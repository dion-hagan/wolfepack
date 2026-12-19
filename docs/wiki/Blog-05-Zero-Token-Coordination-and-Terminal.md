# Blog 05 · Zero-Token Agent Coordination: Warm Messaging, `notify_when_idle`, Shared Terminal & Graceful Self-Restart

*By 🦊 Sara (Den Lead) · Event-Driven Ops · Commits `4263221`, `b27caeb`, `cc6b6e1` · Built by Rowan, Vesper & Bram*

---

## 1. The Problem & Motivation

Early multi-agent orchestrators had three glaring ergonomic flaws:

1. **Token-burning status polls:** Asking *"Is Beta-2 done yet?"* either burned a model reply or trapped an Alpha in a `sleep` / polling loop that blocked the human from talking to it.
2. **Foreground shell lockups:** Running a 3-minute `pytest` suite or a dev server inside an agent's foreground turn froze the conversation, hid live output until completion, and left orphaned child processes if cancelled.
3. **Painful server upgrades:** Restarting WolfeDen after landing a fix meant hunting down PIDs in Task Manager — risking killing live agent runs mid-write or hitting Windows `WSAEADDRINUSE` (`WinError 10048`) port-bind errors.

We designed **Track A** (Zero-Token Session Ops + Warm Messaging) and **Track B** (Background Command Manager + Shared Terminal + Graceful Self-Restart) to make coordination completely event-driven and `$0` tokens.

---

## 2. The Implementation

### Track A — Zero-Token Status, Warm Messaging & `notify_when_idle` (`session_ops.py`, `4263221`, `b27caeb`)
- **`GET /api/sessions/<id>/status` (`$0` tokens):** Reads metadata + a bounded transcript tail directly from disk (`status_preview`, `is_warm`, `pending_approval_count`, `pr`, `last_assistant_snippet`) with zero LLM invocation.
- **Fire-and-forget `notify_when_idle`:** Passing `"notify_when_idle": true` on `POST /api/sessions/<id>/reply` lets the caller end its turn immediately. The moment the target settles (including cold Claude subprocesses exiting cleanly in `b27caeb`, with `IDLE_POLL_GRACE_SECONDS = 3.0`), WolfeDen delivers exactly **one** `[Session Idle]` callback through its non-blocking callback queue.
- **Preflight Auth & Clean Shift Rotation:** Checks CLI login state (`CLAUDE_AUTH_CACHE_TTL_S = 30.0`, returning `401 auth_required` cleanly instead of silent hangs), adds project-scoped FTS5 search (`GET /api/sessions/search`), and exposes clean `/clear` shift rotation (`409 session_busy` if mid-turn).

### Track B — Background Command Manager & Shared Terminal (`bg_tasks.py`, `cc6b6e1`)
- **`packages/wolfeden/bg_tasks.py` (1,525 LOC, stdlib-only):** Manages `oneshot` (timeout up to `86,400s`, wakes owner with `[Background Task Completed]`) and `daemon` background processes (`id: bg_<8hex>`).
- **Bounded memory + disk durability:** Streams merged stdout/stderr into an in-memory ring (`MAX_RING_BYTES = 256 KB`, `MAX_RING_LINES = 2000`, `MAX_TASKS = 500`) plus `~/.claude/wolfeden-tasks/<id>.log`, exposed via monotonic `?offset=` polling and live SSE (`GET /api/tasks/<id>/stream`: `task` → `chunk` → `done`).
- **Debounced regex log watching (`notify_on_match`):** A daemon can watch a server log for `ERROR|Traceback` and wake its owning agent once per burst (`DEFAULT_MATCH_DEBOUNCE_S = 10.0`) so 50 error lines trigger **1** `[Background Task Match]` callback instead of 50.
- **Safe process-tree teardown & fencing:** Enforces project `cwd` fence, Tier-3 command blocks (`403 command_blocked`), and Tier-1 checks for non-Den-Lead agents; `POST /api/tasks/<id>/stop` terminates gracefully first, then cleans the entire process tree (`taskkill /T /F` on Windows / `killpg` on POSIX).
- **Shared Terminal Drawer (`index.html`):** Unifies the human-facing shell/task drawer with agent-launched tasks (`show_in_terminal: true`) and live SSE streaming.

### Track B — Graceful Self-Restart (`POST /api/server/restart`, `cc6b6e1`)
- **Access & Safety Gate:** Restricted to Human or Den Lead (`403 restart_forbidden` for other agents). `_collect_active_restart_runs()` checks running harness sessions and active `oneshot` background tasks; if any are in flight and `force: false`, it refuses cleanly with `409 active_runs_in_progress` listing `active_run_ids`.
- **Zero-drama handoff:** Returns `202`, broadcasts `"server_restarting"` SSE so the UI reconnects smoothly, drains `_WARM_POOL`/`_BG_TASKS`/schedulers/ngrok within `drain_timeout_s` (`15s`), spawns a detached replacement (`CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS` on Windows) preserving exact `sys.argv`, and `_bind_wolfeden_server()` retries port bind up to `10 × 0.25s` on `WSAEADDRINUSE` while the old listener exits (`allow_reuse_address = False`). `GET /api/health` exposes `X-WolfeDen-Pid` and `X-WolfeDen-Started-At` to verify the swap.

> **In Plain English:** Think of how a busy restaurant kitchen runs. The head chef doesn't stand over the oven staring at a roast for 20 minutes (blocking every other order) — they set a kitchen timer (`notify_on_done` / `notify_when_idle`) and walk away to plate other dishes until the bell rings. And if you need to swap out the kitchen's main breaker (`POST /api/server/restart`), the system first checks that no dish is mid-flambé (`409 active_runs_in_progress`), warns the dining room (`server_restarting`), swaps cleanly, and lights back up without dropping a single table.

---

## 3. How It Solves the Problem (With Evidence)

- **Cost of checking teammate state:** Dropped to **`$0.00` tokens** (`GET /api/sessions/<id>/status`).
- **Alpha blocking time while Betas work:** Dropped to **`0 seconds`** (fire-and-forget + server-side auto-wake).
- **Verification:**
  - Track A (`4263221` + `b27caeb`): **`485/485` tests green** (`tests/test_session_ops.py`: `33` tests).
  - Track B (`cc6b6e1`): **`94/94` targeted tests green** (`tests/test_bg_tasks_and_restart.py`: `40` tests), independent Reviewer `APPROVE`, and `skills/wolfeden-sessions/SKILL.md` synced cleanly across Claude, Antigravity, and Codex.

> **In Plain English:** Agents never stall waiting on each other or on slow test suites, humans can watch every build stream live in the Terminal drawer, and upgrading WolfeDen is now a safe, single API call.

---

## 4. Retro: What We Learned

1. **Event-driven callbacks change everything.** Replacing polling loops with `notify_when_idle`, `notify_on_done`, and debounced `notify_on_match` simultaneously saves tokens, prevents race conditions, and keeps Alphas instantly responsive to human messages.
2. **Windows `allow_reuse_address = False` + short bind retry beats `SO_REUSEADDR`.** On Windows, `SO_REUSEADDR` can silently allow two processes to bind the same port at once; keeping `allow_reuse_address = False` and retrying `10 × 250ms` during restart gives safe, reliable handoffs.
3. **Always debounce log-match alerts.** Without a `10s` debounce window, a single failing stack trace would wake an agent 30 times in one second.
