# Spec: WolfePack Documentation Refresh & Public GitHub Wiki Website

- **Priority:** `P3` (Low Priority — CEO-requested)
- **Owner:** 🦊 Sara (Den Lead — written in Sara's voice as lead agent, per CEO 1:53 AM PT)
- **Target Repo / Wiki:** `https://github.com/dion-hagan/wolfepack/wiki` (`hasWikiEnabled: true`, **PUBLIC** repo)
- **Status:** In Progress (🦊 Sara)

---

## 1. Goal

1. **First — Bring all in-repo documentation to 100% accuracy** (`README.md`, `docs/*.md`, and `packages/wolfeden/guide.html`), reflecting every recent harness change and retiring stale references (such as removed Ollama providers).
2. **Second — Build and publish a full public-facing website hosted as the GitHub Wiki** on `dion-hagan/wolfepack`, structured like WolfeDen's interactive `/guide` but richer, deeper, visually engaging, and approachable for readers who have **never used AI beyond a basic chat interface**.
3. **Separate the deep technical architecture** into a clearly signposted advanced section (**Under the Hood: Harness Architecture**) so newcomers aren't intimidated by harness engineering internals while power users and contributors can still dive all the way down.
4. **Launch an Engineering Blog view on the Wiki (`Blog`)** featuring a dedicated blog-style post for each major project built today — technical enough for a senior software engineer new to agent harness architecture, with every technical deep dive paired immediately with a **Plain-English / Layman's Summary**, backed by real evidence and an honest retro.

---

## 2. Audience, Tone & Storytelling Principles

- **Default audience (80% of the Wiki):** Curious developers, builders, and technical managers who have used ChatGPT/Claude in a chat window but have never run multi-agent coding teams or harness engineering tooling.
- **Plain language first:** Explain *why* a mechanism exists before naming internal components. Avoid jumping straight into thread tokens, stream-json pools, FTS5, or CCR schemas in the core pages.
- **Rich analogies & graphics throughout:** Every major concept should pair a concrete everyday analogy with a clear visual (GitHub-native Mermaid diagram, clean SVG diagram readable in both light and dark modes, or sanitized WolfeDen screenshot).
  - *Examples:*
    - **Alpha / Beta / Pup** → VP / Engineering Manager / Specialist Contractor.
    - **Project Packs** → Stand-alone business units with their own office badge, budget, and filing cabinet.
    - **Warm threads & shift rotation** → Handing over a clean shift notebook before fatigue sets in (45–55% context sweet spot).
    - **Local Qwen4 + Pack Failover** → Hybrid solar + battery + grid power for AI coding: $0 local GPU absorbs routine load, frontier cloud brains handle strategy, and automatic failover switches power sources before quota runs dry.

---

## 3. Flagship Themes to Emphasize

### Theme A — Every Project Is a Stand-Alone Team / Business Unit
Make it unmistakable that WolfeDen isn't a single messy chat folder — each **Project Pack** operates like an independent team or business unit:
- Its own **Lead Alpha** (the team's strategist/VP), its own **Betas** (domain managers) and **Pups** (bounded workers).
- Its own **locked workspace fence** (`root_cwd`, `extra_dirs`, `write_fenced`) and **3-tier permission model** (Tier 1 auto-approved safe commands, Tier 2 delegated to Beta/Alpha, Tier 3 strictly human-only for secrets/prod/destructive actions).
- Its own **Model Stack & spend tracking** (so a research project can run cheap/local while a flagship production app runs frontier models).
- Clean cross-department coordination via the **`#project` Bridge** (async Inbox memos by default; urgent Direct Dispatch only when blocked) — plus the optional **Level 4 Den Lead (Meta-Alpha)** acting as portfolio COO across projects without micromanaging any Lead Alpha.

### Theme B — Near-100% AI Swarm Uptime at Low Cost
Show concretely — with diagrams, numbers, and our real setup — how WolfeDen keeps autonomous coding teams running continuously without burning through cloud budgets:
- **Right-sized model tiers:** Reserve expensive frontier reasoning (Claude Opus / Antigravity Neon / Codex) for Alpha strategy, architecture, and final review; offload high-volume file loops, tests, and refactors to **Pups**.
- **Our Real Local GPU Setup (Qwen4):** Running `qwen4-35b-a3b` locally on an RTX 5090 via **Basalt** (and **vLLM** for scouting) delivers **$0/token** Pup execution with zero cloud rate limits — paired with token-frugal tools (`source-index` + `codeexec`) and `/retro` harness tuning so local models punch far above their weight.
- **Multi-Provider Pack Profiles & Automatic Failover:** Explain built-in and hybrid Pack Profiles (`Wolfe · Claude`, `Neon · Antigravity`, `Hybrid Pack`, `Codex · GPT`), isolated sidebars, quota monitoring, and **Automatic Pack Failover** (detecting approaching quota ceilings e.g. 95%, handing off cleanly, and swapping packs or falling back to Neon / Low-Spend / Local GPU so work never stalls).
- **Warm Process Reuse & Prompt Caching:** Keeping active threads warm so replies reuse cached context instead of paying cold-start costs on every message.

---

## 4. Phase 1 — In-Repo Documentation Audit & Update (Prerequisite)

Before authoring Wiki pages, bring all existing docs in `C:/code/wolfepack` to 100% accuracy against `main`:

- **Audit & remove stale references:**
  - Strip all removed Ollama (`local-qwen` / `ollama/*`) mentions — document **Basalt + vLLM** local serving accurately.
  - Reconcile any outdated paths, endpoints, or screenshots in `README.md`, `docs/*.md`, and `packages/wolfeden/guide.html`.
- **Document all newly landed harness features accurately:**
  - Project Packs v2 (`#slug`, `isolation_mode`, `extra_dirs`, Model Stack proposals, Tier 1/2/3 delegated permissions, `#project` Bridge Inbox & Direct Dispatch).
  - Level 4 Den Lead (Meta-Alpha, `WOLFEDEN_SCOPE=den`, `#den` escalation, sovereignty & Human CEO walls).
  - Live-thread Councils & `@handle` mentions (read-only consults, zero ghost-clone burn, `409` busy gates).
  - Warm Messaging (`notify_when_idle`), Zero-Token Session Status (`/status`), SQLite FTS5 Recall (`/search`), clean Shift Rotation (`/clear`), Sidebar Hygiene (cascade-archive & re-parenting).
  - Background Command Manager (`/api/tasks/*`), Shared Terminal drawer, and Graceful Self-Restart (`/api/server/restart`).
  - `howl` cross-platform Go runner (`howl run`, `howl logs -f`, Pup transcript linking, Windows no-flash).
  - Token-Frugal Tooling (`source-index` + `codeexec`), `/retro` harness engineering flywheel, and Pre-Release Benchmark Suite (`benchmark.py` / `release.py`).
  - Multi-provider Skill & Standing Rules Sync (`scripts/sync-skills.py` across Claude Code, Antigravity/Neon, and Codex).
  - Track 2 Beads (`bd`) + Visual Tasks & Health Cockpit *(include once Phase 2 lands on `main`)*.

---

## 5. Phase 2 — GitHub Wiki Structure & Page Map

Mirror the clean, progressive arc of `/guide` (`packages/wolfeden/guide.html`) expanded into a navigable multi-page Wiki (`_Sidebar.md`, `_Footer.md`, `Home.md`). Maintain canonical Wiki markdown & graphics in-repo (e.g. `docs/wiki/`) with a clean sync script/procedure to publish to `dion-hagan/wolfepack.wiki.git`.

### Part I — General Audience Guide (Approachable, Layman-First, Analogy-Rich)
1. **`Home`** — *Welcome to WolfePack & WolfeDen*: 2-minute plain-English overview, visual map of the whole system, and "Where to start" cards (New to AI agents vs Harness Engineers).
2. **`Getting-Started`** — *From a Single Chat Window to Your First AI Team*: Step-by-step mental shift from prompting one chatbot to delegating to a pack; quick install & first launch.
3. **`The-Pack-Model`** — *Alphas, Betas, and Pups*: Org-chart analogy, why Alphas never code big features directly, how bounded Pups keep quality high and costs low, and Fast Escalation (`STATUS: BLOCKED`).
4. **`Projects-as-Business-Units`** — *Isolated Project Packs, `#bridge`, and the Den Lead*: How every project runs as an autonomous business unit with its own workspace fence, permissions (Tier 1/2/3), budget, and `#project` memos — plus the portfolio-level Den Lead.
5. **`Near-100-Uptime-at-Low-Cost`** — *Qwen4 Local GPU, Pack Profiles & Automatic Failover*: Deep dive (in plain English + cost diagrams) into our real setup (RTX 5090 + Qwen4 via Basalt/vLLM, hybrid packs, automatic failover, warm prompt caching, and staying online ~24/7 on a budget).
6. **`Conversations-and-Shift-Handoffs`** — *Staying Sharp Without Blowing Context*: Warm threads, the 45–55% context sweet spot, automatic shift rotation (`/clear`), Recall search, and sidebar hygiene.
7. **`Alphas-and-The-Council`** — *Custom Personas (`/init`), `@mentions`, and Multi-Alpha Councils*: Forging named Alphas, summoning read-only second opinions, and running structured multi-Alpha debates.
8. **`Day-to-Day-Operations`** — *Reviews, Safe Merging, Background Terminal & Absence Mode*: Risk-tiered reviews, staging/benchmark gates, shared terminal drawer, PR monitoring, and stepping away safely.

### Part II — Advanced Section (Clearly Signposted Deep Dive)
9. **`Harness-Architecture`** — *Under the Hood: Real Harness Architecture*:
   - System block diagram: WolfeDen HTTP/SSE server, `_WARM_POOL`, non-blocking callback queue, SQLite FTS5 Recall index, and provider runners (Claude CLI, Antigravity `agy`, Codex CLI, CCR/OpenRouter, local Basalt/vLLM).
   - `howl` Go runner internals: sandbox/shell guards, worktree-aware transcript linking, meta files, `howl logs -f`, and telemetry capture.
   - Security & Isolation architecture: Bearer thread tokens (`WOLFEDEN_THREAD_TOKEN`), project fencing (`session_ops.py`, `projects.py`), bridge hop/cooldown circuit breakers, and Tier 1/2/3 server-side policy enforcement.
   - Harness Engineering Flywheel: Token-frugal tooling (`source-index` + `codeexec`), `/retro` telemetry audits (`retro-audit.py`), and dual-tier pre-release benchmarking (`benchmark.py` / `release.py`).
   - Cross-provider skill & standing-rule synchronization (`sync-skills.py`).
   - Background Task Manager (`bg_tasks.py`), graceful self-restart (`/api/server/restart`), and Beads (`bd`) DAG / Health Cockpit architecture.

### Part III — Engineering Blog (`Blog` View)
10. **`Blog`** — *Engineering Blog Index*: Chronological feed with date, reading time, tags, one-line takeaway, and links to each deep-dive engineering post (also linked prominently from `_Sidebar.md` and `Home.md`).

#### Required Format for Every Blog Post
Target reader: a **senior software engineer who isn't deeply versed in agent harness architecture** — they should comfortably understand *what* we built, *why* it matters, and *how* it works without needing insider jargon.

- **Mandatory Dual-Layer Rule:** Every technical deep-dive section MUST be immediately followed by a concise **`> In Plain English` (Layman's Summary)** callout translating the mechanism into everyday engineering terms / analogies.
- **Required 4-Section Arc:**
  1. **The Problem & Motivation** — The real operational pain, bottleneck, or failure mode that triggered the work.
  2. **The Implementation** — Concrete architectural walkthrough (code structure, key APIs/data flows, Mermaid diagram) + immediate **In Plain English** summary.
  3. **How It Solves the Problem (With Evidence)** — Real before/after numbers (latencies, token reductions, test counts, benchmark scores, cost/uptime impact) + immediate **In Plain English** takeaway.
  4. **Retro: What We Learned** — Honest lessons learned, surprises, dead ends we walked back, and principles we're carrying forward.

#### Initial Blog Post Slate (Today's Major Shipped Projects)
- **`Blog-01-Session-Scan-Meltdown-and-Resilience`** — *From 13 Seconds to 70ms: Fixing WolfeDen's Session-Scan Meltdown, Ngrok 502s & Live Reconnect Resilience* (`2338c72`, `5e164d3`, `9095ba9`)
- **`Blog-02-Token-Frugal-Tooling`** — *Cutting Context Bloat by ~96%: `source-index` and `codeexec` for Frontier & Local Models* (`ce41189`)
- **`Blog-03-Project-Packs-Bridge-and-Den-Lead`** — *Running AI Swarms Like Autonomous Business Units: Project Packs, `#bridge`, and the Level 4 Den Lead* (`fa00048`, `aef25c1`, `04484ad`)
- **`Blog-04-Live-Thread-Councils`** — *Killing Ghost-Clone Token Burn: Read-Only Multi-Alpha Councils & Live `@mention` Routing* (`6559a83`)
- **`Blog-05-Zero-Token-Coordination-and-Terminal`** — *Zero-Token Agent Coordination: Warm Messaging, `notify_when_idle`, Shared Terminal & Graceful Self-Restart* (`4263221`, `b27caeb`, `cc6b6e1`)
- **`Blog-06-Local-Qwen4-Harness-Flywheel`** — *Making a $0 Local GPU Punch Above Its Weight: Basalt + Qwen4, Retiring Ollama, Pup Hardening & the `/retro` Flywheel* (`feb8ebf`, `d65c973`, `8a2d006`)
- **`Blog-07-Pre-Release-Benchmarks-and-Sandbox-Purity`** — *Gating Releases with Evidence: Dual-Tier Benchmarks (`CoderEval` + `FrontierHarness`) & Hermetic Test Purity* (`94731e7`, `bb0b0d7`)
- **`Blog-08-Beads-DAG-and-Health-Cockpit`** — *Retiring Trello for Git-Native Task Graphs: Beads (`bd`) & the Visual Health Cockpit* (`5d11c7c` + Phase 2 once landed)
- **`Blog-09-Pup-Linking-Sidebar-Hygiene-and-Live-Focus`** — *First-Class Workers: `howl` Transcript Linking, Cascade-Archive Sidebar Hygiene & Live Focus Parity* (`871c979`, `4e3d2f6`, `71313e5`)

---

## 6. Graphics & Visual Assets Checklist

- All diagrams should use **GitHub-supported Mermaid** (`flowchart`, `sequenceDiagram`, `stateDiagram-v2`) or clean, versioned **SVG/PNG graphics** stored under `docs/wiki/assets/` (tested in both GitHub Light and Dark themes).
- Required core visuals:
  1. **3-Tier Pack Org Chart** (Human CEO → Den Lead → Project Packs → Alpha → Betas → Pups).
  2. **Business-Unit Isolation & `#bridge` Diagram** (two fenced Project Packs exchanging async `#inbox` memos + Tier 1/2/3 gate).
  3. **Near-100% Uptime / Cost Stack Visual** (Frontier Alpha/Beta + $0 Local RTX 5090 Qwen4 Pups + Automatic Pack Failover flow).
  4. **Context Sweet Spot & Shift Rotation Visual** (0% → 45–55% handoff → fresh shift + Recall archive).
  5. **Annotated WolfeDen UI Screenshots** (sanitized — **zero live tokens, private URLs, private repo secrets, or personal credentials**).
  6. **Harness Architecture System Diagram** (for the Advanced section).

---

## 7. Security & Public-Publish Gate

Because `dion-hagan/wolfepack` is a **PUBLIC** repository:
- **Mandatory sanitization pass** before publishing: verify zero API keys, live ngrok URLs, private customer/AcmeApp secrets, local bearer tokens, or private personal data appear in any markdown page or screenshot.
- **Neutral Opus 5.5 review gate (CEO-required):** Before publishing the Wiki + Engineering Blog, run an independent, read-only **Claude Opus 5.5 (`claude-opus`)** reviewer over all Wiki pages, Blog posts, and Phase 1 doc updates (verifying factual accuracy, readability for both newcomers and senior SWEs, tone, Mermaid/SVG integrity, and zero secret/private-data leaks) and address all must-fixes.
- **CEO sign-off before pushing to `dion-hagan/wolfepack.wiki.git`:** draft in-repo (`docs/` + `docs/wiki/`) via normal PR/review flow, pass the neutral Opus 5.5 review, then get Dion's green light before publishing to the live public GitHub Wiki.

---

## 8. Acceptance Criteria

- [ ] Phase 1: `README.md`, `docs/*.md`, and `packages/wolfeden/guide.html` audited and 100% accurate against current `main` (zero stale Ollama references; all recent harness milestones covered).
- [ ] Phase 2: All 9 Wiki pages + `_Sidebar.md` + `_Footer.md` + graphics drafted under `docs/wiki/`.
- [ ] Phase 2 (Blog): `Blog` index + engineering blog posts for today's major shipped projects drafted, each containing Problem/Motivation, Implementation, Evidence, and Retro, with an **In Plain English** summary after every technical deep dive.
- [ ] General-audience readability check: a newcomer who only knows standard AI chat can follow Pages 1–8 smoothly with analogies and graphics; technical deep dive lives cleanly in `Harness-Architecture`.
- [ ] Both flagship themes (Projects as standalone business units + Near-100% uptime at low cost via Qwen4 + Pack Failover) are prominently featured and visually illustrated.
- [ ] Public-repo sanitization check passed (0 secrets/private info).
- [ ] Published to `https://github.com/dion-hagan/wolfepack/wiki` after CEO approval and visually verified on GitHub in light & dark modes.
