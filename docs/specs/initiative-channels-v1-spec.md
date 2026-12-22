# Token-Safe Initiative & System Channels v1 — Design Spec

- **Bead:** `wp-m2a.1` (Initiative `wp-m2a`: *Token-Safe Initiative & System Channels*)
- **Authors:** Rook (`@rook` / `torin`, Platform & Ops Alpha) + Sable (`@sable`, UI/UX & Docs Alpha)
- **Status:** Draft v1.0 (ready for `@sable` UX sign-off -> unlocks `wp-m2a.2` backend & `wp-m2a.3` frontend)
- **Date:** 2026-12-22
- **Related Specs & Epics:** `wp-06a.15` (Team Den Layout Phase 2), `wp-3qi` ([wolfeden-plugin-system-spec.md](./wolfeden-plugin-system-spec.md)), `wp-4y0.30` (paid-route delivery gates)

---

## 0. Executive Summary & Non-Negotiable Invariants

Today, the `# Channels` group in Team Den (`packages/wolfeden/js/team-den-phase2.js`) only lists ephemeral multi-agent **Councils**. Every time a project wants shared visibility across an Initiative (Bead state changes, PR/review verdicts, Pulse checkpoints, or Alpha/Beta handoff notes), either a human has to open separate DMs or agents have to wake each other through heavy Bridge/Council turns.

**Initiative & System Channels v1** adds persistent, log-first, token-safe rooms scoped per project:
- **Initiative Channels (`#init-<epic-id>`):** Auto-provisioned for every Initiative Epic (`issue_type == "epic"`, `label == "initiative"`) and auto-archived when the Initiative closes.
- **0-Token System Channels (`#ops-pulse`, `#deploys`):** Auto-seeded per project (and on `#den`) and populated directly by WolfeDen server hooks at **0 LLM tokens**.
- **Custom Channels (`#<slug>`):** Optional human- or Alpha-created project channels (e.g., `#release-v1-4`).
- **Councils** remain first-class multi-agent deliberation rooms, cleanly separated in the sidebar with their own badge so zero existing Council UX breaks.

### Five Non-Negotiable Token & Safety Invariants
1. **Zero-Wake-by-Default:** Posting a message to any channel appends to JSONL and fans out over SSE at **0 LLM tokens**. Nobody wakes unless explicitly `@handle`-mentioned.
2. **No Broadcast Wakes:** `@all`, `@everyone`, `@here`, and `@channel` NEVER wake agents. They are accepted as plain text and reported in `wake_results` as `ignored_broadcast`.
3. **Bounded Unread Delta Only:** When an explicit `@handle` wakes a target agent, WolfeDen injects **only** unread messages since that thread's cursor (`seq > cursor`), hard-capped at **`<= 10 messages`** and **`<= 2,048 UTF-8 bytes`** (+ optional `<= 280 char` pinned summary). Full channel history is NEVER injected into an agent prompt.
4. **Loop & Budget Guards:** Every `@mention` wake enforces hop-limit **`<= 2`**, per-`(channel_id, target_thread_id)` cooldown **`30s`**, self-mention suppression, per-message wake fan-out cap (**`<= 2`** for agent senders, **`<= 3`** for human senders), plus `wp-4y0.30` paid-route (`blocked` / `requires_confirmation`) and Pulse `lock_drain` gates.
5. **Same-Project Fence:** `@handle` in a channel resolves ONLY within the channel's `project_id`. Cross-project communication stays strictly on `#<project-slug>` Project Bridge (`bridge.py`).

---

## 1. Storage Layout, Schemas & `/api/channels` REST + SSE Contract

### 1.1 Module & On-Disk Layout
New Python stdlib-only module: **`packages/wolfeden/channels.py`** (no external dependencies; mirrors `projects.py`, `bridge.py`, and `task_ledger.py` atomic I/O patterns).

```text
~/.wolfepack/projects/<project_id>/channels/
  index.json            # Atomic JSON manifest of all channels in this project
  cursors.json          # Atomic per-thread read/wake watermarks { "<thread_id>": { "<channel_id>": { "last_read_seq": 42, "last_wake_ts": "..." } } }
  <channel_id>.jsonl    # Append-only UTF-8 LF newline-delimited messages (1 JSON object per line)
```

- **Den-level system channels** (`#ops-pulse`, `#deploys` across all projects) live under `~/.wolfepack/projects/den/channels/` using the reserved `project_id = "den"` (same convention as `bridge.DEN_PROJECT_ID`).
- **Atomicity & Concurrency:**
  - `index.json` and `cursors.json` write via sibling temp file + `fsync` + `os.replace` with Windows `PermissionError` short-backoff retries, guarded by a per-project `threading.RLock`.
  - `<channel_id>.jsonl` appends under the same per-project lock, assigning a strictly monotonic integer `seq` (`1, 2, 3, ...`) tracked on the channel record in `index.json` (and reconciled from file tail on startup if a crash occurs mid-write).
  - Path validation rejects `..`, symlinks, and non-matching channel IDs (`^ch_[a-z0-9_-]{4,64}$`).

### 1.2 Channel Metadata Schema (`index.json` entry)
```json
{
  "id": "ch_init_wp-m2a",
  "project_id": "proj_ad9bad73",
  "slug": "init-wp-m2a",
  "display_name": "#init-wp-m2a",
  "title": "Initiative: Token-Safe Initiative & System Channels",
  "kind": "initiative",
  "initiative_id": "wp-m2a",
  "status": "active",
  "pinned_summary": "v1 spec in review; backend wp-m2a.2 + UI wp-m2a.3 next.",
  "topic": "Persistent JSONL channels, 0-token feeds & bounded @mention wakes",
  "created_by": "system",
  "created_at": "2026-12-22T11:05:00Z",
  "updated_at": "2026-12-22T11:12:30Z",
  "archived_at": null,
  "last_seq": 14,
  "last_message_at": "2026-12-22T11:12:30Z",
  "last_message_preview": "Rook: Spec draft ready for @sable UX sign-off",
  "wake_policy": {
    "allow_agent_mentions": true,
    "max_delta_messages": 10,
    "max_delta_bytes": 2048,
    "max_hops": 2,
    "cooldown_sec": 30
  }
}
```

- `kind` enum: `"initiative" | "system" | "custom"`.
- `status` enum: `"active" | "archived"`.
- System channels (`#ops-pulse`, `#deploys`) default to `wake_policy.allow_agent_mentions = false` so automated ops feeds never accidentally trigger LLM wakes (human `@mentions` in system channels still work if needed, or may be explicitly enabled).

### 1.3 Message Record Schema (`<channel_id>.jsonl` line)
```json
{
  "id": "cmsg_20261222111230_00014",
  "channel_id": "ch_init_wp-m2a",
  "project_id": "proj_ad9bad73",
  "seq": 14,
  "ts": "2026-12-22T11:12:30Z",
  "kind": "note",
  "author": {
    "kind": "agent",
    "handle": "rook",
    "display_name": "Rook",
    "emoji": "♜",
    "thread_id": "harness:20261222-004632-cfdcfa",
    "role": "alpha"
  },
  "body": "Drafted docs/specs/initiative-channels-v1-spec.md. @sable please review §5 sidebar & composer UX.",
  "refs": ["wp-m2a.1", "docs/specs/initiative-channels-v1-spec.md"],
  "mentions": ["sable"],
  "hop_count": 0,
  "wake_results": [
    {
      "handle": "sable",
      "target_thread_id": "harness:20261222-093354-e38fc9",
      "status": "woken",
      "delta_count": 3,
      "delta_bytes": 612,
      "hop_count": 1
    }
  ],
  "meta": {}
}
```

- `kind` enum: `"note" | "system" | "bead_event" | "pulse_event" | "deploy_event" | "review_verdict" | "handoff" | "summary"`.
- `body` hard limit: **4,000 UTF-8 bytes** (matching `bridge.py` envelope discipline; link files/PRs via `refs[]` rather than pasting logs).
- `author.display_name` MUST always carry the true sender name (human name or Alpha/Beta persona name, never raw model ID — aligns with `wp-06a.23`).

### 1.4 REST API Contract (`/api/channels*`)

All endpoints respect WolfeDen's existing local auth / bearer thread-token fence (`server.py` caller resolution):
- **Human / Den Lead:** Full access across projects (Den Lead respects `only_when_no_live_lead` for direct wakes, while read & 0-token log posts are allowed).
- **Project Alpha / Beta / Pup:** Strictly fenced to their own `project_id` (`403 project_fence_violation` on cross-project channel access).
- **Pups:** May read project channels and post **0-token** notes (`kind: "note" | "handoff"`), but **cannot wake Alphas/Betas via `@mention`** unless `allow_pup_mentions` is enabled (default `false` -> mentions are logged as plain text with `status: "suppressed_pup_fence"`; Pups escalate blockers via `STATUS: BLOCKED` to their parent Beta).

| Method & Path | Purpose | Query / Body | Response |
| :--- | :--- | :--- | :--- |
| `GET /api/channels` | List channels for a project (auto-reconciles active Initiative epics & system channels on read if stale) | `?project_id=<pid>&include_archived=0\|1&kind=initiative\|system\|custom` | `200 { "channels": [...], "unread_by_channel": { "ch_...": 3 } }` |
| `POST /api/channels` | Create a custom channel (Human or Alpha only; `403` for Beta/Pup) | `{ "project_id", "slug", "title", "topic?", "pinned_summary?" }` | `201 { "ok": true, "channel": {...} }` (409 on duplicate slug) |
| `GET /api/channels/<id>` | Get single channel metadata + Initiative Bead summary (if `kind=="initiative"`) | `?project_id=<pid>` | `200 { "channel": {...}, "initiative": {...}? }` |
| `PATCH /api/channels/<id>` | Update `title`, `topic`, `pinned_summary`, or `wake_policy` (Human or Alpha only) | `{ "pinned_summary"?: "...", "topic"?: "...", "wake_policy"?: {...} }` | `200 { "ok": true, "channel": {...} }` |
| `GET /api/channels/<id>/messages` | Fetch paginated messages | `?since=<seq>&before=<seq>&limit=50` (default `50`, max `200`) | `200 { "channel_id", "messages": [...], "last_seq", "has_more": bool }` |
| `POST /api/channels/<id>/messages` | Append a message (0-token by default; optional explicit `@handle` wake) | `{ "body", "kind"?: "note", "refs"?: [...], "no_wake"?: false, "meta"?: {} }` | `201 { "ok": true, "message": {...}, "wake_results": [...] }` |
| `POST /api/channels/<id>/read` | Advance caller thread's (or human UI's) read cursor | `{ "seq": 14, "thread_id"?: "..." }` | `200 { "ok": true, "last_read_seq": 14 }` |
| `POST /api/channels/<id>/archive` | Archive or unarchive a channel (Human or Alpha only; cannot archive `#ops-pulse`/`#deploys`) | `{ "archived": true\|false, "reason"?: "..." }` | `200 { "ok": true, "channel": {...} }` |

- **`no_wake: true` override:** Lets scripts, humans, or agents reference `@handle` in a status log or summary without triggering a wake (`wake_results[].status = "suppressed_no_wake"`).
- **Human mutation guard:** Follows `server.py`'s existing auth policy (agent bearer tokens work for in-fence Alpha/Beta/Pup channel reads/posts; unauthenticated remote/untrusted callers fail closed with `401`).

### 1.5 Real-Time SSE Contract (`/api/events`)
Reuse WolfeDen's existing global SSE hub (`/api/events`, `server.py:25086`) — no second SSE connection needed (keeps browser HTTP/1.1 connection pool under the 6-connection limit!).
Emit three lightweight JSON event types on `/api/events`:
- `channel_created`: `{ "type": "channel_created", "project_id", "channel": {...} }`
- `channel_message`: `{ "type": "channel_message", "project_id", "channel_id", "seq", "message": {...} }`
- `channel_updated`: `{ "type": "channel_updated", "project_id", "channel_id", "status", "pinned_summary", "last_seq", "archived_at" }`

The Team Den UI subscribes once on `/api/events`, updates sidebar unread badges in O(1), and appends live rows when viewing the matching channel.

---

## 2. Initiative Auto-Provisioning & Auto-Archival Lifecycle

Initiative channels stay in 1-to-1 sync with Beads Initiative Epics (`issue_type == "epic"` and `"initiative"` in `labels`) without manual creation or cleanup:

1. **Deterministic ID & Slug Mapping:**
   - `id = f"ch_init_{epic_id}"` (e.g., `ch_init_wp-m2a`).
   - `slug = f"init-{epic_id}"` (e.g., `init-wp-m2a`), `display_name = f"#init-{epic_id}"`, `title = epic.title`.
   - Using the immutable Bead epic ID guarantees zero slug collisions and stable links even if the epic title is edited.
2. **Auto-Provision Triggers (Idempotent, 0 Tokens):**
   - **On `POST /api/beads` (create):** If `issue_type == "epic"` and `"initiative"` in `labels`, immediately call `channels.ensure_initiative_channel(project_id, epic)` and append a 0-token `system` kickoff line (`"Channel provisioned for Initiative <epic_id>: <title>"`).
   - **On `GET /api/channels` / `sync_initiative_channels(project_id)`:** Reconciles against `beads_store.list_beads(issue_type="epic")` (debounced <= once per 30s per project) so epics created via `bd create` CLI outside the HTTP API also appear automatically.
   - **On `PATCH /api/beads/<id>` (edit):** If an epic's title changes, sync `channel.title`. If a closed epic is reopened (`status` -> `open` or `in_progress`), auto-unarchive `ch_init_<epic_id>` and log `"Initiative reopened — channel restored"`.
3. **Auto-Archive Trigger (0 Tokens):**
   - **On `POST /api/beads/<id>/close` or `PATCH` to `closed`** (or detected during reconciliation):
     - Append a final 0-token `summary` message recording close reason, timestamp, and child Bead count (`"Initiative wp-m2a closed (4/4 child Beads closed). Archiving channel."`).
     - Set `channel.status = "archived"` and `channel.archived_at = utc_now()`.
     - Archived channels remain 100% readable via `include_archived=1` and searchable, but stop accepting new posts (`409 channel_archived`) until reopened.
4. **System Channels Auto-Seeding:**
   - Every active project automatically seeds two non-archivable `kind: "system"` channels on first load:
     - **`#ops-pulse`** (`ch_sys_ops_pulse`): Pulse checkpoints, wind-down/lock/auto-resume notices, Janitor sweep summaries, fleet failover events.
     - **`#deploys`** (`ch_sys_deploys`): Merged commits/PRs, CI/review verdicts, release checkpoints, and staging/prod deploy notices.

---

## 3. 0-Token Server-Emitted Feeds & Event Hooks

All automated channel traffic is emitted directly by Python server code via `channels.append_system_event(...)` — **zero LLM calls, zero `wake_results`, zero token cost**:

| Source Module | Trigger Event | Target Channel | `kind` | Compact Format Example |
| :--- | :--- | :--- | :--- | :--- |
| `beads_store.py` / `server.py` (`/api/beads*`) | Child Bead created, claimed (`in_progress`), blocked, or closed | `ch_init_<parent_epic_id>` (if parent is an Initiative epic) | `bead_event` | `[Bead] wp-m2a.2 -> in_progress (Rook): Implement /api/channels JSONL backend` |
| `pulse.py` (`PulseController`) | Phase transition (`wind_down`, `lock_drain`, restart completed / `boot_auto_resume`) | `#ops-pulse` (project + `#den`) | `pulse_event` | `[Pulse] Restart completed on HEAD cc68352 (drift: 0, resumed 2 Lead Alphas)` |
| `janitor.py` | Live Janitor sweep completes with `actions_taken > 0` | `#ops-pulse` (`#den`) | `pulse_event` | `[Janitor] Sweep pruned 2 stale worktrees, 0 leaked projects` |
| `pr_monitor.py` / review verdict hooks | PR opened/merged or Reviewer Pup finishes (`APPROVE` / `CHANGES_REQUESTED`) | `ch_init_<epic_id>` (when Bead linked) + `#deploys` (on merge) | `review_verdict` / `deploy_event` | `[Review] wp-m2a.2 APPROVED by local-basalt (0 Must-fix, 42 passed)` |
| `server.py` (`_trigger_pack_failover`) | Pack failover / standby promotion | `#ops-pulse` (affected project + `#den`) | `pulse_event` | `[Failover] Promoted standby pack codex (neon 7d quota 92%)` |

- **Deduplication:** System event hooks accept an optional `dedup_key` (e.g., `f"pulse:{window_id}:{phase}"` or `f"bead:{bead_id}:{status}:{revision}"`). If the tail 20 messages already contain the same `dedup_key`, the duplicate is silently dropped so retries/reconciles never spam `#ops-pulse` or `#init-*`.

---

## 4. Zero-Wake `@mention` Delta Routing & Passive Turn Digest

### 4.1 Mention Parsing & Target Resolution
1. Strip fenced code blocks (```` ```...``` ````) and inline code spans (`` `...` ``) before scanning for mentions so code snippets never accidentally wake agents.
2. Match `@([a-zA-Z0-9_-]{2,32})` preceded by start-of-string or whitespace/punctuation (`^|[\s(\[,]`).
3. **Broadcast blocklist (hard reject):** `{"all", "everyone", "here", "channel", "pack", "team"}` -> NEVER wake; record `{ "handle": h, "status": "ignored_broadcast" }`.
4. **Same-project resolution:** Resolve each unique handle (preserving order) against active Alphas and named Betas in `channel.project_id` (matching handle, alias e.g. `rook`/`torin`, or display name stem; prefer the live non-archived seat for that handle in `channel.project_id`).
   - Unknown handle -> `status: "unknown_handle"`.
   - Handle exists only in *another* project -> `status: "cross_project_refused"` (hint: use `#<project>` Bridge).
   - Sender == target (`target_thread_id == sender_thread_id`) -> `status: "suppressed_self"`.
   - Sender is a Pup (`role == "pup"`) and `allow_pup_mentions` is false -> `status: "suppressed_pup_fence"`.

### 4.2 Loop, Fan-Out & Cost Guardrails
Before delivering a wake to each resolved target:
1. **Fan-out cap:** Max **`2`** woken targets per agent-authored message (`3` for human-authored). Additional handles on the same message get `status: "suppressed_mention_cap"`.
2. **Hop-limit loop breaker:** Compute `next_hop = sender_hop_count + 1` (human messages reset `hop_count = 0`; agent messages inherit the triggering channel wake's `hop_count` if sent within the same turn). If `next_hop > wake_policy.max_hops` (default **`2`**), suppress wake with `status: "suppressed_hop_limit"`.
3. **Per-target cooldown:** If `now - cursor[target_thread_id][channel_id].last_wake_ts < wake_policy.cooldown_sec` (default **`30s`**), suppress wake with `status: "suppressed_cooldown"` and `retry_after_sec`. (Human-authored messages bypass cooldown so the CEO is never throttled.)
4. **Paid-route & Pulse safety gates:**
   - Run the same `_providers.resolve_model_route()` check enforced in `wp-4y0.30`: if `route.get("blocked")` or `route.get("requires_confirmation")`, refuse wake (`status: "blocked_paid_route"`, surface `last_callback_blocked_reason` without spending paid API credits).
   - If `pulse.phase == "lock_drain"`, defer wake (`status: "deferred_pulse_drain"`) instead of spawning mid-restart.

### 4.3 Bounded Unread Delta Envelope (`<= 10 msgs` / `<= 2,048 bytes`)
When all checks pass, assemble the wake prompt strictly from unread messages (`seq > last_read_seq` for `(target_thread_id, channel_id)`):
1. Select messages with `seq > last_read_seq` up to and including the triggering message.
2. Slice to at most the **newest `max_delta_messages` (`10`)** messages.
3. Format each message compactly as `[#<seq> <HH:MMZ> <author.display_name>]: <body_snippet>` and trim oldest lines first until the formatted delta block is **`<= 2,048 UTF-8 bytes`** (guaranteeing at least the triggering message itself, truncated to `<= 1,600 bytes` if needed).
4. Record `truncated_count` if older unread messages were dropped so the agent can selectively pull `GET /api/channels/<id>/messages?since=<cursor>` only if needed.
5. Wrap in a structured envelope:

```text
[Channel Mention | #init-wp-m2a | hop: 1/2 | delta: 3/3 msgs (612B)]
Pinned: v1 spec in review; backend wp-m2a.2 + UI wp-m2a.3 next.
---
[#12 11:08Z System]: [Bead] wp-m2a.1 -> in_progress (Rook)
[#13 11:11Z Rook]: Locked JSONL layout & 2KB delta cap.
[#14 11:12Z Rook]: Drafted docs/specs/initiative-channels-v1-spec.md. @sable please review §5 sidebar & composer UX.
---
Reply to channel (0 tokens unless you @mention): POST /api/channels/ch_init_wp-m2a/messages
```

6. Deliver into `target_thread_id` via WolfeDen's existing non-blocking `_deliver_session_reply(...)` (queued cleanly if the target is mid-turn; never blocks the HTTP `POST /api/channels/<id>/messages` caller).
7. Immediately advance `cursors[target_thread_id][channel_id].last_read_seq = trigger_msg.seq` and `last_wake_ts = now_iso`.

### 4.4 Passive 1-Line Unread Channel Digest Header (Natural Turns)
In `packages/wolfeden/server.py` right next to `[Pulse: ...]` and `[Project Inbox: ...]` injection (`L33070-33105`), inject a **single passive line** ONLY when an Alpha or Beta receives a natural turn AND has unread messages in `>= 1` active project channel (excluding any channel whose mention triggered that exact turn):

```text
[Channels: #init-wp-m2a (3 new), #ops-pulse (1 new) — GET /api/channels/<id>/messages?since=<seq>]
```

- Hard cap: top **3** channels by newest unread `last_message_at`, total line length **`<= 180 chars`** (~35 tokens).
- Duplicate guard: skip if `"[Channels:"` is already present in `msg_body`.
- Zero extra wakes, zero history dump — agents pull only what is relevant to their current task.

---

## 5. Team Den `# Channels` Sidebar & `@mention` Composer UX (`wp-m2a.3` — `@sable`)

### 5.1 Sidebar Structure (`packages/wolfeden/js/team-den-phase2.js`)
Upgrade `groupSidebarItems()` and `syncSidebar()` (`team-den-phase2.js:256, 945-1075`) so the left sidebar's `# Channels` section renders clean, scannable channel rows while preserving existing Council threads:

1. **Section Ordering inside `# Channels`:**
   - **System** (pinned compact rows at top): `#ops-pulse`, `#deploys` — subtle gear/signal icon, muted count pill when unread, never shouts with warm amber unless a failure/alert event arrived.
   - **Initiatives**: `#init-<epic-id>` sorted by latest activity — displays short Initiative title (`Initiative: ` prefix stripped for scannability), Bead status dot (`in_progress` emerald / `open` slate), and unread count pill (`3`). Archived Initiative channels fold behind a collapsed *"Archived (N)"* toggle.
   - **Custom** (if any exist): `#<slug>` + `+` button in the `# Channels` header to create a custom channel (Human/Alpha).
   - **Councils** (kept visibly distinct): Existing multi-agent Council rows remain accessible under a `Councils` sub-group (or icon badge) with their `+ New Council` button intact so zero existing workflows break.

### 5.2 Channel Stage & Header
Selecting any channel switches the main pane into the **Channel View** (sharing the unified 48px Team Den header height):
- **Header:** `#init-wp-m2a` + Initiative title + clickable Bead epic pill (deep-links to `/tasks?bead=wp-m2a`) + **Filter chips** (`All` | `Notes` | `Events`) + **Archive** toggle (hidden on system channels).
- **Pinned Summary Banner:** Compact collapsible 1-line strip showing `pinned_summary` (inline-editable by Human) + live child Bead progress (`2/4 done`).
- **Message Timeline:**
  - **System / Bead / Pulse / Deploy rows (`bead_event`, `pulse_event`, `deploy_event`, `review_verdict`, `system`):** Dense single-line log rows with muted timestamp (local timezone via `Intl.DateTimeFormat`), small category pill, and clickable `refs[]` file/Bead links.
  - **Human & Agent Notes (`note`, `handoff`, `summary`):** Full message row with true sender name + emoji/monogram avatar (`wp-06a.23`), highlighted `@handle` pills, `refs[]` chips, and a subtle wake receipt pill when a wake occurred (e.g., `Woke @sable · 3 msgs / 612B` or `0-token log`).
  - **Live SSE streaming:** Appends incoming `channel_message` events in real time; auto-calls `POST /api/channels/<id>/read` when scrolled to bottom.

### 5.3 Token-Aware `@mention` Composer
- **Default state (Zero-Wake reassurance):** Displays a quiet emerald/muted badge right inside the composer footer: **`0-token log · posts do not wake agents`**.
- **Explicit `@mention` preview:** As soon as the user types `@`, show a keyboard-navigable autocomplete popover listing active project Alphas & Betas (handle + emoji + role + presence dot). When valid `@handle`(s) are present in the draft, the composer badge dynamically switches to warm amber:
  **`Will wake @sable (bounded delta <=10 msgs / 2KB)`** — plus a toggleable *"Log only (no wake)"* checkbox (`no_wake: true`).
- **Broadcast guard inline:** Typing `@all`, `@everyone`, or `@here` shows a subtle inline tooltip: *"Broadcast mentions do not wake agents — mention a specific @handle to wake."*
- **Responsive & Theme Rules:** Strictly uses WolfeDen CSS variables (`--bg`, `--surface`, `--surface-2`, `--text`, `--muted`, `--accent`, `--ok`, `--warn`, `--danger`), dark/light safe, with touch-friendly 44px targets on iPad/iOS (`wp-06a.25`).

---

## 6. Alignment with Plugin `events.schema@1` (`wp-3qi`) & Core Contracts

To keep `wp-m2a` cleanly integrated with Wren's Plugin System (`docs/specs/wolfeden-plugin-system-spec.md`, `packages/wolfeden/core-contracts.json`):

1. **Reserved Route Prefix (`core-contracts.json`):**
   - Add `"/api/channels"` to `reservedRoutePrefixes` alongside `/api/beads`, `/api/permissions`, `/api/updates`, and `/api/pulse` so no plugin can shadow core channel endpoints.
2. **Read-Only Plugin Event Bus (`events.schema` `1.0.0 -> 1.1.0`, additive minor bump):**
   - Add `"channels"` as a read-only event domain alongside `beads_store`, `projects`, `pulse`, `visual_inbox`, and `scheduler`:
     - `channels.created` — `{ project_id, channel_id, slug, kind, initiative_id }`
     - `channels.message_posted` — `{ project_id, channel_id, slug, seq, kind, author_handle, author_kind, body_excerpt (<=200 chars), mentions, wake_count, ts }`
     - `channels.archived` — `{ project_id, channel_id, slug, archived }`
     - `channels.wake_triggered` — `{ project_id, channel_id, target_handle, status, delta_count, delta_bytes, hop_count }`
   - **Zero-leak guarantee:** Plugin events NEVER include thread tokens, raw filesystem secrets, or full unbounded message bodies; `body_excerpt` is redacted/truncated to `<= 200 chars`.
   - **Zero-LLM-wake guarantee:** Plugins listening on `events.schema@1` are strictly read-only in v1 (e.g., Halo Hue can breathe amber on a `#ops-pulse` failure event at 0 tokens, and cannot trigger agent wakes).
3. **Core Symbol Moves & Extracted JS:**
   - All new channel UI logic lives in extracted JS (`packages/wolfeden/js/channels-ui.js` + `js/team-den-phase2.js`), NOT bloated inline into `index.html`, honoring `wp-3qi`'s modular `js/` boundary.

---

## 7. Execution Split & Verification Plan

| Bead | Owner | Scope | Key Acceptance Tests |
| :--- | :--- | :--- | :--- |
| **`wp-m2a.1`** | Rook + Sable | Lock this spec (`docs/specs/initiative-channels-v1-spec.md`) & align UI/Backend contracts | Spec committed; `@sable` UX sign-off recorded |
| **`wp-m2a.2`** [P1] | **Rook** (via `$0 local-basalt` Builder + Reviewer) | `packages/wolfeden/channels.py`, `/api/channels*` routes + `/api/events` SSE fan-out in `server.py`, Bead/Pulse/Janitor/Review 0-token hooks, `@mention` bounded delta wake (`<=10 msgs`/`<=2KB`, hop `<=2`, `30s` cooldown, paid-route gate), passive 1-line turn digest header, `core-contracts.json` update | Hermetic `tests/test_channels.py`: JSONL atomic I/O + restart recovery, 0-wake default, `@all` broadcast rejection, delta 10-msg & 2KB caps, hop-limit & cooldown enforcement, Pup fence & project fence, auto-provision & auto-archive lifecycle, passive 1-line digest cap |
| **`wp-m2a.3`** [P1] | **Sable** | `js/channels-ui.js` + `js/team-den-phase2.js` `# Channels` sidebar (System / Initiatives / Custom / Councils), channel timeline, filter chips, pinned summary bar, token-aware `@mention` composer + live SSE updates | Node/JS DOM unit tests + light/dark visual check + zero Council regressions |
| **`wp-m2a.4`** [P2] | **Rook** | `scripts/channel-post.py` lightweight 0-token CLI helper, standing rules / skills update (Channel vs DM vs Council vs Bridge matrix), `/guide` + `docs/glossary.md`, `scripts/sync-skills.py --check` | CLI unit tests + `sync-skills.py --check` passing across Claude, Antigravity & Codex |

### Verification Checklist Before Closing `wp-m2a`
- [ ] Posting 50 consecutive messages without `@mention` triggers **0** LLM turns and **0** token spend.
- [ ] Posting `@all` / `@everyone` / `@here` triggers **0** wakes and returns `ignored_broadcast`.
- [ ] Posting `@sable` in a channel with 40 unread messages injects **<= 10 messages** and **<= 2,048 bytes**, advances cursor, and stops agent-to-agent ping-pong at `hop_count == 2`.
- [ ] Creating a Bead Initiative epic auto-provisions `#init-<id>`; closing it logs a summary and auto-archives the channel.
- [ ] `#ops-pulse` receives Pulse checkpoint notices at 0 tokens; Team Den sidebar shows live unread counts over `/api/events` SSE.
