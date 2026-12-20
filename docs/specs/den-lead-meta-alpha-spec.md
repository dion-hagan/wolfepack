# Level 4 Spec: Den Lead (Meta-Alpha) — Cross-Project Lead Agent of WolfeDen

> **Status:** Approved by CEO (2026-12-18 PT) — Ready for implementation  
> **Scope:** WolfeDen (`packages/wolfeden/`), Permissions (`permissions.py`), Projects (`projects.py`), Bridge (`bridge.py`), UI (`index.html`), Docs (`docs/levels.md`), Rules & Skills (`rules/AGENTS.md`, `skills/project-bridge/SKILL.md`)  
> **Builds On:** [Track 1: Project-Scoped Packs & Alpha Bridge](track1-project-packs-spec.md)

---

## 1. Goals & Core Principles

1. **First-Class Den-Wide Seat (`All Projects` Home).** Above individual Project Lead Alphas sits a single **Den Lead (Meta-Alpha)** (initially **🦊 Sara**, `@sara`) operating at the **All Projects** level rather than crammed inside one repository.
2. **Global Read Visibility, Sovereign Project Alphas.** The Den Lead can inspect every project's health, sessions, spend/burn, fence warnings, pending approvals, and global Bridge Log — while steering other projects **through their Project Lead Alphas via `#project` Bridge by default**, never micromanaging another Alpha's Betas or Pups.
3. **Scoped Direct-Wake Fallback.** The Den Lead may directly reply to or wake a session inside another project **only when that project has no live Lead Alpha seat** (`_find_live_project_lead_seat(project) is None`). When a live Lead Alpha seat exists, direct cross-project replies return `403 live_lead_seat_exists` and direct the Den Lead to use `#<slug>` Bridge instead.
4. **Cross-Project Permission Solver for Alphas.** When a Project Alpha (or its Betas/Pups) hits a **Tier-2** permission prompt, project rule gap, or non-sensitive extra-directory fence block, the Den Lead can resolve it across projects without interrupting the Human CEO — while **Tier-3 Human-Only Guardrails remain 100% untouched**.
5. **Clean Separation of Concerns.** WolfePack itself gets its own dedicated Project Lead Alpha (`WolfePack - Neon`) so the Den Lead coordinates across all projects cleanly without dual-hatting day-to-day repo execution.

---

## 2. Domain Model & Storage

### 2.1 Den Lead Config (`~/.wolfepack/den-lead.json`)

Stored atomically alongside `~/.wolfepack/projects/` via a new helper section in [projects.py](file:///C:/code/wolfepack/packages/wolfeden/projects.py) (or dedicated `den_lead` block exposed via `/api/den-lead` and embedded in `/api/config`):

```json
{
  "version": 1,
  "alpha_handle": "sara",
  "thread_id": "harness:20261219-042724-be059c",
  "model_stack_id": "neon",
  "scope": "den",
  "direct_wake_policy": "only_when_no_live_lead",
  "can_solve_alpha_permissions": true,
  "updated_at": "2026-12-19T04:50:00Z"
}
```

- **Singleton per WolfeDen instance:** At most one active Den Lead seat at a time.
- **Unassigned from single projects:** The Den Lead's `thread_id` is **not** bound to a single `project_id` in `thread_projects` (its effective scope is `"den"`). If a thread is promoted to Den Lead via `PATCH /api/den-lead`, WolfeDen removes any legacy `thread_projects[thread_id]` assignment cleanly and updates its runtime token record in `_THREAD_TOKENS` / `runtime-tokens.json`.
- **Rotation-safe:** When the Den Lead thread rotates via auto-compact/handoff (`_rotate_thread`), WolfeDen automatically rebinds `den-lead.json`'s `thread_id` to the rotated successor thread and issues its new `WOLFEDEN_THREAD_TOKEN` with `tier: "den_lead"`.

### 2.2 Caller Identity (`_resolve_caller_from_headers`)

Extend caller resolution in [server.py](file:///C:/code/wolfepack/packages/wolfeden/server.py):

- `_THREAD_TOKENS[token]` stores `tier: "den_lead"` (and `project_id: ""`, `scope: "den"`, `alpha_handle: "sara"`).
- `_resolve_thread_authoritative_identity(tid)` checks `load_den_lead()` first: if `tid == den_lead["thread_id"]`, it returns `("den_lead", "", den_lead["alpha_handle"])`.
- `_thread_env(thread_id)` injects `WOLFEDEN_THREAD_ID`, `WOLFEDEN_THREAD_TOKEN`, and `WOLFEDEN_SCOPE=den` (omitting `WOLFEDEN_PROJECT_ID`).

---

## 3. Authorization & Enforcement Matrix

| Capability / Endpoint | Human (CEO) | **Den Lead (`den_lead`)** | Project Alpha (`alpha`) | Beta / Pup |
| --- | --- | --- | --- | --- |
| `GET /api/sessions` | All projects | **All projects** (filterable by `?project_id=`) | Own project by default | Own project only |
| `GET /api/projects`, `/api/projects/<id>`, `/api/projects/directory` | All | **All** (full enriched metadata, spend, health, fence counts) | Directory + own project | Own project (`403` directory) |
| `GET /api/bridge/log` & `GET /api/projects/<id>/bridge/inbox` | All | **All** (global audit + any project's inbox) | Own project inbox only | `403` |
| `GET /api/projects/<id>/memory`, `/fence-events`, `/permissions` | All | **Read all projects** | Own project only | Own project (`403` cross-project) |
| `POST /api/projects/<target>/bridge/inbox` & `/dispatch` | Any | **Any project** (sender stamped `from_project_id: "den"`, `from_project_name: "WolfeDen (Den Lead)"`, `from_alpha_handle`) | Any project (with hop/cooldown limits) | `403` |
| `POST /api/sessions/<id>/reply` (and warm message) | Any thread | **Own Den Lead threads + any thread in a project with NO live Lead Alpha seat** (`403 live_lead_seat_exists` if project has a live Lead Alpha seat) | Own project threads only | Own project threads only |
| `POST /api/projects`, `PATCH /api/projects/<id>` | Any field | **Create/configure projects, bind `lead_alpha_handle`/`lead_thread_id`, edit `extra_dirs` (non-sensitive), presets, description, slug, check_cmd** — **NEVER** directly mutate `model_stack_id` (`403 human_approval_required`; must use stack proposal) | Own project non-billing fields | `403` |
| `POST /api/projects/<id>/seat/launch` | Any project | **Any project** (boot or focus a project's Lead Alpha seat) | Own project | `403` |
| `POST /api/projects/<id>/stack-proposal` | Any | **Any project** (submits proposal for Human CEO 1-click approve) | Own project | `403` |
| `POST /api/projects/<id>/stack-proposal/resolve` | **Human CEO ONLY** | `403 human_approval_required` | `403` | `403` |
| `POST /api/runs/launch` | Any | **Can launch `alpha` (to seed/boot a project Lead Alpha), or Den-level `beta`/`pup` scouts; cannot launch Betas/Pups inside a project that already has a live Lead Alpha seat** (`403 live_lead_seat_exists`) | Own project (`beta`/`pup`/`alpha` within project) | Own project (`beta` cannot launch `alpha`; `pup` only `pup`) |
| `GET /api/approvals` (global pending approvals) | All | **All projects** (sees every pending approval across Alphas, Betas, Pups) | Own project only | Own project only |
| `POST /api/sessions/<id>/approvals/<req_id>` | All (Tier 1–3) | **Any project's Tier-2 approvals** (`allow_once`, `allow_for_project`, `deny`, `escalate_to_human`) — including pending requests from a **Project Alpha**, Beta, or Pup | Own project Tier-2 | Delegated own-project Tier-2 (`beta` only; `pup` always `403`) |
| `POST/DELETE /api/projects/<id>/permissions/rules` & `POST /api/projects/<id>/fence-events/ack` | All | **Any project** (safe non-Tier-3 rules & fence acks; logged with `actor_tier: "den_lead"`, 1-click CEO Revoke) | Own project | `403` |

### 3.1 Direct-Wake Guardrail (`only_when_no_live_lead`)

In `_post_reply` (and Track A's warm-message delivery helper once merged):
1. If `caller["tier"] == "den_lead"` and the target thread belongs to `target_proj`:
   - Call `_find_live_project_lead_seat(target_proj)` (excluding the target thread itself if the target *is* an offline/unassigned seat being woken).
   - If a live Lead Alpha seat exists (`live_seat_id` is running/idle-warm and distinct from target):
     - Return `403`:
       ```json
       {
         "error": "Project '<name>' has a live Lead Alpha seat (@<handle>); coordinate via #<slug> Bridge instead of waking its sessions directly.",
         "code": "live_lead_seat_exists",
         "lead_thread_id": "<live_seat_id>",
         "project_slug": "<slug>"
       }
       ```
   - If **no** live Lead Alpha seat exists (`None`):
     - Allow the wake/reply and append an audit event to `~/.wolfepack/bridge-log.jsonl` with `mode: "den_direct_wake"` so the CEO has full visibility.
2. Target threads with `project_id == ""` (unassigned / Den-level threads) remain directly reachable by the Den Lead.

### 3.2 Solving Permissions Issues for Alphas (Cross-Project Tier-2 Resolver)

Update `can_agent_approve_project_request(project, caller, pending_entry, *, action="allow_once")` in [permissions.py](file:///C:/code/wolfepack/packages/wolfeden/permissions.py):

1. **Tier-3 Hard Human-Only Guardrails stay absolute (NEVER relaxable by Den Lead):**
   - `protected_blocked == True` (`.env`, `staging.env`, credentials, private keys)
   - `is_safety_check == True`
   - `human_only == True` or `permission_tier == 3`
   - Sensitive directories (`_is_sensitive_directory()`: `.ssh`, `.aws`, `.gnupg`, `.kube`, `.claude`, `.gemini`, filesystem roots, `Path.home()`)
   - Destructive / external-impact commands (`git push --force`, `git reset --hard`, `sudo`, production/cloud writes, billing/account mutations)
   - Attempting `allow_once`, `allow_for_project`, or `allow_save` on any Tier-3 item returns `403 human_approval_required` — Den Lead may still call `deny` or `escalate_to_human` with diagnostic context for the CEO.
2. **Tier-2 Cross-Project Resolution for Den Lead:**
   - When `caller["tier"] == "den_lead"` and `is_tier3` is `False`:
     - Bypass the same-project check (`caller["project_id"] != project["id"]`).
     - Respect `project.permission_delegation.mode == "human_only"`? **Yes — `human_only` projects always require Human CEO.** For `"beta_delegated"` and `"alpha_auto"` projects, Den Lead is authorized to resolve Tier-2 approvals on **any** thread in the project — specifically solving the deadlock where a **Project Alpha** itself hits a Tier-2 permission prompt or needs a safe project rule / preset / `extra_dir` added.
     - Den Lead can also call:
       - `POST /api/projects/<id>/permissions/rules` (validated through `_permissions.add_project_permission_rule`, rejecting blanket wildcards & protected patterns)
       - `DELETE /api/projects/<id>/permissions/rules/<rule_id>`
       - `PATCH /api/projects/<id>` to add a safe `ro`/`rw` entry to `extra_dirs` (validated through `_is_sensitive_directory`) or enable a standard repo preset in `permission_delegation.presets`.
   - Every Den Lead permission resolution records `actor_tier: "den_lead"`, `actor_handle`, `actor_thread_id`, and `reason` in the project's `permissions.json` audit log with 1-click CEO **Revoke**.
3. **Global Pending Approvals Feed (`GET /api/approvals`):**
   - Add `GET /api/approvals` returning all currently pending approvals across sessions (filtered to own project for `alpha`/`beta`, full cross-project list for `human` and `den_lead`), including `project_id`, `project_name`, `session_key`, `thread_role` (`alpha`/`beta`/`pup`), `permission_tier`, `tool_name`, `target_summary`, `suggested_rule`, and `escalated_to_human`.
   - Optional notification hook: when a **Project Alpha** thread blocks on a Tier-2 approval (or explicitly calls `escalate_to_den_lead` / drops an urgent `#den` permission memo), surface it immediately in `GET /api/approvals` and optionally deliver a lightweight non-spammy wakeup to the Den Lead seat.

### 3.3 Addressing Den Lead via Bridge (`#den`)

Extend [bridge.py](file:///C:/code/wolfepack/packages/wolfeden/bridge.py):
- Reserve virtual target slug **`#den`** (project id `"den"`):
  - Any Project Lead Alpha can send `POST /api/projects/den/bridge/inbox` or `POST /api/projects/den/bridge/dispatch` to escalate blockers, cross-project dependencies, or Tier-2 permission requests straight to the Den Lead seat (`den-lead.json`'s `thread_id`).
  - Replies from the Den Lead route back to the sender project's Lead Alpha seat identically to project-to-project bridge replies.
  - Project slug validation rejects creating a normal project with slug `"den"` (reserved).

---

## 4. REST API Contract

- `GET /api/den-lead` — Return current Den Lead config + enriched `alpha` persona + live seat status (`running` / `idle` / `offline`).
- `PATCH /api/den-lead` — **Human CEO only** (`403` for all agents). Set or clear `alpha_handle`, `thread_id`, `model_stack_id`, `direct_wake_policy`, `can_solve_alpha_permissions`. Automatically unassigns `thread_id` from single-project `thread_projects` and updates `_THREAD_TOKENS`.
- `POST /api/den-lead/launch` — **Human CEO only**. Boot or focus the Den Lead seat thread using `den-lead.json`'s persona & stack.
- `GET /api/approvals` — Pending permission approvals across all projects (`human` & `den_lead`) or own project (`alpha`/`beta`).
- `POST /api/projects/den/bridge/inbox` & `POST /api/projects/den/bridge/dispatch` — Project Alpha → Den Lead escalation bridge.

---

## 5. WolfeDen UI Spec ([index.html](file:///C:/code/wolfepack/packages/wolfeden/index.html))

1. **All Projects Rail Home — Pinned Den Lead Seat:**
   - Top of the **All Projects** view displays a compact **Den Lead** card (e.g. `🦊 Sara · Lead Agent of WolfeDen` with a warm gold/rose crown badge, live status dot, and 1-click jump to her thread).
   - Clicking the Den Lead card focuses her thread while keeping **All Projects** visibility active in the sidebar.
2. **All Projects Global Approvals Pill:**
   - When any Project Alpha/Beta/Pup has a pending approval, show a subtle badge on the **All Projects** rail button and a global approvals drawer so both CEO and Den Lead can inspect/resolve or revoke.
3. **Settings → Den Lead Control:**
   - Compact **Den Lead (Meta-Alpha)** section in Settings allowing the Human CEO to pick the Den Lead Alpha persona, bind an existing live thread (reusing Bram's thread selector pattern), or launch/focus the Den Lead seat.
4. **Composer `#den` Autocomplete:**
   - Typing `#` in any Project Alpha thread includes `#den — WolfeDen Lead (Sara)` at the top of the Bridge autocomplete list.

---

## 6. Org Ladder, Standing Rules & Skills

1. **[docs/levels.md](file:///C:/code/wolfepack/docs/levels.md):** Add **Level 4: Den Lead (Meta-Alpha over Project Alphas)**:
   - Coordinates multiple independent Project Packs, resolves cross-project dependencies & Tier-2 Alpha permission blockers, monitors global burn/health, and reports a unified cross-project status to the Human CEO.
   - Respects Project Alpha sovereignty (uses `#project` Bridge; never bypasses a live Project Alpha to micromanage its Betas/Pups).
   - Skip-level privacy extends cleanly: Den Lead never peeks into private Human ↔ Project Alpha skip-levels unless invited.
2. **[rules/AGENTS.md](file:///C:/code/wolfepack/rules/AGENTS.md) & [skills/project-bridge/SKILL.md](file:///C:/code/wolfepack/skills/project-bridge/SKILL.md):**
   - Document `#den` escalation for Project Alphas and the `only_when_no_live_lead` + Tier-2 permission-solver rules for Den Lead.
   - Sync across Claude Code, Antigravity, and Codex via `python C:/code/wolfepack/scripts/sync-skills.py --check`.

---

## 7. Phased Implementation Plan (2 Clean Milestones)

| Milestone | Scope | Key Files | Acceptance Tests |
| --- | --- | --- | --- |
| **M1: Den Lead Role, Direct-Wake Guardrail, Alpha Permission Solver & `#den` Bridge** | Add `den-lead.json` store in `projects.py`, `tier="den_lead"` caller & token persistence + auto-rotate rebind in `server.py`, global read-all endpoints + `GET /api/approvals`, `only_when_no_live_lead` guardrail on `/reply` and `/runs/launch`, `can_agent_approve_project_request` Tier-2 Den Lead support (preserving Tier-3 & `human_only`), `#den` virtual bridge target in `bridge.py`, and `/api/den-lead` endpoints. | `projects.py`, `permissions.py`, `bridge.py`, `server.py` | Hermetic unit + API tests verifying: Den Lead global read; `403 live_lead_seat_exists` when project has live Alpha vs allowed direct wake + audit log when offline; Den Lead resolves Project Alpha/Beta/Pup Tier-2 approvals & saves safe rules; `403 human_approval_required` on Tier-3 secrets/safety/stack switch & `PATCH /api/den-lead`; `#den` bridge round-trip; auto-rotation preserves Den Lead binding. |
| **M2: Den Lead UI, Level 4 Docs & Synced Skills** | Add All-Projects pinned Den Lead card, Settings Den Lead selector/launcher, `#den` autocomplete, global approvals badge in `index.html`; add Level 4 to `docs/levels.md`; update `rules/AGENTS.md` + `skills/project-bridge/SKILL.md` and run `sync-skills.py --check`. | `index.html`, `docs/levels.md`, `rules/AGENTS.md`, `skills/project-bridge/SKILL.md` | Playwright UI E2E test for Den Lead card/binding/`#den` autocomplete + `sync-skills.py --check` + full `unittest` suite green. |
