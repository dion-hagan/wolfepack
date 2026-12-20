# Spec: WolfeDen Guide Overhaul — Multi-Page Feature Reference, Live Glossary & FAQ

- **Status:** Ready for CEO Terminology Ratification → Dispatch to `#wolfepack` (`@torin`)
- **Author:** 🦊 Sara (Level 4 Den Lead)
- **Canonical Sources:**
  - `docs/glossary.md` (maintained via `/glossary` skill — `skills/glossary/SKILL.md`)
  - `docs/faq.md` (maintained via `/faq` skill — `skills/faq/SKILL.md`)
  - `packages/wolfeden/guide.html` (served at `/guide` and `/guide.html`)

---

## 1. Vision & Audience

The current `packages/wolfeden/guide.html` is a single long scrolling technical overview (8 high-level sections). We are upgrading it into a **living, multi-page product guide** tailored to a builder who **has used AI chat (and maybe dabbled in agents) but has never operated a multi-agent harness like WolfeDen**.

### Core Principles
1. **Empowerment first, mechanics second:** Spend as much energy showing *what WolfeDen empowers you to DO* (running parallel repos like a CEO, offloading ~90% of Pup tokens to `$0` local GPU or cheap OpenRouter models, waking up to reviewed PRs, never losing context across shifts) as *how to configure it*.
2. **Zero decision fatigue:** Every feature page includes an opinionated **"Where to Start (Our Recommendation)"** preset and **"What Has Personally Worked For Us"** field notes drawn from real daily WolfePack usage.
3. **Single shared CEO ↔ Den vocabulary:** Inline jargon tooltips (`.term[data-tip]`) across every page resolve straight to the **Glossary**, backed by `docs/glossary.md`.
4. **Living documentation that never rots:** `docs/glossary.md` and `docs/faq.md` are rendered dynamically (or compiled via a verified sync step) into `/guide` so updating markdown via `/glossary` or `/faq` updates the site immediately—no hand-editing raw HTML twice.

---

## 2. Information Architecture (Multi-Page Navigation)

Upgrade `packages/wolfeden/guide.html` from a single scroll dump to a clean **left-rail multi-page workspace** with client-side hash routing (`#home`, `#feature/<slug>`, `#glossary`, `#glossary/<term-slug>`, `#faq`, `#faq/<q-slug>`), instant **global search** (`Ctrl+K` / `/` in the left rail) across all feature pages, Glossary terms, and FAQ entries, and previous/next chapter footers.

### Page Map (13 Pages Total)

| # | Route | Page Title | Focus |
|---|---|---|---|
| 0 | `#home` | **Start Here: What WolfeDen Empowers You To Do** | Plain-English intro, "Chat vs. Harness" mental shift, 4 real-world superpowers, 5-minute quickstart |
| 1 | `#feature/pack-hierarchy` | **The Pack: Alphas, Betas, Pups & Councils** | Delegation model, `@handle` read-only Councils, `/init` persona forge, Fast Escalation (`STATUS: BLOCKED`), `howl run` |
| 2 | `#feature/threads-workspace` | **Threads, Warm Shifts & Workspace Panel** | Warm threads, 45–55% context sweet spot, Auto-Rotation, `/clear`, Sidebar Previews, Right Workspace Panel (Changes, Console, Search, Artifacts) |
| 3 | `#feature/projects-bridge` | **Projects as Business Units, `#bridge` & Den Lead** | Write-fenced repos (`root_cwd`, `extra_dirs`), Lead Alpha Seat, Bridge Inbox vs. Direct Dispatch, Level 4 Den Lead (`#den`) |
| 4 | `#feature/tasks-beads` | **Tasks & Beads Cockpit** | Git-native DAG (`bd`), priorities, dependencies, PR/branch links, Pack Health Cockpit |
| 5 | `#feature/usage-fleet` | **Usage, Spend Guard & Fleet Planner** | Pack Analytics (`tok/s`, `Cache Hit %`), Runway math, Local GPU Slot Cap (`SAFE_BASALT_PUP_CAP=4`) & KV Thrash protection, OpenRouter Spillover, What-If Playground, Low-Spend & Over-Leverage Guards |
| 6 | `#feature/packs-failover` | **Model Stacks, Pack Failover & CCR** | Smart Pack Advisor + Hardware Scan, Priority Failover, Routing & Fallback state machine, CCR Gateway & isolated profiles, Local Basalt & vLLM |
| 7 | `#feature/permissions` | **Permissions & Tier 1 / 2 / 3 Safety Fence** | Safe presets (Tier 1), delegated Beta/Alpha/Den Lead rules (Tier 2), Human CEO hard walls (Tier 3), audit history & 1-click Revoke |
| 8 | `#feature/cron-absence` | **Cron Watchers & Absence Mode** | Zero-token scheduled watchers, alert loops, unattended safety guardrails |
| 9 | `#feature/memory-skills` | **Memory, Recall (FTS5), Checkpoints & Skills** | Cross-session FTS5 Recall, `/undo` Turn Checkpoints, Skill Curator (`/propose-skill`), Cross-provider `sync-skills.py` |
| 10 | `#feature/remote-updates` | **Remote Access (ngrok), Mobile & Auto-Updates** | Phone access, static ngrok domain, OAuth email gate, release channels (`stable` / `beta` / `latest`), graceful self-restart |
| 11 | `#glossary` | **Glossary (CEO ↔ Den Vocabulary)** | Searchable, category-filtered dictionary of all UI metrics, GPU/inference concepts, and WolfePack jargon (fed directly from `docs/glossary.md`) |
| 12 | `#faq` | **FAQ (Common Moments of Friction)** | Searchable, category-filtered real-world troubleshooting cards with Quick Fix first (fed directly from `docs/faq.md`) |

---

## 3. Mandatory 5-Part Template for Every Feature Page

Every `#feature/*` page **must** include all five clearly signposted blocks:

1. **What It Empowers You To Do** — Plain-English capability statement + 1 concrete "before vs. after" scenario.
2. **How It Works** — Clean visual diagram (inline SVG or structured flow cards) + plain-English walkthrough with clickable Glossary tooltips (`.term[data-tip]`).
3. **Parameters & Settings Reference Table** — Structured responsive table listing real UI labels, config keys, defaults, valid ranges/options, and operational impact:
   - Columns: `Parameter` | `Where in UI / Key` | `Default` | `Options / Range` | `What It Controls`
   - Examples of exact real parameters to document per page:
     - **Threads & Rotation:** `auto_rotate_enabled` (`true`), `max_compactions` (`2`, range `1–10`), `max_children` (`12`, range `4–50`), context sweet spot (`45–55%`).
     - **Projects & Bridge:** `isolation_mode` (`write_fenced`), `root_cwd`, `extra_dirs` (`ro`/`rw`), `allow_incoming_inbox` (`true`), `allow_incoming_dispatch` (`true`), `max_dispatch_hops` (`2`), `dispatch_cooldown_sec` (`30s`), `allow_beta_council_consults` (`false`), subject/body caps (`120` / `1200` chars).
     - **Usage & Fleet:** `SAFE_BASALT_PUP_CAP` (`4`), `MAX_UNSAFE_BASALT_PUP_CAP` (`12`, requires `allow_unsafe_basalt_cap`), `spillover_chain` (`qwen4 → deepseek → glm`), `low_spend_mode` (manual + auto-enable), `overloadBurnRateInput` (`$8/hr` default), `failover_threshold` (`95%`).
     - **Packs & Failover:** Smart Pack Advisor (`Expected Workload`, `Budget $`, `Period`, `Preferred Cloud/Local`, `Sync to CCR`), Failover priority order, `When Last Enabled Pack Hits Limit`, `When Native CLI Unavailable`, `When OpenRouter Exact Model Fails`, Role slots (`Alpha`, `Beta`, `Pup`, `Reviewer`, `Scout`), `Isolate pack threads`.
     - **Permissions:** `permission_delegation.mode` (`beta_delegated` | `alpha_auto` | `human_only`), `presets` (e.g., `shell-inspect`), `scope_cap` (`project_safe`), Tier-2 actions (`allow_once`, `allow_for_project`, `deny`, `escalate_to_human`), Tier-3 hard-wall categories.
     - **Remote & Updates:** `ngrokEnabledToggle`, `ngrokDomainInput`, `ngrokOAuthProvider`, `ngrokOAuthEmailInput`, `ngrokAllowUnauthToggle`, `updateChannelSelect` (`stable` | `beta` | `latest`), `autoUpdateToggle`, `janitorCronInput`.
4. **Where to Start (Our Recommendation)** — Highlighted Emerald callout with the single best starter config for a newcomer.
5. **What Has Personally Worked For Us** — Highlighted Warm Amber field-note card with authentic lessons from running WolfePack daily (e.g., capping RTX 5090 Basalt Pups at 4 to prevent Slot 2 KV thrash while spilling overflow to OpenRouter; running Antigravity Neon for Alpha + Qwen4 local/OpenRouter for ~91% of Pup tokens; rotating shifts at 50% context; reusing named Betas via `/clear` with `cwd`; keeping Alphas out of multi-file edits).

---

## 4. Single-Source Architecture for Glossary & FAQ (Zero Drift)

To guarantee `/glossary` and `/faq` updates always appear live in `/guide` without hand-editing HTML:

- Add a tiny read-only endpoint in `packages/wolfeden/server.py`:
  - `GET /api/guide/content` → parses `docs/glossary.md` and `docs/faq.md` (with mtime-cached JSON payload: `{ glossary: [...], faq: [...], updated_at: ... }`).
  - Also embed a lightweight static fallback snapshot in `guide.html` (or render cleanly if offline) so opening `guide.html` directly still works, while serving from WolfeDen always reflects the latest `docs/glossary.md` and `docs/faq.md` live!
- Any `.term[data-term="kv-thrash-risk"]` element on a feature page automatically pulls its tooltip text from the live Glossary payload and clicking **"Open in Glossary →"** jumps straight to `#glossary/kv-thrash-risk`.

---

## 5. Living Guide Hygiene Contract

Keep the Guide updated continuously as WolfeDen evolves:
1. Add a **Guide Hygiene** line to `templates/pull_request_template.md`:
   - `[ ] If this PR adds/changes a UI feature, metric, warning, or setting: updated the Guide feature page, docs/glossary.md (/glossary), and docs/faq.md (/faq) as needed.`
2. Add a concise pointer in `templates/antigravity-plugin-AGENTS.md` and `CLAUDE.md` referencing `/glossary` and `/faq` for proactive terminology stewardship and friction capture.

---

## 6. Visual Craft, Accessibility & Verification Plan

- **Design system:** Warm earth-tone dark palette (`#161311` canvas → `#1f1b18` surface → `#28221d` elevated cards, Cream `#f3ece4` primary ink, Burnt Amber `#e89c52` active/CTA, Deep Forest Emerald `#6bc48c` healthy/recommendations, Coral `#e06c65` warnings/Tier-3). High WCAG contrast (`>= 7:1` titles, `>= 4.5:1` body).
- **Mobile & preservation:** Keep `overflow-x: clip`, `.hide-xs`, `@media (max-width: 960px)`, `@media (max-width: 520px)`, and all assertions in `tests/test_wolfeden_mobile_ui.py` 100% green.
- **New hermetic tests (`tests/test_wolfeden_guide.py`):**
  1. `GET /guide` returns 200 with valid UTF-8 (no BOM) and LF endings.
  2. `GET /api/guide/content` parses `docs/glossary.md` and `docs/faq.md` with non-empty categories, terms, and FAQs (including `KV Thrash Risk` and `TPS`).
  3. Every feature page slug in the TOC has a matching section and a parameter table (`<table>`), a "Where to Start" block, and a "What Has Personally Worked For Us" block.
  4. Zero broken `#glossary/*` or `#feature/*` links.
