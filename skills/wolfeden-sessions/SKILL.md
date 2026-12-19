---
name: wolfeden-sessions
description: >-
  WolfeDen session status, management and messaging from any agent provider. Use to
  check another session's state for zero tokens, rename or re-model a thread, archive
  yourself when your work is Done, rotate a long Alpha/Beta thread onto a fresh shift,
  search transcripts across your project, or send a warm reply that tells you when the
  target goes idle instead of blocking your turn.
---

# WolfeDen Sessions (`wolfeden-sessions`)

WolfeDen tracks every harness thread across every provider (Claude, CCR, Codex, Antigravity `agy`, OpenRouter/packrun, local GPU). This skill is how you **look at** and **manage** those sessions without burning tokens and without blocking your own turn.

The theme throughout: **status and coordination are free**. Asking "is Beta-3 done yet?" must never cost a model call, and waiting for an answer must never cost you a turn.

## Caller identity (read this first)

Every example below authenticates as *you*. WolfeDen exports these into every launched agent environment:

```bash
# Exported into every launched agent session
: "${WOLFEDEN_URL:=http://127.0.0.1:4100}"
AUTH=(-H "Authorization: Bearer $WOLFEDEN_THREAD_TOKEN")
# Fallback when no bearer token is present (same-project only):
#   -H "X-WolfeDen-Thread-Id: $WOLFEDEN_THREAD_ID"
```

- `WOLFEDEN_THREAD_TOKEN` is your bearer identity: it carries your `thread_id`, `tier` and `project_id`. Prefer it.
- `X-WolfeDen-Thread-Id` identifies you by thread id alone. Use it only as a **read-only fallback** (`GET /status`, `GET /search`); it carries no tier. Every mutating route (`PATCH`, `/clear`, `/archive`, `/pin`, `/reply`) requires `Authorization: Bearer $WOLFEDEN_THREAD_TOKEN` — a thread-id header alone returns `401 auth_token_required`.
- A **human** caller (no headers, or the human UI) has full access across projects. An **agent** caller is fenced to its own project.

## 1. Zero-token session status

```bash
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/sessions/<url-encoded-id>/status"
```

Reads the session's metadata and a **bounded tail** of its transcript from disk. **It calls no LLM — the cost is $0 tokens.** This is the correct way to ask "what is that session doing?" — never send a reply just to find out.

| Field | Meaning |
| --- | --- |
| `id` | Canonical thread id (`harness:run-1`, `claude:<uuid>`, ...) |
| `display_title` | Human-facing title (custom name if set, else auto title) |
| `role` | `alpha` \| `beta` \| `pup` \| `reviewer` \| `worker` \| `manager` \| `""` |
| `status` | `running` \| `done` \| `error` \| `blocked` \| ... |
| `model` | Resolved model id |
| `effort` | Reasoning effort, when the harness reports one |
| `project_id` | Owning project (`null` when unassigned) |
| `cwd` | Working directory currently bound to the thread — rebind it while idle (`PATCH`, §2) or onto a fresh shift (`/clear`, §3) |
| `is_warm` | `true` when a live warm process is holding this thread |
| `archived` | Whether the thread is archived in the sidebar |
| `last_assistant_snippet` | Bounded tail of the last assistant message |
| `status_preview` | The sidebar status line (see the `thread-preview` skill) |
| `status_preview_kind` | `working` \| `action` \| `blocked` \| `done` \| `idle` \| `snippet` \| `""` |
| `pending_approval_count` | Permission prompts waiting on a human or Beta |
| `pr` | Linked PR, when the session opened one |
| `updated_at` | Last activity timestamp |

**Read `status_preview` + `status_preview_kind` first.** A `blocked` or `action` kind means a human decision is outstanding; `is_warm` tells you whether a reply will reach a live process or spin one up.

## 2. Session management and self-archiving

```bash
curl -sS -X PATCH "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/sessions/<url-encoded-id>" \
  -d '{"display_title":"Wolfe — session messaging","model":"claude-opus","effort":"high"}'
```

Updatable fields:

| Field | Notes |
| --- | --- |
| `title` / `display_title` | Sets a custom title (marks the thread as renamed, so auto-titling stops overwriting it) |
| `model` | Requested model for subsequent turns |
| `effort` | Reasoning effort for subsequent turns |
| `cwd` | Rebinds the session's working directory to a different git worktree. **Idle harness sessions only** (`status != "running"` and not `is_warm`). Validated against the project write fence: **`403 outside_project_fence`** when outside it, **`400`** for missing/invalid/null paths, **`409 session_busy`** when running or warm |
| `archived` | `true` / `false` — sidebar archive state |

### Archiving yourself when your work is Done

A Manager or Beta that has finished **all** its cards can retire itself cleanly instead of lingering as a stale sidebar entry:

```bash
# PATCH form
curl -sS -X PATCH "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/sessions/<your-own-id>" -d '{"archived": true}'

# Equivalent convenience route
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/sessions/<your-own-id>/archive" -d '{"archived": true}'
```

Archive yourself only when every card is Done, every PR is merged or closed, and nothing is waiting on you. **Never archive a sibling or a parent** — that is the parent's call, and archiving a parent stops every agent inside it.

### Project fencing

| Caller | Scope |
| --- | --- |
| **Human** | Full access to every project and every session |
| **Alpha / Beta (agent)** | Own project only |
| **Pup** | Own project, read-mostly; may not mutate siblings |

- Inspecting or mutating a session in another project returns **`403 cross_project_denied`**.
- A Pup attempting to mutate a sibling session returns **`403 pup_mutation_denied`**.
- A Pup may still read status, and may archive itself.

Do not attempt to work around a fence. If a Pup needs a sibling changed, it asks its Beta; if a Beta needs another project, it asks its Project Lead Alpha (see the `project-bridge` skill).

## 3. Clean shift rotation (`/clear`)

Long Alpha/Beta threads accumulate two kinds of baggage: repeated in-place compactions that keep re-summarising an ever-larger transcript, and finished children nested underneath. Rotating gives the thread a **fresh 0%-context shift** that inherits its identity (title, role, project, pins) while the old shift stays fully searchable through Recall.

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/sessions/<url-encoded-id>/clear" \
  -d '{}'
```

- **Rotatable roles:** `alpha`, `beta`, `wolfe`, `manager`. **Pups, reviewers and workers are never rotated** — their lifetime is bounded by the card they were spawned for. For a non-rotatable role, or when you pass `{"mode": "in_place"}`, the session resets in place instead of being replaced.
- **Claude threads** receive a native `/clear`; other providers get the equivalent fresh-shift handoff.
- **Refuses with `409 session_busy` when a turn is in flight.** Rotation never interrupts live work — wait for the turn to finish, or use `notify_when_idle` (§5) to be told when it does.
- Rotation is normally **automatic**: WolfeDen rotates an eligible idle thread once it crosses the configured compaction or child-thread limit. Manual `/clear` is for "rotate now, deliberately" — for example starting a genuinely new phase of work.

### Reusing a named Beta in a new git worktree

Pass `"cwd"` (plus optionally `"display_title"` / `"label"`) to rebind the fresh shift to a different working directory — the pattern for rotating an idle named Beta onto a new worktree instead of spawning a throwaway Beta:

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/sessions/<url-encoded-id>/clear" \
  -d '{"cwd": "C:/code/myrepo-wt/feature-branch"}'
```

- **`cwd` is validated before anything rotates:** it must be an absolute, existing directory inside the project write fence — **`403 outside_project_fence`** when it is not (read-only `extra_dirs` and other projects' roots count as outside), **`400`** for a missing, relative or non-string path.
- The **fresh 0%-context shift is bound to the new `cwd`** and inherits its persona: `display_title` (unless overridden), `role`, `project_id`, `parent_id` and `model`; an optional `"label"` renames the sidebar entry.
- The **previous shift is automatically archived**, cascading cleanly to its finished direct Pups, so the sidebar keeps exactly **one live thread per named Beta**.
- **Refuses with `409 session_busy` when a turn is in flight** — the same guard as the rotation above.

## 4. Project-scoped transcript and session search

```bash
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/sessions/search?q=flaky+auth+test&limit=20"
```

Backed by a local **SQLite FTS5** index plus metadata matching, so it returns in milliseconds without a model call.

| Param | Meaning |
| --- | --- |
| `q` | Query text (required). Punctuation is escaped for you — a query like `side-by-side` never raises an FTS5 syntax error |
| `limit` | Max results (optional) |
| `provider` | Filter to one provider (optional) |
| `role` | Filter by role, e.g. `beta` (optional) |
| `project_id` | **Human callers only.** Agents are scoped automatically to their own project |

Results are **automatically scoped to your project** — an agent cannot search another project's transcripts, and passing a different `project_id` returns `403 cross_project_denied`. Use this to find *why* a decision was made ("did we already rule out Redis TTL 60s?") without re-reading a whole transcript into your context.

## 5. Warm live replies and `notify_when_idle`

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/sessions/<url-encoded-id>/reply" \
  -d '{"message":"Blocked on the flaky auth test — is it yours or mine?"}'
```

### Warm pool

When `warm_sessions_enabled` is on, WolfeDen keeps a pool of live processes (`_WARM_POOL`) and **reuses** them:

- A reply to a warm session lands in the existing process, keeping the **prompt cache warm** — materially cheaper and faster than a cold start.
- WolfeDen **never cold-spawns on top of a busy session**. If the target is mid-turn, `is_warm` plus the busy check tell you to wait rather than stack a second process.

### Preflight auth check

Before dispatching, WolfeDen verifies the standalone CLI is logged in. If it is not, the reply returns **`401`** with:

```json
{ "code": "auth_required", "error": "..." }
```

That is a **human** action, not a retry: the human owner must run `claude auth login` (or the provider's equivalent). Do not retry in a loop; surface it to the human and end your turn.

### `notify_when_idle` — wait without blocking

The single most useful field here. Adding it turns a reply into **fire-and-forget**:

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/sessions/<beta-id>/reply" \
  -d '{"message":"Ready for your review pass on the export fix.",
       "notify_when_idle": true,
       "notify_target_thread_id": "'"$WOLFEDEN_THREAD_ID"'"}'
```

- **End your turn immediately after sending.** Never poll, never `sleep`, never loop on `/status` waiting for the target. Polling burns tokens and blocks the human from talking to you.
- `notify_target_thread_id` defaults to **your own `thread_id`**, so you can omit it when you want the callback to come back to you.
- When the target finishes its turn, WolfeDen delivers **one** structured `[Session Idle]` callback to your thread via the **non-blocking callback queue**. One notification per subscription — not a stream.

This is the correct pattern for Alpha → Beta and Beta → Pup delegation: dispatch, end your turn, and let the callback wake you.

## 6. Background commands and shared terminal (`/api/tasks/*`)

Long-running or noisy commands do not belong in your foreground turn. The **Background Command Manager** runs them as child processes, captures merged stdout/stderr into a bounded ring plus an on-disk log, streams the output live, and wakes your session when it matters. The WolfeDen **Terminal drawer** (the shared terminal panel) is the human-facing view of the same tasks.

### Start a task

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/tasks/start" \
  -d '{
        "command": "python -m pytest tests/ -q",
        "cwd": "C:/code/myproject",
        "kind": "oneshot",
        "timeout_s": 900,
        "notify_on_done": true,
        "notify_on_match": "ERROR|Traceback",
        "min_interval_s": 10,
        "show_in_terminal": true,
        "label": "pytest-run"
      }'
```

Returns **`202`** with the task snapshot (`id` matches `bg_[0-9a-f]{8}`).

| Field | Meaning |
| --- | --- |
| `command` | String (run through the shell) or list of strings (spawned directly). Required |
| `cwd` | Working directory. Humans: any existing directory. Agents: inside their project fence |
| `kind` | `"oneshot"` (default) or `"daemon"` (survives as a service; add `health_url`/`ready_regex` for probes) |
| `timeout_s` | Oneshot cap (default 3600, max 86400); `0` on a daemon means no timeout |
| `notify_on_done` | Wake the owner with `[Background Task Completed]` when it settles (default: on for agent oneshots) |
| `notify_on_match` | Regex; each matching output line wakes the owner with `[Background Task Match]` |
| `min_interval_s` | Debounce between match wakes (default `10` seconds) — a burst of 50 matching lines is one wake |
| `show_in_terminal` | `true` (default) lights the task up in the Terminal drawer |
| `label` | Human-friendly name shown in the drawer and wake messages |

### List, inspect and stream

```bash
# Agents always get the background-task list; humans pass ?type=bg (or any filter)
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/tasks?type=bg"
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/tasks?status=running&kind=daemon&owner_thread_id=$WOLFEDEN_THREAD_ID"

# Bounded tail (default 200 lines) or resume from a byte offset
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/tasks/<id>?tail=200"
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/tasks/<id>?offset=1024"

# Live SSE stream: a "task" snapshot frame, then "chunk" frames, then one "done" frame
curl -sS -N "${AUTH[@]}" "$WOLFEDEN_URL/api/tasks/<id>/stream"

# Stop: graceful terminate first, whole-process-tree kill if it ignores that
curl -sS -X POST "${AUTH[@]}" "$WOLFEDEN_URL/api/tasks/<id>/stop"
```

`GET /api/tasks/<id>` returns `{task, output, next_offset, truncated}` — `next_offset` is monotonic, so `?offset=<next_offset>` resumes exactly where you left off. The bare human `GET /api/tasks` keeps the Kanban board shape (`tasks`, `active_count`, `archived_count`, `workload_guard`) and adds `bg_tasks` alongside it.

### Wake-ups and fencing

- **Completion wake:** when a task settles and `notify_on_done` is on, the owner receives one structured `[Background Task Completed]` message (status, exit code, duration, bounded tail) through the same non-blocking callback queue as `[Session Idle]`. End your turn after dispatching; the wake brings you back.
- **Monitor wake:** with `notify_on_match`, each line matching the regex triggers one `[Background Task Match]` wake, debounced by `min_interval_s` (default `10s`). This is the cheap "watch the log for me" pattern.
- **Fencing:** an agent's `cwd` must sit inside its project fence, and `command` is checked against the project permission policy — Tier-3 (human-only) commands are blocked for everyone (`403 command_blocked`), and non-Den-Lead agents additionally need a Tier-1 (auto-approve) match (`403 permission_denied` otherwise).
- **Ownership:** agents may only inspect or stop tasks they own or that belong to their descendants. Another project's task is `403 cross_project_denied`; an unrelated sibling in the same project is `403 task_access_denied`. Mutating routes require the Bearer token (`401 auth_token_required`); a thread-id header alone cannot start or stop tasks.

## 7. Graceful WolfeDen self-restart (`POST /api/server/restart`)

Upgrading WolfeDen should not require finding the process and killing it. This route drains the server, spawns a detached replacement on the same port, and exits — the UI reconnects automatically.

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/server/restart" \
  -d '{"force": false, "drain_timeout_s": 15}'
```

- **Who may call it:** the **Human** owner or the **Den Lead** (`WOLFEDEN_SCOPE=den`) only. Regular Project Alphas, Betas and Pups get **`403 restart_forbidden`**, and restart is disabled outright in `DEMO_MODE`.
- **`409 active_runs_in_progress`:** with `force: false`, running harness sessions and active `oneshot` background tasks block the restart. The body lists `active_run_ids` and a `hint` (retry with `force=true` or wait). `force: true` restarts anyway and reports what was in flight as `active_runs_at_restart`.
- **`202` response:** `{"ok": true, "restarting": true, "pid": <old pid>, "active_runs_at_restart": [...]}`. The old pid broadcasts a `"server_restarting"` SSE event, then the replacement process respawns detached and retries the port bind briefly while the old listener exits (`EADDRINUSE` resolves in a couple of seconds instead of failing startup).
- **`409 restart_in_progress`:** a second restart request while one is pending is a conflict, not a re-schedule.
- **Verifying the swap:** `GET /api/health` answers `{"ok": true}` with `X-WolfeDen-Pid` and `X-WolfeDen-Started-At` headers — a new pid/start time means the restart landed.

## Rules of thumb

- **Check status before you reply.** `/status` is free; a reply costs tokens and interrupts someone's work.
- **Never block your turn waiting on another session.** Send with `notify_when_idle: true` and end your turn. Server-side auto-wake delivers the callback when the target goes idle.
- **Read `status_preview_kind` first** when sweeping the sidebar: `blocked` and `action` need a human; `working` and `done` do not.
- **Archive yourself, never a peer.** Archiving a parent stops every agent inside it.
- **Stay inside your project fence.** Cross-project needs go through your Alpha (see `project-bridge`), not through an endpoint you are not allowed to call.
- **Treat `401 auth_required` and `409 session_busy` as signals, not errors to retry** — the first needs the human to log in, the second needs the target to finish its turn.
