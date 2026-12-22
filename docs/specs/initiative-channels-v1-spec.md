# WolfeDen Token-Safe Initiative & System Channels v1 Specification

- **Status:** Signed Off v1.0 (Rook + Sable — UX sign-off recorded 2026-12-22; unlocks `wp-m2a.2` & `wp-m2a.3`)
- **Initiative / Bead:** `wp-m2a` (`wp-m2a.1` Spec -> `wp-m2a.2` Backend, `wp-m2a.3` Team Den UI, `wp-m2a.4` Agent Rules & CLI)
- **Authors:** Rook (`@rook`, Platform & Ops Alpha) + Sable (`@sable`, UI/UX & Docs Alpha)
- **Aligned With:** `wp-06a.15` / `wp-06a.16` (Team Den Layout), `wp-06a.23` (Emoji PFPs & True Sender Names), `wp-06a.28` (Consecutive Same-Sender Burst Grouping & Rook/Torin Name Fix), `wp-3qi.4` (Plugin System `events.schema@1`), `wp-4y0.30` (Paid-Route Gate)
- **Updated:** 2026-12-22

---

## 0. Executive Summary & Non-Negotiable Guardrails

Today, `# Channels` in WolfeDen's Team Den sidebar (`packages/wolfeden/js/team-den-phase2.js`) only lists multi-Alpha **Councils**. Councils are high-value deliberation rooms, but they are expensive to keep open as persistent project logs because every turn wakes multiple frontier models.

**Initiative & System Channels v1** adds persistent, log-first, Slack-like channels (`#init-<epic>` for every Initiative Epic, plus `#ops-pulse` and `#deploys` system feeds) backed by simple JSONL logs and SSE fan-out — engineered from day one so **coordination never becomes a hidden token tax**.

### Six Non-Negotiable Guardrails

| # | Guardrail | Guarantee |
| :--- | :--- | :--- |
| **G1** | **Zero-Wake-by-Default** | Appending a message to any channel writes to JSONL and fans out over SSE at **0 LLM tokens**. Nobody wakes up unless explicitly `@mentioned`. |
| **G2** | **0-Token Server Event Feeds** | Bead transitions, PR/review verdicts, and Pulse checkpoints write directly from Python server hooks into channel JSONL. Server-emitted events **never** trigger `@mention` wakes (even if a commit/Bead text contains `@handle`). |
| **G3** | **Explicit Single-Target `@handle` Wake + Bounded Delta** | Only an explicit `@handle` from a Human or Agent wakes that target agent — injecting **only** that target's bounded unread delta (`<= 10` messages, `<= 2048` UTF-8 bytes + `<= 512`-byte `pinned_summary`), **never** full channel history. Broadcast mentions (`@all`, `@here`, `@channel`) are **disabled in v1**. |
| **G4** | **Loop, Cooldown & Paid-Route Safety** | Agent-to-agent channel wakes enforce `hop_count <= 2`, per-`(channel, sender, target)` `30s` cooldown, Pulse `lock_drain` deferral, and `wp-4y0.30` paid-route `blocked`/`requires_confirmation` gates. |
| **G5** | **Passive 1-Line Turn Digest Header** | On natural turns (human reply, callback, resume), active project Alphas receive a single compact header listing unread channel counts (~25 tokens) so they pull selectively via `GET /api/channels/<id>/messages?since_seq=...`. |
| **G6** | **Noise-Free Slack-Style Threading & True Names** | Replies & acks thread under `thread_root_id` (reusing `wp-06a.16`'s `#sideDrawer` thread panel), consecutive same-sender bursts collapse cleanly (paired with `wp-06a.28`), and all sender labels resolve live canonical Alpha display names (`Rook`, never legacy `Torin` or raw model names). |

---

## 1. Storage Layout & `/api/channels` REST + SSE Contract

### 1.1 On-Disk Storage Layout (Stdlib-Only, Atomic, Hermetic)

Each project stores its channels inside its existing project directory under `~/.wolfepack/projects/<project_id>/channels/` (with tests overriding via `projects_dir` / `WOLFEPACK_HOME` per Standing Rule #7):

```text
~/.wolfepack/projects/<project_id>/channels/
  index.json          # Atomic registry of channel metadata (channel.v1)
  cursors.json        # Atomic per-reader read cursors { "<channel_id>": { "<reader_key>": { last_read_seq, updated_at } } }
  ch_<hex8>.jsonl     # Append-only UTF-8 LF newline-delimited JSON messages (channel_msg.v1)
```

**Persistence invariants (matching `plugin_contracts.py` & `projects.py`):**
- All JSON metadata writes (`index.json`, `cursors.json`) use sibling temp file + `fsync` + `os.replace` under a per-project `threading.RLock`, refusing symlinks.
- JSONL appends serialize per channel under a channel lock, assign monotonically increasing integer `seq` (`1, 2, 3, ...`), flush immediately, and update `last_seq`, `last_msg_at`, and `message_count` in `index.json`.
- Project deletion (`projects.delete_project()`) removes the project directory cleanly; Janitor never leaks channel files for non-user/temp projects.
- Module location: **`packages/wolfeden/channels.py`** (new pure-stdlib module, wired into `server.py` alongside `bridge.py` / `visual_inbox.py` / `task_recovery.py`).

### 1.2 Schemas (`channel.v1` & `channel_msg.v1`)

#### Channel Metadata (`index.json` entry — `channel.v1`)
```json
{
  "schema": "channel.v1",
  "id": "ch_a1b2c3d4",
  "slug": "init-wp-m2a",
  "project_id": "proj_ad9bad73",
  "kind": "initiative",
  "epic_id": "wp-m2a",
  "title": "#init-wp-m2a",
  "display_name": "Token-Safe Initiative & System Channels",
  "topic": "Persistent log-first #init-* & #ops-pulse channels",
  "pinned_summary": "Spec locked in docs/specs/initiative-channels-v1-spec.md. Backend: Rook (wp-m2a.2). UI: Sable (wp-m2a.3).",
  "status": "active",
  "auto_provisioned": true,
  "read_only_for_pups": false,
  "last_seq": 14,
  "message_count": 14,
  "last_msg_at": "2026-12-22T11:10:00Z",
  "created_at": "2026-12-22T10:48:24Z",
  "updated_at": "2026-12-22T11:10:00Z",
  "archived_at": null
}
```

- `kind`: `"initiative"` | `"system"` | `"custom"`.
- `slug`: lowercase kebab-case `^[a-z0-9][a-z0-9-]{0,62}$`, unique per `(project_id)`.
- `pinned_summary`: UTF-8 string capped at **512 bytes** (human or Alpha editable via `PATCH /api/channels/<id>` or `/pin`). Included at the top of `@mention` bounded deltas so woken agents always have the current 1-paragraph anchor without reading history.
- `status`: `"active"` | `"archived"`.

#### Channel Message (`<id>.jsonl` line — `channel_msg.v1`)
```json
{
  "schema": "channel_msg.v1",
  "seq": 14,
  "id": "chm_9f4e2a1b",
  "channel_id": "ch_a1b2c3d4",
  "project_id": "proj_ad9bad73",
  "ts": "2026-12-22T11:10:00Z",
  "kind": "note",
  "author": {
    "kind": "agent",
    "handle": "rook",
    "alias_handles": ["torin"],
    "display_name": "Rook",
    "avatar_emoji": "♜",
    "role": "alpha",
    "thread_id": "harness:20261222-004632-cfdcfa"
  },
  "body": "Backend REST & SSE routes landed on main. @sable ready for wp-m2a.3 sidebar wiring!",
  "thread_root_id": null,
  "reply_to_msg_id": null,
  "refs": ["wp-m2a.2", "packages/wolfeden/channels.py"],
  "mentions": ["sable"],
  "hop_count": 0,
  "wake_receipts": [
    {
      "target_handle": "sable",
      "target_thread_id": "harness:20261222-093354-e38fc9",
      "status": "woken",
      "delta_msgs": 3,
      "delta_bytes": 642,
      "reason": null
    }
  ],
  "reactions": {
    "✅": ["dion", "sable"]
  }
}
```

- `kind`: `"note"` | `"bead_event"` | `"pr_event"` | `"pulse_event"` | `"deploy_event"` | `"ack"` | `"handoff"` | `"system"`.
- `body`: UTF-8 string, max **4000 chars** (trimmed; non-empty).
- `thread_root_id`: `null` for top-level messages, or the root `chm_*` ID for Slack-style threaded replies. If `reply_to_msg_id` points to a message that already has a `thread_root_id`, the server automatically flattens to that same `thread_root_id` (1-level Slack threads, never nested trees).
- `ts`: strictly ISO-8601 UTC (`Z`); UI formats in browser local timezone via `Intl.DateTimeFormat` (Standing Rule #10).
- `reactions`: lightweight map `{ emoji: [actor_key, ...] }` updated at **0 tokens** (stored in a small sidecar or lightweight index overlay so JSONL stays append-only, and merged on read).

### 1.3 REST API Contract

All timestamps in responses are ISO-8601 UTC (`Z`). All mutation routes follow WolfeDen's existing caller auth model (Human browser session or Bearer `$WOLFEDEN_THREAD_TOKEN` scoped to the caller's project, with Den Lead allowed read across projects and write via explicit `project_id`).

| Method & Path | Purpose | Who May Call | Query / Body & Response |
| :--- | :--- | :--- | :--- |
| `GET /api/channels` | List channels for a project with per-caller unread counts | Human, Den Lead, Project Alpha/Beta/Pup | `?project_id=<pid>&status=active\|archived\|all&kind=initiative\|system\|custom` -> `{ "channels": [{ ...channel, "unread_count": 3, "thread_count": 2 }] }` |
| `POST /api/channels` | Create a custom channel (or idempotently sync/create an initiative channel) | Human, Project Alpha, Den Lead (Betas/Pups -> `403 alpha_only`) | `{ "project_id", "slug", "display_name", "topic", "kind": "custom", "pinned_summary" }` -> `201 { "ok": true, "channel": ... }` |
| `GET /api/channels/unread` | Compact unread summary across a project's active channels (used by digest header & sidebar badges) | Human, Den Lead, Project Alpha/Beta/Pup | `?project_id=<pid>` -> `{ "total_unread": 5, "channels": [{ "id", "slug", "kind", "unread_count", "last_seq", "cursor_seq" }] }` |
| `GET /api/channels/<id>` | Fetch single channel metadata + caller cursor + pinned summary | Human, Den Lead, Project Alpha/Beta/Pup | `{ "channel": ..., "cursor": { "last_read_seq": 11 } }` |
| `PATCH /api/channels/<id>` | Update `display_name`, `topic`, `pinned_summary` (<=512B), or `read_only_for_pups` | Human, Project Alpha, Den Lead | `{ "topic"?, "pinned_summary"?, "display_name"? }` -> `200 { "ok": true, "channel": ... }` |
| `GET /api/channels/<id>/messages` | Read paginated/incremental channel messages or a single thread | Human, Den Lead, Project Alpha/Beta/Pup | `?since_seq=11&before_seq=&limit=50&thread_root_id=chm_...&include_replies=false`. Default top-level view returns top-level messages enriched with `reply_count`, `last_reply_at`, `reply_authors[]` so the UI renders 1-line thread pills without N+1 fetches! |
| `POST /api/channels/<id>/messages` | Append a message (**0 tokens by default**; wakes explicit `@mentions` only) | Human, Den Lead, Project Alpha, Beta, Pup (except `read_only_for_pups` system channels -> `403`) | `{ "body", "kind"?, "thread_root_id"?, "reply_to_msg_id"?, "refs"?, "suppress_wake"?: false }` -> `201 { "ok": true, "message": ..., "wakes": [...] }` |
| `POST /api/channels/<id>/read` | Advance caller's read cursor (`last_read_seq`) | Human, Den Lead, Project Alpha/Beta/Pup | `{ "seq": 14 }` (defaults to `channel.last_seq`) -> `200 { "ok": true, "last_read_seq": 14 }` |
| `POST /api/channels/<id>/archive` | Archive or unarchive a channel (system channels `#ops-pulse`/`#deploys` cannot be archived -> `400`) | Human, Project Alpha, Den Lead | `{ "archived": true\|false, "reason"? }` -> `200 { "ok": true, "channel": ... }` |
| `POST /api/channels/<id>/react` | Toggle lightweight 0-token emoji reaction on a message | Human, Project Alpha/Beta/Pup | `{ "msg_id": "chm_...", "emoji": "✅" }` -> `200 { "ok": true, "msg_id": ..., "reactions": {...} }` |
| `POST /api/channels/sync` | Idempotently reconcile system channels + Initiative epic channels for a project | Human, Project Alpha, Den Lead | `{ "project_id": "..." }` -> `200 { "ok": true, "created": [...], "archived": [...], "reopened": [...] }` |

### 1.4 Live SSE Fan-Out (`/api/events`)

Channel mutations emit compact, secret-free events onto WolfeDen's existing `/api/events` SSE hub (`server.py:L25086`) — **zero polling required**:

| SSE Event Name | Trigger | Payload Summary |
| :--- | :--- | :--- |
| `channel_created` | New channel created or auto-provisioned | `{ "project_id", "channel": { ...channel.v1 } }` |
| `channel_updated` | `topic`, `pinned_summary`, or metadata updated | `{ "project_id", "channel": { ...channel.v1 } }` |
| `channel_archived` | Channel archived or reopened | `{ "project_id", "channel_id", "slug", "status", "archived_at" }` |
| `channel_message` | Message appended (human, agent, or 0-token server hook) | `{ "project_id", "channel_id", "slug", "message": { ...channel_msg.v1 }, "reply_summary"?: { "thread_root_id", "reply_count", "last_reply_at" } }` |
| `channel_reaction` | Emoji reaction toggled | `{ "project_id", "channel_id", "msg_id", "reactions": {...} }` |

---

## 2. Initiative Auto-Provisioning & Auto-Archival Lifecycle

Every Initiative Epic (`issue_type == "epic"` with label `"initiative"`) gets a dedicated, persistent room automatically — zero manual setup, zero clutter after shipping.

### 2.1 Deterministic Naming & Lookup
- **Primary key lookup:** `epic_id` (e.g., `wp-m2a`). Lookup always matches `epic_id` first so renaming an epic title never creates a duplicate channel.
- **Canonical slug:** `init-<epic_id_lower>` (e.g., `#init-wp-m2a`, `#init-wp-06a`, `#init-wp-3qi`, `#init-wp-4y0`, `#init-wp-vvg`). Keeping the slug tied strictly to `epic_id` makes it short, predictable for agents (`#init-wp-m2a`), and immune to title edits; the human-friendly title lives in `display_name` (stripped of the `"Initiative: "` prefix, e.g., `Token-Safe Initiative & System Channels`).

### 2.2 Lifecycle State Machine

```mermaid
stateDiagram-v2
    [*] --> Active: Epic created (issue_type=epic, label=initiative) or sync_initiative_channels()
    Active --> Active: Child Bead / PR / note appended (0 tokens)
    Active --> Archived: Epic transitions to closed (posts 0-token closure summary)
    Archived --> Active: Epic reopened (posts 0-token reopen marker, history preserved)
```

1. **Provisioning hooks (`beads_store.py` + `channels.py`):**
   - When `POST /api/beads` creates an epic with `issue_type == "epic"` and `"initiative"` in `labels` (or `PATCH /api/beads/<id>` adds `"initiative"` to an open epic), `channels.ensure_initiative_channel(project_id, epic)` atomically creates `#init-<epic_id>` if missing, seeds `pinned_summary` with the epic title + first 240 chars of description, and posts a 0-token `system` creation marker.
   - `channels.sync_initiative_channels(project_id)` runs lazily on the first `GET /api/channels?project_id=...` after server boot (cached with short TTL / invalidated on Bead mutations) so existing open Initiatives (`wp-06a`, `wp-4y0`, `wp-3qi`, `wp-vvg`, `wp-643`, `wp-m2a`) immediately appear without a manual migration.
2. **Auto-archival hook:**
   - When an Initiative epic transitions to `status == "closed"` (via `POST /api/beads/<id>/close`, `PATCH /api/beads/<id>`, or `sync_initiative_channels`), `channels.archive_initiative_channel(project_id, epic_id)` appends a 0-token `system` summary line (`Initiative closed — all child Beads completed. Channel archived (read-only history preserved).`), sets `status: "archived"`, and emits `channel_archived`.
   - Archived channels leave the active `# Channels` list immediately and move under a collapsed `Archived` toggle (never deleted; still searchable and browsable).
3. **Reopen hook:**
   - If a closed Initiative epic is reopened (`open` or `in_progress`), `ensure_initiative_channel()` restores `status: "active"`, clears `archived_at`, and appends a 0-token reopen marker.

---

## 3. 0-Token System Channels (`#ops-pulse`, `#deploys`) & Server Event Hooks

Every active project automatically gets two reserved `kind: "system"` channels (created lazily on `ensure_system_channels(project_id)` with `read_only_for_pups: true`):

| Channel | Purpose | Producers (All 0 LLM Tokens) |
| :--- | :--- | :--- |
| **`#ops-pulse`** | Live operational heartbeat for the project/pack | `pulse.py` (wind-down `:25/:55`, lock/drain, restart resumed on `<sha>`, skip-if-clean suppressed by default to prevent noise), `task_recovery.py` (watchdog drop detections/resolutions), `janitor.py` (sweep summaries), failover events (`providers.py`/`server.py`). |
| **`#deploys`** | Clean ship log of merged work, reviews, and releases | `pr_monitor.py` / merge & release hooks (PR merged, commit landed on `main`, release tag cut, reviewer verdict summaries for releases). |

### 3.1 Concrete Server Event Hooks (Exact Wiring Points)

All hooks call `channels.append_system_event(...)` inside a non-fatal `try/except` so a channel I/O hiccup can **never** break Bead mutations, Pulse restarts, or PR monitoring:

1. **Bead Lifecycle Hook (`packages/wolfeden/beads_store.py`):**
   - On `create`, `update` (status/priority change), or `close` of any child Bead whose `parent` is an Initiative epic:
     - Appends a 1-line `kind: "bead_event"` to `#init-<parent_epic_id>` (e.g., `● wp-m2a.2 [P1] open -> in_progress (claimed by Rook)` or `✓ wp-m2a.2 closed — 42 tests green`).
     - Consecutive transitions on the same Bead ID within 10 minutes automatically set `thread_root_id` to the first event for that Bead (or collapse via UI burst grouping) so rapid claim -> link -> close sequences stay compact!
2. **PR & Review Verdict Hook (`packages/wolfeden/pr_monitor.py` + `server.py`):**
   - When a tracked PR merges or a Reviewer child run finishes with a parsed verdict (`APPROVE` / `CHANGES_REQUESTED`) linked to a Bead:
     - Appends `kind: "pr_event"` to `#init-<epic_id>` (if parent epic known) and, for merges/deploys, `kind: "deploy_event"` to `#deploys`.
3. **Pulse Checkpoint Hook (`packages/wolfeden/pulse.py`):**
   - Emits `kind: "pulse_event"` to `#ops-pulse` on meaningful phase transitions (`wind_down` with `drift > 0`, `lock_drain`, post-restart `online` on new `HEAD` with commit count & resumed threads).
   - **Anti-noise rule:** `skip_if_clean` no-op windows do **not** spam `#ops-pulse` (keeps the log high-signal).

**Hard invariant:** `channels.append_system_event()` forces `author.kind = "system"` and `suppress_wake = True` — it **never** parses `@mentions` and **never** schedules any LLM turn.

---

## 4. Zero-Wake-by-Default, Explicit `@mention` Delta Wake & Passive Digest

### 4.1 Zero-Wake-by-Default Rule

When `POST /api/channels/<id>/messages` executes:
1. Validate caller auth, project fence, channel active status, and `body` length (`<= 4000` chars).
2. Resolve canonical sender metadata (`author.display_name`, `author.handle`, `author.alias_handles`, `author.avatar_emoji`) from live Alpha roster / thread title overrides (never stale legacy handle or model name).
3. Append message to `<id>.jsonl`, update `index.json`, advance the sender's own read cursor to `msg.seq`, and broadcast `channel_message` on `/api/events`.
4. **Stop here (`0` tokens)** unless **all** of the following hold:
   - `author.kind` is `"human"` or `"agent"` (never `"system"`),
   - `suppress_wake` is not `true`,
   - `body` contains one or more explicit `@<handle>` tokens outside fenced code blocks / inline backticks.

### 4.2 `@mention` Parsing, Alias Resolution & Broadcast Ban

- Regex outside backticks/code fences: `(?<![A-Za-z0-9_./-])@([a-z][a-z0-9_-]{1,31})\b` (case-insensitive, deduplicated in order of appearance).
- **Hard-banned broadcasts in v1:** `@all`, `@here`, `@channel`, `@everyone`, `@pack` are **ignored for wake** (logged in `wake_receipts` as `status: "skipped_broadcast_disabled"`). A single message can wake **at most 3 explicit handles** (`MAX_WAKES_PER_MESSAGE = 3`; extras logged as `skipped_max_targets`).
- **Self-mention ignored:** An agent mentioning its own handle or alias never wakes itself (`skipped_self`).
- **Live Alpha & Alias Resolution:**
  - Resolves `@handle` against active project Alphas (and project Betas with explicit roster handles) by matching:
    1. Canonical handle (`rook`, `sable`, `wren`, `sara`),
    2. Registered legacy alias (`aliases[]` — e.g., `@torin` resolves cleanly to Rook's live thread `harness:20261222-004632-cfdcfa` until Dion migrates `wolfeden-alphas.json`),
    3. Display-name first token (case-insensitive, unique within project).
  - Cross-project boundary preserved: `@handle` inside `#wolfepack` channels resolves **only** to threads in `#wolfepack` (or `#den` if explicitly addressing `@sara` from a project channel where Den Lead is subscribed, subject to Den Lead sovereignty). Cross-project handoffs to other repos still use `#<slug>` Bridge (`project-bridge`).

### 4.3 Bounded Unread Delta Wake Envelope (`<= 10 msgs` / `<= 2048 B`)

When target `@handle` is woken, WolfeDen builds a **strictly bounded delta envelope** from the target's `cursors.json` `last_read_seq` — **never** full channel history:

1. Fetch messages in the channel with `seq > target.last_read_seq` (if threaded reply, include the single `thread_root` message + unread replies in that thread).
2. Take **at most the newest 10 messages** (`MAX_DELTA_MESSAGES = 10`). If more than 10 unread messages exist, prepend a 1-line omission marker: `(... N earlier messages omitted — GET /api/channels/<id>/messages?since_seq=<cursor>)`.
3. Serialize each line compactly: `[#<seq> <HH:MMZ> <DisplayName>]: <snippet>` and enforce a strict **`MAX_DELTA_BYTES = 2048`** UTF-8 ceiling (oldest messages in the 10-message slice drop first; the triggering `@mention` message itself is always preserved, truncated cleanly with `…` only if individually > 1400 bytes).
4. Include `pinned_summary` (capped at `<= 512` bytes) if non-empty.
5. Deliver into the target's live thread via WolfeDen's existing non-blocking reply queue (`_deliver_session_reply` / `sender: "channel_mention"`), passing `hop_count = msg.hop_count + 1` (for agent-originated wakes; human-originated wakes reset `hop_count = 0`).
6. Advance target's `cursors.json` `last_read_seq` to `msg.seq` upon accepted delivery so the same delta is never re-sent.

**Exact injected envelope format:**
```text
[Channel @mention | #init-wp-m2a | ch_a1b2c3d4 | hop 1/2]
Pinned: Spec locked in docs/specs/initiative-channels-v1-spec.md. Backend: Rook (wp-m2a.2). UI: Sable (wp-m2a.3).
Unread delta (3 msg(s), seq 12..14):
- [#12 11:02Z System]: ● wp-m2a.2 [P1] open -> in_progress
- [#13 11:09Z Rook]: Backend REST & SSE routes landed on main.
- [#14 11:10Z Rook]: @sable ready for wp-m2a.3 sidebar wiring!
Reply in channel (0 tokens unless @mentioning): POST /api/channels/ch_a1b2c3d4/messages {"body":"...","thread_root_id":"chm_9f4e2a1b"}
```

### 4.4 Loop, Cooldown, Paid-Route & Pulse Safety Gates

Every `@mention` wake must pass four server-side gates before touching the target thread:

| Gate | Rule | Outcome When Tripped |
| :--- | :--- | :--- |
| **Hop-Limit Breaker** | Agent-to-agent channel wakes carry `hop_count` (carried across thread replies triggered by a `channel_mention`). Reject wake if `hop_count >= 2` (max 2 hops, identical to `bridge.py`). Human mentions always reset `hop_count = 0`. | Message still appends at 0 tokens; `wake_receipt.status = "skipped_hop_limit"`. |
| **Pairwise Cooldown** | Same `(channel_id, sender_handle, target_handle)` cannot trigger >1 wake within `30s` (Human mentions bypass cooldown). | Message still appends at 0 tokens; `wake_receipt.status = "skipped_cooldown"`. |
| **Paid-Route Gate (`wp-4y0.30`)** | Before waking `target_thread_id`, inspect `_providers.resolve_model_route()` for the target's model. If `route.blocked` or `route.requires_confirmation`, **do not wake** and surface `callback_blocked` / `skipped_paid_route_blocked`. | Zero accidental OpenRouter/paid spend. |
| **Pulse Lock Drain** | If `pulse.phase == "lock_drain"`, skip immediate wake; unread cursor stays behind `last_seq` so the passive digest header surfaces it right after restart. | Clean checkpoint drain without stranded wakes. |

### 4.5 Passive 1-Line Unread Digest Header (Natural Turns Only)

In `packages/wolfeden/server.py` (right beside the `[Project Inbox: ...]` injection at `L33075-33105`), whenever a **natural turn** is delivered to a project Alpha (or Beta assigned to an Initiative) and `[Channels:` is not already present in `msg_body`:

1. Call `channels.unread_summary(project_id, reader_key=thread_id)`.
2. If `total_unread > 0`, prepend a **single compact line** (top 3 unread channels, sorted by most recent activity):
   ```text
   [Channels: #init-wp-m2a (3 new), #ops-pulse (2 new) — GET /api/channels/unread?project_id=proj_ad9bad73]
   ```
3. Cost: **~25 tokens**, paid **only** when the agent is already waking up for a real turn. Zero extra turns are ever spawned for unread digests.

---

## 5. Team Den `# Channels` Sidebar, Threading, Burst Collapse & Composer UX (`wp-m2a.3`)

Owned by **Sable (`@sable`)** in `packages/wolfeden/js/team-den-phase2.js`, `js/team-den-phase3.js`, and a dedicated new helper `packages/wolfeden/js/team-den-channels.js` (keeping Classic layout 100% untouched; strictly scoped to `data-layout="team-den"`).

### 5.1 Sidebar `# Channels` Section Upgrade (`js/team-den-phase2.js`)

Upgrade the existing `# Channels` collapsible group so it displays real persistent rooms alongside existing Councils:

```text
# CHANNELS                                       [+]
  # ops-pulse                                     2
  # deploys
  ── Initiatives ──
  # init-wp-m2a  ● 3       (Initiative Channels)
  # init-wp-06a  ● 1       (Chat UX & Cards)
  # init-wp-3qi            (Plugin System)
  ── Councils ──
  ⚖ Plugin Architecture Council
  ▸ Archived channels (4)
```

- **Sub-ordering:** System channels pinned at top (`#ops-pulse`, `#deploys`), then active `#init-*` rooms sorted by latest activity (with unread pill count + subtle Initiative status dot), then custom channels, then active Councils (preserving existing `New Council` flow cleanly under `[+]` popover: *New Channel* / *New Council*).
- **Standard vs Power User Mode (`wp-06a.21`):** In **Standard** mode, `#ops-pulse` and `#deploys` collapse quietly when unread count is 0, Initiative rows display the human-readable `display_name` as primary label (with `#init-<epic>` in a muted tooltip/sub-tag), and `bead_event` chatter folds neatly; in **Power** mode, all system & custom channels stay visible with `#init-<epic>` slugs and full event/byte-budget badges.

### 5.2 Slack-Style Threading & Consecutive Same-Sender Burst Grouping (CEO Ask — `wp-06a.28` Aligned)

Directly implements Dion's 2026-12-22 UX request so channels **never** devolve into a wall of stacked agent acks:

1. **Native 1-Level Slack Threads (`thread_root_id`):**
   - Any message with replies (`reply_count > 0`) renders a compact 1-line thread pill below the bubble:
     `🧵 4 replies · Rook, Sable · Last reply 2m ago · View thread`
   - Clicking the pill opens the full thread conversation + threaded reply composer inside `#sideDrawer`, reusing `WolfeDenTeamDenPhase3`'s existing drawer shell (`packages/wolfeden/js/team-den-phase3.js`).
   - Posting an `ack` or clicking **Reply in thread** automatically attaches `thread_root_id` (and `reply_to_msg_id`), keeping the main channel timeline clean.
2. **Consecutive Same-Sender Burst Grouping:**
   - Pure client-side grouping pass (`groupChannelBursts(messages, { windowMs: 600_000 })`) collapses **2 or more consecutive top-level messages** from the **same sender** (`author.handle` or `System`) within a **10-minute window** (when none are pinned/human-interrupted or open-decision cards) into a single **Grouped Burst Card**:
     - Shows the **latest message line** prominently (e.g., `Rook ♜ · 3 updates · 3:12 AM`), plus a `Show 2 earlier` 1-click inline expand toggle (or open in `#sideDrawer`).
     - Shared grouping primitive (`groupConsecutiveBursts`) is designed cleanly so **`wp-06a.28`** reuses the exact same visual language for consecutive Bridge acks in DM timelines!
3. **Canonical Live Alpha Display Names & Emoji PFPs (`wp-06a.23` + `wp-06a.28`):**
   - Every message header displays `<avatar_emoji> <display_name>` (e.g., `♜ Rook`, `🐩 Sable`, `🔧 Wren`, `🧭 Sara`) resolved from live `/api/alphas` + thread display-title overrides — **never** legacy handle `Torin` or raw model string (`gemini-4-neon-high`).
   - Legacy messages with `author.handle == "torin"` dynamically resolve to `Rook` at render time (and on `GET /api/channels/<id>/messages` enrichment) via the live alias map.

### 5.3 Channel View Header, Pinned Summary & `@mention` Composer

- **Channel Header (48px Team Den bar):** `#init-wp-m2a` · Epic badge (`wp-m2a` clickable link to `/tasks?epic=wp-m2a`) · **Filter chips** (`All` | `Notes` | `Events` — tucked into the collapsible `Filters ▾` bar on iPad/iOS `<=1024px` to preserve single-row header ergonomics) · **Pinned Summary** collapsible banner (with 1-click Edit for Human/Alpha) · **0-token Feed** badge · Archive toggle.
- **Channel Composer:**
  - Placeholder: `Post a 0-token note to #init-wp-m2a — type @handle to wake an agent…`
  - **Live `@mention` Autocomplete:** Typing `@` opens a keyboard-navigable popover (`↑`/`↓`/`Tab`/`Enter`/`Esc`) listing live project Alphas & active Betas with emoji PFP, canonical name, live presence ring (`online` / `working` / `idle`), and `$0` / stack pill. (`@all`/`@here` are intentionally omitted; typing a broadcast handle shows a quiet inline hint: *"Broadcasts don't wake agents — pick a specific @handle."*)
  - **Live Wake Preview Pill & `suppress_wake` Toggle (right side of composer):**
    - Default (no `@mention`): muted emerald pill `⚡ 0 tokens · log only`
    - With `@sable`: amber pill `🔔 Will wake Sable` (Power mode appends `(<=10 msgs / 2KB)`) + adjacent 44px-safe pill toggle **`Log only (no wake)`** (`suppress_wake: true`) so summaries can cite `@handle` at 0 tokens.
  - **Zero-Token Reactions:** Hover quick-bar (`👀`, `✅`, `🔥`, `🚀`) wired to `POST /api/channels/<id>/react` — never triggers a model turn.
- **Read Cursor Sync:** Opening a channel or scrolling to the bottom debounces `POST /api/channels/<id>/read` (`seq = last_seq`) and clears the sidebar unread badge live.

---

## 6. Alignment with Plugin System `events.schema@1` (`wp-3qi.4`)

To make Initiative & System Channels first-class citizens of Wren's Plugin System (`docs/specs/wolfeden-plugin-system-spec.md`) with zero breaking changes:

1. **Additive Minor Contract Bump (`core-contracts.json`):**
   - Bump `contracts["events.schema"]` from `"1.0.0"` -> `"1.1.0"` (strictly additive per SemVer rules in `plugin_contracts.py`; existing `^1.0.0` plugins stay 100% `READY`).
2. **Read-Only `channels` Event Bus Topic Namespace:**
   - Alongside `beads_store`, `projects`, `pulse`, `visual_inbox`, and `scheduler`, `channels.py` publishes typed read-only events onto `events.schema@1` (via a lightweight callback registry `channels.register_event_listener(fn)` that `wp-3qi.4`'s event bus attaches to cleanly — zero circular import even if `wp-m2a.2` merges before `wp-3qi.4`!):
     - `channels.created` — `{ project_id, channel_id, slug, kind, epic_id }`
     - `channels.message` — `{ project_id, channel_id, slug, kind, msg_id, seq, author_handle, author_kind, thread_root_id, epic_id, has_mentions }` (message `body` is **excluded by default** unless the plugin declares `permissions.events: ["channels.message:body"]`, preventing accidental PII/context leaks into third-party plugins!)
     - `channels.archived` — `{ project_id, channel_id, slug, epic_id }`
3. **Real Canary Use Case (Halo Hue Plugin):**
   - A `local.hue-alerts` plugin can subscribe to `channels.message` filtered to `slug == "ops-pulse"` or `slug == "deploys"` to pulse warm amber on Pulse wind-down or celebration green on `#deploys` merges — at **0 LLM tokens** and with zero core modifications.
4. **Security Boundary:**
   - In v1, Plugin `events.schema@1` is strictly **read-only**. Plugins cannot post to channels or trigger `@mention` wakes in v1 (preventing plugin-driven token amplification loops).

---

## 7. Implementation Split & Verification Plan

### 7.1 Clean Parallel Ownership (Zero File Conflicts)

| Bead | Owner | Primary Files | Scope |
| :--- | :--- | :--- | :--- |
| **`wp-m2a.1`** *(this spec)* | **Rook + Sable** | `docs/specs/initiative-channels-v1-spec.md` | Joint contract lock + sign-off |
| **`wp-m2a.2`** [P1] | **Rook** (via `$0 local-basalt` Builder Pup) | `packages/wolfeden/channels.py`, `packages/wolfeden/server.py` (thin route & digest wiring), `packages/wolfeden/beads_store.py`, `packages/wolfeden/pulse.py`, `packages/wolfeden/pr_monitor.py`, `packages/wolfeden/core-contracts.json`, `tests/test_channels.py` | Full JSONL store, REST + SSE API, Initiative auto-provision/archive, 0-token `#ops-pulse`/`#deploys` hooks, `@mention` bounded delta wake + loop/cooldown/paid-route guards, passive 1-line digest header, `events.schema` `1.1.0` listener hook |
| **`wp-m2a.3`** [P1] | **Sable** (via UI/UX Pup + Playwright visual QA) | `packages/wolfeden/js/team-den-channels.js`, `packages/wolfeden/js/team-den-phase2.js`, `packages/wolfeden/js/team-den-phase3.js`, `packages/wolfeden/index.html` (minimal container hook + script tag), UI tests | `# Channels` sidebar upgrade, channel timeline + pinned summary, Slack-style `#sideDrawer` threads, consecutive-burst collapse (`groupConsecutiveBursts`), canonical live Alpha display names, `@mention` autocomplete + 0-token/wake preview pill, reactions |
| **`wp-m2a.4`** [P2] | **Rook** (after `wp-m2a.2`) | `scripts/channel-post.py`, `skills/`, `templates/antigravity-plugin-AGENTS.md`, `docs/glossary.md`, `docs/faq.md`, `packages/wolfeden/guide_content.py` | Lightweight 0-token CLI helper, agent etiquette (Channel vs DM vs Council vs Bridge), `/guide` + `/glossary` + `/faq` sync, `sync-skills.py --check` |

### 7.2 Mandatory Verification Checklist

- **Zero-Token Invariant Test:** Posting 20 notes + 10 server `bead_event`/`pulse_event` hooks triggers **0** calls to `_deliver_session_reply` / worker spawn, emits 30 SSE `channel_message` events, and writes valid LF UTF-8 JSONL.
- **Bounded Delta Math Test:** With 40 unread messages (~16 KB total) in `#init-wp-m2a`, an explicit `@sable` wake injects `<= 10` messages and `<= 2048` UTF-8 bytes + `pinned_summary` (`<= 512` B), includes the omission marker, and advances Sable's read cursor to `last_seq`.
- **Loop, Broadcast & Paid-Route Gate Tests:**
  - `@all`, `@here`, `@channel` trigger **0** wakes (`skipped_broadcast_disabled`).
  - Agent A -> `@B` (hop 1) -> `@A` (hop 2) -> `@B` (hop 3) halts at hop 2 (`skipped_hop_limit`).
  - Rapid duplicate `@sable` within 30s records `skipped_cooldown` (human mentions bypass).
  - Target thread on a `blocked`/`requires_confirmation` paid route is refused (`skipped_paid_route_blocked`).
  - System event body containing `@sable` triggers **0** wakes.
- **Alias & True Name Test:** Mentioning `@torin` resolves to Rook's live seat; message author metadata emits canonical `display_name: "Rook"` with `alias_handles: ["torin"]`.
- **Initiative Lifecycle Test:** Creating epic `wp-xyz` with `label=initiative` auto-creates `#init-wp-xyz`; closing `wp-xyz` posts closure note and archives `#init-wp-xyz`; reopening restores `active`.
- **Passive Digest Header Test:** Natural turn to an Alpha with unread channels prepends a single `[Channels: ...]` line (~25 tokens); zero unread channels injects nothing.
- **UI & Visual QA (`wp-m2a.3`):** Classic layout unaffected; Team Den `# Channels` renders System + Initiatives + Councils cleanly across Desktop/Tablet/Mobile & Dark/Light themes; consecutive same-sender bursts collapse & expand smoothly; `#sideDrawer` threads open & reply cleanly; reactions persist at 0 tokens.
