# Spec: Guided First-Run Onboarding — Architecture, State Machine, Upgrade/Migration Plan & UX Design (`wp-06a.35`)

- **Status:** Phase 1 DESIGN SPEC ONLY — pending `@sable` UX sign-off + CEO `action-card` approval. **No implementation code ships from this spec until the action-card is approved.**
- **Amendments:** G1–G7 independent design-review pass applied 2026-12-23 — Den-Lead-first conversation flow (wizard = display/confirm surface, not a silent interview), explicit pause/resume + skipped-first-task-terminal reserved as CEO decision D-1, tour ↔ `/guide` ↔ Settings mapping, real preserved DOM IDs (no `#threadsView`), exact detection readers/counting logic, deterministic client-key slug + recorded actual created slug, corrected citations + iPad-parity breakpoint alignment.
- **Bead:** `wp-06a.35` (initiative `wp-06a` · CEO ask `brg_41159b5c5e`)
- **Author:** Claude (Torin · Pup, `torin/wp-06a-35-onboarding-spec` worktree) · 2026-12-23
- **Scope:** WolfeDen Den UI (`packages/wolfeden/`), onboarding persistence (`onboarding.py`), extracted wizard (`js/` + `css/`), Living Guide docs. Desktop shell integration is contract-only (handed to `wp-kzl.2`).
- **Related:** `docs/specs/den-lead-meta-alpha-spec.md` (Den Lead domain), `docs/specs/desktop-packaging-and-mobile-companion-rfc.md` §150/§306/§370-372 (shell reuse + sign-off sequencing), `docs/specs/custom-themes-v1-spec.md` (theme token contract), `docs/audits/2026-12-20-v130-ui-cleanup-audit.md` (v1.3.0 UI floor + P3-4 empty-state CTAs), `skills/ui-ux-deep-dive/SKILL.md` (@sable workflow), `skills/init/SKILL.md` (Alpha forge), `scripts/check-monolith-freeze.py` (§22 budget).

> **Naming note:** "onboarding" already means the model/transport contract gate in `packages/howl/internal/runner/onboarding.go` and `providers.py:538 validate_model_onboarding`. User-facing copy in this spec always says **"first run"** / **"getting started"**; code identifiers use `onboarding_*` only for the Den UI wizard module, which is a disjoint concept.

---

## 1. Executive Summary

A brand-new WolfeDen install currently boots into a dense cockpit (sidebar, rails, settings, cockpit strip) with no story for what a **Den Lead**, **Project**, **Pack**, **Alpha**, **Bead**, **permission fence**, or **quota** is. The v1.3.0 UI audit already flagged "Live Empty-State Onboarding CTAs" as polish candidate P3-4 (`docs/audits/2026-12-20-v130-ui-cleanup-audit.md:86`), and the desktop packaging RFC commits the first-run flow to this bead (`desktop-packaging-and-mobile-companion-rfc.md:150,306`).

This spec designs a **guided first-run wizard** that:

1. Opens with a warm, jargon-free welcome (no concept vocabulary up front).
2. Makes the **Den Lead** setup required-but-non-blocking: persona pick → name/default → provider validation → seat launch, all through **existing human-only endpoints** (`PATCH /api/den-lead`, `POST /api/den-lead/launch`).
3. Pairs the CEO with the **live Den Lead**, who asks the goal question and guides first Project + Pack creation in its own thread (`#den` bridge inbox). The wizard is the **display-and-confirm surface** for that conversation — never a silent form interview standing in for the Den Lead — with permissions/fences explained **at point of use** (`POST /api/projects`, `POST /api/setup/recommend`).
4. Launches a **real first task** from natural-language intent: Bead created (`POST /api/beads`), delegation visible (`POST /api/runs/launch` tier `pup`), live progress (SSE `/api/events` + `GET /api/sessions/<id>`), review moment, and a **first-success celebration**.
5. Is **resilient**: reload, cancel, or a transient provider error never duplicates a Den Lead, Project, Pack, or Bead (client-key idempotency + reconciliation lookups, §4.4).
6. Is **upgrade-safe**: existing installs are auto-marked `migrated_complete` with zero interruption; an existing install missing its Den Lead gets a targeted, non-blocking recovery banner that never touches live threads (§5).
7. Ships as **extracted `js/`+`css/`+`onboarding.py`** under a strict Monolith Freeze budget (`index.html ≤ +20`, `server.py ≤ +25` net lines, §6.5) with **zero DOM loss**.
8. Adds exactly **one new backend surface**: `GET /api/onboarding` + `PATCH /api/onboarding` for state persistence/detection. Every wizard step otherwise maps to an existing route (§4.5).

Phase 1 deliverable (this document) precedes any implementation: `@sable` produces the interactive mockup + 3-viewport audit; the CEO approves via `action-card`; only then do Phases 2A/2B/2C build (§7, §9).

### Success measures

- A fresh install reaches a completed first task in **≤ 5 wizard steps and ≤ 6 minutes** without reading external docs.
- **Zero** duplicate artifacts across adversarial reload/cancel/retry tests (§8 matrix cases ID-1..ID-6).
- Existing installs see **zero** new interruptions post-upgrade (migration cases MG-1..MG-5).
- Dark + Warm Parchment Light parity and WCAG AA on all three viewports (audit cells §6.1).
- `python scripts/check-monolith-freeze.py --strict --max-index-html-net 20 --max-server-py-net 25` passes on every phase diff.

---

## 2. Design Principles

1. **Reuse, don't rebuild.** Every capability the wizard needs already exists as an HTTP route with correct authz (human-only Den Lead/project mutations, fence-checked launches). The wizard is a *conductor* of existing endpoints — one new persistence endpoint, zero new business logic in `server.py`.
2. **Warm, simple, zero jargon upfront.** First-run copy never says "Bead", "Pack", "Tier-2", or "Meta-Alpha" before the concept has been *used* once. Plain-language first ("your first task", "your team's workspace"), term second ("…tracked as a **Bead**"), definition on demand.
3. **Progressive disclosure with optional learn-more.** Each step teaches at most one new concept inline (one sentence + one visual), with a `Learn more` affordance deep-linking to `/guide#<anchor>` (`GET /api/guide/content`, `guide_content.py:19-20`) and the glossary. Power details stay in existing Settings sections; the wizard never duplicates them.
4. **Required Den Lead, non-blocking flow.** Den Lead setup is required to finish onboarding, but the wizard is always dismissible: dismissing parks state (`dismissed: true`), shows a calm nudge banner, and resumes exactly where it left off. The app is never hard-blocked (zero DOM loss, no modal jail).
5. **Idempotent by construction.** Every mutating step persists a `client_key` *before* the call and reconciles against the server *before* retrying (§4.4). At-least-once calls with deterministic dedupe keys; no duplicate Den Leads, projects, packs, or beads — ever.
6. **Real success, visible teamwork.** The wizard ends with an actual task running in the user's project, delegation and review visible in the Threads/Inbox surfaces the user just learned about, then a celebration that rewards momentum (`ui-ux-deep-dive` Lens 5: "momentum & payoff").
7. **Upgrade-safe, never disruptive.** Detection is conservative (§5.1): the state file is written once, forward-migrated by schema version, and never overwrites a completed or migrated state. Recovery for a missing Den Lead reuses the existing human-only endpoints with `force_new: false` (seat reuse built into `POST /api/den-lead/launch`, `server.py:29729,29755`).
8. **Accessible and theme-native.** Full keyboard + ARIA stepper contract, focus trap, `aria-live` progress, `prefers-reduced-motion` celebration; token-only styling that works across Dark, Warm Parchment Light, and all six custom themes (`custom-themes-v1-spec.md` §1 attribute contract).
9. **Monolith Freeze discipline.** All new code in extracted modules; `index.html`/`server.py` receive only thin delegation hooks inside the strict budgets; verified by `scripts/check-monolith-freeze.py --strict` in every PR's CI.
10. **Design-first gate.** No visible UI ships before `@sable` mockups + CEO `action-card` (RFC sequencing rule, `desktop-packaging-and-mobile-companion-rfc.md:372`). Backend-only Phase 2A may proceed in parallel with the mockup round.

---

## 3. Current-State Inspection (grounding anchors)

| Surface | Existing fact | Anchor |
| --- | --- | --- |
| Den Lead store | `~/.wolfepack/den-lead.json`, schema v1, atomic writes, `load_den_lead`/`update_den_lead`; default stack `claude` | `projects.py:27,215,269,277,346`; `DEN_LEAD_SCHEMA_VERSION=1` `projects.py:34` |
| Den Lead seat | `GET /api/den-lead` enriches `seat_status` (running/idle/offline) + `#den` inbox count; `_find_live_den_lead_seat` follows rotation chains | `server.py:25809,1244,1293` |
| Den Lead mutations | `PATCH /api/den-lead` and `POST /api/den-lead/launch` are **Human/CEO only** (`_require_human_caller`, def `server.py:24975`); launch is idempotent (`reused:true` when a live seat matches the handle, `server.py:29755`) | `server.py:27539,29729`; `_boot_den_lead_seat` `server.py:1309` |
| Alpha roster | `GET /api/alphas` (built-ins incl. Wolfe/Sara + custom); `/init` forge skill writes via `POST /api/alphas` with `self_init` | `server.py:25803`; `skills/init/SKILL.md:36-59` |
| Provider detection | `GET /api/providers?refresh=1` → TTL-cached `detect_providers(probe_local=True)` (claude bin, agy SDK/sign-in, CCR wrapper, local runtimes) | `server.py:25796,24448`; `providers.py:1196` |
| Hardware + recommendations | `GET /api/setup/hardware`; `POST /api/setup/recommend` → budget-aware 5-role model stack recommendation | `server.py:26140,29318`; `recommender.py:1230` |
| Projects & packs | `POST /api/projects` (Human/Den-Lead only; payload passthrough; `packs` supported; explicit slug normalization; origin stamping); `GET /api/projects`, `GET /api/projects/directory` | `server.py:29765`; `projects.py:2308,779,539,562` |
| Permissions & fences | `GET /api/permissions?scope=user|project` (allow/deny/protected deny, AGY mirror); Tier-1/2/3 model + Den Lead Tier-2 solver; project write fence enforced on launch (`outside_project_fence`) | `server.py:26129`; `permissions.py:6974+`; `server.py:34830-34834`; `docs/specs/den-lead-meta-alpha-spec.md` §3.2 |
| Beads | `POST /api/beads` (create + optional `pack_id`/`estimated_minutes` link store); `PATCH /api/beads/<id>` (status/assignee/notes/labels); `POST /api/beads/<id>/close`; `GET /api/beads/<id>`; cockpit `GET /api/cockpit/health` | `server.py:30544,27788,30643,31135,26805`; `beads_store.py:1304,1343,1422` |
| Delegation & progress | `POST /api/runs/launch` (tier enforcement pup/beta/alpha/den_lead, cwd fence); `GET /api/sessions`, `GET /api/sessions/<id>`; SSE `GET /api/events`; `POST /api/sessions/<id>/reply` | `server.py:30849,34772,26178,25478`; den-lead spec §3 matrix |
| Approvals & quotas | `GET /api/approvals`; `GET /api/spend-guard`; provider quota enrichment on `/api/projects` | `server.py:25815,26266,1149` |
| UI shell | 4-page shell (Threads/Inbox/Command/Settings) + hash router (`parseShellHashRoute` returns `null` for unknown hashes → an overlay wizard needs **no shell changes**) | `js/four-page-shell.js:16,127-196` |
| Den Lead card | `#denLeadCard` (hidden until enriched), gold token family dark `12725-12736` / light `12743-12754` | `index.html:23144,12725-12754` |
| Settings nav | `#settingsNav` sections 0–13 (`data-settings-jump`), quick-links row | `index.html:23342-23366` |
| Empty-state CTAs | `[data-empty-action]` delegation already handles `new-project` / `new-agent` / `open-tasks` (wp-e3l.5) | `index.html:70505-70535` |
| Staggered boot | Non-critical boot fetches staggered behind critical ones; contract **pinned by test regex** | `index.html:71210-71226`; `tests/test_wolfeden_502_ngrok.py:872-900` |
| Banner pattern | `pack-failover-banner.js` + `css/pack-failover-banner.css` (extracted banner precedent for the recovery nudge) | `packages/wolfeden/js/` |
| Modal a11y floor | Global Escape chain, closed-drawer `visibility:hidden`, `:focus-visible` 2px ring (v1.3.0 fixes P2-2/P2-3) | audit §3 P2-2, P2-3 |
| Theme system | `data-theme="dark|light"` + orthogonal `data-color-theme` + `data-theme-bg-opacity`; `WolfeDenThemes.getReportThemeTokens(theme)` | `custom-themes-v1-spec.md` §1, §4 |
| Living Guide | `docs/glossary.md` + `docs/faq.md` parsed by `guide_content.py` → `GET /api/guide/content` → `/guide` page; `/glossary` + `/faq` skills | `guide_content.py:19-20`; `server.py:25469`; `routes_static.py:482` |
| Hermetic tests | `tests/_isolation.py install_test_sandbox()` redirects `~/.wolfepack`/`~/.claude`/`~/.gemini`; `_HermeticE2EServerMixin` + fake `bd` CLI + Playwright Chromium Dark/Light × Desktop/Mobile | `tests/_isolation.py:1-24`; `tests/test_beads_timeline_ui.py:1-50`; `tests/test_wolfeden_e2e_smoke.py` |
| Monolith Freeze | Rules: net-growth, inline-js-function (named `function` defs ≤8-space indent), inline-css, inline-style-block, **new-route-branch** (`if/elif path == "/literal"`); module-delegation calls (`if _mod.handle_x(self, path, parts, query, srv=…): return`) are **not** route-literal branches — proven by the channels/memory/avatar/queue-triage cluster | `scripts/check-monolith-freeze.py:20-32,138-148`; `server.py:25493-25497,26383,25794,28453` |
| Desktop shell | RFC: shell detects first-run, deep-links the onboarding route; `howl doctor --json` + `hardware.Detect()` feed discovery; `wp-kzl.2` reuses this bead's semantics; UI waits for action-card | RFC `:150,306,370-372,416` |

---

## 4. State Machine & Persistence

### 4.1 `onboarding-state.json` (exact schema)

Path: `~/.wolfepack/onboarding-state.json` — a sibling of `den-lead.json` resolved through the same `_resolve_den_lead_path`-style guard (`projects.py:196-212`) so hermetic test sandboxes (`tests/_isolation.py`) redirect it for free. Written only by `packages/wolfeden/onboarding.py` via the existing atomic-write pattern (`projects.py:346 _atomic_write_json`: temp file + replace, UTF-8 no BOM, LF).

```json
{
  "version": 1,
  "state": "not_started",
  "mode": "wizard",
  "install_profile": null,
  "detected_app_version": "",
  "detected_at": "",
  "updated_at": "",
  "dismissed": false,
  "steps": {
    "welcome":             { "status": "pending", "entered_at": "", "completed_at": "" },
    "den_lead_setup":      { "status": "pending", "entered_at": "", "completed_at": "",
                             "client_key": "", "alpha_handle": "", "model_stack_id": "",
                             "launched_thread_id": "", "attempts": 0, "last_error": "" },
    "first_project_pack":  { "status": "pending", "entered_at": "", "completed_at": "",
                             "client_key": "", "goal": "", "project_name": "",
                             "project_slug": "", "created_project_slug": "",
                             "workspace_folder": "", "model_stack_id": "",
                             "created_project_id": "", "created_pack_id": "",
                             "attempts": 0, "last_error": "" },
    "first_task_launch":   { "status": "pending", "entered_at": "", "completed_at": "",
                             "client_key": "", "intent": "", "bead_title": "",
                             "bead_id": "", "run_id": "", "launched_thread_id": "",
                             "review_thread_id": "", "attempts": 0, "last_error": "" },
    "celebration_complete":{ "status": "pending", "entered_at": "", "completed_at": "" }
  },
  "tour_runs": []
}
```

Field rules:

- `version` — integer schema version; starts at `1`. Forward migration only (§5.5).
- `state` — one of `not_started | welcome | den_lead_setup | first_project_pack | first_task_launch | celebration_complete | migrated_complete | recovery_missing_den_lead`. (Lifecycle, §4.2.)
- `mode` — `wizard` (first run) | `tour` (replayable, §5.4). One active mode at a time; tour runs are recorded in `tour_runs` (last 5 kept) and never alter primary step artifacts.
- `install_profile` — `fresh | existing_complete | existing_missing_den_lead | null` (set once at detection, §5.1).
- `steps.<id>.status` — `pending | in_progress | done | skipped`. `skipped` is only legal for `welcome` and `first_task_launch` (the task step may be deferred; Den Lead and project steps are required to reach `celebration_complete`).
- `client_key` — `uuid4().hex` generated **once** when the step first enters `in_progress` and persisted **before** any mutating call is issued. It is the idempotency key (§4.4).
- `project_slug` — the **deterministic requested slug** `first-project-<client_key[0:8]>`, computed from the step's `client_key` alone (never from goal text, which can change between attempts) and persisted before the create call. `created_project_slug` — the **actual slug recorded from the successful `POST /api/projects` response**; the server may de-duplicate via `_unique_slug`/`_normalize_explicit_slug` (projects.py:754-779, e.g. appending `-1`), so reconciliation matches on either value (G6).
- `attempts` — mutating-call attempt counter per step; capped at 5 with a 30 s cooldown between auto-retries (§4.4.3).
- `dismissed` — `true` when the user parks the wizard; a nudge banner offers resume (§4.2 `paused`).

### 4.2 States & transitions

```
                        ┌────────────────────────────────────────────┐
                        │            (boot detection, §5.1)          │
                        └───────┬───────────────┬────────────────┬───┘
                                │ fresh         │ existing +     │ existing,
                                ▼               │ Den Lead OK    │ Den Lead MISSING
                          not_started           ▼                ▼
                                │        migrated_complete  recovery_missing_den_lead
                                ▼          (terminal; tour        (banner + focused
                             welcome        entry only)            recovery step, §5.3)
                                ▼                │                     │
                        den_lead_setup ◄─────────┘ (replay re-entry)   │ recovery completes
                                ▼                                      ▼
                        first_project_pack ───────────────────► (resume wizard at
                                ▼                                den_lead_setup=done)
                        first_task_launch
                                ▼
                        celebration_complete  (terminal)

  Any non-terminal state ──cancel/dismiss──► paused (flag `dismissed:true`, state retained)
  paused ──nudge banner / Settings / deep link──► resume at last in_progress step
```

| # | From | Trigger | To | Guard / side effect |
| --- | --- | --- | --- | --- |
| T1 | `not_started` | First `GET /api/onboarding` on a fresh install | `welcome` | Detection wrote the state file (§5.1); wizard auto-opens once per browser session (`sessionStorage` flag), never on top of a running task |
| T2 | `welcome` | User clicks **Let's set up the den** | `den_lead_setup` | Step `welcome.status=done`; `client_key` for den_lead generated here |
| T2s | `welcome` | User clicks **Skip for now** | `welcome` (skipped) + `dismissed:true` | Nudge banner appears; required steps unchanged |
| T3 | `den_lead_setup` | Seat launched & `GET /api/den-lead` shows `seat_status != offline` with matching `alpha_handle` | `first_project_pack` | Reconciliation confirms exactly one live seat (§4.4.2) |
| T4 | `first_project_pack` | Project+pack created (or adopted via slug lookup) | `first_task_launch` | `created_project_id`/`created_pack_id` persisted |
| T5 | `first_task_launch` | First run reached a terminal success state (or bead closed) | `celebration_complete` | Celebration overlay plays once (`celebrated` flag in `tour_runs`-independent marker `steps.celebration_complete.completed_at`) |
| T5s | `first_task_launch` | User clicks **Do this later** | `first_task_launch` (skipped) | Nudge: "Launch your first task" CTA on the Threads empty state (`[data-empty-action]`) until done. **Not terminal:** a skipped first task parks onboarding with the nudge; reaching `celebration_complete` with `first_task_launch=skipped` (the "skipped first-task terminal") is deliberately **not** granted by this spec — it is open CEO decision **D-1** (§9.3) |
| T6 | any → `celebration_complete` | — | terminal | Wizard stops auto-opening; replayable via tour (§5.4) |
| T7 | `recovery_missing_den_lead` | Recovery step completes (Den Lead bound + seat live) | wizard resumes at `first_project_pack` | Never touches live threads (§5.3) |
| T8 | existing install detected | Boot/first GET | `migrated_complete` | Terminal, zero interruption; tour entry available |

**`paused`** is not a `state` value — it is `dismissed:true` with the last state retained, so resume is exact. The required-flow nature of the fresh-install wizard therefore means *required to finish, never required to sit through*: **any step may be paused and resumed** — dismiss parks the exact step (mid-form input retained in `sessionStorage`), the nudge banner and the Settings §14 entry restore it, and parking never rolls back an artifact already created (§4.4.3). The nudge is a single extracted-module banner (`js/onboarding-wizard.js` renders it into the existing sidebar hearth area / above `#threadHeader` (index.html:23448) via append-only DOM; see preservation list §6.4).

### 4.3 Step catalog (concept, copy, APIs, artifact, teachable moment)

| Step | Teaches (one concept) | Plain-language copy (draft — @sable owns final) | Existing APIs used | Artifact produced |
| --- | --- | --- | --- | --- |
| `welcome` | none — mood only | "Welcome to your den. Five short steps and your AI team is ready for its first real task." + what-you'll-meet preview (Den Lead, Project, Pack, first task) as friendly cards, **no definitions yet** | `GET /api/config` (app version), `GET /api/providers` (silent capability probe for later steps) | none |
| `den_lead_setup` | **Den Lead** = "the manager agent who runs the whole den and coordinates every project" | 1) Pick who leads (roster personas from `GET /api/alphas`, e.g. Sara 🦊; name + default stack pre-filled). 2) **Connect a provider** — validation card shows claude CLI / CCR / agy / local results from `GET /api/providers?refresh=1` with per-provider ✓/✗ and a plain-what-this-means line. 3) **Launch** the seat — button disabled until ≥1 provider validates. Live: seat boot progress via `GET /api/den-lead` polling (2 s, cap 30 s) + SSE `/api/events`. 4) **Hand-off (G1):** the booted Den Lead posts its first `#den` message asking what the user wants to build — the wizard displays that live message plus a jump-to-thread link; from here the Den Lead, not a wizard form, drives the conversation. | `GET /api/alphas`, `GET /api/providers?refresh=1`, `PATCH /api/den-lead` (human), `POST /api/den-lead/launch` (human, reuse-idempotent), `GET /api/den-lead`, `GET /api/events`, `GET /api/projects/<den-project-id>/bridge/inbox` (server.py:26003) | `den-lead.json` updated + live seat thread |
| `first_project_pack` | **Project** = "a workspace + its goals"; **Pack** = "the team roster & model mix for that workspace" | 1) The **Den Lead asks the goal** in its thread (from the `den_lead_setup` hand-off); the wizard mirrors that question and offers the goal box — typing here posts the answer into the Den Lead conversation (`POST /api/sessions/<id>/reply` or the `#den` bridge inbox), it does not run a local interview. 2) The Den Lead replies with a proposed project + pack; the wizard renders it as a **proposal card** (name, workspace folder — text input + `GET /api/projects/directory` suggestions, default `_get_default_cwd()` server.py:5341 — pack roster, model stack). Fence explainer appears **here**, at point of use: "Agents can only touch files inside this folder — that's your fence. Sensitive folders (.ssh, .env, credentials) are always off-limits." + Tier-1/2/3 one-liner with Learn-more → `/guide#permissions`. 3) Sensible defaults card: recommended 5-role stack from `POST /api/setup/recommend` (hardware + workload `medium` + budget default) with **Accept recommended** / **Customize** (existing Settings §3-4 links). 4) **Human-confirm create** → the wizard fires `POST /api/projects` as the human caller with `name`, the deterministic explicit `slug` (G6), `root_cwd`, `packs[0]` (lead alpha seat optional), `description` (the Den Lead's goal text), `permission_delegation` defaults, and records the **actual created slug** from the response into `created_project_slug`. (Alternative, CEO-gated: the Den Lead may create the project itself as `den_lead` caller — server.py:29765 allows it — with the wizard adopting the artifact by slug; default is human-confirm.) | `GET /api/projects/<den-project-id>/bridge/inbox` (GET :26003 / POST :30281), `POST /api/sessions/<id>/reply`, `GET /api/projects/directory`, `POST /api/setup/recommend`, `GET /api/setup/hardware`, `POST /api/projects` (human), `GET /api/permissions?scope=project`, `GET /api/projects` (reconciliation) | Project + primary Pack records |
| `first_task_launch` | **Task/Bead** = "a tracked unit of work"; **delegation & review** = "the Lead hands work to a Pup; a Reviewer checks it" | 1) Natural-language intent — stated in the Den Lead thread or typed into the wizard box (posted through the same Den Lead conversation path as step 3 above; the Den Lead may propose the task from the goal conversation) + 3 safe starter chips (e.g. "Explore this codebase and summarize it", "Fix the failing test in tests/", "Write a README for this project"). 2) Wizard derives a bead title + description (`Agent: Claude (Torin)`-style first line per §10 naming rules when the agent files it — here the human files it, so no Agent line). 3) **Create & launch**: `POST /api/beads` (title, description, labels `["first-task"]`, `pack_id`) then `POST /api/runs/launch` (`tier:"pup"`, `project_id`, `cwd`=project root, `permission_mode:"acceptEdits"`, prompt references the bead id; low-spend mode → local `$0` model per stack). 4) Live progress card: session status via `GET /api/sessions/<id>` + SSE; "Watch it work" deep-links to the Threads page (`#threadScroll` pane). 5) Review moment: on pup terminal success, offer **Request a review** → `POST /api/runs/launch` (`tier:"reviewer"`, `permission_mode:"plan"`, read-only) or route a `#den` memo (`POST /api/projects/den/bridge/inbox`) if the Den Lead seat is live. | `POST /api/beads`, `POST /api/runs/launch`, `GET /api/sessions/<id>`, `GET /api/events`, `GET /api/beads/<id>`, `PATCH /api/beads/<id>` (status), `POST /api/beads/<id>/close` (optional "close the loop"), `POST /api/projects/den/bridge/inbox` | Bead + Pup run (+ optional Reviewer run) |
| `celebration_complete` | **Quota** (last teachable moment, optional) | Celebration overlay: "Your first task is done. Your den is alive." + confetti-free tasteful motion (reduced-motion safe) + summary card (Den Lead · Project · Pack · Task closed) + **optional** quota card: "Every model has a quota — a spending and rate budget. Here's yours." (`GET /api/spend-guard` + provider quotas already enriched in `GET /api/projects`) + Learn-more → `/guide#quotas`, `docs/glossary.md`. CTAs: Open Tasks · Meet your Den Lead · Start another task · Done. | `PATCH /api/onboarding` (mark complete), `GET /api/spend-guard`, `GET /api/cockpit/health` (summary card) | state → `celebration_complete` |

**Den-Lead-first contract (G1).** The wizard never simulates Den Lead questions or answers locally. Every guidance string the wizard shows in steps 3–4 must originate from the live Den Lead seat (thread reply / `#den` bridge inbox, `GET /api/projects/<den-project-id>/bridge/inbox` server.py:26003) or from deterministic server-side data (`POST /api/setup/recommend`, `GET /api/providers`). If the seat is not live, the step renders "Waiting for your Den Lead…" with a jump-to-thread link and a re-launch affordance (`POST /api/den-lead/launch`, reuse-safe) — a form-interview fallback is explicitly **not** a substitute for the Den Lead conversation.

Concept coverage check (bead acceptance): Den Lead ✓ step 2 · Project ✓ step 3 · Pack ✓ step 3 · Alpha ✓ step 2 (persona) + step 3 (pack lead seat) · Task/Bead ✓ step 4 · Permissions ✓ step 3 point-of-use · Quotas ✓ step 5 optional learn-more.

### 4.4 Idempotency keys & retry/resume semantics

**Contract:** every mutating wizard action is *at-least-once* with a *deterministic dedupe key*, so page reload, cancel, double-click, or a transient provider error can never create a duplicate Den Lead, Project, Pack, or Bead.

#### 4.4.1 Key generation & persistence order

1. On entering a mutating step, the wizard generates `client_key = crypto.randomUUID().hex` (fallback: `uuid`-style hex via `Math.random` + timestamp — never rely on `crypto.randomUUID` availability assumptions; module exposes a pure `makeClientKey()` for Node unit tests).
2. The wizard `PATCH /api/onboarding {step, client_key}` **first** and waits for 200. Only then may it issue the existing-endpoint mutation. If the PATCH fails, the mutation is not issued (state stays resumable; no orphan calls).
3. On success of the mutation, the wizard `PATCH /api/onboarding {step, artifact_ids…}` to record the artifact, then advances.

#### 4.4.2 Reconciliation before retry (resume algorithm)

On page load / wizard resume, for the current step with `status:"in_progress"` and a `client_key` but **no** recorded artifact, the wizard reconciles *before* re-issuing:

| Step | Reconciliation lookup | Adopt rule |
| --- | --- | --- |
| `den_lead_setup` | `GET /api/den-lead` | If `alpha_handle` == recorded handle: if `seat_status != "offline"` → adopt `thread_id`, mark done. If offline → re-issue `POST /api/den-lead/launch {alpha_handle, force_new:false}` — the endpoint itself returns `reused:true` for a live seat (`server.py:29729,29755`) or boots exactly one seat. If `alpha_handle` differs (user changed persona mid-flight) → treat as new intent only after explicit user confirmation; never silently overwrite. |
| `first_project_pack` | `GET /api/projects` | Look for a project whose `slug` equals the recorded `project_slug` (`first-project-<client_key[0:8]>` — deterministic from the client key alone, never from goal text) **or** the recorded `created_project_slug` (the actual server-response slug; `_unique_slug` may have appended a suffix, `projects.py:754-779`). Found → adopt `id` + actual slug, mark done. Not found → `POST /api/projects` with the **explicit deterministic slug**; on success record the response's actual slug into `created_project_slug`; a slug collision 400 means the create actually succeeded before the response was lost → re-run the lookup and adopt. |
| `first_task_launch` | `GET /api/beads?project_id=<id>` + `GET /api/sessions` | Bead: match by recorded `bead_title` **and** description fingerprint marker `[first-run:<client_key>]` (appended to the bead description at create time; mirrors the task-recovery fingerprint pattern, `docs/faq.md:177`). Found → adopt `bead_id`. Run: sessions whose `label` contains the bead id → adopt `launched_thread_id`; none → launch exactly one pup run, then persist. |

#### 4.4.3 Retry semantics

- **Transient errors** (network, 5xx, 429, provider-detect timeouts): auto-retry with backoff 1 s / 3 s / 9 s (max 3 auto-retries, `attempts` cap 5, 30 s cooldown between manual retries). `last_error` recorded for the inline error card. No duplicate side effects: every retry passes through §4.4.2 reconciliation first.
- **Validation errors** (4xx): no auto-retry; field-level error shown; step stays `in_progress`.
- **Double-click guard:** the primary CTA disables for the duration of the call (`aria-busy="true"`); the `client_key` makes even a lost-disable race safe.
- **Cancel semantics:** cancel never rolls back a server-side artifact that already exists (den-lead.json is a singleton; a project is user data). Cancel = park (`dismissed:true`), keep artifacts recorded, resume at the same step. The confirmation copy (via `js/impact-confirm.js` pattern) says exactly what was already created and what happens next.
- **Server-side single-writer:** `onboarding.py` guards state writes with its own `threading.RLock` (same discipline as `_PROJECTS_LOCK`, def `projects.py:149`, used by the den-lead/project writers at `projects.py:272,285`); concurrent tabs reconcile through the same file — last-write-wins is acceptable because `client_key`+artifact fields are merged per-step (PATCH applies only keys present in the body, mirroring `update_den_lead`'s merge semantics, `projects.py:288-297`).

#### 4.4.4 Demo mode

`DEMO_MODE` serves the wizard a canned state (`onboarding.py` demo branch, mirroring `server.py:25657-25713` demo routes): GET works, PATCH returns 403 read-only, and the wizard renders demo fixtures for provider/project/step previews without mutation.

### 4.5 Route mapping — zero new redundant backend APIs

**Exactly one new endpoint pair**, handled by the extracted `packages/wolfeden/onboarding.py` via thin delegation lines (the `_channels_routes.handle_*` pattern, `server.py:25493-25497`):

| Method & path | Purpose | Auth | Notes |
| --- | --- | --- | --- |
| `GET /api/onboarding` | Return `{state, mode, install_profile, steps, detected_app_version, nudge}`; triggers lazy detection (§5.1) + forward migration on first call | any valid caller (read-only; desktop shell `howl` may probe it) | Demo mode: canned state |
| `PATCH /api/onboarding` | Merge-persist step fields: `{step, status, client_key, artifact fields…, dismissed, mode}`; per-step key allowlist; atomic write | **Human/CEO only** (`_require_human_caller` pattern, `server.py:27543-27549`) | Agents get 403; write-through only — no business logic |

Everything else the wizard calls **already exists**:

| Wizard need | Existing route (method) | server.py anchor |
| --- | --- | --- |
| App version / defaults | `GET /api/config` | 26126 |
| Provider capability + validation | `GET /api/providers?refresh=1` | 25796 → 24448 → `providers.py:1196` |
| CCR gateway detail (validation card) | `GET /api/ccr/status` | 26145 |
| Hardware tier (defaults card) | `GET /api/setup/hardware` | 26140 |
| Sensible model-stack defaults | `POST /api/setup/recommend` | 29318 → `recommender.py:1230` |
| Persona roster | `GET /api/alphas` | 25803 |
| Den Lead config read | `GET /api/den-lead` | 25809 → 1293 |
| Den Lead config write | `PATCH /api/den-lead` | 27539 (human-only; `_require_human_caller` def :24975) |
| Den Lead seat boot/reuse | `POST /api/den-lead/launch` | 29729 (human-only; `reused:true` idempotency at :29755) |
| Folder suggestions | `GET /api/projects/directory` | 25882 |
| Project+Pack create | `POST /api/projects` | 29765 (human/den_lead; packs payload; explicit slug) |
| Projects read (reconciliation) | `GET /api/projects` | 25865 |
| Permissions state (fence explainer) | `GET /api/permissions?scope=project` | 26129 |
| Approvals surface (learn-more) | `GET /api/approvals` | 25815 |
| Bead create | `POST /api/beads` | 30544 |
| Bead read (reconciliation) | `GET /api/beads?project_id=…` / `GET /api/beads/<id>` | 26629 / 26801 → `_handle_get_single_bead` :31135 |
| Bead status update | `PATCH /api/beads/<id>` | 27788-27879 |
| Bead close ("close the loop") | `POST /api/beads/<id>/close` | 30643 |
| Cockpit summary (celebration card) | `GET /api/cockpit/health` | 26805 |
| Delegation launch (pup / reviewer) | `POST /api/runs/launch` | 30849 → 34772 (fence + tier enforced) |
| Session status / list (live progress) | `GET /api/sessions`, `GET /api/sessions/<id>` | 26178, 26611 |
| Live event stream | `GET /api/events` (SSE) | 25478 |
| Reply to Den Lead seat (review routing) | `POST /api/sessions/<id>/reply` | den-lead spec §3 |
| `#den` bridge memo (goal question, review routing) | `POST /api/projects/<den-project-id>/bridge/inbox` | 30281 (POST), 26003 (GET); Den project id = `_bridge.DEN_PROJECT_ID` (server.py:1301); den-lead spec §3.3 |
| Quota card | `GET /api/spend-guard` (+ provider quotas in `GET /api/projects`) | 26266, 1149 |
| Learn-more content | `GET /api/guide/content` → `/guide#<anchor>` | 25469; `guide_content.py:19-20`; `routes_static.py:482` |

**No new route literals in `server.py`:** the `/api/onboarding` matching lives inside `onboarding.py`; server.py gains only delegation calls (which `_ROUTE_BRANCH_RE`, `scripts/check-monolith-freeze.py:142-144`, does not flag) — budgeted at ≤ +25 net lines in §6.5.

---

## 5. Upgrade & Migration Safety Plan (zero disruption to existing users)

### 5.1 Auto-detection rule (conservative, write-once)

Detection runs **lazily on first `GET /api/onboarding`** (plus an optional one-line warm call in `_activate_background_services`, `server.py:36239`, so a cold first paint never blocks on it), inside `onboarding.py`, under a module lock:

```
if state file exists and version == 1:            -> honor it (no rewrite; merge detected_app_version only)
if state file exists and version < 1:             -> forward-migrate (§5.5)
if state file absent:
    # Counting logic — exact existing readers only, no new store access (G5):
    projects_n = len((load_projects_state() or {}).get("projects") or [])
        # projects.py:2198; index ~/.claude/wolfeden-projects.json (PROJECTS_PATH, projects.py:25);
        # hermetic-test guard projects.py:187-190; reads run under _PROJECTS_LOCK (projects.py:149)
    sessions_n = len(_list_sessions_readonly() or [])
        # server.py:11244 (effective def; earlier draft at :4090) — the same reader GET /api/sessions
        # uses (server.py:26182). Counted UNFILTERED: archived sessions included (archive filtering is
        # a display concern, server.py:26199-26205) — any session record at all marks an existing install.
    den_lead   = load_den_lead() or {}            # projects.py:269 (DEN_LEAD_PATH projects.py:27)
    handle     = str(den_lead.get("alpha_handle") or "").strip()
    if projects_n == 0 and sessions_n == 0 and not handle:
        profile = "fresh";                  state = "not_started"
    elif handle:
        profile = "existing_complete";      state = "migrated_complete"   # T8, terminal, zero interruption
    else:
        profile = "existing_missing_den_lead"; state = "recovery_missing_den_lead"  # §5.3
    write state file once (atomic via _atomic_write_json, projects.py:346, under onboarding.py's own
    lock); record detected_app_version (server.py:196 _read_app_version), detected_at
```

Rules:

- **Presence of ANY project, session, or Den Lead handle = existing install.** A fresh install has none of the three.
- Detection never mutates projects, sessions, den-lead.json, or any live state — it only writes `onboarding-state.json`.
- `migrated_complete` is terminal: the wizard never auto-opens for existing users; only the tour entry (§5.4) reaches it.
- The nudge banner is shown only for profiles `fresh` (pre-completion) and `existing_missing_den_lead` (recovery), never for `existing_complete`.

### 5.2 Upgrade scenarios

| Scenario | Detection result | User experience |
| --- | --- | --- |
| Brand-new install (empty `~/.wolfepack`) | `fresh` | Wizard auto-opens once after first paint (staggered boot slot, §6.5); required-to-finish but dismissible |
| Existing install, Den Lead configured, projects/sessions present | `existing_complete` → `migrated_complete` | **Zero interruption.** No modal, no banner. Settings tour entry available |
| Existing install, projects/sessions, `den-lead.json` absent or `alpha_handle: null` | `existing_missing_den_lead` | Non-blocking recovery banner (§5.3) + optional focused step; live threads untouched |
| Existing install upgraded across a schema change (`version` < 1) | forward migration | Unknown/new fields preserved; state machine re-derives from artifacts; no user-visible change |
| Demo mode (`DEMO_MODE`) | canned fixture | Read-only wizard preview; PATCH 403 |
| Multiple browser tabs | shared state file | Per-step merge semantics (§4.4.3); reconciliation makes cross-tab races safe |

### 5.3 Missing-Den-Lead recovery (targeted, non-blocking)

- **Entry:** banner rendered by `js/onboarding-wizard.js` (append-only node above the chat header / in the sidebar hearth area, `pack-failover-banner.js` styling precedent): *"Your den is missing its Den Lead — the manager agent that coordinates every project. Set it up in one step."* Buttons: **Set up Den Lead** · **Later** · **Dismiss** (dismiss persists `dismissed:true` for the profile; re-nag at most once per 24 h via `detected_at`-relative cooldown stored in the state file).
- **Flow:** one focused step (persona pick + validation + launch) reusing §4.3 `den_lead_setup` APIs. On completion the wizard offers to continue the full first-run flow only if the install is otherwise fresh; for `existing_missing_den_lead` it returns to normal UI with a one-line toast.
- **Safety:** recovery uses the same human-only endpoints; `POST /api/den-lead/launch` is called with `force_new:false` so an existing live seat is reused, never duplicated (`server.py:29729,29755`). `PATCH /api/den-lead` thread promotion already cleans legacy single-project bindings (`projects.py:301-341`). Live threads, sessions, projects, and bridge state are never read-for-modification or interrupted.

### 5.4 Replayable tour (Help / Settings entry, mapped to `/guide`)

- **Entries:** (a) new Settings nav item `14. First-Run Tour & Help` (`data-settings-jump="sec-onboarding-tour"`, added to `#settingsNav` after section 13 — append-only, `index.html:23342-23355`); (b) the existing empty-state CTA delegation extended by the wizard module itself (capture-phase listener for `[data-empty-action="start-onboarding"]`, zero inline-index.html edits, `index.html:70505` pattern); (c) desktop shell deep link `#onboarding` (contract for `wp-kzl.2`: `parseShellHashRoute` returns `null` for unknown hashes, `js/four-page-shell.js:127-196`, so the shell can deep-link without shell changes — the wizard module listens for `hashchange === "#onboarding"`).
- **Entry-point mapping (G3) — tour ↔ `/guide` ↔ Settings:**

| Affordance | Target | Content source |
| --- | --- | --- |
| Settings §14 "First-Run Tour & Help" | Tour replay (`mode:"tour"`) + **Open the Guide** link | `#settingsNav` (index.html:23342) |
| `/guide` page (served by `routes_static.py:482`) | New "First-Run Tour & Getting Started" feature section: what each step teaches, replay instructions, links back to Settings §14 and the `#onboarding` deep link | `GET /api/guide/content` (server.py:25469) parsed from `docs/glossary.md` + `docs/faq.md` (`guide_content.py:19-20`) |
| Tour step `Learn more` | `/guide#<anchor>` per concept (den-lead, project, pack, alpha, bead, permissions, quotas) + glossary term anchors | same guide-content pipeline; anchors land with the Phase 2C glossary/FAQ updates |
| Nudge banner "Restart the tour" | Tour replay in `mode:"tour"` | wizard module |

- **Behavior:** opens the same stepper in `mode:"tour"`. Completed steps render as **"Already set up · Open"** (deep links to the real IDs: `#denLeadCard`, `#projectsView`, `#tasksView`); pending steps run live with the same idempotency guarantees. The tour never deletes or overwrites artifacts; re-running setup for a missing piece is an explicit per-step confirmation. `tour_runs` records `{run_id, started_at, completed_at, mode}` (last 5).
- **Help copy** (Living Guide, Phase 2C): the `/guide` section above + `docs/glossary.md` term "First-Run Tour" + `docs/faq.md` entry ("I upgraded and WolfeDen looks different / I skipped onboarding — how do I run it again?") — all served through the existing `/api/guide/content` pipeline, zero new guide infrastructure.

### 5.5 Schema & version compatibility

- `version: 1` now. Forward migration: a future version N>1 migrates 1→N by preserving unknown fields verbatim and re-deriving step states from artifact reconciliation (§4.4.2). No backward migration is ever attempted; an older server reading a newer file treats unknown `version` as "do not write" (read-only degrade).
- `detected_app_version` records `_read_app_version()` at detection; a version bump never re-triggers detection for an existing state file (prevents upgrade re-nagging).

---

## 6. Desktop (1440px), iPad (1024/820px) & iOS (390px) Audit & Layout Spec

> Audit method mirrors the v1.3.0 sweep: automated headless Playwright across theme × viewport cells against a hermetic ephemeral server (`tests/_isolation.py`), plus read-only verification — see §8. This section is the **layout contract @sable's mockups must satisfy and Phase 2B implements**.

### 6.1 Viewport-by-viewport layout & cut/triage matrix

Wizard chrome: a **full-viewport overlay dialog** (append-only root `#onboardingWizardRoot`), deliberately *not* a shell view — the hash router and all four pages stay untouched (§4.5, `js/four-page-shell.js:16`).

| Element | Desktop 1440×900 | iPad 1024×768 / 820×1180 | iOS 390×844 |
| --- | --- | --- | --- |
| Container | Centered dialog, max-width 880px, 32px gutters, backdrop `rgba` scrim + blur(2px) | max-width 720px, 24px gutters | Full-screen sheet (`100dvh`), safe-area insets (`env(safe-area-inset-*)`), no scrim tap-dismiss |
| Stepper | Left rail 240px: `<ol>` steps, icon + label + status dot, `aria-current="step"` | Top progress bar: `Step 2 of 5` + 5 segment dots + current label (rail collapses; same DOM, CSS-only reorder) | Compact: `Step 2 of 5` + dots row; step labels move into the `aria-live` announcement only |
| Content pane | Two-column where needed (form left, teachable/preview card right ≥ 640px pane width) | Single column; preview cards stack below inputs | Single column; learn-more panels become bottom sheets |
| Primary CTA | Bottom-right of dialog, 44px min-height | Full-width sticky footer button | Sticky bottom bar (56px + safe-area), thumb-reach zone |
| Provider validation card | 2×2 grid | 2-col grid | 1-col list with status icons |
| Live progress (first task) | Inline card + "Watch it work" link | Inline card | Inline card + persistent mini-pill (collapses header safely per audit P3-3 guard) |
| Celebration | Overlay + summary card + confetti (motion-safe) | Same, scaled | Sheet + summary card; confetti replaced by a single tasteful pulse under `prefers-reduced-motion` |
| **Cut on small viewports** | — | Power-user fields collapse into `Customize` disclosure (Standard default, `ui-ux-deep-dive` Lens 3) | Same; plus: sidebar nudge banner hidden while sheet open (z-order), no horizontal scroll ever (`scrollWidth == clientWidth` audit gate) |

Hard layout gates (from the v1.3.0 audit scorecard, all cells): 0 invisible text (<2.2:1), 0 low-AA (<4.5:1 body), 0 horizontal overflow, 0 clipped/overlapping controls, ≥44px touch targets on iPad/iOS, single-row header/footer discipline on iOS.

**Breakpoint & iPad-parity alignment note (G7).** The wizard CSS must reuse the repo's existing breakpoint vocabulary rather than inventing new widths — `index.html` already uses `max-width` 480/540/560/600/640/680/720/760/768/820/900/960/1180 and `min-width: 1200` (e.g. `:11798`, `:12441`, `:18086` at 820; `:10027` at 900; `:2868` at 960; `:14329` min-1200), and `guide.html` uses 960/520. Mapping: desktop two-column content activates at `min-width: 1200`; the stepper rail collapses to the top bar at `max-width: 1024` so **iPad 1024 (landscape) and iPad 820 (Air/mini portrait) share identical stepper, CTA and card geometry — one iPad parity family** (both already cross existing 820/900 breakpoints); the compact sheet treatment kicks in at `max-width: 480`, covering iOS 390. Widths stay aligned with the sibling responsive audit `wp-06a.25` (same iPad/iOS cells) so audit findings transfer between the two efforts.

### 6.2 Keyboard / a11y / ARIA stepper contract

- Dialog: `role="dialog" aria-modal="true" aria-labelledby="obTitle" aria-describedby="obDesc"`; opened only after first paint (staggered slot), focus moves to the step heading (not the first input) to avoid keyboard-triggered autofill surprises.
- **Focus trap:** Tab/Shift+Tab cycle within the dialog (existing modal pattern + `js/impact-confirm.js` precedent); closed dialog returns focus to the invoker (or `#denLeadCard` area); body scroll locked while open.
- **ARIA stepper:** `<ol class="ob-stepper">` with `<li aria-current="step">` on the active step, `aria-disabled` on future steps; step changes announce via a polite `aria-live="polite"` region ("Step 2 of 5: Connect your Den Lead").
- Esc: if the step has unsaved input or partial progress → confirmation dialog (impact-confirm pattern) offering *Keep going* / *Save & exit*; otherwise close (park). Esc never discards a recorded artifact (§4.4.3).
- All interactive elements reachable by keyboard; `:focus-visible` 2px ring (global rule, audit P2-3); form fields have real `<label>`s; error messages linked via `aria-describedby` + `role="alert"`; celebration summary is `role="status"`.
- `prefers-reduced-motion`: celebration + step transitions degrade to opacity-only; no confetti/pulse.

### 6.3 Dark + Warm Parchment light token parity (and custom themes)

- **Token-only styling** — no hardcoded hex outside `css/onboarding-wizard.css` token fallbacks. Reuse: base scheme tokens (`--bg`, `--surface`, `--surface-2`, `--border`, `--text`, `--muted`, `--dim`, `--accent`/`--claude`, `--ok`, `--warn`, `--danger`), the `--tk-*` family (incl. `--tk-burnt` CTA discipline per audit P1-2), and the Den Lead gold family (`--den-lead-gold-*`, `--den-lead-crown-*`, dark `index.html:12725-12736` / light `12743-12754`) for the Den Lead step + celebration accents.
- Warm Parchment light block: `:root[data-theme="light"], body.theme-light, body.light` (audit P1-1 base); contrast floor AA ≥4.5:1 body, ≥3:1 borders/icons in **both** schemes (audit P2-1 lifts already applied repo-wide — the wizard must not regress them).
- Custom themes: styling stays orthogonal to `data-color-theme` (six themes + default, `custom-themes-v1-spec.md` §1); the wizard consumes the same token surface so all themes work without per-theme rules. If a theme token is missing, fall back to base tokens — never to a raw hex.
- Report-card/iframe parity is out of scope (wizard renders no HTML report cards).

### 6.4 Zero DOM loss guarantee (preservation contract)

**Append-only integration.** The only `index.html` edits are: 1 `<link>` (css), 1 `<script>` (js), 1 hidden root `<div id="onboardingWizardRoot">`, ~3 boot-slot lines, and (Phase 2C) 1 settings-nav button + its section anchor. Explicitly preserved (never modified/removed/re-parented):

- `#denLeadCard` (+ `denLeadCardJumpBtn`, `data-den-lead-action` handlers, `index.html:23144,54013`)
- `#openNewModal` / `js/team-den-new-menu.js` wiring (`:64-66`)
- `#settingsNav` items 0–13 + `data-settings-jump` contract (`:23342-23355`)
- `[data-empty-action]` delegation block (wp-e3l.5, `:70505-70535`) — the wizard adds a **separate** capture listener in its own module for `start-onboarding`; the inline block is untouched
- The Threads page pane IDs — there is **no `#threadsView` div** (G4); the page is composed of `#threadsSidebarPane` (index.html:23098), `#threadHeader` (:23448), `#threadScroll` (:23516), `#threadInner` (:23517), `#threadProgressDock` (:23528) — plus the view sections `#inboxView` (:23750), `#projectsView` (:23787), `#tasksView` (:23861), `#beadsTimelineView` (:24049), `#beadShowView` (:24059), `#performanceView` (:24077), `#usageView` (:24241), `#settingsView` (:24418), `#schedulesView` (:25448), `#memoryView` (:25613); `#pulsePillBtn`, `#sideDrawer`, `#composerReadOnlyBanner`, global Escape chain, `:focus-visible` rule
- Staggered boot contract (`:71210-71226`) and its pinned test (`tests/test_wolfeden_502_ngrok.py:872-900`): the wizard boot slot is a **new independent `setTimeout`**, never inside the pinned blocks
- All existing DOM ids/hooks asserted by current Playwright suites (§8 regression pins)

### 6.5 Monolith Freeze budget (stricter than §22 defaults)

| File | Budget | Contents |
| --- | --- | --- |
| `packages/wolfeden/onboarding.py` | new module (no cap) | State store (atomic JSON, lock), detection, forward migration, reconciliation helpers, `handle_get_onboarding` / `handle_patch_onboarding` (path matching + auth + demo guard inside), human-only PATCH enforcement |
| `packages/wolfeden/js/onboarding-wizard.js` | new module (no cap) | UMD (`window.WolfeDenOnboarding` + `module.exports`, `js/four-page-shell.js:5-13` pattern) — pure helpers (`makeClientKey`, `nextState`, `reconcilePlan`, `layoutResolver`, copy strings) + DOM renderer, banner, tour, SSE/poll progress, celebration |
| `packages/wolfeden/css/onboarding-wizard.css` | new file (no cap) | All wizard/banner/celebration styles, token-only |
| `packages/wolfeden/server.py` | **≤ +25 net** | 1 import, 3 delegation call-sites (GET cluster `:25493-25497` style; PATCH delegation in `do_PATCH`; optional warm detection call in `_activate_background_services`), explanatory comments. **No `path ==` literals** (freeze rule `new-route-branch`) |
| `packages/wolfeden/index.html` | **≤ +20 net** | `<link>` +1, `<script>` +1, root `<div>` +1, staggered boot slot ~+3, (2C) settings-nav item +1/+section anchor. **No new named inline functions** (freeze rule `inline-js-function`), ≤30 added CSS-declaration lines, no new `<style>` block |

Verification (every phase PR, CI + local): `python scripts/check-monolith-freeze.py --strict --max-index-html-net 20 --max-server-py-net 25` (plus default-limit runs), `node --check` on the js module, hermetic `--diff-file` test per `tests/test_monolith_freeze.py` pattern.

---

## 7. Phased Implementation Plan (3 clean PRs)

Sequencing rule from the RFC (`desktop-packaging-and-mobile-companion-rfc.md:372`): **no visible UI and no shell chrome before the CEO action-card**; backend Phase 2A may proceed in parallel with the @sable mockup round.

### Phase 2A — Backend: state, detection, migration, endpoints (PR #1)

- `packages/wolfeden/onboarding.py`: schema (§4.1), atomic store + lock, lazy detection + write-once (§5.1), forward migration (§5.5), reconciliation helpers (§4.4.2 server-side lookup functions for tests), `handle_get_onboarding` / `handle_patch_onboarding` (human-only PATCH, demo guard).
- `packages/wolfeden/server.py` ≤ +25: import + 3 delegation lines (no route literals).
- Tests: hermetic backend matrix (§8 rows BE-*).
- **Gate:** none (no visible UI). Model tier per §15: Sonnet-class **high** (server wiring + new persistence module + migration risk, bounded files); evidence: touches `server.py` delegation only, no money/auth-schema change, but authz + write-path correctness matter.
- Acceptance: all BE tests green; freeze check passes; live `:4100` smoke read-only (`GET /api/onboarding` on the real install returns `migrated_complete` for this machine — **no live state mutation beyond the one-time state-file write**, which §5.1 guarantees is inert for existing installs).

### Phase 2B — Frontend: extracted wizard (PR #2) — **gated on @sable mockups + CEO action-card**

- `js/onboarding-wizard.js` + `css/onboarding-wizard.css`: stepper, five steps (§4.3), provider validation card, defaults card (`/api/setup/recommend`), fence explainer, live progress card, celebration, nudge/recovery banners, tour mode, `#onboarding` deep link, capture-phase empty-state listener.
- `index.html` ≤ +20: link/script/root/boot-slot only.
- Tests: Node unit + Playwright grid (§8 rows JS-*, PW-*).
- Acceptance: PW grid green in both themes across all viewports; freeze check with tightened budgets; zero DOM loss assertion test; staggered-boot pin test still green.

### Phase 2C — Replayable tour entry + Living Guide (PR #3)

- Settings nav item 14 + `sec-onboarding-tour` section (index.html ≤ +20 for this PR): tour card, "Run the tour" button, Help copy, deep-link docs.
- Living Guide sync (no code): `/guide` feature-page section via `docs/glossary.md` + `docs/faq.md` (parsed by `guide_content.py:19-20`), new glossary terms ("First-Run Tour", "First Task", cross-links to Den Lead/Pack/Bead/Quota terms), `docs/faq.md` entries (upgrade/replay/skip questions), `/glossary` + `/faq` skill consistency (`sync-skills.py --check` if skills touched).
- Desktop shell handoff (doc-only): `wp-kzl.2` integration note — shell detects first-run via `GET /api/onboarding`, deep-links `#onboarding`, folds autostart/remote-access consents and `howl doctor --json` discovery summary into the same flow (RFC §150/§306); celebration moment per this spec.
- Acceptance: guide/faq render in `/guide` dark+light; tour replayable from Settings on a `migrated_complete` install; freeze check green.

**Cross-PR coordination (§8 fewer-rebuilds):** before each merge, heads-up the open PRs touching `index.html`/`server.py` (same-area rule) — notably `wp-06a.25` (iPad/iOS responsive audit, same viewports) and `wp-06a.43` (composer queue, same chat chrome); leave notes on their beads. Migration numbers: none (no SQL). Label flow per §9: `work in progress` → `needs review` → `ready to merge`.

---

## 8. Test Matrix

Harness: `tests/_isolation.py install_test_sandbox()` (hermetic `~/.wolfepack`/`~/.claude`/`~/.gemini` temp dirs), `_HermeticE2EServerMixin` + fake `bd` CLI from `tests/test_wolfeden_e2e_smoke.py` / `tests/test_beads_timeline_ui.py:1-50` pattern, Playwright Chromium headless.

### 8.1 Hermetic backend (Phase 2A) — `tests/test_onboarding_state.py`, `tests/test_onboarding_routes.py`

| ID | Case | Assert |
| --- | --- | --- |
| BE-1 | Fresh fixture (empty dirs) → detection | profile `fresh`, state `not_started`, file written once |
| BE-2 | Existing fixture (projects + den-lead handle) | `existing_complete` → `migrated_complete`, zero UI interruption signal (no nudge flag) |
| BE-3 | Existing fixture (projects, no den-lead handle) | `existing_missing_den_lead` → `recovery_missing_den_lead`, nudge flag set |
| BE-4 | Detection idempotency | Second call never rewrites; completed state never overwritten; `detected_app_version` merged only |
| BE-5 | State transitions | Every T1-T8 legal; illegal transitions rejected 400; `skipped` only on welcome/first_task |
| BE-6 | PATCH auth | Agent-tier caller → 403; human → 200; demo mode → 403 read-only; GET open to valid callers |
| BE-7 | Merge semantics | Partial PATCH applies only present keys (den-lead merge pattern, `projects.py:288-297`); unknown keys rejected per allowlist |
| BE-8 | Atomicity | Crash between temp-write and replace leaves valid previous file (LF, UTF-8 no BOM) |
| BE-9 | Forward migration | v0/unknown-version fixture → migrate or read-only degrade, never crash |
| BE-10 | Reconciliation helpers | Slug lookup finds created project; bead fingerprint match; seat-reuse plan for den-lead |
| BE-11 | Concurrency | Two threads PATCH same step → merged state, no lost `client_key` |
| BE-12 | Monolith freeze | `--diff-file` hermetic run of the Phase 2A diff passes tightened budgets |

### 8.2 Node unit (Phase 2B) — `tests/test_onboarding_wizard_js.py` (node --check + pure-helper tests, beads-timeline pattern)

| ID | Case |
| --- | --- |
| JS-1 | `makeClientKey()` uniqueness/format; stable across calls until step reset |
| JS-2 | `nextState(state, action)` pure reducer: all transitions + guards |
| JS-3 | `reconcilePlan(step, state, serverSnapshot)` → adopt/launch decision table (§4.4.2) |
| JS-4 | Viewport/layout resolver: 1440/1024/820/390 → rail vs bar vs compact |
| JS-5 | Copy strings: no jargon terms before their teach step (lint-style assertions) |
| JS-6 | UMD export contract (`module.exports` + `window.WolfeDenOnboarding`) |

### 8.3 Playwright E2E (Phase 2B/2C) — `tests/test_onboarding_e2e.py`

Grid: **{Dark, Light} × {Desktop 1440×900, iPad 1024×768, iPad 820×1180, iOS 390×844} = 8 cells**, screenshots per cell → `pr-assets/` (sample data flagged in PR body).

| ID | Flow | Cells |
| --- | --- | --- |
| PW-1 | Happy path: welcome → den lead (persona+validate+launch) → project/pack (defaults accepted) → first task (bead+pup launch) → progress → celebration | all 8 |
| PW-2 | Reload mid-step resumes at same step with artifacts intact (ID-1) | Desktop + iOS |
| PW-3 | Cancel → parked → nudge banner → resume exact step (ID-2) | Desktop + iPad |
| PW-4 | Provider error → inline retry card → backoff → recovery (ID-3) | Desktop |
| PW-5 | Double-click CTA race → exactly one artifact (ID-4) | Desktop + iOS |
| PW-6 | Recovery banner on missing-Den-Lead fixture → one-step recovery, live threads untouched (MG-3) | Desktop + iPad |
| PW-7 | Tour replay from Settings on `migrated_complete` install; completed steps show "Already set up" | all 8 (2C) |
| PW-8 | Keyboard-only: Tab cycle, focus trap containment, Esc confirm, aria-current stepper, live announcements | Desktop + iOS |
| PW-9 | Theme parity: token contrast audit (no <4.5:1 body, no <3:1 borders), no hardcoded-hex regressions | all 8 |
| PW-10 | Zero DOM loss: preservation list (§6.4) ids/handlers present before+after wizard boot | all 8 |
| PW-11 | `#onboarding` deep link opens wizard from any view; shell hash routing unharmed | Desktop |
| PW-12 | Reduced-motion celebration degradation | Desktop + iOS |

### 8.4 Idempotency/resilience detail cases (backend+frontend combined, ID-*)

| ID | Adversarial case | Expected |
| --- | --- | --- |
| ID-1 | Page reload between PATCH(client_key) and mutation response | Reconciliation adopts or re-issues once; ≤1 artifact |
| ID-2 | Cancel after artifact created, before step advance | Artifact kept + recorded; resume at same step; no duplicate on resume |
| ID-3 | Transient 5xx from `/api/providers` or `/api/projects` | Backoff retry ≤3; then manual retry; never duplicate |
| ID-4 | Double-click / two tabs submit simultaneously | Single client_key path; slug/fingerprint dedupe; 1 artifact |
| ID-5 | Lost response after successful `POST /api/projects` | Slug-collision 400 → lookup adopts recorded slug |
| ID-6 | Server restart mid-wizard | State file intact; resume from last persisted step |

### 8.5 Migration cases (MG-*)

| ID | Case | Expected |
| --- | --- | --- |
| MG-1 | Upgrade over existing complete install | `migrated_complete`; zero modals/banners; tour available |
| MG-2 | Upgrade over fresh install (state already `not_started`/mid-step) | State honored; wizard resumes; no re-detection rewrite |
| MG-3 | Upgrade, den-lead.json deleted | Recovery banner once; recovery step; live sessions/projects untouched (assert session list identical pre/post) |
| MG-4 | Schema version bump fixture | Forward migration preserves unknown fields; no user-visible change |
| MG-5 | Demo mode boot | Canned state; read-only; no live `~/.wolfepack` writes (isolation guard asserts) |

### 8.6 Regression pins

- `tests/test_wolfeden_502_ngrok.py::test_index_html_boot_fetches_are_staggered` stays green (new boot slot is independent).
- Existing Den Lead / projects / beads UI suites green (no selector changes).
- `python scripts/check-monolith-freeze.py --strict` per PR with tightened budgets.
- `sync-skills.py --check` if 2C touches synced skills.

---

## 9. `@sable` UX Review Handoff & CEO Sign-Off Contract

### 9.1 What Torin provides to @sable (per `ui-ux-deep-dive` workflow + RFC §370)

1. This spec (state machine §4.2, step catalog §4.3 with draft microcopy, route mapping §4.5).
2. Component inventory: overlay dialog, stepper (rail/bar/compact), provider validation card, defaults card, fence explainer, live progress card, review-moment card, celebration overlay, nudge/recovery banners, tour step variant.
3. Viewport inputs: §6.1 matrix + the v1.3.0 audit scorecard gates; iOS safe-area + 44px targets; iPad portrait/landscape both in scope.
4. Token tables: base scheme + `--tk-*` + `--den-lead-gold-*` (dark/light line refs §6.3); six custom themes stay orthogonal.
5. API surface + event names for live states (`GET /api/den-lead` seat_status, SSE `/api/events`, session status polling intervals).
6. Cut/triage starting matrix (§6.1) for @sable to refine.

### 9.2 What @sable delivers before any Phase 2B build

- **Interactive mockup**: self-contained theme-safe HTML card (zero external deps) with Dark/Light toggle + viewport switcher (1440/1024/820/390) + before/after where existing empty states are re-pointed; covers all five steps + celebration + banners + tour variant; concrete tokens (radii, 4/8px spacing grid, elevation planes, motion 120–180 ms), final microcopy deck (jargon-free, Lens 5 scannable), and the refined cut/triage matrix per viewport.
- **Desktop + iPad + iOS audit** of the current empty states the wizard re-points (`[data-empty-action]` surfaces), with contrast math per cell.
- Review loop: routine read-only reviewer pass on the Phase 2B/2C diffs (`$0 local-basalt --effort max`, `--role reviewer --permission-mode plan`), must-fixes before merge.

### 9.3 CEO `action-card` (decision vehicle)

One action-card (inline Action card category per `index.html:6970-6982` `.action-card-cat-decision` pattern; chat relay per §14 reporting rules) with the decision summary:

| Option | Meaning | Consequence |
| --- | --- | --- |
| **A — Approve as specced** | Spec + mockups accepted | Phase 2A/2B/2C build proceeds in order; 2B gated on nothing further |
| **B — Approve with changes** | Listed amendments to copy/layout/budget | Amendments recorded on `wp-06a.35` + this spec (append-only note; @sable re-checks delta only) |
| **C — Defer** | Not now | Spec stays on the bead; `wp-kzl.2` desktop shell onboarding integration slips accordingly (RFC dependency); no UI built |

**Open CEO decisions recorded for the action-card (must be answered before the Phase 2B build; G2):**

| ID | Decision | Spec default if unanswered/declined |
| --- | --- | --- |
| **D-1** | May onboarding reach the terminal `celebration_complete` with the first task **skipped** (the "skipped first-task terminal"), or must a real task complete first? | Not granted: skip parks with a nudge (T5s); terminal requires task success (T5) |
| **D-2** | Should the review moment **auto-launch** a reviewer on every first task (roughly doubles first-run cost), or stay an explicit CTA? | Explicit CTA (+ optional `#den` routing) |

Decision recorded on `wp-06a.35` (note prefixed `Claude (Torin):` per §10-11 naming rules; Dion's bead text never rewritten). **No Phase 2B/2C code before approval.** Phase 2A may start on approval of this spec alone (backend-only, no visible UI), per the RFC sequencing rule.

---

## 10. Known Limits & Open Questions

1. **Base drift:** this worktree branch sits 60 commits ahead of the *local* `origin/main` ref and `git fetch` was refused under the Pup gate (Gate0: "Pup role cannot run mutating git command"); remote movement could not be verified. Deliverable is an uncommitted file — no push/PR — but Phase 2A must re-verify the base per §3 of the working rules before branching.
2. **First-task requirement (CEO decision D-1, §9.3):** whether onboarding may finish terminally with the first task skipped is reserved for the CEO action-card; the spec default parks-with-nudge (T5s) and requires task success for `celebration_complete` (T5). Mitigations either way: starter intents default to low-risk exploration tasks; low-spend mode routes to local `$0` models via the stack.
3. **Review moment automation (CEO decision D-2, §9.3):** auto-launching a reviewer on every first task roughly doubles first-run cost; the spec default is an explicit CTA (+ optional `#den` routing). @sable mockups should weight both D-1 and D-2.
4. **Multi-tab races** are handled by merge semantics + reconciliation, not distributed locking; two simultaneous *creates* in two tabs are deduped by slug/fingerprint, but a genuine simultaneous den-lead launch in two tabs relies on `POST /api/den-lead/launch`'s live-seat reuse — acceptable, documented.
5. **Desktop shell integration** (`wp-kzl.2`) is contract-only here: the shell owns autostart/remote-access consents and `howl doctor` discovery summary folding; this spec provides the `#onboarding` deep link + `GET /api/onboarding` probe.
6. **Demo-mode fixtures** must be added to `demo_data.py` in Phase 2A (canned onboarding state) — small, but it touches a shared module; coordinate heads-up per §8 fewer-rebuilds.
7. **`@sable` availability** gates Phase 2B start; Phase 2A is deliberately un-gated to keep the critical path short.

---

## 11. References

- Bead `wp-06a.35` (CEO ask `brg_41159b5c5e`); epic `wp-06a`; sibling `wp-06a.25` (responsive audit), `wp-06a.43` (composer queue); desktop `wp-kzl.2`.
- `docs/specs/den-lead-meta-alpha-spec.md` — Den Lead storage, authz matrix, `#den` bridge, UI spec.
- `docs/specs/desktop-packaging-and-mobile-companion-rfc.md` — §150/306 (reuse), §370-372 (@sable deliverables + sequencing), §416 (acceptance).
- `docs/specs/custom-themes-v1-spec.md` — theme attribute + token contract.
- `docs/audits/2026-12-20-v130-ui-cleanup-audit.md` — UI floor, P1-1 parchment tokens, P2-2/P2-3 a11y fixes, P3-4 empty-state CTAs.
- `docs/glossary.md`, `docs/faq.md`, `packages/wolfeden/guide_content.py` — Living Guide sources.
- `skills/ui-ux-deep-dive/SKILL.md` — @sable workflow, 6 lenses, deliverable format.
- `skills/init/SKILL.md` — Alpha forge flow (Den Lead persona provenance).
- `scripts/check-monolith-freeze.py` — freeze rules + budgets.
- `tests/_isolation.py`, `tests/test_wolfeden_e2e_smoke.py`, `tests/test_beads_timeline_ui.py`, `tests/test_wolfeden_502_ngrok.py` — hermetic/E2E/stagger-pin harnesses.

---

*Phase 1 design spec — uncommitted in worktree `torin/wp-06a-35-onboarding-spec` pending `@sable` mockups and CEO `action-card`. Claude (Torin) · 2026-12-23.*