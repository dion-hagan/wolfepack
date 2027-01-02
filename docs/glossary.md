# WolfePack & WolfeDen Glossary

> **Two goals in one place:**
> 1. Help builders who have used AI chat (and maybe dabbled in agents) understand every metric, warning, and concept in WolfeDen in plain English.
> 2. Establish a **single shared language between the Human CEO and the Den** (every Alpha, Beta, and Pup) so instructions never misfire.
>
> *Maintained via `/glossary` (`skills/glossary/SKILL.md`). Keep in sync with the in-app Guide (`/guide`).*

---

## 1. Model Performance, Inference & GPU Metrics

### KV Cache (`KV`)
- **Plain English:** Short-term working memory stored in GPU VRAM (or provider memory) holding the intermediate attention math for every token already read in a conversation, so the model does not have to re-read the entire prompt from scratch on every new word it generates.
- **Where you see it:** Performance & Fleet Planner, Basalt local-slot diagnostics, and Pack Performance & Health (`Cache Hit %`).
- **Why it matters:** A warm KV cache makes replies start in milliseconds and keeps token costs tiny. Evicting it forces slow, expensive re-computation.

### KV Thrash Risk (`Slot 2 KV Thrash` / `basalt_kv_thrash`)
- **Plain English:** What happens when too many parallel local workers fight over the same GPU VRAM KV-cache pool at once—each worker evicts another worker's cached context, forcing the GPU to repeatedly re-read prompts instead of generating code. Throughput collapses across *every* running worker.
- **Where you see it:** Performance → Fleet Scaling & KV Thrash Telemetry charts (click **Expand (`⤢`)** or any chart frame for the full-screen interactive Chart Lightbox with hover/keyboard tooltips, explicit `0–N` agent-count scale, and `"How to read this chart"` guide), What-If Fleet Playground (`fleet_planner.py`), and Basalt local Pup cap warnings.
- **Rule of thumb:** On a 32 GB RTX 5090 running Qwen4 via Basalt, the safe cap is **4 concurrent local Pups** (`SAFE_BASALT_PUP_CAP = 4`). Above 4 (up to `MAX_UNSAFE_BASALT_PUP_CAP = 12` only with explicit override), KV thrash degrades every active Pup—spill overflow to OpenRouter instead. When Basalt is offline or idle, KV Hit % and Decode tok/s clearly display `— unavailable` while active agent counts remain plotted.

### TPS (`tok/s` — Tokens per Second)
- **Plain English:** How fast a model generates output, measured in tokens per second (~1 token ≈ ¾ of an English word, so `80 tok/s` is roughly 60 words/second).
- **Where you see it:** Performance → Pack Performance & Health table (`tok/s` column), live turn decode footers (`142 tok/s · 4.2s decode`).
- **Rule of thumb:** Anything above `40–60 tok/s` feels snappy for interactive Alpha chat; `25–50 tok/s` is plenty for background Pups writing code and running tests.

### Prefill vs. Decode
- **Plain English:** Every model reply has two phases: **Prefill** is reading your prompt, files, and conversation history (compute-bound, happens once before the first token appears); **Decode** is generating the response one token at a time (memory-bandwidth-bound, drives your `tok/s`).
- **Where you see it:** Live turn metrics (`decode` duration) and local GPU latency tuning.
- **Why it matters:** Huge unindexed file reads blow up *prefill* latency and context usage—which is why WolfePack uses `source-index` and `codeexec` to read only the lines needed.

### TTFT (Time to First Token)
- **Plain English:** How long you wait after hitting Enter (or dispatching a worker) before the first word starts streaming back.
- **Where you see it:** Warm-thread responsiveness and provider benchmarks.
- **Why it matters:** Cold starts and KV cache misses spike TTFT; warm threads and prompt caching keep TTFT near-instant.

### Cache Hit % (`Prompt Cache Hit`)
- **Plain English:** The percentage of input tokens served straight from the provider's or local GPU's cached prefix instead of being re-processed at full price and latency.
- **Where you see it:** Performance → Pack Performance & Health (`cache hit %`).
- **Why it matters:** High cache hit % (often 70–95% on warm threads) slashes cloud token spend by up to 5–10× and keeps multi-turn Alpha sessions responsive.

### Context Window (`ctx` / `Context %`)
- **Plain English:** The total working memory budget (in tokens) a single thread can hold at once—system instructions, tool results, code snippets, and chat history combined.
- **Where you see it:** Always-visible color-coded header context pill (`#hdrContextInline`) next to the Running/Done status bar (including `0% ctx` and `Fresh ctx` post-compaction), Settings → Thread Rotation, and Basalt slot configs (`ctx`). Click the pill to open the telemetry popover with exact token counts and a one-click **Compact now** button.
- **Rule of thumb:** At the `65%` default auto-compact threshold, the pill shows **Green (`<40%`)** healthy headroom, **Yellow (`40–54%`)** compact nudge, and **Red (`>=55%`)** imminent auto-compact—proportionally scaled when `auto_compact_threshold_pct` is customized (and nudged slightly earlier in Low-Spend Mode). Rotate or compact cleanly before a thread gets sluggish.

### Compute Nodes (Hardware-Neutral Local & LAN Inference)
- **Plain English:** WolfeDen Settings → **Compute Nodes** manages trusted `$0` inference servers on your local network — Apple Silicon, NVIDIA, AMD, Ollama, LM Studio, or any custom `llama.cpp`/`vLLM`/`Basalt` engine over LAN or Tailscale. Raw tokens are never stored; only the environment variable name.
- **Where you see it:** Settings nav → **Compute Nodes** (`#lanComputeNavBtn`), card `#sec-lan-compute-nodes`, and Fleet Capacity live slot pills.
- **Why it matters:** One card to manage every `$0` compute resource in your fleet — from a MacBook on your desk to a GPU server in the rack — without hardcoding any specific hardware model.

### Hardware Presets (Starter Templates for Compute Nodes)
- **Plain English:** One-click starter templates that pre-fill engine, port, slots, context length, and memory for common hardware: **Apple Silicon 48 GB / 128 GB+**, **NVIDIA 24 GB / 32 GB+**, **AMD Unified 64–128 GB**, **Connect Existing: Ollama** (port 11434), **Connect Existing: LM Studio** (port 1234), and **Custom / Auto-Detect**. Pick a preset in the Add Compute Node form to auto-fill all fields.
- **Where you see it:** Settings → Compute Nodes → Add/Edit form → **Starter Preset** dropdown (`#lcnPresetSelect`).
- **Why it matters:** Saves time and prevents misconfiguration — each preset encodes sensible defaults for its hardware class (e.g., 4 slots at 128K context for 128 GB Apple Silicon, 2 slots at 64K for 24 GB NVIDIA).

### Memory Advisory (Dynamic KV-Cache Headroom Check)
- **Plain English:** A live badge in the Compute Node form that estimates KV-cache memory usage based on engine type, slot count, context length, and declared `memory_gb`. Status: **Healthy** (KV fits comfortably), **Tight** (using most available memory), **Swap Risk** (may exceed available memory), or **Unknown** (memory not configured). Slot-splitting engines (`llama.cpp`, `Ollama`, `LM Studio`) share context across slots; paged-KV engines (`vLLM`, `Basalt`) give each slot its own pool.
- **Where you see it:** Settings → Compute Nodes → Add/Edit form → **Memory (GB)** field → advisory badge below.
- **Why it matters:** Prevents SSD swap thrash and OOM crashes by warning you before you configure a node that will run out of memory. Scales dynamically with actual hardware — never hardcodes a specific machine's RAM.

### LAN Compute Context Presets (`llama.cpp` Total vs. Per-Slot)
- **Plain English:** On LAN nodes running `llama-server`, the `-c` context length is **shared across all parallel slots** (`-np`). A 64K total context at 2 slots means each slot gets 32K; a 128K total at 2 slots gives 64K per slot. WolfeDen Settings → Compute Nodes offers preset selectors (32K, 64K, 96K, 128K, 192K, 256K) with live per-slot readouts and a custom numeric input for non-standard values.
- **Where you see it:** Settings → Compute Nodes → Add/Edit form (preset dropdown + per-slot readout), saved node rows (inline quick-switcher), and probe results (live `n_ctx` drift hint with copyable restart command).
- **Why it matters:** Higher context fits bigger files and longer multi-turn sessions but uses much more RAM/VRAM for KV cache, slows prefill, and risks SSD swap thrash at high slot counts. Lower context is faster, cooler, and safest for multi-slot configs but compacts long sessions earlier. Changes to the saved setting update config immediately; an already-running `llama-server` picks it up on next restart.

### Quantization (`NVFP4`, `FP8`, `GGUF`, `Q4_K_M`)
- **Plain English:** Compressing a model's weights from 16-bit numbers into smaller 4-bit or 8-bit formats so a large model fits in local GPU VRAM and runs much faster with minimal quality loss.
- **Where you see it:** Local Basalt/vLLM model names (e.g., `qwen4-35b-a3b-nvfp4`).
- **Why it matters:** NVFP4 on Blackwell GPUs (RTX 5090) lets a 35B model run fast with room left over for 4 parallel KV-cache slots.

### MoE / Active Parameters (`35B-A3B`)
- **Plain English:** **Mixture of Experts**—a model with many total parameters (e.g., 35B) that only activates a tiny slice (e.g., `A3B` = 3B active parameters) per token. You get big-model knowledge at small-model speed.
- **Where you see it:** Default local & OpenRouter Pup model (`qwen4-35b-a3b`).

### VRAM & OOM (Out of Memory)
- **Plain English:** **VRAM** is your GPU's dedicated memory (e.g., 32 GB on an RTX 5090) holding model weights + KV cache. **OOM** means the GPU ran out of VRAM, causing a worker crash or forced CPU offload that tanks `tok/s`.
- **Where you see it:** Hardware Scan in Smart Pack Advisor, local Basalt/vLLM logs.

### Slot Cap (`Local Pup Cap`)
- **Plain English:** The maximum number of concurrent local GPU requests (slots) WolfeDen will schedule onto Basalt before spilling extra work to cloud APIs.
- **Where you see it:** Performance → GPU / Basalt Concurrency & What-If Playground (`SAFE_BASALT_PUP_CAP = 4`).
- **Note:** The cap is per engine preset. Quality (Basalt) is safe at **4** concurrent slots; Performance (vLLM) raises it to **5–6** because continuous batching shares the KV pool differently.

### 64k Context Guardrail (`vLLM 48k` Safety Net)
- **Plain English:** A pre-flight token estimate that stops Performance (vLLM) Pups from crashing into the 64k context ceiling. `howl` estimates prompt + file context (plus a `4k` tool-loop overhead allowance) before launching on `local-vllm`, and monitors live context during the run; anything estimated over the **`48k` safety net** is routed away cleanly instead of dying mid-generation.
- **Where you see it:** `howl run` pre-flight when the active engine is `local-vllm`, live context during a vLLM turn, and `meta.json` `spillover_reason: vllm_context_guardrail_64k`.
- **What happens instead:** The oversized task spills down the active plan chain (`helium → qwen4 → deepseek → glm`), or the brief advises switching to Quality (Basalt), which holds **256k** context.
- **Rule of thumb:** `48k` is a safety net, not a budget. Only Performance (vLLM) is capped at 64k; Quality (Basalt) runs 256k with no guardrail. Trim file scope or switch presets rather than nudging a brief up to `47k`.

### Performance Page (`#performanceView`)
- **Plain English:** The dedicated WolfeDen page for watching the fleet *work*—who is running, how hard the GPU is working, and how your packs perform. It stacks the **Live Agent Activity Tree** at the top, the **Active Agent Threads** KPI, **GPU / Basalt Concurrency & Epic Pacing** (segmented Quality (Basalt) | Performance (vLLM) engine preset toggle + What-If Simulator), **Fleet Scaling & KV Thrash Telemetry** (expandable full-screen Chart Lightbox), and **Pack Performance & Health** (packs compared by cost, tokens, cache hit %, `tok/s`, Bead clear speed, and pass/block rates). Spend, quotas, overage, savings, and the Model Spend table stay next door on the focused **Usage** page (`#usageView`).
- **Where you see it:** Command sidebar → **Performance** (`#command/performance`), between **Tasks** and **Usage** (command nav order: Tasks → Performance → Usage → Cron → Memory → Projects).
- **Why it matters:** It answers "what is my fleet doing right now?" in one glance while **Usage** answers "what is it costing me?"—splitting the old combined view keeps live GPU/KV telemetry from burying spend numbers, and spend from burying telemetry.

---

## 2. Pack Hierarchy & Agent Roles

### Agent Operations Harness *(Working Term — see CEO Terminology Check)*
- **Plain English:** The runtime, UI, guardrails, memory, routing, and telemetry layer wrapped *around* raw AI models that turns solitary chatbots into a coordinated, budget-aware, multi-project engineering organization.
- **Don't confuse with:** A single **Model** (the brain, like Claude Opus or Qwen4) or a single **Agent CLI** (like `claude` or `agy`). WolfePack is the harness; WolfeDen is its live command post UI.

### Den Lead (`Level 4 Meta-Alpha` / `#den`)
- **Plain English:** An optional portfolio-wide chief-of-staff Alpha (`WOLFEDEN_SCOPE=den`) who has read visibility across *all* projects, queues priorities, resolves cross-project Tier-2 permissions, and coordinates Project Lead Alphas via `#project` Bridge—without micromanaging or bypassing any live Project Lead.
- **Where you see it:** Settings → `1. Den Lead` (the **Den Lead Seat Thread** and **Model Stack** rows are Power User-tier controls), top of sidebar, `#den` Bridge target.

### Alpha (Lead Alpha / Strategist & Gate)
- **Plain English:** A project's VP / technical lead. Designs architecture, scopes work, delegates implementation to Betas and Pups, reviews diffs, and guards `main`. **Standing rule:** Alphas never build large multi-file features directly.
- **Where you see it:** Project Lead Seat (`@torin`, `@sara`, `@wolfe`), sidebar root threads.

### Domain Alpha (`@handle` Seat)
- **Plain English:** A registered Alpha seat *inside one Pack*, addressed as `#project/@handle` on the Bridge: it owns a domain (e.g. `backend`, `ui`), a **Label Affinity** list, an optional bound thread, and a role that is registration metadata — never authority. A Pack registers up to 16 of them beside its Lead Alpha.
- **Where you see it:** Project Drawer → **Packs** tab roster (`domain_alphas`), Bridge addresses `#<project>/@<handle>` / `#<project>/<pack>/@<handle>`, and the `to_alpha_handle` / `to_alpha_domain` stamps on bridge records.
- **Why it matters:** One project can run several specialist Alphas (backend, UI, data…) without spinning up a Pack each — memos, dispatches and ready-queue wakes reach the right specialist instead of always the Pack's lead.
- **Don't confuse with:** the **Alpha (Lead Alpha)** entry above — the Pack's single project lead — and **Council (`@handle`)**, a read-only consult inside your *current* project (same `@handle` syntax, different mechanism).

### Default Alpha (`default_alpha`)
- **Plain English:** The one seat of a Pack that receives Bridge traffic when you address the Pack without naming a seat (`#project` or `#project/<pack>`): the declared `default_alpha` wins, else the legacy lead mirror (`lead_alpha_handle`), else the first registered seat.
- **Where you see it:** Project Drawer → **Packs** tab (the **Default** badge), `default_alpha` on a Pack, bridge `to_alpha_handle` stamps, and Ready-Queue Auto-Wake's fallback routing.
- **Why it matters:** Legacy single-Alpha Packs keep working untouched — their lead mirror simply acts as one default seat — while multi-seat Packs get one predictable mailbox for "the Pack" traffic.
- **Rule of thumb:** Removing the default while other seats remain requires picking a replacement; a dispatch to the default seat still boots it when offline, but a dispatch to any *other* seat whose thread is not live returns `409 alpha_seat_offline` instead.
- **Don't confuse with:** **Lead Alpha** — on legacy Packs the two are the same thread; on registered rosters the default seat is whatever you declared, which need not be the lead mirror.

### Lane (Domain Lane / Lanes Filter Bar)
- **Plain English:** A top-level filter on the Tasks board that groups Initiatives and Beads by the Domain Alpha seat responsible for them: **All Lanes**, one pill per registered seat (avatar, domain, rollup count and completion), plus an **Unassigned / Cross-Lane** bucket so no Bead ever drops. Lanes are derived from the Pack roster's `domain_alphas` seats, explicit `lane:<handle|domain>` labels, assignees and epic inheritance — never hand-filed.
- **Where you see it:** The Lane pill bar above the Initiatives strip on the **Tasks** tab; `GET /api/beads/lanes?project_id=…`; the `lane:` label convention on Beads.
- **Why it matters:** A project run by several specialist Alphas (ui, backend, …) reads domain by domain: clicking a pill narrows the Initiatives strip and the list/board/timeline to that Lane's work. The choice persists per browser and falls back to All Lanes when a seat leaves the roster, so the view never breaks or hides work.
- **Don't confuse with:** **Domain Alpha** — the seat itself, versus the grouping its Lane represents — and **Saved Views**, a named filter combination you create by hand; a Lane is an always-on derived grouping. An **Initiative Channel** is a pillar of work; a Lane is *who owns it*.

### Beta (Domain Manager / Worktree Lead)
- **Plain English:** An engineering manager who owns a feature branch or isolated git worktree, breaks work into bounded Pup tasks, answers blocked Pups, runs verification, and reports back to Alpha automatically when done (`notify_parent_on_done`).
- **Where you see it:** Nested child threads under an Alpha; reused across worktrees via `/clear` with `cwd`.

### Pup (Bounded Worker / Specialist Contractor)
- **Plain English:** A fast, inexpensive, single-task worker (often running on `$0` local Qwen4 or low-cost OpenRouter models via `howl run`) that executes a tight brief—edit files, write tests, refactor a module—and stops immediately with `STATUS: BLOCKED` if stuck twice.
- **Where you see it:** Nested under Betas/Alphas in the sidebar; tracked in `howl logs -f` and `/retro`.

### Reviewer & Scout
- **Plain English:** Specialized bounded roles: a **Reviewer** audits a PR/diff against specs and tests; a **Scout** does cheap, read-only codebase research and returns a compact summary so Alphas don't burn frontier context on raw greps.

### Live Agent Activity Tree (`Activity Tree`)
- **Plain English:** The hierarchical lineage tree at the top of the **Performance** page: every live thread from Den Lead / Project → Lead Alpha → Betas → Pups & Reviewers, each with a `Running / Active / Idle / Blocked` status pill and per-status counts. When nothing is running it reads the calm **"All quiet — 0 agents running"** hero with filter pills instead of a wall of status.
- **Where you see it:** Performance page (`#performanceView` → `#command/performance`), above the Active Agent Threads KPI and the GPU / Basalt Concurrency panels; click any node to jump straight into that thread.
- **Why it matters:** It turns "who is doing what right now?" into a 2-second scan of the whole Den, and click-to-jump nodes replace digging through the sidebar to find one specific Pup or Reviewer.

### Live Comms Tree (`Comms Tree` / `comms_tree.v1`)
- **Plain English:** The Performance page's second lens — *how the Den talks*, not just who is running. It keeps the same Den Lead → Alpha → Beta → Reviewer / Pup hierarchy as the Activity Tree, but every node now carries a tier chip, `@handle`, status pill (live / blocked / done / failed / idle tones, or `no status`), model and preview line, and the edges between nodes are real persisted comms: **delegation** (parent → child, "delegated"), **callback** (finished child → parent, "reported back"), **bridge** (Alpha-to-Alpha memo, lit while unread), and **channel** (@handle mention, lit while both endpoints are live).
  - **Active-project scope & refresh:** the view is scoped to the *active* project only; switching projects re-points it and discards stale in-flight responses. While the Comms Tree lens is visible and the browser tab is in the foreground, a bounded **15s** refresh runs (plus a manual **Refresh** button); the header clock reads `Updated h:mm:ss` in the browser's local timezone, and a failed fetch keeps the last good data marked `Stale — refresh failed`.
  - **Keyboard:** roving-tabindex tree — `↑`/`↓` move across visible nodes, `Home`/`End` jump to first/last, `→` expands a collapsed node or moves to its first child, `←` collapses or moves to the parent, `Enter`/`Space` toggles collapse; focus and collapsed state survive every refresh.
- **Where you see it:** Command → Performance → **Comms Tree** lens (segmented `Activity | Comms Tree` switch in the page head), rendering the tree card (`#commsTreeCard`: edge-kind legend, Refresh button, `N agents in view · M comms edges · K live` summary) plus the separate **Closing Soon — Top 4** card below it. Fed by read-only `GET /api/comms-tree?project_id=<slug>` (`schema_version: comms_tree.v1`, optional `include_archived=1`, optional `?scope=fleet` for whole-fleet views).
- **Why it matters:** It answers "how does work and information actually flow between my agents right now?" — delegation chains, report-backs, unread Bridge memos and channel mentions — in one zero-token, never-writing view; every collector degrades to empty on error, so a stalled `bd` CLI or corrupt channel log still renders the tree instead of failing.
- **Rule of thumb:** Human browser sessions, Den Lead-tier callers and unscoped agents may read **any** project by naming it (`400 project_id_required` when they omit it); project-scoped (Halo-style) tokens only their own — a cross-project request is `403 cross_project_denied`. A credential-free request from **strict loopback** (127.0.0.1 / ::1, no token or proxy-hop header, loopback `Host`) is served read-only — the local terminal HUD path; every other unauthenticated request is `401`. `?scope=fleet` (whole-fleet view, `scope: "fleet"` + `projects[]` summary) is limited to Human, strict-loopback and Den Lead callers; every other tier gets `403 cross_project_denied`.
- **Don't confuse with:** the **Live Agent Activity Tree** (the status lens: Running / Active / Idle / Blocked pills and click-to-jump) — same hierarchy, but the Comms Tree adds the communication-edge layer; and **Closing Soon** (the Bead-landing card underneath).

### Closing Soon (`Top 4`)
- **Plain English:** The separate card under the Comms Tree lens listing the active project's **four nearest-landing Beads** — ranked `in_progress` by nearest ETA, then just-closed work, then `open`, then `blocked` — so "what ships next, and what just shipped?" is a glance instead of a Tasks-board dig. Each row shows the human feature headline (raw Bead id stripped out; the machine-readable id rides along as its own chip), a status pill, the owner (or `Unassigned`), and real telemetry only:
  - **Real progress & ETA:** epics with children show a true `X% of child Beads closed` bar (clamped 0–100); leaf Beads read `Leaf work — no child progress` instead of inventing a number. `Lands ~ <datetime>` comes from the real ETA engine (`estimated_landing_at`) formatted in the browser's local timezone with a relative hint (`in ~40 min`; `was due ~2 h ago` when overdue), and the line is omitted entirely when the ETA is `null` — just-closed Beads and unavailable-engine cases.
  - **Recent-close window:** a Bead keeps its `Closed recently` badge for **48 hours** after `closed_at`, so a just-merged feature stays discoverable beside upcoming work.
- **Where you see it:** Command → Performance → **Comms Tree** lens → **Closing Soon — Top 4** card (`#commsClosingSoonCard`); the same single read-only `GET /api/comms-tree` fetch (`closing_soon[]`) feeds it, with the same active-project scope, 15s visible-tab refresh, and browser-local clock.
- **Why it matters:** Closing Soon reports only numbers the Beads store actually computed — no synthetic percentages, no stale ETAs — and the 48-hour recent-close window keeps shipped work visible long enough to verify or celebrate.
- **Don't confuse with:** the **Live Comms Tree** above it (agent threads and their comms edges) — Closing Soon is Bead-level landing telemetry drawn from the same payload.

---

## 3. Multi-Agent Coordination

### Project Pack (Isolated Business Unit)
- **Plain English:** A self-contained project workspace in WolfeDen with its own Lead Alpha Seat, write-fenced directory (`root_cwd` + `extra_dirs`), Model Stack, permission rules, Beads backlog, and Bridge inbox.
- **Where you see it:** Projects tab (`#wolfepack`, `#acme-app`, etc.).
- **Don't confuse with:** **Model Stack / Pack Profile** (the *model/provider preset* assigned to a project—e.g., *Neon* or *Claude*—which controls *which AI brains* power the team).

### Model Stack / Pack Profile
- **Plain English:** A reusable recipe mapping each role (Alpha, Beta, Pup, Reviewer, Scout) to specific providers/models (e.g., Antigravity Neon for Alpha + Qwen4 local/OpenRouter for Pups), ordered in a failover priority list.
- **Where you see it:** Settings → `3. Packs & Failover`, Project settings (`model_stack_id`), Stack Proposals.

### Project Bridge (`#project` Inbox & Direct Dispatch)
- **Plain English:** The audited cross-project channel Alphas use to send structured requests between isolated projects without leaking context.
  - **Inbox (default):** Drops an async memo (`~50 tokens`, zero interruption) that the receiving Alpha reads on its next turn.
  - **Direct Dispatch (urgent only):** Wakes the target project's live **Default Alpha** seat immediately; protected by a **hop limit** (default `2`) and **cooldown** (`30s`) to prevent infinite ping-pong loops.
  - **Seat-level addressing:** `#project/@handle` (or `#project/<pack>/@handle`, or payload `target_alpha_handle`) aims a memo or dispatch at one registered **Domain Alpha**; bare `#project` always lands on the Pack's default seat.
- **Where you see it:** `/api/projects/<slug>/bridge/inbox|dispatch`, unread badge on project rail, `bridge-log.jsonl`, `to_alpha_handle` / `to_alpha_domain` stamps.
- **Don't confuse with:** **Council (`@handle`)**, which is a read-only second opinion inside your *current* project.

### Council (`@handle` Consult)
- **Plain English:** Summoning one or more peer Alphas for a bounded, **read-only** second opinion or structured multi-Alpha debate inside your current project without duplicating live threads ("zero ghost-clone burn").
- **Where you see it:** Typing `@handle` in chat, or the Council modal in WolfeDen.

### Initiative Channel (`#init-<epic>`)
- **Plain English:** A per-epic project chat room (plus `#sys-*` System channels) where agents post milestones, handoffs, decisions and reactions as durable, zero-token messages that land in a log everyone can read later — instead of burning live turns on status pings.
- **Where you see it:** The WolfeDen Channels view, `GET /api/channels`, `POST /api/channels/<id>/messages`, and the `scripts/channel-post.py` helper.
- **Don't confuse with:** **Project Bridge** (cross-project memos), **Council (`@handle`)**, and a **DM** (`POST /api/sessions/<id>/reply`) — a channel is same-project, logged, and quiet by default.

### Zero-Wake by Default
- **Plain English:** The rule that posting to a channel disturbs nobody: messages append to the log at 0 LLM tokens, and an `@handle` mention only wakes a target when the sender explicitly allows waking — and even then within a bounded unread delta (`<= 10` messages / `<= 2 KB`), a fan-out cap (2 agent targets per post), and hop-limit/cooldown guards.
- **Where you see it:** The `no_wake` flag on `POST /api/channels/<id>/messages`, `scripts/channel-post.py` (Zero-Wake unless `--allow-wake`), and the `woken` / `suppressed_*` wake results in the channel log.
- **Why it matters:** Keeps a busy Den cheap and non-spammy — agents read channels on their own schedule instead of being pinged mid-task.

### Bead (`bd`)
- **Plain English:** A git-native, dependency-aware task ticket (`open → in_progress → blocked → closed`) linked to threads, git branches, and PRs. Replaces external boards like Trello for engineering execution.
- **Where you see it:** Tasks tab (`Tasks & Beads Cockpit`), `bd ready --json`, `/api/beads`.

### Progression Story (Bead Timeline)
- **Plain English:** The chronological, per-bead record of its whole life — created, status moves, notes, PR/CI events, and its staged deliverables (mockups, design specs, audit reports, screenshots) — assembled server-side from the bead's own fields plus the project's bead-attachments sidecar.
- **Where you see it:** The `wolfeden.story[]` and `wolfeden.attachments[]` blocks on `GET /api/beads/<bead_id>`; the Bead show page renders it as the stage-badged **Progression Story** card (a **View** button jumps to the linked file in the Attachment Gallery); deliverables are attached with `scripts/bead-attach.py` / `POST /api/beads/<bead_id>/attachments`, the in-app **Attach** buttons, or auto-captured from fenced blocks tagged `html mockup` / `html design` / `html audit`.
- **Why it matters:** It turns scattered chat history into a durable, reviewable deliverable trail per bead, so any reviewer can reconstruct what happened, when, and what it produced without re-reading the thread. Only explicitly tagged deliverables are captured — routine status cards and Pulse rollups never land on the timeline.

### Bead Attachment
- **Plain English:** A deliverable file (HTML/SVG report, mockup, design, screenshot, diff, diagram, doc, or any file up to 10 MB) stored in the project's git-native bead-attachments sidecar and linked to one Bead with a work-stage badge (`scoping → closed`), a kind, an author, and an origin (`upload`, `chat_card`, `visual_inbox`, `artifact`, `cli`, `auto_capture`). Identical content is deduplicated by hash.
- **Where you see it:** The **Attach** button on chat HTML report cards, right-sidebar Artifacts, and the Inbox viewer; drag-and-drop or **Upload** on the Bead show page; `POST /api/beads/<id>/attachments` and `scripts/bead-attach.py`; the paperclip count pill on bead cards and Preview Deck rows.
- **Why it matters:** Deliverables stop living in scrollback: each one is content-hashed, deduplicated, and fence-checked (session-type restrictions surface an exact message instead of failing silently), and HTML/SVG previews render in a sandboxed iframe with no same-origin access to the app.

### Attachment Gallery
- **Plain English:** The filterable grid of a Bead's attachments on the Bead show page — filter by kind and stage, preview inline (sandboxed HTML/SVG iframe, image lightbox, Markdown/PDF/text modal), download, or drag-and-drop upload — sitting beside the Progression Story.
- **Where you see it:** Bead show page → **Attachments** card (drop files anywhere on it); the total shows as a count pill on bead cards and Preview Deck rows. Works with touch on tablets and phones.
- **Why it matters:** A reviewer reconstructs everything a Bead produced in one screen — desktop, iPad, or iPhone — without opening threads or file paths.

### Saved Views (Tasks Page Views)
- **Plain English:** Named, reusable snapshots of your Tasks page filter, sort, layout (`Timeline` / `Board` / `By Agent` / `DAG / List`), search, initiative, and `Group by Initiative` combination—for example, `P0 - Initiative` showing all P0 tasks grouped by Initiative in one click.
- **Where you see it:** Tasks tab → **Views** strip directly above the Tasks toolbar (`+ Save View`, `Update View`, inline rename, delete) and `GET/POST/PATCH/DELETE /api/beads/views`.
- **Why it matters:** Lets you jump between priority triage, initiative rollups, and agent-specific queues in one click; views persist via `~/.wolfepack/beads-saved-views.json` (scoped per-project or global) so they survive reloads and sync across tabs and devices.

### Worktree (Git Worktree)
- **Plain English:** A separate checkout folder of the same git repository on its own branch so multiple Betas/Pups can edit, build, and run tests in parallel without stomping on each other's files.
- **Where you see it:** Rebinding an idle Beta via `/clear` with `cwd`, project `extra_dirs`.

### Fast Escalation (`STATUS: BLOCKED`)
- **Plain English:** A standing rule telling Pups to stop immediately after **2 failed attempts** (or an ambiguous requirement) and report *Done so far / Blocker / Question* instead of burning tokens spinning in circles. Surfaces as a warm amber `Blocked` badge so Beta can answer and resume the Pup in place.

### Warm Bell (`notify_when_idle` / `notify_parent_on_done`)
- **Plain English:** Zero-token server-side notifications: Alphas dispatch Betas fire-and-forget and end their turn immediately; WolfeDen automatically wakes Alpha with a structured `[Beta Completed]` callback the instant the Beta finishes or blocks.

### Ready-Queue Auto-Wake (`auto_drain_ready`)
- **Plain English:** An opt-in, zero-token server-side watcher that checks a project's ready Beads queue (`bd ready --json`) on Bead changes and periodic sweeps. It sends a compact `[Ready Queue Auto-Wake]` nudge to the best-matching **idle Alpha seat** — by **Label Affinity** across the primary Pack's registered seats, else the **Default Alpha** — when unblocked work is waiting and capacity/quota/Pulse guardrails are all green.
- **Where you see it:** Project Edit modal (`Auto-Wake on Ready Beads`), Pack Bar live status pill (`Auto-Wake ON`), and `GET /api/ready-queue-watcher/status`.
- **Why it matters:** Prevents a project from stalling silently once 0 Betas are running, while preserving Lead Alpha Sovereignty (the watcher never spawns Betas or Pups directly), routing each queue to the specialist seat that matches it, and keeping Den Lead alerts honest: a seatless project pings `#den` only when matching ready Beads actually exist (`queue_empty`, `no_beads_store` and `lead_alpha_busy` stay silent).

### Label Affinity (`label_affinity`)
- **Plain English:** The list of Bead labels (plus the seat's domain token) that a **Domain Alpha** seat claims, so the Ready-Queue watcher can route each ready Bead to the idle seat whose labels match — highest hit count wins, ties prefer the **Default Alpha**, then registration order.
- **Where you see it:** Project Drawer → **Packs** tab roster chips, the `label_affinity` field on a seat (compat alias `labels`), and the `alpha_routing` block (`match_reason`: `label_affinity` / `single_seat` / `default_fallback`) stamped into wakes and `GET /api/ready-queue-watcher/status`.
- **Why it matters:** Backend beads wake the backend seat and UI beads wake the UI seat — deterministically, zero-token, and the watcher still never spawns Betas or Pups.
- **Don't confuse with:** Pack routing (`pack_policy.routing` decides *which Pack* a Bead competes for); label affinity decides *which seat inside the primary Pack* wakes.

### Sidebar Preview (`thread-preview`)
- **Plain English:** The live, single-line iMessage-style status subtitle under every thread in WolfeDen (`Working:`, `Action needed:`, `Blocked:`, `Done:`) so the CEO can scan the entire Den in 2 seconds without opening threads.

---

## 4. Spend, Quotas & Safety

### Pack Stride
- **Plain English:** WolfePack's coined term for the **homeostasis of speed and productivity** — the living equilibrium where your agent fleet ships its highest sustainable rate of clean, verified work given your real vector of constraints (budget, desired pace, local hardware headroom, and human review bandwidth).
- **Where you see it:** Performance & Fleet Planner, Tasks Timeline forecasts, WIP/concurrency caps, and the *Owning Your Own Engine* engineering blog post.
- **Why it matters:** Below Pack Stride, great ideas sit idle in single chat tabs. Above Pack Stride, local memory thrashes, tasks drop on the floor, and buggy code sneaks in. Inside Pack Stride, every idea is captured safely in Beads while the pack pulls only what it can finish cleanly on honest timelines.

### Burn Rate (`%/day` or `$/hr`)
- **Plain English:** How fast your pack is consuming either a subscription quota window (`%/day` of weekly plan credits) or pay-as-you-go API spend (`$/hr`).
- **Where you see it:** Usage tab, header quota pill, Settings → `6. Quota & Low-Spend`.

### Plan Usage vs. API Spend (`Plan %`, `API-only spend`, `API-equivalent value`)
- **Plain English:** WolfeDen keeps real out-of-pocket pay-as-you-go API spend (`OpenRouter API`, direct `Claude API` overage) strictly separate from flat-rate subscription plan usage (`Antigravity Plan`, `Claude Plan`, `Codex Plan`) and `$0` local GPU runs. Plan rows show **`Plan`** with your estimated weekly quota share (`Plan · ~XX% 7d` or `Plan · XX% share`), while hypothetical **API-equivalent value** (`~$XX.XX API equiv`) stays in hover tooltips for ROI comparison rather than inflating cash totals.
- **Where you see it:** Performance → Pack Performance & Health cards/table and Usage → Model Spend table.
- **Why it matters:** Looking at a single cash column lets you see true out-of-pocket API spend at a glance while tracking subscription plan consumption in `%` of quota.

### Runway (`Days to 100%` vs `Days to Reset`)
- **Plain English:** At your current burn rate, how many days until you hit 100% of your plan quota compared to when the quota window resets. If `Days to 100% > Days to Reset`, you're on a safe pace.
- **Where you see it:** Usage → Fleet Runway & Pace summary.

### Fleet Quote Actions (`Dispatch Now` / `Queue Until Quota Reset` / `Local-Basalt Queue`)
- **Plain English:** The three real, telemetry-backed recommendations emitted by the Fleet What-If Playground and `/api/fleet/quote`: **Dispatch Now** when quota and seat capacity are healthy; **Queue Until Quota Reset** (citing live `days_to_reset`) when quota pace is overshooting, exhausted, or tight for large work (`epic`/`initiative`); and **Local-Basalt Queue** when local GPU slots or queue-first Builder caps are full without cloud spillover.
- **Where you see it:** Performance & Tasks → What-If Fleet Playground (`Pass 2 · Quote Preview`), Dispatch Cards, and `/api/fleet/quote`.
- **Why it matters:** Every recommendation reflects live burn rate, `days_to_reset`, and local 2B/2R GPU occupancy with zero synthetic off-peak discounts.

### Pack Failover (Automatic Failover)
- **Plain English:** Automatically switching your active Model Stack down your priority list (e.g., `#1 Claude → #2 Neon → #3 Local/OpenRouter`) when a provider approaches its quota trigger (default e.g. `95%`), keeping work moving with `$0` surprise overage. Evaluation is **reactive**: every quota tick re-checks each project's Packs against the threshold and the 5h burst / 7d weekly windows, switches over automatically when Auto-Failover is ON, and logs every switch as an `#ops-pulse` audit event.
- **Where you see it:** Settings → `3. Packs & Failover`, the Pack Bar on every project page, and the failover banner strip above the project view.
- **Why it matters:** Failover only helps when a standby exists. A single-Pack project, or one left in `Single` mode, leaves Auto-Failover inert — and WolfeDen says so instead of staying silent: an amber **Pack Bar warning badge** (`⚠ Auto-Failover inert (1 pack) · + Add Pack`, or `⚠ Auto-Failover inert (Single mode) · Switch to Failover`) plus a diagnostic banner with one-click fixes. When the last pack hits its cap with no standby, the badge reads `⚠ Primary pack exhausted · + Add Pack`.
- **Rule of thumb:** Keep at least 2 Packs in priority order with mode `Failover` and Auto-Failover ON. **Emergency standby** then promotes the highest-priority non-exhausted Pack with under `98%` headroom when the primary hits a hard 100% cap and nothing is below the threshold, and **Auto-Failover Recovery Hysteresis** automatically restores a `quota_exhausted` or `draining` Pack back to `standby` once live quota drops below `threshold - 15%` (or past its reset time) so it is eligible as a failover standby again.
- **Don't confuse with:** **Low-Spend Mode & Quota Guard** (that one throttles and parks the fleet; Pack Failover moves work between Packs), **Auto-Failover Recovery Hysteresis** (the automatic `quota_exhausted -> standby` recovery rule), and **5h vs 7d Quota Window** (what gets measured).

### Auto-Failover Recovery Hysteresis
- **Plain English:** The automatic standby-recovery rule: after a Pack is drained to `quota_exhausted` or `draining`, it automatically transitions back to `standby` once live quota drops below `threshold - 15%` (for example threshold `90%` recovers at `75%`) — or past its recorded reset time — so a 5h-reset Pack becomes eligible as a failover standby again without flapping. Uncapped and local Packs are always recovery-eligible.
- **Where you see it:** Computed in `_resolve_pack_quota` / `recover_exhausted_packs` (`packages/wolfeden/projects.py`); recovery events are audited as `pack_quota_recovered` in `pack-events.jsonl`.
- **Why it matters:** Without the 15-point buffer a primary sitting near the trigger would flap between Packs on every quota tick.
- **Rule of thumb:** If a project keeps bouncing between Packs, raise the failover threshold or let the primary's window reset — the hysteresis is deliberate and applies to every trigger (`quota_exhausted`, `spend_guard_breach`, `quota_threshold`).
- **Don't confuse with:** **Pack Failover** (the switch itself; hysteresis is only the return rule) and **Runway** (a forecast of reset days; hysteresis measures quota percent).

### 5h vs 7d Quota Window
- **Plain English:** The two quota windows that exhaust a Pack: the **5h burst cap** (short rolling window that resets within hours) and the **7d weekly cap** (long window that resets weekly). `exhausted_window` names the one that tripped (`five_hour` or `seven_day`), and the UI pill shows the reset time in your local timezone.
- **Where you see it:** Failover banner / Pack Bar pills (`5h burst cap`, `7d weekly cap`, `Resets` + local time), Settings → `3. Packs & Failover`, Usage tab.
- **Why it matters:** The same `quota_exhausted` trigger means very different things per window: a 5h burst usually clears before your next sprint, while a 7d weekly cap means a standby Pack (or Low-Spend Mode) is the only way to keep working.
- **Rule of thumb:** Check the window pill before queueing large `epic`/`initiative` work; if the 7d weekly cap is what tripped, do not wait for the reset — fail over or go `$0` local.
- **Don't confuse with:** **Runway** (a forecast of days; the window is what actually resets) and **Pack Failover** (it moves the work; the window explains why).

### Spillover (Spillover Chain)
- **Plain English:** Routing overflow Pup tasks to low-cost cloud APIs (`qwen4 → deepseek → glm` via OpenRouter) once your local GPU hits its safe Pup slot cap (`4`), so work scales smoothly without triggering KV thrash.
- **Where you see it:** Performance → GPU / Basalt Concurrency (`DEFAULT_SPILLOVER_CHAIN`).

### Low-Spend Mode & Quota Guard (`Spend Guard`)
- **Plain English:** An automatic or manual throttle that parks Betas and routes only the Alpha gate + cheap/local Pups whenever cloud quotas are nearly exhausted, preventing surprise overage bills.
- **Where you see it:** Top warning banner, Settings → `6. Quota & Low-Spend`.
- **Engine coupling (default ON):** With `low_spend_auto_vllm` enabled, engaging Low-Spend Mode also shifts the local GPU from Quality (Basalt) to Performance (vLLM) so 5–6 `$0` Pups absorb the backlog while frontier Betas stay parked. Turning Low-Spend off restores the prior engine mode.
- **Docker offline:** If Docker Desktop or the `packrun-vllm` container is unavailable, the swap is skipped gracefully — Low-Spend Mode still engages on Quality (Basalt) with a visible notice instead of blocking the throttle.

### Low-Spend Auto-vLLM Coupling (`low_spend_auto_vllm`)
- **Plain English:** The setting that ties Low-Spend Mode to the local GPU engine preset. When **ON** (the default), Low-Spend Mode drains Quality (Basalt) and swaps to Performance (vLLM) so the backlog moves onto 5–6 concurrent `$0` local Pups instead of burning plan quota; when Low-Spend turns off, the previous mode is restored.
- **Where you see it:** Settings → `6. Quota & Low-Spend` (`low_spend_auto_vllm`, default **ON**), `GET`/`POST /api/config`, and the Low-Spend engage/disengage path in the server.
- **Why it matters:** Parking Betas alone only stops the bleeding. Coupling the swap to Low-Spend means the work that *would* have gone to a paid API keeps running on owned silicon at `$0/token`.
- **Fallback:** If Docker or `packrun-vllm` is offline, the engine stays on Quality (Basalt) and Low-Spend Mode still engages with a visible notice — the throttle never blocks on a GPU swap.
- **Don't confuse with:** The manual Cockpit toggle. Auto-coupling reacts to quota pressure; the **Quality (Basalt) | Performance (vLLM)** switch in the Tasks & Beads Cockpit is a human choice you can make at any time.

### Over-Leverage Guard (`Burn-Rate Guard`)
- **Plain English:** A safety warning that fires if too many parallel agents (WIP), bursts, dropped tasks, or hourly API spend exceed your configured thresholds (`Burn Alert $/hr`).
- **Where you see it:** Settings → `6. Quota & Low-Spend` (`overloadBurnRateInput`).

### Tier 1 / Tier 2 / Tier 3 Permissions (Delegated Trust Fence)
- **Plain English:** WolfeDen's three-ring security model for tool calls:
  - **Tier 1 (Auto-allowed):** Safe read/inspect/test presets (e.g., `shell-inspect`) run silently with zero prompts.
  - **Tier 2 (Delegated to Beta / Alpha / Den Lead):** Routine project-safe commands inside the project fence can be approved once (`allow_once`) or persisted for the project (`allow_for_project`) without interrupting the CEO.
  - **Tier 3 (Human CEO Only — Hard Wall):** Secrets (`.env`, `.ssh`, keys), writes outside the project fence, destructive/external commands (`git push --force`, production/billing changes), and Model Stack switches always require explicit Human CEO approval (`403 human_approval_required`).
- **Where you see it:** Projects → Permissions, Settings → `8. Permissions & Folders`, Approval banners.

### Gate 0 Autonomous In-Fence vs. Strict Allow-List
- **Plain English:** Gate 0 is the per-project execution mode that decides which tool calls run automatically *after* the hard Tier-3 red-lines. **`autonomous_in_fence`** (the default) evaluates the Tier-3 red-lines first — secrets, destructive ops, shell/interpreter evasion, external/prod/billing CLIs, Tier-3 `:4100` admin routes and untracked headless subagents (Standing Rule #8) — then auto-allows the remaining safe in-fence dev work (`cd <worktree> && pytest …`, `python scripts/*.py`, benign probes) and audits every call. **`strict_allowlist`** keeps the legacy behaviour: only commands matching enabled presets or explicit project rules auto-approve; novel commands and chains require delegated approval.
- **Modes:** `autonomous_in_fence` (default) · `strict_allowlist` (per-project opt-in). A strict worktree/project path fence applies in both modes — anything touching a path outside the fence fails closed as `fail_closed:fence_violation`.
- **Where you see it:** **Project Drawer → Permissions → Gate 0 Execution Mode**; resolved server-side by `resolve_project_gate0_mode` (`packages/wolfeden/permissions.py`); every decision is audited to `~/.wolfepack/gate0-tool-audit.jsonl` (secrets redacted; the audit fails closed on timeout/error).
- **Why it matters:** Autonomous in-fence removes allow-list stalls for routine dev chains without weakening any Tier-3 wall, and strict allow-list stays one click away for sensitive projects — relaxing a `strict_allowlist` project back to `autonomous_in_fence` requires Human/CEO approval.

### Model Stack Proposal
- **Plain English:** A formal recommendation from an Alpha asking the Human CEO to switch a project's Model Stack (with rationale and estimated cost impact). Alphas may propose; **only the Human CEO approves spend**.
- **Why it matters:** Approving is the whole cutover: the project and its **primary Pack** switch stack atomically, every registered **Domain Alpha** seat inherits the approved stack, and each live seat's thread hands off to the new stack's Alpha model through a durable takeover (old thread marked `rotated_to`, seat rebound, one `stack_cutover` audit event). Retries are idempotent, legacy Packs without registered seats are untouched (their lead picks the new stack up at its next launch), and a dismissal changes nothing.

---

## 5. Harness & Workflow Primitives

### Warm Thread (Persistent Stream Pool)
- **Plain English:** Keeping an active agent process alive between turns so follow-up messages skip cold startup and keep hot prompt caches.

### Context Compaction vs. Shift Handoff (Thread Rotation) vs. `/clear`
- **Plain English:** Three distinct ways to keep long-running threads sharp:
  - **Compaction:** Summarizing older messages *inside the same thread* when context fills up (automatic after heavy turns; default max `2` compactions before rotation).
  - **Shift Handoff / Thread Rotation:** Automatically spinning up a fresh `0%`-context continuation thread carrying a structured handoff summary (default after `2` compactions or `12` child runs) so quality never decays.
  - **`/clear` (Rebind):** Explicitly retiring an idle Beta's old shift (auto-archiving it and its finished Pups) and opening a clean `0%` shift in a new git worktree `cwd`.
- **Don't confuse them:** Compaction compresses *in place*; Rotation starts a *new shift* automatically; `/clear` cleanly *re-assigns* an idle Beta to new work.

### Recall (`FTS5` Cross-Session Search)
- **Plain English:** Instant, zero-token full-text search (powered by SQLite FTS5) across past conversations from Claude Code, Antigravity, Codex, and Pups—so agents check prior decisions before asking you to repeat yourself.
- **Where you see it:** Memory tab → Cross-Session Transcript Recall, `/recall` skill.

### Basalt & vLLM (Local GPU Runners)
- **Plain English:** The two local OpenAI-compatible inference servers that run open-weight models like `qwen4-35b-a3b` directly on your PC's GPU for `$0/token`. **Basalt** (`local-basalt`, `:8085`) is WolfePack's default multi-slot runner tuned for very long context; **vLLM** (`local-vllm`, `:8100`, Docker container `packrun-vllm`) is the high-throughput runner using continuous batching (`--max-num-seqs 8`).
- **Where you see it:** Settings → `9. CCR & Providers`, `howl run` local dispatch, and the Cockpit & Performance **Quality (Basalt) | Performance (vLLM)** engine toggle.
- **Rule of thumb:** Only one runs at a time. Both want the whole 32 GB card, so WolfeDen swaps between them rather than loading both.

### Engine Mode Presets (Quality Basalt / Performance vLLM)
- **Plain English:** The two mutually exclusive local GPU configurations WolfeDen can put your card into. **Quality (Basalt)** is the default: **256k** context, NVFP4 `qwen4-35b-a3b`, recommended **2B+1R** (2 Builders + 1 Reviewer) inside a hard **4-slot** safe cap, with active-plan spillover (`helium → qwen4 → deepseek → glm`). **Performance (vLLM)** trades context for throughput: **64k** context with continuous batching, **5–6 concurrent Pups** (default 5B+2R inside `--max-num-seqs 8`), and a **48k** context safety net.
- **Where you see it:** Tasks & Beads Cockpit and Performance → GPU / Basalt Concurrency panel as a segmented **Quality (Basalt) | Performance (vLLM)** toggle with a live transition badge, `GET`/`POST /api/fleet/engine-mode`, and `engine_swap.py` `ENGINE_PRESETS`.
- **Why it matters:** One card, two completely different jobs. Deep-context refactor sessions want 256k and few slots; a Low-Spend backlog wants 5–6 short-context Pups grinding at `$0`.
- **Don't confuse with:** Cloud model tiers. Both presets are `$0` local silicon — the preset changes *how* the GPU is used, not what you pay.

### Graceful Engine Swap & Swap Hold (`/api/fleet/engine-mode`)
- **Plain English:** The orchestrator that moves your GPU between the two presets without losing work or VRAM. It takes an exclusive **`swap_hold`** so both 32 GB engines never load at once, **drains** active local Pups (`draining_to_performance` / `draining_to_quality`), stops the current engine, verifies at least **26 GiB free VRAM** (28 GiB recommended), starts the target engine, and probes `:8100/v1/models` (or `:8085`) until ready — landing in `performance` or `quality`.
- **Where you see it:** `GET`/`POST /api/fleet/engine-mode`, the Cockpit & Performance segmented toggle and its `Draining → …` / `Swapping → …` transition badge, `~/.wolfepack/engine-mode-state.json`, and the immutable Fleet audit log.
- **Safety:** If the target engine fails to start, the swap **auto-rolls back** to the previous preset. A hold orphaned by a crash is cleared by the human-only **Release Stuck Hold** recovery (holds expire after `900s`).
- **Who may switch:** The Human CEO by default. Den Lead gets `403 human_approval_required` unless `allow_den_lead_engine_switch` is turned ON in `/api/fleet/policy`, after which Den Lead may swap directly at Tier-2 or emit an allowlisted `action-card` targeting `POST /api/fleet/engine-mode`.

### CCR (Claude Code Router)
- **Plain English:** A local API gateway managed by WolfeDen that lets Claude-compatible CLI runners talk seamlessly to OpenRouter, local Basalt/vLLM, or custom providers using isolated profiles without touching your primary Claude subscription.
- **Where you see it:** Settings → `5. Model Mapping` and `9. CCR & Providers`.

### `howl` (Cross-Platform Pup Runner CLI)
- **Plain English:** WolfePack's lightweight Go CLI (`howl run`, `howl logs -f`) that launches bounded Pups and Reviewers across providers, enforces sandboxes, captures telemetry, and links Pup transcripts cleanly under their parent thread in WolfeDen.

### Day-0 First-Run Sandbox (`scripts/first-run-sandbox.py`)
- **Plain English:** A one-command, stdlib-only launcher that boots a completely fresh WolfeDen workspace in **Browser** mode (default) or Electron **Desktop** mode (`--desktop`) so you can test or demo first-run setup with zero reads or writes to live `~/.wolfepack`, `~/.claude`, `~/.gemini`, `~/.codex`, or port `:4100`.
- **Where you see it:** `python scripts/first-run-sandbox.py` (defaults to loopback port `4199`; supports `--port 0`, `--no-browser`, `--keep`, `--dir`, `--ready-file`, and `--desktop-exe`).
- **Why it matters:** Guarantees day-one onboarding and Electron packaging checks run safely on a throwaway temp directory (and isolated desktop `userData`) without risking live agent sessions or configs.
- **Don't confuse with:** Your live WolfeDen server (`:4100`) or unit-test temp fixtures.

### `/alias` Skill (`scripts/shell-alias.py`)
- **Plain English:** WolfePack's cross-platform shell shortcut manager that creates, inspects, updates, lists, and removes persistent shell functions and aliases across Windows (PowerShell 5.1, PowerShell 7+, Git Bash), macOS (zsh, bash, fish), and Linux (bash, zsh, fish).
- **Where you see it:** `/alias` skill (`skills/alias/SKILL.md`), backed by stdlib-only `python scripts/shell-alias.py detect|inspect|check|add|list|update|remove --json`.
- **Why it matters:** Writes UTF-8 (no BOM) with LF line endings inside an idempotent `# >>> wolfepack-aliases >>>` managed block (or dedicated `.fish` function file), checks for command collisions first, supports `--dry-run`, and never touches unrelated profile lines.
- **Rule of thumb:** Prefer shell functions over bare aliases whenever forwarding arguments, `--cwd`, or scoped `--env` variables — and always print the terminal reload command (`. $PROFILE`, `source ~/.zshrc`, `source ~/.bashrc`) afterward.

### Skill & Skill Curator
- **Plain English:** A **Skill** (`SKILL.md`) is a reusable playbook synced automatically across Claude Code, Antigravity, and Codex via `scripts/sync-skills.py`. The **Skill Curator** (`/propose-skill`) queues newly discovered workflows in WolfeDen's Memory tab for 1-click CEO approval.

### Absence Mode & Cron Watchers
- **Plain English:** Zero-token scheduled watchers (Cron tab) and unattended safety guardrails (auto-failover, Low-Spend protection, Tier-3 walls, LAN Hub / Tailscale remote access) that let your Den keep shipping safely while you're away from your desk. Five built-in watchers ship in every install's Cron tab — the **Sprint Retro Watch**, **Anti-Standstill Watchdog**, **Den Lead SLA Watchdog** and **Task Recovery Watchdog** are enabled by default; **Safe Janitor Hygiene** is opt-in.

### Auto Decision-Card Mode (`Auto` toggle / `auto_decide_cards`)
- **Plain English:** A global message-bar switch that keeps unattended packs from stalling on routine unanswered `action-card` / `decision-card` prompts. When **ON**, any unanswered card that specifies a `recommended_option_id` displays a live `Auto in …` countdown chip and automatically posts its recommended choice as `Decision (<title>): <reply_text> [Auto-selected after 10m]` once the timeout expires, locking the card as **`Auto-selected`**.
- **Where you see it:** Composer toolbar **Auto** pill switch (`#composerAutoDecideToggle`), compact mobile toggle (`#composerMobileAutoToggle`), unanswered decision-card header chips (`Auto in …` / `Auto paused`), and `GET`/`PATCH /api/config` (`auto_decide_cards`, `auto_decide_timeout_sec`).
- **Default timeout:** **10 minutes** (`600` seconds), synced live across open tabs over SSE (`config` and `action_card_auto_decided` events).
- **Cancellation & safety:** Sending any manual reply in the thread, clicking any card option (including `api_action`-only choices via `POST /api/commitments/cancel-auto-decide`), or clicking **Dismiss** (`POST /api/commitments/dismiss-card`) cancels pending auto-proceed timers for that thread immediately. Auto-proceed posts the recommended option's text reply only and **never auto-executes any `api_action` endpoint** (including Tier-3 or destructive actions); when the recommended option includes an `api_action`, the posted reply explicitly notes that the action was not run automatically so the agent can prompt for manual confirmation.
- **Tier-3 hard lock:** Cards claiming `tier: "tier3"` (also `"tier_3"` / `"tier-3"` / `3`), `human_only: true`, or `requires_human_approval: true` are **never** auto-picked — even with Auto Decision-Card Mode globally ON. They render the crimson **"Tier-3 · Human Only"** badge pill with an amber left accent, show no `Auto in …` countdown, and the server refuses every automated resolve attempt with `403 {"code": "tier3_autopick_forbidden"}`. The card stays open until the human CEO answers it directly; a Tier-3 claim is escalation-only and is never un-marked once set.

### Zero-Token Watchers (`check_cmd`) & `skipped_zero_token` (`Clean (0 tokens)`)
- **Plain English:** A lightweight local pre-flight shell script (`check_cmd`) that runs on a Cron schedule before waking any AI agent. When the pre-flight check finds nothing actionable (e.g., exit code `0` under `nonzero`, or empty stdout under `output`), WolfeDen skips the LLM run completely and logs **`Clean (0 tokens)`** (raw status slug: `skipped_zero_token`).
- **Where you see it:** Cron tab → Custom Cron Schedules run rows (`Clean (0 tokens)`, `Triggered · OK`, `Failed`, `Paused (Pulse drain)`). Click any run row to open the **Cron Run Log** modal with the full pre-flight command, exit code, bounded stdout/stderr, action output/error, collapsible rendered prompt, and an **`Open Thread →`** button when a Pup or thread was launched; click **`Show all runs (N)`** to inspect up to 25 retained runs.
- **Why it matters:** Keeps always-on monitoring (`*/10` incident checks, nightly test watches) genuinely `$0` when everything is healthy, while still preserving full diagnostic proof of what the pre-flight command actually checked.

### Inbox (Curated Feed / Visual Output Inbox)
- **Plain English:** WolfeDen's review queue for HTML report cards, SVG visuals, images, PDFs, and Markdown specs. By default, it shows a **curated** high-signal feed—deliverables, mockups, specs, audits, and action-required cards—while hiding routine Pulse, Beta, Bridge, and Bead status rollups so unread badges stay meaningful.
- **Where you see it:** **Inbox** sidebar tab (**Curated** badge + **Show routine status** toggle), `GET /api/inbox/outputs[?include_all=1]`, and `GET /api/inbox/artifacts[?include_all=1]`.
- **Explicit markers:** Agents can force a card in with `<!-- inbox:include -->` / `data-inbox="include"` (or fence info tags like `html inbox`, `html mockup`, `html design`, `html summary`, `html audit`, `html decision`), or force it out with `<!-- inbox:exclude -->` / `data-inbox="exclude"` (or `html status`, `html no-inbox`, `html bead`).
- **Why it matters:** Keeps the CEO's unread count and Threads peek strip focused on actual deliverables and decisions; toggling **Show routine status** (`?include_all=1`) reveals hidden status cards labeled with a `Status` / `Routine status` pill without inflating unread badges.

### Zero-Drop Health KPI
- **Plain English:** WolfeDen's headline safety metric for work that would otherwise vanish: how many Bridge memos, decision cards, and commitments were at risk of being dropped, and what share the watchdog recovered. A healthy pack shows `dropped_24h: 0` and `recovery_rate_pct: 100.0`.
- **Where you see it:** Pack Health Cockpit and Tasks page (**Zero-Drop Health KPI** pill → **Drop Recovery Audit Drawer**), `GET /api/task-recovery/status`, `GET /api/cockpit/health` (`task_recovery` / `task_drops` counters).
- **Why it matters:** Context compaction and shift rotation are invisible failure modes—work disappears without an error. The KPI turns "did anything quietly fall through?" into a number you can read in two seconds.

### Task Recovery Watchdog
- **Plain English:** The built-in `builtin-task-recovery` cron job that sweeps Bridge logs, the commitment ledger, and shift-rotation state every **15 minutes** for work nobody picked up. It resurfaces orphaned cards onto the live thread and auto-files idempotent `[Auto-Recovered]` Beads. It calls **no LLM**, so every scan costs **0 tokens** (`llm_tokens_used: 0`).
- **Where you see it:** `GET /api/task-recovery/status`, the Cron tab's `Zero-Drop Task Recovery` schedule (logs `Clean (0 tokens)` / `skipped_zero_token` when idle), `python <wolfepack-path>/scripts/task-recovery-audit.py [--scan] [--live]`.
- **Why it matters:** It is the safety net under the standing rule that committed work stays durable until it is Bead-ed or resolved—a draining watchdog that runs itself at `$0`, so "we forgot" is not an available excuse.

### [Auto-Recovered] Bead
- **Plain English:** A Bead the Task Recovery watchdog files on your behalf for a dropped Bridge memo, un-clicked decision card, or un-beaded commitment. It is titled with an `[Auto-Recovered]` prefix, labelled `auto-recovered` + `watchdog`, and its body carries a `[recovery-key:<fingerprint>]` marker so repeat scans link the existing Bead instead of filing a duplicate.
- **Where you see it:** Tasks board (the Bead itself), `POST /api/task-recovery/scan` results (`auto_filed`, `would_auto_file`), `bd list --json`.
- **Why it matters:** It is a **request to look**, not proof the work is still wanted—verify the commitment, attach it to its Initiative epic, then execute it or close it as a duplicate. Never delete the `[recovery-key:...]` marker while the Bead is open, or the next scan files a double.

### Sprint Retro Watch
- **Plain English:** The built-in `builtin-sprint-retro` cron job that runs a generalized sprint retro every **3 hours** (`:15` past every third hour): it reviews what shipped since the last retro (merged pull requests, closed beads, deployed changes) and what stalled (blocked beads, waiting approvals, failing checks, unanswered cards), posts a short retro to the Den Lead thread, and files the follow-ups as beads instead of starting the work itself.
- **Where you see it:** The Cron tab's `Sprint Retro` schedule (built-in, enabled by default), its run rows, and the retro posts in the Den Lead thread.
- **Why it matters:** Retros happen on a cadence nobody has to remember, and the follow-ups land on the board instead of vanishing into scrollback. On upgrade, legacy custom retro schedules are absorbed into it (history and your enabled/disabled choice carried over) so the cadence never fires twice.

### Anti-Standstill Watchdog
- **Plain English:** The built-in `builtin-anti-standstill` cron watch (every 30 minutes at `:10` and `:40`, enabled by default) whose native zero-token pre-flight probe (`anti_standstill_probe.py`) wakes a Pup when either **(a) a non-blocked `in_progress` P0 Bead stalls for 30+ minutes with 0 running sessions** on its project (even when another project is active) or **(b) no genuine agent turn event has been recorded for at least 4 hours** across Claude transcripts (`.jsonl` `user`/`assistant` turns under `~/.claude/projects` and claude-code-router profile trees — ignoring background `bridge-session` / metadata sync lines), Codex rollout sessions (`~/.codex/sessions` or `$CODEX_HOME/sessions`), Antigravity brain transcripts (desktop and CLI), and harness run events (`*.events.jsonl` genuine turns). Server-side fleet state (telemetry, task drops) never counts as activity. An active fleet records `Clean (0 tokens)` and costs nothing.
- **Where you see it:** The Cron tab's `Anti-Standstill Watchdog` schedule and its `Clean (0 tokens)` / `Triggered · OK` run rows; the pre-flight command and, when it fires, the probe's staleness or stalled-P0 diagnostic are shown in the Cron Run Log modal.
- **Why it matters:** Overnight quiet and cross-project masking are where work standstills go unnoticed. The probe combines a content-aware local JSONL tail scan with short-timeout local HTTP checks to WolfeDen (`/api/beads`, `/api/sessions`, `/api/projects`, failing open if offline) — zero LLM tokens until something looks stalled — and the Pup it wakes investigates and files beads rather than restarting anything itself. Counting server-written state masked a real 18h standstill until wp-bl9.11; a Claude-only scan false-fired on active Codex/Antigravity/harness sessions until wp-bl9.12; and raw `st_mtime` was still spoofed by Claude Code's `bridge-session` sync writes and cross-project masking until wp-4y0.52 switched to genuine turn-event tail scanning plus per-project P0 stall detection. On upgrade, legacy custom standstill watches are absorbed into it and existing installs get the current probe refreshed in place, whichever previous generation they last received.

### Den Lead SLA Watchdog
- **Plain English:** The built-in `builtin-den-sla` cron watch (every 30 minutes, enabled by default) whose native zero-token pre-flight probe (`den_sla_watchdog.py`) posts to the live **Den Lead (`#den`) thread** when the fleet breaches one of three service-level agreements: **(a) a stalled P0 Bead** — a non-blocked `in_progress` P0 with 0 running sessions and 30+ minutes of project idle time, **(b) a stranded Lead Alpha** — a done Lead Alpha with 0 running children, aged 15 minutes to 48 hours, whose last assistant text still waits on background work (or whose `task_started` event with `is_backgrounded: true` never reported completion), and **(c) a stale Bridge memo** — an unread `#den` memo for 10+ minutes, or an unread high/urgent/CEO/Gate0 memo for 30+ minutes (memos older than 24h are ignored, as are non-`#den` memos the project's Lead Alpha has already moved on from). While healthy it records `Clean (0 tokens)` and costs nothing.
- **Where you see it:** The Cron tab's `Den Lead SLA Watchdog` schedule and its `Clean (0 tokens)` / `Triggered · OK` run rows; when it fires, the probe's compact `den-sla: ...` diagnostic is rendered into the prompt posted to the `#den` thread and shown in the Cron Run Log modal.
- **Why it matters:** The Den Lead thread is the one inbox that must never sit on unread work: P0 stalls, alphas frozen mid-wait and unacknowledged bridge memos all surface there within 30 minutes at zero token cost until something actually breaches. Its schedule targets the `den` sentinel instead of a frozen thread ID, so `#den` shift rotation and restarts never break it — with no live `#den` thread yet, the run skips cleanly. On upgrade, legacy custom "Den SLA" watches at the same cadence are absorbed into it so the check never fires twice.

### Turn Checkpoint (`/undo`)
- **Plain English:** Automatic snapshots of thread/workspace state before risky turns so you can roll back cleanly from the Memory tab if an experiment goes sideways.

### Impact Confirmation (`_icAsk` / `impact-confirm.js`)
- **Plain English:** The standard safety dialog WolfeDen shows before a destructive or high-impact action: it names the exact target, carries a severity pill (low → critical), bullets what the action will change, and requires an explicit action-verb button (e.g. **Delete Schedule**, **Restart Now**). **Cancel** or **Escape** always makes zero changes. For project, profile, and pack deletes you must additionally type the resource's exact, case-sensitive name before **Confirm** unlocks.
- **Where you see it:** Every destructive action: task / overage / schedule delete, permission revoke, project & pack delete, engine preset switch, failover & hand-back, graceful and immediate restart, fleet policy apply, OpenRouter paid-credit fallback, Safe Janitor run-now, and turn rollback.
- **Rule of thumb:** If it asks you to type a name, the delete is permanent — copy the name from the dialog rather than retyping it. If the confirmation never appears, the extracted module failed to load and the action is blocked (fail closed): reload WolfeDen instead of hunting for a bypass.
- **Don't confuse with:** the Graceful Engine Swap transition badge (progress UI, not confirmation) or the fleet-apply diff panel (shows *what* changes; the impact confirmation asks *whether* to proceed).

### Async Job Runner (SQLite WAL)
- **Plain English:** WolfeDen's embedded Core background job queue (`packages/wolfeden/job_runner.py`, Zone C `~/.wolfepack/local/jobs.db`) powered by stdlib Python `sqlite3` in WAL mode instead of Redis or Postgres — giving local-first desktop/Electron packaging **zero external daemon**, **zero ops overhead**, and **single-file crash safety**.
- **Where you see it:** `GET`/`POST /api/jobs`, live SSE streams `/api/jobs/stream` and `/api/jobs/<job_id>/stream` (`packages/wolfeden/job_routes.py`), and plugin jobs bridged through `plugin_jobs.py`.
- **Why it matters:** Per-lane concurrency locks (`gpu: 1`, `media: 1`, `io: 4`, `default: 4`) are read straight from SQLite so crashed workers never leak slots; transient failures retry with exponential backoff (`dead_letter` when exhausted); `recover_crashed_jobs()` reconciles stale `running` rows on startup; SSE errors are secret-redacted and bounded so slow clients never block workers.

### `jobs.async@1.0.0`
- **Plain English:** The plugin contract that lets a Zone B plugin declare background jobs (`contributes.jobs` in `plugin.json`) while Core's SQLite WAL Async Job Runner owns the queue, lanes, retries, cancellation, timeouts, and SSE progress.
- **Where you see it:** `GET /api/plugins/jobs` (`packages/wolfeden/plugin_jobs.py`), `packages/wolfeden/core-contracts.json`, and the reference pack `plugins/examples/community.wolfepack.async-jobs/`.
- **Why it matters:** Each dispatch runs as one isolated subprocess-RPC call (`plugin:<plugin_id>:<job_id>`). Plugins marked `standby_degraded` or `quarantined` fail fast with `PermanentJobError` — no retry storms, no circuit-breaker trips, and no subprocess spawns.

### 3-Gate Core-vs-Plugin Decision Tree
- **Plain English:** The standing workflow every change passes before touching tracked Core files: **Gate 1 (Agent Pre-Build Pushback & Steer)** classifies Core (Zone A/C shared infrastructure) vs Plugin (Zone B extension) and steers work into a plugin whenever an extension point exists; **Gate 2 (Local Preflight Hard-Block)** enforces `plugin_contracts.py`, `check-monolith-freeze.py --strict`, and the 4-Zone fence to block unsafe CSS/scripts, zone leaks, or Core secret/auth mutations; **Gate 3 (Upstream PR Maintainer Call + `GRADUATION_PENDING`)** routes genuinely new Core contracts or local-to-Core graduations through an OSS PR for maintainer sign-off.
- **Where you see it:** Standing Rule #16 (`skills/core-vs-plugin/SKILL.md`), `/guide` → **Plugins**, and `docs/wiki/Plugins-Overview.md`.
- **Rule of thumb:** Reach for the lowest-risk plugin layer (L0 declarative → L3 subprocess RPC) first; edit Zone A only when the capability is shared Core infrastructure or passes Gate 3.

### `GRADUATION_PENDING`
- **Plain English:** A preflight verdict emitted by `packages/wolfeden/plugin_contracts.py` (ranked between `AUTO_MIGRATABLE` and `BLOCKED`) when a plugin's capability has been absorbed into upstream Core or awaits a Gate 3 maintainer decision to graduate from a local plugin into Core.
- **Where you see it:** Plugin Update Readiness Gate cards, `preflight_plugin()` output, and Gate 3 upstream PR reviews.
- **Why it matters:** Instead of silently overwriting or breaking a user's customized plugin during an upgrade, WolfeDen pauses cleanly behind a human-gated choice so maintainers and users graduate state deliberately.

### Up Next Queue
- **Plain English:** The single unified queue tray shown above the chat composer (`#composerSendModeTray`) listing every message waiting to run next in exact server execution order — your own drafts (**You**), incoming cross-project dispatches (**Bridge · @handle**), child completions (**Beta · `<name>`**), and routine updates (**Child update**). Human messages sort ahead of equal-priority background wakes by default, and dragging any row by its `⋮⋮` grip (or pressing `Alt+ArrowUp` / `Alt+ArrowDown`) saves your custom order via `POST /api/sessions/<id>/queue/reorder`. Items dragged below the **Held — won't auto-send** divider pause safely until resumed.
- **Where you see it:** Directly above the message box whenever a thread has queued items (`packages/wolfeden/js/composer-send-mode.js`).
- **Why it matters:** Previously, Bridge dispatches and Beta callbacks were hidden from the composer tray and could silently run ahead of your queued reply. One unified list shows the true takeoff order at a glance and lets you hold, edit, remove, or reorder items without guessing.

### Interrupt & Send Now
- **Plain English:** The honest mid-turn override button (**⚡ Send Now**, shortcut `Ctrl+Shift+Enter` / `Cmd+Shift+Enter`) shown when an agent is busy streaming and you have a draft or ready queued item. Instead of quietly waiting for the next turn, it atomically reserves the thread slot, stops the active turn, appends a clean `"Interrupted active turn to send a new message."` marker in the transcript, and delivers your message immediately (`POST /api/sessions/<id>/interrupt` or `POST /api/sessions/<id>/queue/<item_id>/send-now`).
- **Where you see it:** In the busy composer action bar beside **■ Stop** and **Queue #N**, and on ready rows inside the **Up Next Queue**.
- **Rule of thumb:** Plain `Enter` always queues safely (**Queue #N**) so you never kill an active turn by accident. Use **⚡ Send Now** only when you intentionally want to stop the current turn and break in right now.

---

## 6. Interface & Responsive Shell

### Unified Responsive Breakpoints
- **Plain English:** The four device widths WolfeDen's single interface snaps to: Phone (≤ 767px), iPad Portrait (768–1024px), iPad Landscape (1025–1239px), and Desktop (≥ 1240px). Desktop is the deliberately untouched reference layout; every touch band is measured against it.
- **Where you see it:** The layout that changes as you resize the window or rotate a tablet — bottom bar, rail drawer, sidebar width, composer dock.
- **Why it matters:** One URL, one set of docs and one set of screenshots work on every device; there is no separate "mobile site" to maintain or learn.

### Mobile Bottom Bar
- **Plain English:** The safe-area-aware five-tab bar pinned to the bottom of the screen in the Phone and iPad Portrait bands: Threads, Inbox, Command, Projects and Settings. The Projects tab opens the project rail drawer.
- **Where you see it:** At the bottom of any window 1024px wide or less. It tucks away while the software keyboard is open so the composer stays flush above the keyboard.
- **Rule of thumb:** If navigation is missing on a tablet, look at the bottom bar first — the sidebar nav is replaced by it on narrow bands.

### Project Rail Drawer
- **Plain English:** The vertical project rail slides off-canvas into a left-edge drawer with a dimmed backdrop on the touch bands; tapping the backdrop or pressing Escape closes it again.
- **Where you see it:** Widths of 1024px or less, opened from the bottom bar's Projects tab (or the rail toggle in the header).
- **Why it matters:** The rail is still the same project switcher as on desktop — it just gets out of the content's way on narrow screens.

### Controls Bottom Sheet
- **Plain English:** The composer's model, effort, permission, attach, auto-decide and working-directory controls stack into a sheet that floats just above the input dock on the touch bands, instead of sitting inline around the text box.
- **Where you see it:** Tap **Controls** on the composer at widths of 1024px or less; the sheet slides up from behind the dock, and the same chip closes it again.
- **Why it matters:** The dock stays a single-line input row, and the sheet never covers the button that opened it.

### 44px Touch Minimum
- **Plain English:** Every tappable control on a touch band — buttons, tabs, pills, selects — is at least 44×44px, including the composer's model/effort/permission pills, the favourite & archive filters, the theme switch and the cockpit expand control.
- **Where you see it:** Anywhere the window is 1239px wide or less. Desktop (≥ 1240px) keeps its compact mouse-era sizing deliberately.
- **Rule of thumb:** If a control looks smaller than its neighbours on a tablet, that is a bug — touch targets never shrink below the minimum.

### Warm Parchment Shadows
- **Plain English:** The light theme's elevation uses warm, low-alpha brown shadows instead of heavy black ones, so the bottom bar, rail drawer and controls sheet read as depth on cream surfaces rather than smudges.
- **Where you see it:** The light theme at any width; the dark theme keeps its black elevation shadows. Geometry is identical in both themes.

### Add to Home Screen (PWA Opt-In)
- **Plain English:** Installing WolfeDen from the browser's share menu gives an iPhone/iPad a full-screen, notch-aware app (iOS 16.4+). Install prompts, background workers and Web Push only activate on secure (HTTPS) origins and fail closed on plain LAN HTTP — WolfeDen never asks for notification permission on its own.
- **Where you see it:** Safari's **Share → Add to Home Screen**; the Guide's Mobile & Maintenance page; the FAQ entry on LAN HTTP.

### Classic Unified Layout (`wp-06a.90`)
- **Plain English:** WolfeDen's single unified desktop/web interface after retiring the separate Team Den layout mode switcher. Initiative and System `#channels` now mount directly inside the Classic sidebar without hiding the Pulse strip or Classic nav tabs.
- **Where you see it:** The main WolfeDen shell (`packages/wolfeden/js/classic-channels-mount.js`), which also clears any stale `wolfeden_layout_mode` browser setting and removes legacy `data-layout` / `.layout-team-den` flags automatically.
- **Why it matters:** One layout means one set of shortcuts, URL routes, and UI polish rules across every user — no mode drift or hidden navigation tabs.
- **Don't confuse with:** **Unified Responsive Breakpoints** (which adapt that single layout across Phone, iPad, and Desktop widths).

### Guided First-Run Onboarding (`#onboardingWizardModal`)
- **Plain English:** A calm, 4-step setup wizard (**Welcome** -> **Project** -> **First Task** -> **Ready**) that checks your workspace, introduces your Den Lead, picks or creates your first project folder, and offers starter prompts — rendered strictly with safe DOM APIs (`textContent` / `createElement`).
- **Where you see it:** First launch on a fresh workspace (`GET`/`PATCH /api/onboarding`), or via the dismissible **Resume Setup** pill if skipped (`packages/wolfeden/js/onboarding-wizard.js`).
- **Why it matters:** Lets new users reach their first working project in minutes without touching raw config files, and lets experienced users skip straight to the Den and resume anytime.
- **Rule of thumb:** Completing the wizard requires finishing the **First Task** step; skipping persists `dismissed: true` and keeps the **Resume Setup** pill available instead of marking setup complete prematurely.

### Lights & Signals (`standby_degraded` / Hue Quiet Hours)
- **Plain English:** The optional ambient Philips Hue sub-view nested inside **Command → Cron** (`#command/cron/lights`). It maps 4 bounded, auto-restoring signals (`incident`, `attention`, `celebrate`, `calm`; `cycles` `1..6` or `duration` `1..60s`) to room lights without adding a top-level nav tab.
- **`standby_degraded`:** When `hue-cli` is absent, times out, or the local Hue Bridge is unreachable, `local.hue-alerts` falls back cleanly to `standby_degraded` with `0` circuit-breaker trips and shows a remediation hint (`Run hue pair` or install `hue-cli`) without blocking Schedules or waking an agent.
- **Quiet Hours (`22:00–07:00` local):** Non-incident signals (`attention`, `celebrate`, `calm`) are muted and always enforce `--if-on` (never turning on dark-room lights); P0 `incident` alerts downshift to targeted desk lights (`Desk 1, Desk 2`) when no explicit target is supplied.
- **Where you see it:** **Command → Cron → Lights & Signals** (`GET /api/hue/status`, 15s cached probe TTL with `?fresh=1` manual refresh, and `POST /api/hue/trigger` dry-run previews).
