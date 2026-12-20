# Spec: Multi-Pack Projects (`v3`) & Unified Beads Cockpit

- **Status:** Approved by CEO (Dion) — 2026-12-19 PT
- **Author:** Sara (Den Lead)
- **Target Project:** `WolfePack - Neon` (`proj_ad9bad73` / `C:/code/wolfepack`)
- **Related In-Flight Beads:** `wp-15p` (realtime Antigravity/Gemini + Codex/GPT quotas), `wp-5vu` (per-pack Usage analytics), `wp-63t` (Janitor cron agent)

---

## 1. Problem Statement

1. **Duplicate Projects per Model Stack:** `packages/wolfeden/projects.py` (`PROJECT_SCHEMA_VERSION = 2`) enforces a 1:1 coupling between a codebase/product (`root_cwd`, `.beads/`, memory, permissions) and a single `model_stack_id` + Lead Alpha seat. As a result, working on AcmeApp with multiple stacks creates four separate projects (`AcmeApp - Neon`, `AcmeApp (Claude)`, `AcmeApp (local)`, `AcmeApp Legacy Team`) that split history, permissions, memory, and Usage comparisons.
2. **Disjointed Tasks / Beads UI:** In `packages/wolfeden/index.html`, **Pack Tasks** bolts two completely separate systems together via a CSS toggle (`.tasks-view.beads-mode #kanbanBoard { display: none !important; }`):
   - **Beads DAG** (`/api/beads`, flat grid, own toolbar + `+ New Bead`, ignores search box, hides `bead.assignee` unless a thread is manually linked).
   - **Pack Kanban** (legacy `/api/tasks` `tasks.json`, 5 columns, separate `+ New Task` / `Sync PRs` / `Archived` controls, unaware of `.beads/`).
   - It is hard to see at a glance which **Pack** and **Agent** currently own each task, who is blocked, and who has spare capacity.

---

## 2. Architecture & Nomenclature (`Project` -> `Packs` -> `Model Stack`)

### 2.1 Three-Layer Ownership Model

| Layer | Owns | Examples |
| --- | --- | --- |
| **Project** *(1 per repo / product)* | `id`, `slug`, `name`, `root_cwd`, `extra_dirs`, `isolation_mode`, `repo_slug`, `check_cmd`, **shared `.beads/` DAG**, **shared `permissions.json`**, **shared project memory**, **shared Bridge Inbox**, consolidated PR/CI & Usage rollups | `AcmeApp`, `WolfePack`, `SampleApp` |
| **Pack** *(1..N children of a Project)* | `pack_id`, `slug`, `name`, `color`, `model_stack_id`, Lead Alpha seat (`lead_alpha_handle`, `lead_thread_id`), reusable Betas/Pups, `state` (`active` \| `standby` \| `draining` \| `paused` \| `quota_exhausted`), `priority` (`1..N`), `concurrency_cap`, optional `label_affinity[]` | `AcmeApp / Neon`, `AcmeApp / Claude`, `AcmeApp / Local` |
| **Model Stack** *(reusable blueprint)* | Role-to-model mapping (`alpha`, `beta`, `pup`, `reviewer`) referenced by `pack.model_stack_id` | `neon`, `claude`, `codex`, `local-qwen4` |

### 2.2 Project Schema `v3` (`packages/wolfeden/projects.py`)

```json
{
  "version": 3,
  "id": "proj_acmeapp",
  "slug": "acme-app",
  "name": "AcmeApp",
  "root_cwd": "C:/code/acme-app",
  "extra_dirs": [{"path": "C:/code/acme-app-wt", "mode": "rw"}],
  "isolation_mode": "write_fenced",
  "pack_policy": {
    "mode": "failover",
    "auto_failover": false,
    "failover_quota_pct": 90,
    "routing": "priority_or_label"
  },
  "packs": [
    {
      "id": "pack_neon",
      "slug": "neon",
      "name": "Neon",
      "color": "#6bc48c",
      "model_stack_id": "neon",
      "lead_alpha_handle": "vela",
      "lead_thread_id": "harness:20261219-094602-bac8e7",
      "state": "active",
      "priority": 1,
      "concurrency_cap": 3,
      "label_affinity": []
    },
    {
      "id": "pack_claude",
      "slug": "claude",
      "name": "Claude",
      "color": "#e89c52",
      "model_stack_id": "claude",
      "lead_alpha_handle": "wolfe",
      "lead_thread_id": null,
      "state": "standby",
      "priority": 2,
      "concurrency_cap": 3,
      "label_affinity": []
    }
  ],
  "primary_pack_id": "pack_neon",
  "legacy_slug_aliases": ["acme-app-neon", "acme-app-claude", "acme-app-local"],
  "thread_packs": {
    "harness:20261219-094602-bac8e7": "pack_neon"
  }
}
```

### 2.3 Backwards Compatibility (`v2` -> `v3`)

- Loading any `v2` project automatically synthesizes a single default Pack (`id: "pack_<stack>"` or `"pack_default"`, `state: "active"`, `priority: 1`) from its existing `model_stack_id`, `lead_alpha_handle`, and `lead_thread_id`.
- Top-level compatibility getters (`project["model_stack_id"]`, `project["lead_alpha_handle"]`, `project["lead_thread_id"]`) mirror the **primary active Pack** so existing callers, Den Lead guardrails, and tests continue to work without breakage.
- `legacy_slug_aliases` resolves old Bridge slugs (e.g., `#acme-app-neon`) to the consolidated Project + matching Pack cleanly.

---

## 3. Multi-Pack Orchestration Modes

1. **`single`:** 1 Pack, zero extra UI chrome or routing overhead.
2. **`failover` (Active / Standby priority chain):**
   - Priority-1 `active` Pack receives all incoming `#project` Bridge messages and claims ready Beads.
   - Wired into **`wp-15p`** realtime provider quota feeds (Claude OAuth, Antigravity/Gemini live quota, Codex/GPT live quota) + Spend Guard:
     - When the active Pack crosses `failover_quota_pct` (default `90%` on 5h or 7d window), enters `quota_exhausted`, or hits repeated provider outages:
       - If `auto_failover: true` (opt-in per project), WolfeDen marks the primary `draining`/`quota_exhausted`, promotes the next healthy `standby` Pack to `active`, logs an audit event (`pack_failover`), and wakes/notifies the new Pack's Lead Alpha seat.
       - If `auto_failover: false` (safe default — human owns spend), WolfeDen raises a high-signal 1-click **"Fail over `<Project>` -> `<Next Pack>`"** banner + notifies Den Lead.
   - Never loses state: the promoted Pack inherits the exact same `.beads/` DAG, repo fence, permissions, and project memory.
3. **`simultaneous` (Parallel Multi-Pack Swarm):**
   - Two or more Packs in `state: "active"` work the same Project concurrently.
   - **Collision-free Bead claiming:** claiming a Bead (`POST /api/beads/<id>/claim` or `PATCH /api/beads/<id>`) atomically stamps `pack_id` + `assignee` + `thread_id` (returning `409 already_claimed` if another Pack claimed it first).
   - **Label affinity routing:** optional `label_affinity` (or explicit `pack:<slug>` Bead label) lets e.g. `Neon` pull `ui,docs` while `Claude` pulls `backend,migrations`, with untagged ready Beads drained by free capacity.
   - **Worktree isolation:** Betas prefix worktrees by pack (`<wt>/<pack-slug>-<beta>-<bead>`) so parallel Packs never touch the same working tree.

---

## 4. API & Bridge Contracts

### 4.1 Pack Management & Consolidation APIs (`packages/wolfeden/server.py` + `projects.py`)

- `GET /api/projects` & `GET /api/projects/<id>`: returns `v3` shape including `packs[]`, `pack_policy`, `primary_pack_id`, plus backwards-compatible top-level mirrors.
- `POST /api/projects/<id>/packs`: attach a new Pack to a Project (`name`, `model_stack_id`, `lead_alpha_handle`, `state`, `priority`, `concurrency_cap`, `label_affinity`).
- `PATCH /api/projects/<id>/packs/<pack_id>`: update state (`active` / `standby` / `paused`), priority, concurrency cap, label affinity, or lead handle.
- `DELETE /api/projects/<id>/packs/<pack_id>`: remove an idle/non-last Pack (refused if running threads exist unless forced/reassigned).
- `POST /api/projects/<id>/failover`: manual or confirmed failover to `target_pack_id` (updates states, logs audit event, optionally notifies new Lead Alpha).
- `POST /api/projects/merge`: **Zero-loss Consolidation** (`target_project_id`, `source_project_ids[]`, `pack_assignments`, `dry_run: bool`):
  - Folds each source project into a Pack under `target_project_id`.
  - Remaps every `thread_projects` entry to `(target_project_id, pack_id)` in `thread_packs`.
  - Merges `beads-links.json` (stamping `pack_id`), `permissions.json` rules (union), `legacy_slug_aliases`, and inbox history without dropping any transcripts or Usage telemetry.
  - Marks merged source projects archived/removed atomically only after backup/verification; supports `dry_run: true` preview.

### 4.2 Bridge Addressing (`packages/wolfeden/bridge.py`)

- `#<project-slug>` (`POST /api/projects/<slug>/bridge/inbox|dispatch`): resolves to the Project's primary active Pack (or best-matching active Pack).
- `#<project-slug>/<pack-slug>` (or `target_pack_id` field in Bridge payload): targets a specific Pack's Lead Alpha seat directly.
- Preserves Level 4 Den Lead `only_when_no_live_lead` sovereignty **per Pack** (if the targeted Pack has a live Lead Alpha seat, direct replies/launches return `403 live_lead_seat_exists`).

### 4.3 Usage Analytics Hook (`wp-5vu` Forward Compatibility)

- Every session/run usage record and `/api/usage/packs` rollup carries `(project_id, pack_id, pack_name, model_stack_id, role, resolved_model)`.
- On `v2` projects (before Phase 1 lands), `pack_id` defaults cleanly to `f"pack_{model_stack_id}"` / `project_id`, so `wp-5vu` requires zero rework when `v3` ships.

---

## 5. Unified Tasks / Beads Cockpit UI (`packages/wolfeden/index.html`)

### 5.1 Single Source of Truth

- Retire the split **Beads DAG** vs **Pack Kanban** mode tabs and duplicate `+ New Task` / `+ New Bead` buttons.
- **Beads (`/api/beads?project_id=<id>&enriched=1`) ARE the Tasks.**
- If legacy `tasks.json` items exist for a project, surface a lightweight collapsible **Legacy Tasks (N)** banner with one-click **"Import to Beads"** and **"Archive Legacy"** actions — never a competing top-level board.
- Project selection syncs automatically with the active Project selected in the left rail (with an explicit `All Projects` option when in Den Lead / global view).

### 5.2 Three Unified View Modes (Same Data, Shared Toolbar)

One unified toolbar: **Layout switcher (`Board` | `By Agent` | `DAG / List`)** · **Pack filter (`All Packs` | `<Pack>`…)** · **Agent filter** · **Priority filter** · **Live search** · **`Sync PRs`** *(auto-links open/merged PRs citing `Bead: <id>`)* · **`+ New Bead`**.

1. **Board (Kanban — Default):**
   - Columns: **`Blocked`** · **`Ready`** (`open` with zero open deps) · **`In Progress`** · **`In Review`** *(derived automatically when `in_progress` + linked open PR or active `reviewer` thread)* · **`Closed (Recent)`** (collapsible / time-bounded).
   - Drag-and-drop cards across `Blocked` / `Ready` / `In Progress` / `Closed` calls `PATCH /api/beads/<id>` optimistically with rollback on error.
2. **By Agent (Swimlanes — At-a-Glance Responsibility):**
   - Horizontal swimlanes grouped by **Pack -> Agent**:
     - Each live Alpha/Beta in the Project/Pack gets a lane header showing avatar/color, Pack badge, model alias, live status dot (`running` / `idle` / `blocked`), and active count (`2 in progress · 1 blocked`).
     - Dedicated **Unassigned / Ready** lane at the top or bottom with 1-click **"Assign / Dispatch"** directly onto an idle Beta.
   - Instantly answers: *"Who owns what? Who is stuck? Which Pack/Agent is free?"*
3. **DAG / List View:**
   - Compact tabular triage view emphasizing `blocked by` dependency chains, priority (`P0`–`P4`), Pack, Owner, PR/CI status, and age.

### 5.3 Bead Card Anatomy (At-a-Glance Ownership)

Every Bead card in Board & Swimlane views renders:
- **Top row:** Priority badge (`P0`–`P4`) · Bead ID (`wp-mfm`) · **Pack pill** (color-coded: `Neon`, `Claude`, `Local`) · Status pill.
- **Title + Dependency strip:** Concise title + clickable `blocked by <id>` chips (clicking highlights/scrolls to the blocker).
- **Owner & Live Activity strip (always visible):**
  - Resolves owner from **both** `bead.assignee` and live linked `wolfeden.threads` (Beta + active Pups/Reviewers).
  - Live status chip: e.g. `● Vesper · running (4m · +2 Pups)` or `◐ Bram · blocked` or `○ Unassigned` — clicking jumps straight into that agent's chat thread.
- **PR / CI pill + Quick Actions:** Linked PR `#N` + CI badge + hover/footer quick actions (`Dispatch`, `Assign`, `Link PR`, `Close`).

### 5.4 Initiatives / Epics Hierarchy & Filtering (Native `bd` Epics)

When 2–3 major initiatives run concurrently on a repo, a flat stream of Beads is hard to parse. Beads (`bd` 1.4.0+) already supports native `issue_type: "epic"` and hierarchical `--parent` / `parent-child` links — zero invented sidecar schema required:

- **Backend (`packages/wolfeden/beads_store.py` + `/api/beads`):**
  - Expose `parent_id` / `epic_id`, `issue_type`, and child rollups (`children_total`, `children_closed`, `children_in_progress`, `children_blocked`, `active_agents[]`) on `GET /api/beads?enriched=1`.
  - Support `parent` (and `issue_type: "epic"`) in `POST /api/beads` and `PATCH /api/beads/<id>` (wiring `bd create --parent <id>` / `bd dep add <child> <epic> --type parent-child`), plus optional `initiative:<slug>` label fallback for Beads without an explicit parent Epic.
  - Support `?epic_id=<id>` (or `?initiative=<id>`) filter on `GET /api/beads`.
- **Frontend Initiative Strip (top of Unified Beads Cockpit):**
  - Horizontal strip of compact **Initiative Cards / Pills**: `All Initiatives` | `[Multi-Pack Projects v3 · 1/3 · 33% · ● Torin]` | `[Realtime Usage & Analytics · 1/2 · 50% · ● Rowan]` | `[Standalone]` | `+ New Initiative`.
  - Clicking an Initiative filters **all 3 layouts** (`Board`, `By Agent`, `DAG / List`) to that Initiative's child Beads while showing its progress bar, active Agents, and blocked count.
  - Optional **"Group by Initiative"** toggle in `Board` and `DAG / List` views to see collapsible per-Initiative sections side by side.
  - `+ New Bead` / Edit Bead modal includes an **Initiative (Parent Epic)** selector so new tasks attach cleanly in one click.

---

## 6. Consolidated Multi-Pack Rail & Header UI

- **Left Project Rail:** One entry per **Project** (`AcmeApp`, `WolfePack`, `SampleApp`) with compact stacked Pack status pips (`● Neon` `○ Claude` `● Local`). Hovering shows per-pack state + realtime quota %.
- **Project Header Pack Switcher Bar:**
  - `All Packs` | `Neon [Active · 22% wk]` | `Claude [Standby · 14% wk]` | `Local [5090]` | `+ Add Pack` | `Policy: Failover ▾`
  - Filters threads, Beads, and Cockpit health to the selected Pack (or `All Packs`), lets you drag failover priority or toggle `Failover <-> Simultaneous`, and exposes the **Consolidate / Merge Projects** modal in Project Settings.

---

## 7. Phased Execution Plan & Verification

1. **Phase 1 — Backend `v3` Project -> Multi-Pack Schema, Merge API & Bridge Routing** *(P1)*
   - Upgrade `packages/wolfeden/projects.py` to `v3` with lossless `v2` auto-upgrade & top-level compatibility mirrors.
   - Add Pack CRUD, `POST /api/projects/merge` (with `dry_run`), `#project/pack` Bridge routing, and `pack_id` on `beads-links.json` + `/api/beads/<id>/claim`.
   - Hermetic tests covering `v2 -> v3` upgrade, multi-pack merge without thread/usage loss, Bridge `#slug` + `#slug/pack` routing, Den Lead per-pack sovereignty, and Standing Rule #7 isolation.
2. **Phase 2 — Unified Tasks / Beads Cockpit UI (Board, By Agent Swimlanes, DAG/List)** *(P1, depends on Phase 1)*
   - Replace split Beads DAG / Pack Kanban views in `packages/wolfeden/index.html` with the single unified Beads cockpit (Board / By Agent / DAG-List, drag-and-drop, Pack + live Agent ownership chips, unified search/filters, `Sync PRs` -> Beads auto-link, legacy `tasks.json` import drawer).
   - Automated frontend/backend tests + live visual verification screenshots of all 3 views.
3. **Phase 3 — Consolidated Multi-Pack Rail, Pack Switcher & Live Quota Failover** *(P2, depends on Phase 1, Phase 2, and `wp-15p`)*
   - Unified Project rail icons with Pack pips, Project Header Pack Switcher + Policy bar, Merge Projects UI wizard, and `wp-15p` quota-driven Failover engine (`auto_failover` + 1-click banner) + Simultaneous atomic claim & label affinity.
   - End-to-end hermetic tests verifying quota-triggered failover, simultaneous parallel claim collision rejection (`409`), and live consolidation of multi-pack projects.
