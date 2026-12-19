# Track 1 Spec: Project-Scoped Packs & Alpha Bridge

> **Status:** Draft for CEO review  
> **Scope:** WolfeDen (`packages/wolfeden/`), Hooks (`hooks/`), Skills (`skills/`), and `howl` CLI pass-through  
> **Out of Scope (Track 2):** Retiring Trello & WolfeDen Native Tasks/Health Engine (will consume `project_id` defined here)

---

## 1. Goals & Core Principles

1. **One Project = One Isolated Pack Boundary.** Every active repository gets its own focused Pack (1 Lead Alpha seat + project-local Betas & Pups), its own bounded memory, its own Model Stack, and its own filesystem/API fence.
2. **Short Curated Alpha Roster, Reusable Across Projects.** Creating a new Alpha remains an intentional organizational event (like hiring a Director). An Alpha *persona* can hold **Project Seats** in multiple projects without leaking context, threads, or memory between them.
3. **User Owns Spend & Model Stacks.** The human owner can switch any Project's Model Stack in 1 click. Alphas may *propose* stack changes with a rationale, never switch silently.
4. **Zero-Friction, Non-Disruptive Cross-Project Comms.** Betas and Pups are strictly fenced to their project. Only Alphas bridge projects—choosing between **Project Inbox** (async, zero-disruption, ultra-low token cost) and **Direct Async Dispatch** (live Alpha wake for urgent blockers).
5. **Home-First Storage, Zero Repo Dirt.** Canonical project config & memory live in `~/.wolfepack/projects/<project-id>/` with an optional in-repo `.wolfepack/` override for team-shareable fields.

---

## 2. Domain Model & Data Schemas

### 2.1 Separating "Model Stack" from "Project Pack"

| Concept | Backing File | Meaning |
| --- | --- | --- |
| **Model Stack** *(renamed in UI from "Pack Profile")* | `~/.claude/wolfeden-profiles.json` ([providers.py](file:///C:/code/wolfepack/packages/wolfeden/providers.py)) | Model lineup (`alpha`, `beta`, `pup`, `reviewer`, `scout` slots + failover policy). Existing API key `pack_profiles` preserved for backwards compatibility. |
| **Alpha Persona** | `~/.claude/wolfeden-alphas.json` ([council.py](file:///C:/code/wolfepack/packages/wolfeden/council.py)) | Persistent identity (`handle`, `name`, `gender`, `traits`, `color`, `persona_prompt`). No longer hard-bound to a single project. |
| **Project & Project Seat** | `~/.wolfepack/projects/<id>/project.json` + index in `~/.claude/wolfeden-projects.json` ([projects.py](file:///C:/code/wolfepack/packages/wolfeden/projects.py)) | Workspace root, extra dirs, isolation mode, Model Stack, Lead Alpha Seat (`lead_alpha_handle` + `lead_thread_id`), and thread membership (`thread_projects`). |

### 2.2 Project Manifest (`~/.wolfepack/projects/<project-id>/project.json`)

```json
{
  "version": 2,
  "id": "proj_a1b2c3d4",
  "slug": "beatstash",
  "name": "BeatStash",
  "description": "Two-pane video wall fed from X bookmarks",
  "status": "active",
  "color": "#e89c52",
  "root_cwd": "C:/code/dual-video-wall",
  "extra_dirs": [
    { "path": "C:/code/shared-assets", "mode": "ro" }
  ],
  "isolation_mode": "write_fenced",
  "lead_alpha_handle": "wolfe",
  "lead_thread_id": "claude:9f2a...",
  "model_stack_id": "claude",
  "pending_stack_proposal": null,
  "repo_slug": "Beat-Stash/beatstash",
  "check_cmd": "python scripts/check.py",
  "bridge_policy": {
    "allow_incoming_inbox": true,
    "allow_incoming_dispatch": true,
    "max_dispatch_hops": 2,
    "dispatch_cooldown_sec": 30,
    "allow_beta_council_consults": false
  },
  "permission_delegation": {
    "mode": "beta_delegated",
    "presets": ["git-local", "python-dev", "shell-inspect"],
    "delegated_betas": "all_project_betas",
    "scope_cap": "project_safe"
  },
  "created_at": "2026-12-18T23:50:00Z",
  "updated_at": "2026-12-18T23:50:00Z"
}
```

#### Field Rules & Security Precedence
- **`isolation_mode`:** `"write_fenced"` *(default)* | `"strict"` | `"advisory"`.
- **`extra_dirs[].mode`:** `"ro"` *(default)* | `"rw"`. Sensitive dirs (`.ssh`, `.aws`, `.claude`, `.gemini`, filesystem roots, `Path.home()`) remain blocked via `_is_sensitive_directory()` in [permissions.py](file:///C:/code/wolfepack/packages/wolfeden/permissions.py).
- **In-Repo Override (`<root_cwd>/.wolfepack/project.yaml` or `project.json`):**
  - *Allowed override fields (safe, team-shareable):* `description`, `repo_slug`, `check_cmd`, `memory_append`.
  - *Never overridable from repo (always user-home authoritative):* `root_cwd`, `extra_dirs`, `isolation_mode`, `model_stack_id`, `lead_alpha_handle`, `bridge_policy`. Prevents an untrusted repository from widening filesystem access or altering billing stacks.
- **Backwards Compatibility:** Existing projects in `~/.claude/wolfeden-projects.json` with legacy `cwd` auto-migrate lazily to `root_cwd`, `isolation_mode="write_fenced"`, `extra_dirs=[]`, preserving all existing `thread_projects` mappings.

### 2.3 Project Memory (`~/.wolfepack/projects/<project-id>/MEMORY.md`)
- Extends [memory_store.py](file:///C:/code/wolfepack/packages/wolfeden/memory_store.py) with per-project bounded memory (default cap: `1200` tokens, configurable `200–4000`).
- **Global memory stays lean:** `USER.md` (owner style/timezone) + global `MEMORY.md` (machine-wide toolchain/standing habits).
- **Optional in-repo memory:** If `<root_cwd>/.wolfepack/MEMORY.md` exists, it is merged beneath user-home project memory (capped to budget) and marked read-only in the UI unless edited in-repo.
- **Delivery to Sessions:** Injected into the launch/handoff/auto-compact preamble for sessions belonging to `project_id` (and never leaked into global `~/.claude/rules/` or `~/.gemini/.../rules/`).

### 2.4 Model Stack Proposal Schema (`pending_stack_proposal`)

```json
{
  "id": "prop_8f1c2d",
  "proposed_stack_id": "neon",
  "proposed_by_alpha": "sara",
  "proposed_by_thread_id": "agy:52ddc9ba...",
  "rationale": "Claude weekly quota is at 88%; Neon stack handles this UI refactor cleanly at zero extra API cost.",
  "est_cost_impact": "Saves ~$12/wk in Claude overage",
  "status": "pending",
  "created_at": "2026-12-18T23:55:00Z"
}
```
- Only 1 pending proposal per project at a time (new proposal replaces previous pending one).
- User approves or dismisses via UI button or `POST /api/projects/<id>/stack-proposal/resolve`. Approval atomically updates `model_stack_id` and notifies the Project Alpha thread.

### 2.5 Alpha-to-Alpha Bridge Schemas

Stored in `~/.wolfepack/projects/<project-id>/inbox.json` and global audit log `~/.wolfepack/bridge-log.jsonl`:

```json
{
  "id": "brg_7a4e10",
  "mode": "inbox",
  "from_project_id": "proj_beatstash",
  "from_project_name": "BeatStash",
  "from_alpha_handle": "wolfe",
  "from_thread_id": "claude:9f2a...",
  "to_project_id": "proj_wolfepack",
  "to_project_name": "WolfePack",
  "to_alpha_handle": "sara",
  "to_thread_id": "agy:52ddc9ba...",
  "kind": "bug_report",
  "priority": "normal",
  "subject": "Archive state resets on page reload",
  "body": "Users in BeatStash hit archive resets after refresh. Repro: archive 2 threads, F5.",
  "refs": ["PR#41", "packages/wolfeden/server.py"],
  "hop_count": 1,
  "status": "unread",
  "reply": null,
  "created_at": "2026-12-18T23:55:00Z",
  "resolved_at": null
}
```
- `mode`: `"inbox"` | `"dispatch"`.
- `kind`: `"question"` | `"bug_report"` | `"request"` | `"handoff"` | `"fyi"`.
- `status`: `"unread"` | `"acknowledged"` | `"replied"` | `"dismissed"`.

---

## 3. Enforcement Architecture

### 3.1 Process Environment & Caller Identity (`_thread_env`)
Extend `_thread_env(thread_id)` in [server.py](file:///C:/code/wolfepack/packages/wolfeden/server.py#L7024-L7034) to inject:
- `WOLFEDEN_THREAD_ID`: canonical thread ID
- `WOLFEDEN_PROJECT_ID`: assigned project ID (when project-scoped)
- `WOLFEDEN_THREAD_TOKEN`: per-process random 32-byte hex bearer token stored in an in-memory server map `_THREAD_TOKENS[token] = {"thread_id", "tier", "project_id", "alpha_handle"}` (persisted across server restarts in `~/.wolfepack/runtime-tokens.json` with `0600`-equivalent user-only perms so warm threads survive restarts).

**Caller Resolution Rules:**
- Requests with `Authorization: Bearer <token>` (or `X-WolfeDen-Thread-Id` fallback for legacy scripts, looked up in session metadata) are identified as **Agent callers** with authoritative `(tier, project_id)`.
- Requests from the local WolfeDen browser UI (no agent token) retain full **CEO / Human** privileges across all projects.

### 3.2 Filesystem Fence (`write-fenced + read-warned`)
Two complementary layers cover every runtime (Claude Code, CCR Pups, Antigravity/Neon, Codex):

1. **Real-Time PreToolUse Hook (`hooks/project-fence-hook.py`):**
   - Invoked automatically on Claude Code & CCR Pup tool calls when `WOLFEDEN_PROJECT_ID` is set.
   - Resolves target path(s) against `project.root_cwd`, `<root_cwd>/.claude/worktrees/`, and `project.extra_dirs`.
   - Always exempts safe WolfeDen scratch/handoff temp paths and `set-preview.py`.
   - **Write tools** (`Edit`, `Write`, `MultiEdit`, `NotebookEdit`, plus shell redirection/file-mutation targeting explicit external paths):
     - `strict` or `write_fenced`: **hard block (exit 2)** with clear error: `"Blocked by project fence (BeatStash): write outside C:/code/dual-video-wall. Escalate to your Project Alpha."`
     - `advisory`: allow + append warning to `fence-events.jsonl`.
   - **Read tools** (`Read`, `Glob`, `Grep`):
     - `strict`: **hard block (exit 2)**.
     - `write_fenced` *(default)* or `advisory`: **allow** + append lightweight event `{ts, thread_id, tool, target_path, kind: "read_outside_fence"}` to `~/.wolfepack/projects/<id>/fence-events.jsonl`.
2. **Universal Post-Turn / Transcript Scanner (Server-Side):**
   - For runtimes without Claude-style PreToolUse hooks (e.g., Antigravity, Codex), WolfeDen configures `cwd = project.root_cwd`, scopes `additionalDirectories` exclusively from `project.extra_dirs`, injects the boundary rule into the system preamble, and scans new tool-use events in session logs to record the exact same `fence-events.jsonl` warnings in the UI.

### 3.3 API & Pack Visibility Fence
Enforced in [server.py](file:///C:/code/wolfepack/packages/wolfeden/server.py):

| Endpoint | Human (CEO) | Project Alpha | Project Beta / Pup |
| --- | --- | --- | --- |
| `GET /api/sessions` | All (filterable by `?project_id=`) | Scoped to own `project_id` by default | **Strictly scoped** to own `project_id` |
| `POST /api/runs/launch` | Any project | Own `project_id` only; auto-stamps `project_id`, defaults `cwd=root_cwd` | Own `project_id` only (`403` if mismatched `project_id` or `cwd` outside fence) |
| `POST /api/sessions/<id>/reply` | Any thread | Own `project_id` threads | Own `project_id` threads only (`403 cross_project_denied` otherwise) |
| `GET /api/projects/directory` | Full directory | Allowed (names, statuses, Lead Alpha handles, stack IDs — *no* internal threads/Pups) | `403` (Alphas only) |
| `POST /api/projects/<target>/bridge/*` | Allowed (impersonate/test) | **Allowed** (with loop/hop & policy checks) | `403` (`"Cross-project communication requires your Project Alpha"`) |

### 3.3A 3-Tier Delegated Permission Engine (Zero Pup Babysitting)
Eliminates human babysitting of routine Pup utility commands while enforcing hard guardrails inside `~/.wolfepack/projects/<id>/permissions.json`:

1. **Tier 1 — Project Baseline Allowlist & Auto-Detected Presets (0ms, 0 tokens):**
   - On project creation, auto-detect safe dev utility presets from `root_cwd` files:
     - `.git` → `git-local` (`git status`, `diff`, `log`, `branch`, `show`, `rev-parse`, `add`, `commit`, `worktree` — never `push --force` or `reset --hard`)
     - `requirements.txt` / `pyproject.toml` / `setup.py` → `python-dev` (`python -m unittest`, `pytest`, `ruff`, `mypy`)
     - `deno.json` / `package.json` → `web-deno-node` (`deno task`, `deno test`, `npm test`, `vitest`, `tsc`, `biome`)
     - `go.mod` → `go-dev` (`go test`, `go vet`, `go build`)
     - Always enabled: `shell-inspect` (read-only local inspection constrained to `root_cwd` + worktrees)
   - `_WarmWorker._handle_control_request` checks Tier 1 rules before queuing in `_APPROVALS`; matching non-dangerous commands inside `project.root_cwd` / worktrees auto-approve at 0ms and log an audit entry.
2. **Tier 2 — Delegated Live Approver (`beta_delegated` Default):**
   - `permission_delegation.mode`: `"beta_delegated"` *(default)* | `"alpha_auto"` | `"human_only"`.
   - Novel non-dangerous Pup requests route to the Pup's parent Beta (when `beta_delegated` and authorized) or the Project Lead Alpha — never interrupting the human CEO.
   - Alpha or authorized Beta responds via `POST /api/sessions/<pup_id>/approvals/<req_id>` with `allow_once`, `allow_for_project` (persists normalized safe rule to project `permissions.json` so no future Pup asks again!), `deny`, or `escalate_to_human`.
   - **Pups can never approve permissions** (`403` enforced server-side via `WOLFEDEN_THREAD_TOKEN`).
   - All Alpha/Beta-added rules are logged in `permissions.json` audit history with 1-click CEO **Revoke**.
3. **Tier 3 — Hard Human-Only Guardrails (NEVER Auto-Approvable):**
   - Secrets / credentials (`protected_blocked == True`: `.env`, `staging.env`, `.ssh`, `.aws`, keys)
   - Safety-check escalations (`is_safety_check == True`)
   - Writes outside the Project Fence (`root_cwd` / worktrees / `rw` `extra_dirs`)
   - Destructive / external-impact commands (`_DESTRUCTIVE_CHAIN_EXES`, `git push --force`, `git reset --hard`, `sudo`, cloud/prod writes, billing/account mutations)

### 3.4 Addressing Rules, Beta Consults & Alpha-to-Alpha Bridge Safeguards

#### Unambiguous Addressing (`@handle` vs `#project`)
- **`@<handle>` (e.g., `@wolfe`, `@sara`)** = **Same-Project Council Consult** ("borrow another Alpha's brain inside my current project"). Runs as a stateless read-only Council turn in the current project's `cwd` & context; never crosses projects or interrupts another project's live Alpha seat.
- **`#<project>` (e.g., `#wolfepack`, `#beatstash`)** = **Cross-Project Bridge** to that Project's single **Lead Alpha Seat** (`project.lead_thread_id`). Eliminates ambiguity even when one Alpha persona leads multiple projects.
- **Alphas call explicit tools** (`council_ask` vs `bridge_inbox` vs `bridge_dispatch`) and decide the optimal mode; in the UI composer, typing `@` or `#` surfaces a grouped autocomplete (*Consult here* vs *Bridge to Project*) with an inline `Inbox` *(default)* / `Dispatch` pill.

#### Beta Escalation & Council Consult Policy
- **Cross-Project Bridge from a Beta:** Always blocked (`403`); Betas escalate to their own Project's Lead Alpha thread (which is in-project).
- **Same-Project Council Consults (`/api/council/ask` / `@handle`) from a Beta:** Disabled by default (`bridge_policy.allow_beta_council_consults: false`) so Betas route escalations through their Project Alpha (preserving architectural oversight and preventing hidden flagship quota burn). Can be enabled per project (`true`) for trusted senior Betas, still strictly fenced to that project's `cwd` & `project_id`.

#### Bridge Modes & Safeguards
1. **Project Inbox (`POST /api/projects/<target>/bridge/inbox`):**
   - Appends message to target project's `inbox.json` and global `bridge-log.jsonl`.
   - Does **not** wake target Alpha immediately (zero interruption, ~50 tokens).
   - Target Alpha automatically receives a 1-line header on its next turn (or via `GET /api/projects/<my_id>/bridge/inbox?status=unread`): `"[Project Inbox: 2 unread cross-project memos — check via bridge skill]"`.
   - WolfeDen UI shows a subtle unread count pill on the target Project in the left rail.
2. **Direct Async Dispatch (`POST /api/projects/<target>/bridge/dispatch`):**
   - Validates `bridge_policy.allow_incoming_dispatch`, `hop_count <= max_dispatch_hops` (default `2` — prevents Alpha A ↔ Alpha B ping-pong loops!), and `dispatch_cooldown_sec` (default `30s`).
   - Resolves target project's **live Lead Alpha Seat** (`lead_thread_id`). If no live seat exists yet (or the thread is archived/stopped), automatically boots a fresh seat for `target.lead_alpha_handle` inside `target.root_cwd` using `target.model_stack_id`.
   - Sends a structured, bounded dispatch envelope into target Alpha's live thread (`POST`-equivalent internal reply), instructing target Alpha to reply via `POST /api/projects/<from_id>/bridge/reply/<bridge_id>`, which posts the answer asynchronously back into sender Alpha's thread.
   - Logs full exchange in `bridge-log.jsonl` for CEO auditability.

---

## 4. REST API Contract

### Projects & Seats
- `GET /api/projects` — List enriched projects (includes `lead_alpha`, `model_stack_id`, `isolation_mode`, `pending_stack_proposal`, `unread_inbox_count`, `fence_warning_count`, `thread_count`, `running_count`, `spend_usd`).
- `POST /api/projects` — Create project (`name`, `root_cwd`, `extra_dirs?`, `isolation_mode?`, `lead_alpha_handle?`, `model_stack_id?`, `repo_slug?`, `check_cmd?`, `color?`).
- `PATCH /api/projects/<id>` — Update project fields (user-controlled fields including `model_stack_id`, `isolation_mode`, `extra_dirs`, `lead_alpha_handle`).
- `POST /api/projects/<id>/seat/launch` — Boot (or focus existing) Lead Alpha Seat thread for `lead_alpha_handle` in `project.root_cwd` with project memory & stack.
- `GET /api/projects/directory` — Lightweight cross-project directory for Alphas (`[{id, slug, name, status, lead_alpha_handle, description}]`).

### Project Memory & Fence Audit
- `GET /api/projects/<id>/memory` / `PUT /api/projects/<id>/memory` — Read/save bounded project `MEMORY.md` (with token budget validation matching [memory_store.py](file:///C:/code/wolfepack/packages/wolfeden/memory_store.py)).
- `GET /api/projects/<id>/fence-events` — Recent read-warnings / blocked-write audit events (`?limit=50`).
- `POST /api/projects/<id>/fence-events/ack` — Clear/acknowledge warning badge.

### Model Stack Proposals
- `POST /api/projects/<id>/stack-proposal` — Alpha submits `{proposed_stack_id, rationale, est_cost_impact}`.
- `POST /api/projects/<id>/stack-proposal/resolve` — User submits `{decision: "approve" | "dismiss", note?}`.

### Alpha-to-Alpha Bridge
- `POST /api/projects/<target_id>/bridge/inbox` — Drop async memo in target project's inbox.
- `POST /api/projects/<target_id>/bridge/dispatch` — Wake target project's Lead Alpha asynchronously.
- `GET /api/projects/<id>/bridge/inbox` — List incoming/outgoing memos for project (`?status=unread|all`).
- `POST /api/projects/<id>/bridge/<bridge_id>/reply` — Mark replied/acknowledged and route response back to sender project's Alpha thread.
- `GET /api/bridge/log` — CEO global audit feed of all cross-project communications (`?limit=100`).

---

## 5. Agent Skill (`skills/project-bridge/SKILL.md`)

Synced across Claude Code, Antigravity, and Codex via `scripts/sync-skills.py`:
- **Audience:** Alphas only (skill instructs Betas/Pups to escalate to their Project Alpha).
- **Decision Rubric built into skill:**
  - **Use `Project Inbox`** (default) for bug reports, non-blocking feature requests, FYIs, and work handoffs — keeps the receiving project uninterrupted and saves tokens.
  - **Use `Direct Async Dispatch`** only when blocked on an active task, verifying a breaking cross-repo contract, or handling an urgent incident.
  - **Keep payloads tight** (`subject <= 80 chars`, `body <= 600 chars`, include concrete file/PR refs) so cross-project handoffs stay cheap.
- Also documents `stack-proposal` so an Alpha knows how to recommend a Model Stack switch with rationale instead of asking the user to manually dig through settings.

---

## 6. WolfeDen UI Spec ([index.html](file:///C:/code/wolfepack/packages/wolfeden/index.html))

1. **Far-Left Project Rail (Slack/Discord-style slim vertical strip):**
   - Top button: **All Projects** (bird's-eye overview).
   - Project icons with color dot, live running indicator, unread Bridge Inbox badge, and subtle amber dot if `pending_stack_proposal` or unacked `fence_warning_count > 0`.
   - Bottom `+` button to create a new Project.
2. **Scoped Sidebar & Reused Alpha Badging:**
   - Inside a selected Project: sidebar shows **only** that Project's Lead Alpha seat (e.g., `🦊 Sara`), Betas, and Pups, plus a compact Project header showing `root_cwd`, active **Model Stack pill** (1-click switcher!), and **Isolation Mode pill** (`Write-Fenced`).
   - In **All Projects** view: reused Alphas automatically display project-qualified badges (`🦊 Sara · BeatStash`, `🦊 Sara · WolfePack`) so you never confuse two seats wearing the same persona.
3. **Inline CEO Controls:**
   - **Stack Proposal Banner:** Appears cleanly at top of Project view when an Alpha proposes a stack switch, showing rationale + estimated impact + **Approve / Dismiss** buttons.
   - **Fence Warning Drawer:** Clicking the read-warning indicator shows which agent read what external path, with 1-click **"Add as Read-Only Extra Dir"** or **"Dismiss"**.
   - **Bridge Drawer / Feed:** View incoming/outgoing memos & dispatches across projects with 1-click jump into either Alpha thread.

---

## 7. Phased Implementation Plan (4 Clean Milestones)

Each milestone is independently testable, mergeable to `main`, and sized for a Beta + Pup squad:

| Milestone | Scope | Key Files | Acceptance Tests |
| --- | --- | --- | --- |
| **M1: Project v2 Store, Seats & Scoped Memory** | Upgrade `projects.py` to v2 home-dir storage + optional in-repo override (with security precedence), add project-scoped `MEMORY.md` in `memory_store.py`, add `/api/projects/*` CRUD + `/seat/launch` + `/memory` + stack proposal endpoints. | `projects.py`, `memory_store.py`, `server.py` | Unit + API tests for v1→v2 migration, in-repo override security rules, seat reuse across 2 projects, stack proposal approve/dismiss. |
| **M2: Isolation Fences & Delegated Permissions** | Add `WOLFEDEN_PROJECT_ID` + `WOLFEDEN_THREAD_TOKEN` to `_thread_env`, build `hooks/project-fence-hook.py` (`write_fenced`/`strict`/`advisory`), enforce Beta/Pup project scoping on `/api/sessions`, `/api/runs/launch`, `/api/sessions/*/reply`, add post-turn fence scanner + `/fence-events`, AND implement the 3-Tier Delegated Permission Engine (`permissions.json`, auto-detected repo presets, `beta_delegated` default auto-approval + `allow_for_project` + hard Tier-3 human-only guardrails + audit/revoke API). | `server.py`, `permissions.py`, `projects.py`, `hooks/project-fence-hook.py` | Unit + integration tests verifying Beta/Pup `403` on cross-project reply/launch, write block outside `root_cwd`, read warning logged in `write_fenced` & blocked in `strict`, repo preset auto-detection, 0ms Tier-1 auto-approve, Beta/Alpha `allow_for_project` vs Pup `403`, and Tier-3 hard escalation to human. |
| **M3: Alpha-to-Alpha Bridge + Skill** | Implement `bridge.py` (`inbox` + `dispatch` + `reply` + loop breaker + cooldown + `bridge-log.jsonl`), `/api/projects/directory`, live Lead Alpha seat wake/boot, and `skills/project-bridge/SKILL.md` synced to all providers. | `bridge.py`, `server.py`, `skills/project-bridge/SKILL.md` | Tests for inbox delivery without wake, dispatch waking live seat, hop-limit loop breaker, Beta/Pup `403` on bridge endpoints, `sync-skills.py --check`. |
| **M4: WolfeDen UI (Project Rail, Stack Switcher, Bridge & Fence UX)** | Add far-left Project Rail, project-scoped sidebar + `🦊 Sara · Project` All-Projects badging, 1-click Model Stack switcher + proposal approval banner, Fence Warning drawer, and Bridge Inbox/Log view. | `packages/wolfeden/index.html` | Playwright + API UI tests: switching projects isolates sidebar, reused Alpha badges properly in All Projects, stack proposal approve updates pill, bridge inbox badge clears on reply. |

---

## 8. Open Edge Cases (Already Handled in Spec)
- **What if a thread isn't assigned to any Project?** It appears under **All Projects** (and an "Unassigned" filter) with a 1-click "Assign to Project" menu; legacy workflows don't break.
- **What if an Alpha persona leads 2 projects and gets dispatched from Project A to Project B?** Dispatch targets `(to_project_id, to_project.lead_thread_id)`—never just `@handle`—so even if Sara leads *both* BeatStash and WolfePack, BeatStash-Sara cleanly dispatches to WolfePack-Sara's separate thread!
- **What if the server restarts mid-bridge?** `inbox.json`, `bridge-log.jsonl`, and `runtime-tokens.json` are persisted on disk via atomic writes, so no memos or active thread tokens are lost.
