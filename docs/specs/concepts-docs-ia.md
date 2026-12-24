# Spec: WolfePack `/docs/concepts` Hub & 16 Interactive Concept Guides

- **Status:** In Progress (`wp-643.13`)
- **Author:** Vesper (Neon Beta)
- **Target Surface:** `site/` (`wolfepack.dev` static build, CSS, interactive zero-CDN JS, `Dockerfile`), `tests/test_website_*.py`
- **Design System:** Mid-Century Nocturnal Editorial Dark (default) + Warm Parchment Light, WCAG AA contrast, zero external CDNs, strict CSP (`default-src 'self'; style-src 'self'; script-src 'self'`)

---

## 1. Phase 1 Research: What Makes Best-in-Class OSS Conceptual Docs Effortless

Before writing a single concept page, we synthesized the structural patterns shared by the highest-rated conceptual documentation systems in developer infrastructure, observability, and workflow orchestration—specifically asking how they make deep systems legible to readers who arrive **without** prior domain jargon:

| Reference System | What They Nail | How WolfePack Adopts It |
| --- | --- | --- |
| **Temporal** | Leads with a plain-English *mental model* ("what survives a crash") and state-transition visuals before ever naming an API or config key. | Every concept opens with **At a Glance** + **Mental Model & Story** using everyday studio/company analogies before showing commands or workflows. |
| **Stripe & Diátaxis** | Strictly separates *Explanation (Concepts)* from *How-To* and *Reference*; maintains calm reading geometry (`~68–74ch` prose measure) with crisp callouts and scannable summaries. | `/docs/concepts` is a dedicated conceptual layer alongside the 9 Field Guide & Architecture Docs—no raw API dumps, no clickbait blog headlines. |
| **Grafana & OpenTelemetry** | Defines the *signal* before the *knob*, pairing every operational metric (saturation, latency, thrashing) with visual cause-and-effect curves and explicit "safe zone" rules of thumb. | **Performance**, **Simulations**, and **Pulse** include live zero-CDN interactive simulators (KV Thrash curve, Fleet Runway slider, hourly `:00` Pulse scrubber) paired with concrete **Rules of Thumb**. |
| **Linear** | Opinionated, exact noun-based vocabulary ("Issues", "Cycles", "Projects") and crisp state-machine clarity with zero hype. | Every concept page uses its **exact canonical concept title** (e.g., `Den Lead`, `Alpha`, `Tasks / Beads`, `Pulse`)—never marketing slogans or clickbait. |
| **Dagster & Prefect** | Graph-first mental models where readers *see* how dependencies block, unblock, and roll up into parent goals. | **Tasks / Beads** ships an interactive **Bead DAG State Flow** showing live `open -> in_progress -> blocked -> closed` transitions and automatic Initiative rollup. |
| **Astro Starlight & Cloudflare Docs** | Predictable 3-rail layout: grouped left sidebar, centered editorial prose with quick-jump section anchors, sticky right **On This Page** scrollspy TOC, collapsible mobile drawers, instant cross-doc search, and sequential Prev / Next navigation. | Every `/docs/concepts/<slug>` page uses our 3-rail `.doc-layout` shell with a 4-group Concept Sidebar, Quick-Jump Section Pills, Sticky On-This-Page scrollspy TOC, Prev/Next Concept cards, and full `/search-index.json` + `/sitemap.xml` integration. |

### Five Accessibility Principles for Non-Expert Readers
1. **No Cold Jargon Drops:** Whenever a systems term appears (e.g., *KV cache*, *git worktree*, *Tier-3 fence*), explain it in one plain-English phrase inline on first use.
2. **Concept Name as Title:** Page `<h1>` and `<title>` lead with the exact noun readers see in WolfeDen (`Performance`, `Inbox`, `Pulse`), so scanning the sidebar or search results takes < 1 second.
3. **One Canonical Storytelling Arc:** Every concept page follows the exact same 6-section rhythm so readers build instant spatial muscle memory across all 16 pages:
   1. **At a Glance** — 2–3 sentence plain-English definition, role/owner badge, and key takeaway strip.
   2. **Mental Model & Story** — A grounded real-world analogy and a short concrete story showing why the concept exists and what breaks without it.
   3. **Interactive Visual** *(on simulator pages)* or **Visual Diagram** *(on companion editorial-SVG pages)* — Either one of the 6 interactive zero-CDN simulators or a bespoke Mid-Century Nocturnal inline editorial SVG diagram.
   4. **How to Use It** — Concrete day-to-day workflow steps in WolfeDen (zero assumed deep internals).
   5. **Rules of Thumb** — 3–5 crisp operational heuristics and safe-zone thresholds.
   6. **Related Concepts** — Direct cross-links to neighboring concepts in the 16-page graph plus relevant Field Guide / Engineering Blog deep dives.
4. **Show Cause and Effect, Don't Just Describe It:** Abstract thresholds (`4 local Pups`, `-5m wind-down`, `Tier 2 vs Tier 3`) become unforgettable the moment a reader drags a slider or toggles a scenario and watches throughput, runway, or permission walls react immediately.
5. **Respect Strict Security & Theme Craft:** Zero external CDNs, zero inline `<script>` or inline `style="..."` attributes (strict CSP `style-src 'self'; script-src 'self'`), WCAG AA contrast in both Mid-Century Nocturnal Dark and Warm Parchment Light themes, and zero horizontal overflow down to `390px` mobile.

---

## 2. Information Architecture & Route Map

### Routes Published
- **Hub:** `/docs/concepts` (`site/dist/docs/concepts/index.html`)
  - Hero banner with breadcrumb (`Home / Docs / Concepts`), instant cross-site search + 4-group filter pills (`All Concepts (16)` + 4 groups of 4), a "How to Read This Guide" orientation strip, and 4 grouped visual card grids (4 cards per group = 16 cards).
  - Each concept card displays its group badge, exact concept title, 1–2 sentence plain-English summary, reading time, and an `Interactive Simulator` or `Editorial Diagram` pill so readers spot hands-on visuals immediately.
- **16 Concept Deep-Dive Pages:** `/docs/concepts/<slug>` (`site/dist/docs/concepts/<slug>/index.html`)
- **Integration Points:**
  - **Header Navigation:** Add `Concepts` (`/docs/concepts`) or prominent Docs integration (keep primary header clean at 7 concise links: `Overview`, `Benchmarks`, `Architecture`, `Engineering Blog`, `Docs`, `Concepts`, `Founder`, and add `Concepts` to the footer and `/docs` hub banner + `/docs/<slug>` chapter sidebar!).
  - **`/docs` Index:** Prominent featured **Concepts Hub** callout banner above the Architecture & Field Guide grids (preserving the 9 `.doc-card` cards cleanly while giving Concepts top-of-page visibility).
  - **`/search-index.json`:** Add all 16 concepts (with `"type": "concept"`, badge `"Concept · <Group>"`) plus `/docs/concepts` hub entry, and update `site/static/app.js` search result badges to style `is-concept` distinctly.
  - **`/sitemap.xml`:** Include `/docs/concepts` and all 16 `/docs/concepts/<slug>` routes (total URLs: `26 + 17 = 43`).
  - **`/manifest.json`:** Add `routes.concepts = "/docs/concepts"`, `counts.concepts = 16`, and top-level `concepts: [...]` catalog array.

### Canonical 16-Concept Catalog (4 Groups × 4 Concepts)

| # | Group | Exact Concept Title | Route Slug | Visual Type |
| --- | --- | --- | --- | --- |
| 1 | Pack Hierarchy | **Den Lead** | `/docs/concepts/den-lead` | Interactive #3: Pack Hierarchy Explorer (`focus="den-lead"`) |
| 2 | Pack Hierarchy | **Alpha** | `/docs/concepts/alpha` | Interactive #3: Pack Hierarchy Explorer (`focus="alpha"`) |
| 3 | Pack Hierarchy | **Beta** | `/docs/concepts/beta` | Interactive #3: Pack Hierarchy Explorer (`focus="beta"`) |
| 4 | Pack Hierarchy | **Pup** | `/docs/concepts/pup` | Interactive #3: Pack Hierarchy Explorer (`focus="pup"`) |
| 5 | Workspaces | **Command** | `/docs/concepts/command` | Editorial SVG: 4-Page Shell & Command Operations Map |
| 6 | Workspaces | **Threads** | `/docs/concepts/threads` | Editorial SVG: Warm Thread, Context Meter & Shift Rotation |
| 7 | Workspaces | **Inbox** | `/docs/concepts/inbox` | Editorial SVG: Visual Output Inbox Pipeline |
| 8 | Workspaces | **Tasks / Beads** | `/docs/concepts/tasks-beads` | Interactive #5: Bead DAG State Flow |
| 9 | Observability & Cadence | **Performance** | `/docs/concepts/performance` | Interactive #1: KV Thrash Simulator |
| 10 | Observability & Cadence | **Simulations** | `/docs/concepts/simulations` | Interactive #4: What-If Fleet Runway Slider |
| 11 | Observability & Cadence | **Pulse** | `/docs/concepts/pulse` | Interactive #2: Pulse Window Scrubber |
| 12 | Observability & Cadence | **Pack Sprint** | `/docs/concepts/pack-sprint` | Editorial SVG: Pack Stride Homeostasis & Sprint Cadence |
| 13 | Companion Core Concepts | **Project Packs & Bridge** | `/docs/concepts/project-packs-bridge` | Editorial SVG: Write-Fenced Packs & Audited `#bridge` Flow |
| 14 | Companion Core Concepts | **Permissions & Guardrails** | `/docs/concepts/permissions-guardrails` | Interactive #6: 3-Tier Permission Router |
| 15 | Companion Core Concepts | **Skills & Standing Rules** | `/docs/concepts/skills-standing-rules` | Editorial SVG: Canonical Skill & 2-Scope Standing Rules Fan-Out |
| 16 | Companion Core Concepts | **Council** | `/docs/concepts/council` | Editorial SVG: Zero Ghost-Clone Read-Only `@handle` Consult |

---

## 3. Navigation & Layout Contract (Every Concept Page)

Every `/docs/concepts/<slug>` page renders inside the 3-rail `.doc-layout` shell:

1. **Page Banner:**
   - Breadcrumb: `Home / Docs / Concepts / <Concept Title>`
   - Metadata pills: Group badge, `Concept N of 16`, reading time, and visual type pill (`Interactive Simulator` or `Editorial Diagram`)
   - Exact Concept Title (`<h1>`) + crisp 1-sentence subtitle
   - **Quick-Jump Section Pills** (`nav.concept-quickjump`) linking straight to every H2 section on the page (`At a Glance`, `Mental Model & Story`, `Interactive Visual` / `Visual Diagram`, `How to Use It`, `Rules of Thumb`, `Related Concepts`).
2. **Left Rail — Grouped Concept Sidebar (`aside.doc-sidebar.concept-sidebar`):**
   - Collapsible `<details data-doc-chapters open>` (auto-collapsed on `<= 1024px`, open on desktop)
   - Link back to `All Concepts Hub` (`/docs/concepts`)
   - All **4 groups** rendered with distinct uppercase mono group headings and all 16 concept links
   - Active concept highlighted with `aria-current="page"`
3. **Center Stage (`article.doc-main`):**
   - Rendered Markdown prose following the 6-section storytelling arc, with the interactive simulator mount (`div.concept-sim[data-concept-sim="..."]`) or inline editorial SVG (`figure.concept-diagram-figure`) embedded directly inside Section 3
   - **Related Concepts** cross-link card grid linking to 3–4 neighboring concepts + relevant Architecture Doc or Blog post
   - **Prev / Next Concept Navigation (`nav.article-nav`)** stepping cleanly through the 16-concept reading order (and wrapping cleanly back to `/docs/concepts` at boundaries)
4. **Right Rail — Sticky On-This-Page TOC (`aside.toc-aside`):**
   - `<details class="toc-details" data-toc open>` with live IntersectionObserver scrollspy (`.is-active` highlighting) via `app.js`

---

## 4. Visual Grammar & 6 Interactive Zero-CDN Simulators

All interactive visuals live in `site/static/concepts.js` (zero dependencies, zero external CDNs, zero inline `<script>`, zero inline `style="..."` attributes—all dynamic geometry uses SVG attributes or CSS classes / `data-*` states so strict CSP `style-src 'self'; script-src 'self'` passes with 0 console errors). Every color flows through CSS variables (`--bg`, `--surface`, `--surface-inset`, `--border`, `--text`, `--text-soft`, `--muted`, `--accent`, `--accent-strong`, `--teal`, `--sage`, `--rose`, `--danger`) so Dark and Warm Parchment Light themes both exceed WCAG AA contrast.

### Simulator 1 — **KV Thrash Simulator** (on `Performance`)
- **Control:** Range slider `1` to `8` concurrent local Basalt Pups (default `4`), plus workload split preset buttons (`Balanced 2B / 2R`, `Lean 2B / 1R`, `Overloaded 7 Pups`).
- **Live Visual:** Dual-metric SVG chart plotting **Per-Pup Speed (`tok/s`)** and **RTX 5090 32 GB KV-Cache Pressure (%)** across `1–8` slots, highlighting the `<= 4` safe zone (`2B/2R` builder/reviewer split) vs the post-4 cliff where KV evictions collapse throughput across every active worker.
- **Live Readout:** Active slot allocation, estimated per-Pup `tok/s`, aggregate throughput, KV pressure status pill (`Optimal`, `Safe Cap (2B/2R)`, `KV Thrash — Spill to Cloud`), and plain-English coaching sentence.

### Simulator 2 — **Pulse Window Scrubber** (on `Pulse`)
- **Control:** Range scrubber `0` to `65` minutes across an hourly `:00` Pulse window (tail zoomed over the final 10 minutes for legibility), plus quick-jump phase buttons (`Sprint :12`, `Wind-Down :56`, `Lock Drain :01`, `Auto-Resume :04`).
- **Live Visual:** Horizontal SVG clock-aligned timeline showing **Sprint** (`:00–:55`, green), **Wind-Down** (`:55–:00`, `-5m`, amber), **Lock Drain** (`:00–:03`, `+3m` soft grace, rose), and **Auto-Resume** (new `HEAD` checkpoint), with an animated/scrubbable playhead needle.
- **Live Readout:** Current clock offset, phase badge, what Alphas/Betas/Pups do right now (e.g., "Hold new Pup spawns & wrap WIP"), and whether `skip-if-clean` bypasses restart.

### Simulator 3 — **Pack Hierarchy Explorer** (on `Den Lead`, `Alpha`, `Beta`, `Pup`)
- **Control:** Interactive 4-tier clickable SVG/button architecture diagram (**Den Lead** -> **Alpha** -> **Beta** -> **Pup**, anchored beneath **Human CEO**). Each page initializes focused on its own tier (`data-default-tier="den-lead|alpha|beta|pup"`), and readers can click any tier to compare.
- **Live Readout:** Selected tier's **Authority**, **Typical Model / Budget**, **Scope & Fence**, **Handoff Flow** (who it delegates to and who wakes it), and a direct link to that tier's concept page.

### Simulator 4 — **What-If Fleet Runway Slider** (on `Simulations`)
- **Control:** Two sliders — **Active Betas** (`1–5`, default `2`) and **Local GPU Offload Share** (`0%–90%`, default `75%` on `$0` RTX 5090 / Mac Studio), plus preset toggles (`Pack Stride`, `All-Cloud Burst`, `Low-Spend Mode`).
- **Live Visual:** SVG stacked bar & runway gauge comparing **Days to 100% Quota** vs **7-Day Reset Horizon**, plus `$0 Local` vs `Cloud Spillover` token split.
- **Live Readout:** Projected runway days, pace verdict (`Safe Pace — Resets First`, `Tight Margin`, `Will Exhaust Early — Enable Spillover`), weekly frontier quota %, and estimated weekly cloud spend.

### Simulator 5 — **Bead DAG State Flow** (on `Tasks / Beads`)
- **Control:** Clickable interactive dependency graph showing an Initiative Epic (`Initiative: Checkout Polish`) with 4 child Beads (`Spec`, `Backend API`, `Frontend UI`, `E2E Tests`) where `Frontend UI` depends on `Backend API` and `E2E Tests` depends on both. Clicking any Bead cycles or toggles its state (`open -> in_progress -> blocked -> closed`) or preset scenario buttons (`Fresh Sprint`, `Mid-Sprint Blocker`, `All Green Rollup`).
- **Live Visual:** Inline SVG DAG with directional dependency arrows, color-coded state nodes, automatic `blocked` propagation indicators, and a live **Initiative Rollup** progress bar that automatically shifts the parent Initiative from `open` -> `in_progress` -> `closed` when the final child closes.
- **Live Readout:** Ready queue (`bd ready`), blocked count, Initiative status badge, and explanation of the last state transition.

### Simulator 6 — **3-Tier Permission Router** (on `Permissions & Guardrails`)
- **Control:** Interactive scenario switcher (6 realistic tool-call scenarios: `Read file & run pytest`, `Edit file inside project worktree`, `Install dev test dependency`, `Read .env / SSH keys`, `Force-push main branch`, `Switch Model Stack / billing`).
- **Live Visual:** Inline SVG 3-ring concentric/routed gate diagram lighting up the exact decision path (**Tier 1 Auto-Allow**, **Tier 2 Delegated Beta/Alpha/Den Lead**, or **Tier 3 Human CEO Hard Wall — `403 human_approval_required`**).
- **Live Readout:** Assigned tier, approving authority, audit log behavior, and why that boundary exists.

---

## 5. Companion Editorial SVG Diagrams (7 Pages)

The remaining 7 concept pages ship bespoke, zero-CDN inline editorial SVG diagrams styled with the exact same Mid-Century Nocturnal palette and Light-mode framing:
- **Command:** 4-Page Shell & Command Operations Map (`Threads` / `Inbox` / `Command` / `Settings`)
- **Threads:** Warm Thread Lifecycle, Context Window Sweet Spot (`45–55%`), Compaction, and Shift Handoff (`0%` fresh thread)
- **Inbox:** Visual Output Inbox Extraction Pipeline (HTML Cards, Images, PDFs, Markdown -> Unread Queue -> Jump to Source Thread)
- **Pack Sprint:** Pack Stride Homeostasis Curve (Under-Utilized vs Pack Stride Sweet Spot vs Over-Leveraged Thrash)
- **Project Packs & Bridge:** Isolated Write-Fenced Project Packs exchanging audited `#bridge` Inbox Memos (`~50 tok`) & Urgent Dispatches (hop limit + cooldown)
- **Skills & Standing Rules:** Single-Source `SKILL.md` & Two-Scope `RULES.md` Fan-Out to Claude Code, Antigravity, and Codex
- **Council:** Zero Ghost-Clone Read-Only `@handle` Consult vs Cold Clone Token Burn

---

## 6. Verification & Acceptance Plan

1. **Static Build & Compilation:** `python site/build.py`, `python -m py_compile site/build.py site/server.py`, and `node --check` on `site/static/app.js`, `site/static/theme-init.js`, and `site/static/concepts.js`.
2. **Core & E2E Suites:**
   - Update `tests/test_website_core.py` and `tests/test_website_blog_docs_e2e.py` for the expanded manifest (`16` concepts, `/docs/concepts` route), sitemap (`43` URLs), and search index (`40` entries).
   - Add `tests/test_website_concepts.py` covering:
     - `/docs/concepts` hub + all 16 exact concept titles and canonical slugs
     - Zero broken internal links, zero missing assets, zero external CDNs, zero private app leaks
     - Sticky TOC, 4-group Concept Sidebar with active highlight, Quick-Jump section pills, and Prev/Next links on all 16 pages
     - All 6 interactive simulators mounted and responding to slider/toggle/click interactions in Playwright Chromium across **Dark + Light** themes and **Desktop (1440×900) + Mobile (390×844)** viewports with **0 console errors**, **0 pageerrors**, **0 CSP errors**, and **0 horizontal overflow**.
3. **Leak Guard:** `tests/test_no_private_app_leaks.py` stays 100% green.
4. **Independent Review:** Run one read-only `glm-pro` (`--effort medium --max-turns 25 --permission-mode plan`) Reviewer Pup before committing.
