# WolfeDen v1.3.0 UI Cleanup & Bug Audit (`wp-e3l.1`)

- **Date:** 2026-12-20
- **Baseline Release:** `v1.3.0` (`9aa5a0f`)
- **Branch:** `bram/wp-e3l-1-ui-cleanup-audit`
- **Audit Method:** Automated headless Playwright Chromium sweep across **6 theme × viewport cells** (Dark & Light × Desktop `1440×900`, iPad `768×1024`, Mobile `390×844`) × **20 interactive surfaces per cell** (**120 surface snapshots**) against a hermetic ephemeral `:0` server (`tests/_isolation.py`) with multi-project, multi-card, multi-bead, scaling-telemetry, schedules, janitor, and council fixtures — paired with read-only `GET` verification against live `:4100` (zero live mutations).

---

## 1. Surfaces Audited (20 Surfaces × 6 Cells = 120 Snapshots)

1. **Chat Overview (`/`)** — Project Rail, Sidebar, Den Lead card, Hearth card, Cockpit Health Strip, Empty State
2. **Pulse Pill & Popover** — `#pulsePillBtn`, `#pulsePopover`, Escape dismissal
3. **Rich Alpha Thread & Cards** — Inline HTML report card (sandboxed iframe), Action/Decision card, Dispatch card, local file preview link (`file:///`), tool-call groups
4. **Inline Bead Preview Deck** — Hover & click across local (`wp-a1b`), blocked (`wp-c2d`), cross-project (`bp-9x2`), and missing 404 (`wp-missing404`) tabs
5. **Right Side Workspace Panel (`#sideDrawer`)** — Artifacts, Search, Changes, and Console tabs + closed/open visibility
6. **Beta Read-Only Guard Banner** — `#composerReadOnlyBanner` lock state on Beta/Pup threads
7. **Modals (Open + Scroll + Escape Dismissal)** — `#restartChoiceModal`, `#newModal`, `#recallModal`, `#councilModal`
8. **Tasks & Beads Cockpit (`#tasksView`)** — Initiatives strip, Kanban board, toolbar controls, running ETA pills
9. **Bead Show Page (`#beadShowView`)** — PACK-SITREP sections, LOGSTAT telemetry, DAG dependencies, real pointer click from Kanban card (including Mobile `390×844`)
10. **What-If Playground Drawer (`#fleetWhatIfDrawer`)** — Pass 1 simulation + Pass 2 `fleet_quote.v1`
11. **Usage & Performance (`#usageView`)** — Provider quota cards, savings, daily trend, fleet capacity, Scaling Telemetry SVG Line Charts (timeline, concurrency, KV thrash/failure)
12. **Schedules & Safe Janitor (`#schedulesView`)** — Janitor card, presets bar, schedule cards
13. **Projects (`#projectsView`)** — Project cards, isolation badges, create-project form
14. **Memory & Skills (`#memoryView`)** — `USER.md` / `MEMORY.md` editors, token meters, proposal queue, staleness audit
15. **Settings (`#settingsView`)** — Settings nav, sticky Settings search (`#settingsSearchInput`), Den Lead, Pack Advisor, Pack Profiles, Model Mapping, Quota, Pulse config, LAN Hub, CCR & Providers
16. **About Page (`/about`)** — Vision prose, animated conveyor, dark/light theme parity
17. **Guide Page (`/guide`)** — Visual manual, TOC rail, screenshots (`/assets/guide-*.png`), dark/light theme parity

---

## 2. Before vs. After Quantitative Scorecard

| Matrix Cell | Before (Invis / Low AA / Blockers) | After (Invis / Low AA / Blockers) |
| --- | --- | --- |
| **Dark · Desktop (`1440×900`)** | 1 invis · 65 low-AA · Recall Esc fail | **0 invis · 0 low-AA · 0 errors** |
| **Light · Desktop (`1440×900`)** | 56 invis · 99 low-AA · Recall Esc fail | **0 invis · 31 marginal secondary pills · 0 errors** |
| **Dark · iPad (`768×1024`)** | 1 invis · 53 low-AA · Recall Esc fail | **0 invis · 0 low-AA · 0 errors** |
| **Light · iPad (`768×1024`)** | 32 invis · 81 low-AA · Recall Esc fail | **0 invis · 28 marginal secondary pills · 0 errors** |
| **Dark · Mobile (`390×844`)** | 1 invis · 49 low-AA · Kanban unclickable | **0 invis · 0 low-AA · Kanban clickable · 0 errors** |
| **Light · Mobile (`390×844`)** | 31 invis · 77 low-AA · Kanban unclickable | **0 invis · 29 marginal secondary pills · Kanban clickable · 0 errors** |

Across all **120 post-fix snapshots**: **0** `pageerror`, **0** unexpected `console.error`, **0** unexpected `4xx`/`5xx` HTTP calls, **0** broken images, **0** zero-size SVGs, **0** horizontal overflow (`scrollWidth > clientWidth`), **0** clipped headers or modals, **0** overlapping controls, and **0** invisible text elements (`< 2.2:1`).

---

## 3. P1 & P2 Issues Fixed in This Branch

### P1-1. Missing Root Light-Theme CSS Variables (`packages/wolfeden/index.html`, `packages/wolfeden/guide.html`)
- **Symptom:** Over 400 component-level `:root[data-theme="light"]` rules applied light backgrounds (`#ffffff`, `#fcfaf7`, `#f6efe3`), while root `:root` variables stayed dark (`--text: #f3ece2`, `--bg: #161311`), rendering **56 invisible text elements** (`1.00:1–2.10:1` cream-on-white) across Sidebar, Chat messages (`.md` hardcoded `#f2ebe1`), Pulse popover, Composer, Settings, Memory, Schedules, Projects, and What-If drawer. `/guide` also lacked a light-mode token block.
- **Fix:** Added a warm-parchment `:root[data-theme="light"], body.theme-light, body.light` base token block to `index.html` and `guide.html`, switched `.md` prose to `var(--text)`, scoped dark terminal tokens strictly to `.term-viewer`/`.term-shell-bar`, added `--codex`/`--antigravity` theme variables for Settings model mapping, fixed `.hearth-pill-btn` ivory-on-dark fireplace overlay text, and updated Light-mode `.hermes-pill`, `.iso-badge`, `.fleet-pace-pill`, `.btn-send`, and schedule skip/delete accents.

### P1-2. Running Bead ETA Pill Invisible in Both Dark & Light Themes (`packages/wolfeden/index.html`)
- **Symptom:** `.bead-eta-pill.is-running` used `color: var(--tk-burnt-ink)` (designed for solid accent fills) on `background: var(--tk-burnt-soft)` (soft tint), producing **1.41:1** in Dark mode (`#1a120c` on `#3f2d1f`) and **1.16:1** in Light mode (`#fffdf9` on `#f8eade`).
- **Fix:** Switched `.bead-eta-pill.is-running` to `color: var(--tk-burnt)` and tightened Light-mode `--tk-burnt` (`#c85b18` → `#a6460c`) so both pill text and primary CTA fills clear WCAG AA (`>= 4.5:1`).

### P1-3. HTTP `502 bd_error` on Projects Without Initialized `.beads/` (`packages/wolfeden/beads_store.py`, `packages/wolfeden/index.html`)
- **Symptom:** Read-only probe against live `:4100` showed projects without `.beads/` initialized returned HTTP `502 Bad Gateway` (`bd_error: Error: no beads database found`) on `GET /api/beads?project_id=...`. Because the default **All Projects** Tasks Cockpit fans out across every active project, opening Tasks flooded the browser console with `502` responses and showed a red error banner on single-project views.
- **Fix:** Added `is_no_beads_db_error()` in `beads_store.py` (strictly excluding CLI-missing messages and genuine crashes/lock errors) so `BeadsClient.list_beads()` degrades cleanly to HTTP 200 `{"ok": true, "beads": [], "count": 0, "beads_initialized": false}`. Updated `loadBeadsBoard()` in `index.html` to show a calm informational notice (`Run bd init...`) instead of a red error card when `beads_initialized === false`.

### P1-4. Mobile (`390×844`) Tasks Kanban Unclickable & Crushed Behind `#beadsToolbar` (`packages/wolfeden/index.html`)
- **Symptom:** Responsive `@media (max-width: 900px)` rules only styled legacy `.kanban-board` selectors and appeared before the v1.3.0 Unified Beads Cockpit rules (`.beads-board-panel`, `.beads-kanban`). On `390×844` mobile, `.beads-kanban` stayed trapped at `flex: 1; min-height: 0; overflow-y: hidden` underneath the multi-row `#beadsToolbar`, intercepting clicks on `.bead-card`.
- **Fix:** Added a `@media (max-width: 900px)` block after `#tasksView` / `#beadShowView` stacking `#tasksView .beads-kanban` vertically with `overflow: visible` and collapsing `#beadShowView .bead-show-grid` to a single column. Verified real Playwright pointer clicks open `#beadShowView` cleanly on Mobile.

### P2-1. Dark & Light Mode Contrast Floor Sweep (`packages/wolfeden/index.html`, `about.html`, `guide.html`)
- **Symptom:** Dark-mode `--dim: #7b7064` (`3.12:1–3.89:1`) and `--tk-dim: #867a6d` (`3.87:1–4.30:1`) drove ~60 WCAG AA misses across timestamps, metadata labels, and card headers; Light-mode `--amber: #a95f14` on `/about` (`3.40:1–4.26:1`) and `--dim: #7a7066` on `/guide` also dipped under 4.5:1.
- **Fix:** Lifted Dark `--dim` to `#9d9183`, Dark `--tk-dim` to `#9e9284`, Dark `/guide` `--dim` to `#9e9386`, Dark `#hdrDrawerActivityBadge` to `#f6c48a`, Dark `/guide` `.eyebrow` to `#f6c48a`, and darkened Light `/about` `--amber` to `#8f4c09` and Light Tasks `--tk-dim`/`--tk-burnt`/accent pills. Dark mode now registers **0 low-contrast elements across all 20 surfaces**.

### P2-2. Modal `Escape` Dismissal Parity (`packages/wolfeden/js/recall-modal.js`, `packages/wolfeden/index.html`)
- **Symptom:** `#recallModal` (and `#undoModal`, `#apiFallbackModal`, `#addPackModal`, `#mergeProjectsModal`) ignored the `Escape` key.
- **Fix:** Added `Escape` dismissal to `recall-modal.js` and extended `index.html`'s global `Escape` chain to cover all five modals.

### P2-3. Closed Drawer Visibility & Keyboard Focus-Ring Hygiene (`packages/wolfeden/index.html`)
- **Symptom:** Closed `#sideDrawer:not(.open)` and `.proj-drawer:not(.open)` stayed `visibility: visible`, keeping offscreen controls keyboard-tabbable and collapsing `.drawer-head` tabs onto action buttons. Several inputs/buttons also suppressed focus outlines without `:focus-visible` fallbacks.
- **Fix:** Set `visibility: hidden; pointer-events: none;` on closed `#sideDrawer` and `.proj-drawer` (restored on `.open`) and added a global `:focus-visible` ring (`2px solid var(--claude)`).

---

## 4. Follow-Up Polish Candidates (For New Beads Under `wp-e3l` on `main`)

*(Left out of this PR intentionally to keep the diff surgical and avoid `.beads/` merge collisions; Torin can file these cleanly on `main`.)*

1. **[P2] Expose a Dark/Light Theme Toggle in Main WolfeDen App & `/guide`:** Now that `index.html` and `guide.html` have full warm-parchment Light-mode token parity, add a persisted theme toggle button (synced with `/about`'s `localStorage` key + `prefers-color-scheme`) in the sidebar/Settings header and `/guide` top bar.
2. **[P3] Polish Remaining ~30 Marginal Light-Mode Secondary Badges (`3.2–4.4:1` -> `>= 4.5:1`):** Fine-tune remaining light-mode secondary tints (`.overage-pill`, `.mode-toggle-models`, `.bead-deck-bar-hint`, `.role-tag.role-alpha`, `.fleet-chip-k`, `.bead-show-pill.pri`) to bring Light mode from 0 invisible / ~30 marginal pills down to 0/0 strict WCAG AA parity with Dark mode.
3. **[P3] Mobile Chat Auto-Hide Header Pointer-Event Guard:** When `.main.chat-chrome-hidden` collapses `#threadHeader` on mobile scroll-down, add `visibility: hidden; pointer-events: none;` to `.main.chat-chrome-hidden .header` so collapsed header buttons cannot be accidentally focused or hit-tested behind `#cockpitHealthStrip`.
4. **[P3] Live Empty-State Onboarding CTAs:** Audit zero-session / zero-schedule / zero-project empty states for one-click primary CTAs and concise human microcopy per `ui-ux-deep-dive` Lens 5.
