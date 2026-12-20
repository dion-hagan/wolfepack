# Spec: WolfeDen 4-Page Shell Redesign & Visual Output Inbox

- **Status:** Ready for Implementation -> `#wolfepack` (`@torin`) at **P1**
- **Author:** Sara (Level 4 Den Lead)
- **Recovered From:** 2026-12-20 09:27Z UI/UX Deep Dive & Interactive 4-Page Prototype
- **Related Surfaces:** `packages/wolfeden/index.html`, `packages/wolfeden/server.py`, `tests/test_wolfeden_mobile_ui.py`

---

## 1. Problem Diagnosis

A forensic audit of WolfeDen's top chrome and navigation (`packages/wolfeden/index.html`) identified three structural UX problems:

1. **2-Row Tab Wrapping (`#navTabs`):** Seven top-level tabs (`Threads`, `Projects`, `Tasks`, `Cron`, `Memory`, `Usage`, `Settings`) are packed into a 5-column grid, wrapping onto two cramped rows with two awkward orphans on row 2.
2. **~240-356px of Stranded Chrome Across Non-Thread Views:** Switching to `Tasks`, `Cron`, `Memory`, `Usage`, or `Settings` leaves the entire Threads sidebar (search bar, pack switcher, filter pills, `#sessionList`) stranded on the left, while `#settingsView` renders a *second* inner sidebar (`#settingsNav`).
3. **No Dedicated Home for "For Your Eyes" Visual Outputs:** Agents already produce rich inline HTML report cards, image renders, PDFs, and local Markdown reports, but they stay buried in chronological chat scrollback instead of surfacing in a calm, scannable review queue.

---

## 2. Information Architecture: 4-Page Top-Level Shell

Replace the 7-tab `#navTabs` grid with a crisp **single-row 4-page segmented navigation bar** at the top of the left sidebar (`grid-template-columns: 1fr 1fr 1.05fr 34px`):

| # | Top-Level Page | Icon / Label | Dedicated Left Sidebar | Main Stage |
| --- | --- | --- | --- | --- |
| 1 | **Threads** | `Threads` | Search + pack switcher + **Inbox Peek Strip** (unread pill + latest output preview) + grouped thread list | Active chat thread + right Workspace Panel (Changes, Console, Search, Artifacts) |
| 2 | **Inbox** | `Inbox` (+ unread badge) | Search + type filter chips (`All`, `HTML`, `Images`, `PDF`, `Markdown`) + Unread/All toggle + "Mark all read" + scannable deliverable cards | Full Visual Output viewer (sandboxed HTML report iframe, image lightbox, PDF viewer, Markdown preview) + **Jump to Source Thread** & **Open Raw / Expand** actions |
| 3 | **Command** | `Command` | Unified Den Operations navigation: **Tasks**, **Cron**, **Memory**, **Usage**, and **Settings** (with active left-accent indicator, live status/count pills, and quick back-links) | Existing Tasks/Beads Cockpit, Cron Watchers, Memory/Recall, Usage/Fleet Planner, or Settings views mapped 1-to-1 |
| 4 | **Settings** | Gear icon (`⚙`) | `#settingsNav` promoted directly into the left sidebar (eliminating the double sidebar), preserving Settings search (`wp-3vx`) | Existing Settings sections unchanged |

### Naming Rationale: `Command`
- Crisp, single-word, CEO-grade label that fits cleanly on one line alongside `Threads`, `Inbox`, and `⚙`, and pairs naturally with sub-routes (`Command / Tasks`, `Command / Cron`, `Command / Memory`, `Command / Usage`, `Command / Settings`).

---

## 3. Visual Output Inbox Specification

### 3.1 What Appears in the Inbox
The Inbox aggregates **"for the user's eyes"** visual deliverables produced across active/recent threads (scoped to the selected project rail item, or across all projects in the Den Lead view), sharing the artifact extraction pipeline with the in-thread Right Panel Artifacts tab:

1. **HTML Report Cards & SVG Visuals** (`html` / `svg` fenced blocks emitted by Alphas / Den Lead)
2. **Image Renders** (PNG/JPEG/WebP generated diagrams, screenshots, hero illustrations)
3. **PDF Documents** (attached or referenced local PDF deliverables)
4. **Markdown Previews** (reports, specs, retros, and `file:///` Markdown links intended for human reading)

### 3.2 Sidebar List & Threads Peek Strip
- **Threads Inbox Peek Strip:** Compact warm-accent strip pinned near the top of the Threads sidebar whenever unread outputs exist (e.g. `Inbox · 3 new — Mistral 5 Nano Benchmark Card`). Clicking opens `Inbox` with that deliverable pre-selected.
- **Inbox Cards:** Each row shows a type badge (`HTML`, `IMG`, `PDF`, `MD`), 2-line clamped title, source agent/project/relative timestamp (viewer-local `Intl.DateTimeFormat`), and an unread dot.
- **Read State:** Selecting an item marks it read automatically (with a manual "Mark unread" / "Mark all read" control). State persists cleanly server-side or per-profile so unread counts stay accurate across reloads.

### 3.3 Preview Stage
- **HTML / SVG:** Uses the existing strictly sandboxed theme-aware iframe (`sandbox="allow-scripts"`, no `allow-same-origin`, injected `--bg`/`--surface`/`--text`/`--accent` CSS tokens, Preview | Source toggle, Expand modal).
- **Images:** Responsive zoom/fit stage served safely through the fenced local-file endpoint.
- **PDFs:** Embedded viewer or safe local preview frame with filename & open/download action.
- **Markdown:** Rendered through WolfeDen's existing fenced local-file Markdown previewer.
- **Context Header:** Deliverable title, type pill, project/thread chip, timestamp in viewer-local timezone, **Jump to Thread** button, and **Mark Read/Unread**.

### 3.4 Backend API Surface
Add lightweight, read-safe endpoints in `packages/wolfeden/server.py` (or a small companion module `packages/wolfeden/inbox_artifacts.py` to keep `server.py` modular):

- `GET /api/inbox/artifacts[?project_id=<id>&type=all|html|image|pdf|markdown&unread_only=0|1&limit=50]`
  - Scans/caches extracted visual deliverables from session transcripts and recorded artifacts (mtime-cached, zero LLM calls, workspace-fenced paths only).
  - Returns `{ items: [...], unread_count: N, counts_by_type: { html, image, pdf, markdown } }`.
- `POST /api/inbox/artifacts/<artifact_id>/read` (`{"read": true|false}`)
- `POST /api/inbox/artifacts/read-all` (`{"project_id": "..."}`)

---

## 4. Command Page & Tasks Polish

- **Command Sidebar:** Top-level nav items for **Tasks**, **Cron**, **Memory**, **Usage**, and **Settings** route 1-to-1 to the existing views, removing duplicate headers and adding uniform breadcrumb / quick-return links.
- **Standalone Beads Pill Polish:** Update the `Standalone` pill count in Tasks to lead with active tasks (`8 active · 30` instead of a noisy combined total `30 beads`).
- **Hash / Deep-Link Continuity:** Existing deep links (`#bead=<id>`, `#tasks`, `#cron`, `#memory`, `#usage`, `#settings`) continue to work seamlessly by selecting the corresponding top-level page (`Command` or `Settings`) and sub-view.

---

## 5. Visual Craft, Theme Parity & Responsive Requirements

- **Tokens:** Strictly use WolfeDen's CSS custom properties (`--bg`, `--surface`, `--surface-2`, `--border`, `--border-strong`, `--text`, `--muted`, `--dim`, `--accent`, `--ok`, `--warn`, `--danger`) so both Dark and Light modes maintain WCAG AA contrast (`>= 4.5:1` body, `>= 7:1` headings).
- **Mobile & Narrow Viewports:** Preserve responsive sidebar drawer behavior, `overflow-x: clip`, `.hide-xs`, and keep `tests/test_wolfeden_mobile_ui.py` 100% green.
- **Global Timezone Rule:** All API timestamps are ISO-8601 UTC (`Z`); all UI timestamps format in the viewer's browser-local timezone via `Intl.DateTimeFormat(..., { timeZoneName: 'short' })`.
- **File Hygiene:** LF line endings, UTF-8 without BOM.

---

## 6. Verification Plan

1. **Backend & Contract Tests (`tests/test_wolfeden_nav_inbox.py`):**
   - `GET /api/inbox/artifacts` extracts HTML cards, images, PDFs, and Markdown links, enforces workspace path fencing, and respects `type` and `unread_only` filters.
   - `POST /api/inbox/artifacts/<id>/read` and `/read-all` persist read state and update `unread_count`.
2. **Frontend / UI / Mobile Verification:**
   - 4-page segmented nav renders on a single row with no wrapping at desktop widths.
   - Switching `Threads` -> `Inbox` -> `Command` -> `⚙` swaps the left sidebar cleanly with zero stranded Threads chrome and zero double Settings sidebars.
   - Existing Playwright & mobile test suites (`tests/test_wolfeden_mobile_ui.py`, full pytest suite) remain 100% green.
   - Visual verification in both Dark and Light themes.
