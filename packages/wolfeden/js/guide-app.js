/* WolfeDen 14-Page Living Product Guide Controller
 *
 * Powers hash routing (#home, #feature/<slug>, #glossary[/<slug>], #faq[/<slug>]),
 * legacy anchor redirects, live hydration from GET /api/guide/content (with full
 * embedded offline fallback), interactive Glossary hover/focus tooltips + click
 * deep-links, Glossary & FAQ filtering/rendering, safe markdown rendering,
 * global Ctrl+K / "/" instant search modal, Prev/Next chapter navigation,
 * theme toggle synchronization, and copy buttons.
 *
 * Zero external dependencies. Served at /js/guide-app.js by routes_static.py.
 */
(function (global) {
  "use strict";

  var THEME_KEY = "wolfeden_theme";
  var LEGACY_THEME_KEY = "wolfeden_about_theme";
  var SUN_SVG =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<circle cx="12" cy="12" r="4"/>' +
    '<path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>' +
    "</svg>";
  var MOON_SVG =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>' +
    "</svg>";

  var PAGES = [
    { route: "home", group: "Start", num: "00", shortTitle: "Start Here", title: "Start Here: What WolfeDen Empowers You To Do" },
    { route: "feature/pack-hierarchy", group: "Core Features", num: "01", shortTitle: "The Pack & Councils", title: "The Pack: Alphas, Betas, Pups & Councils" },
    { route: "feature/threads-workspace", group: "Core Features", num: "02", shortTitle: "Threads & Shifts", title: "Threads, Warm Shifts & Workspace Panel" },
    { route: "feature/projects-bridge", group: "Core Features", num: "03", shortTitle: "Projects & #bridge", title: "Projects as Business Units, #bridge & Den Lead" },
    { route: "feature/tasks-beads", group: "Core Features", num: "04", shortTitle: "Tasks & Beads", title: "Tasks & Beads Cockpit" },
    /* Command nav order (wp-e3l.10): Tasks -> Performance -> Usage -> Cron -> Memory -> Projects.
     * The dedicated Performance page (#performanceView / #command/performance) owns the fleet's live
     * work: the Live Agent Activity Tree (Running / Active / Idle / Blocked pills + click-to-jump),
     * the Active Agent Threads KPI, GPU / Basalt Concurrency & Epic Pacing (#usageFleetPanel, engine
     * preset toggle + What-If Simulator), Fleet Scaling & KV Thrash Telemetry (#usageScalingCard,
     * Chart Lightbox), and Pack Performance & Health (#packAnalyticsCard).
     * The focused Usage page (#usageView / #command/usage) owns the money: overage hero, provider
     * quotas, spend/weekly/cache KPIs, Claude Cloud API savings, overage-vs-offload trend, token
     * offload split, and the Model Spend table.
     * route stays "feature/usage-fleet" so existing #feature/... links and data-term anchors keep
     * resolving; only the display title changed to name both pages. */
    { route: "feature/usage-fleet", group: "Core Features", num: "05", shortTitle: "Performance & Usage", title: "Performance, Usage & Fleet Planner" },
    { route: "feature/packs-failover", group: "Core Features", num: "06", shortTitle: "Stacks & Failover", title: "Model Stacks, Pack Failover & CCR" },
    { route: "feature/permissions", group: "Core Features", num: "07", shortTitle: "Permissions Fence", title: "Permissions & Tier 1 / 2 / 3 Safety Fence" },
    { route: "feature/cron-absence", group: "Core Features", num: "08", shortTitle: "Cron & Absence", title: "Cron Watchers & Absence Mode" },
    { route: "feature/memory-skills", group: "Core Features", num: "09", shortTitle: "Memory & Skills", title: "Memory, Recall (FTS5), Checkpoints & Skills" },
    { route: "feature/remote-updates", group: "Core Features", num: "10", shortTitle: "Remote & Updates", title: "Remote Access (LAN / Tailscale), Mobile & Auto-Updates" },
    { route: "feature/plugins", group: "Core Features", num: "11", shortTitle: "Plugins", title: "Plugins: Customize Everything Without Touching Core" },
    { route: "glossary", group: "Living Reference", num: "AZ", shortTitle: "Glossary", title: "Glossary (CEO ↔ Den Vocabulary)" },
    { route: "faq", group: "Living Reference", num: "QA", shortTitle: "FAQ", title: "FAQ (Common Moments of Friction)" }
  ];

  var PAGE_BY_ROUTE = {};
  PAGES.forEach(function (p, i) {
    p.index = i;
    PAGE_BY_ROUTE[p.route] = p;
  });

  var LEGACY_ROUTES = {
    "quickstart": "home",
    "pack-tiers": "feature/pack-hierarchy",
    "context-warm": "feature/threads-workspace",
    "pack-profiles": "feature/packs-failover",
    "council-roster": "feature/pack-hierarchy",
    "pack-advisor": "feature/usage-fleet",
    "releases-updates": "feature/remote-updates",
    "project-packs": "feature/projects-bridge",
    "harness-flywheel": "feature/memory-skills",
    "lan-hub": "feature/remote-updates"
  };

  /* Embedded offline fallback snapshot of docs/glossary.md (all 85 canonical terms).
   * When served from WolfeDen, GET /api/guide/content hydrates fresh data live.
   */
  var FALLBACK_GLOSSARY = [
    {
      slug: "sprint-retro-watch",
      term: "Sprint Retro Watch",
      aliases: ["builtin-sprint-retro", "Sprint Retro"],
      category: "Harness & Workflow Primitives",
      short_def: "The built-in cron schedule that runs a generalized sprint retro every 3 hours: it reviews what shipped and what stalled since the last retro, posts a short retro to the Den Lead thread, and files the follow-ups as beads instead of doing the work itself.",
      where_seen: "Cron tab → Sprint Retro built-in schedule (enabled by default), its run rows, and the retro posts in the Den Lead thread.",
      why_matters: "Retros happen on a cadence nobody has to remember, and follow-ups land on the board instead of vanishing into scrollback. On upgrade, legacy custom retro schedules are absorbed into it so the cadence never fires twice.",
      see_also: ["absence-mode-cron-watchers", "task-recovery-watchdog", "anti-standstill-watchdog"]
    },
    {
      slug: "anti-standstill-watchdog",
      term: "Anti-Standstill Watchdog",
      aliases: ["builtin-anti-standstill", "Overnight Anti-Standstill Watchdog"],
      category: "Harness & Workflow Primitives",
      short_def: "The built-in zero-token watch (every 30 minutes) whose pre-flight probe (anti_standstill_probe.py) wakes a Pup when either a non-blocked in-progress P0 bead stalls for 30+ minutes with 0 running sessions on its project, or no genuine agent turn event (Claude user/assistant turns ignoring bridge-session sync noise, Codex rollouts, Antigravity transcripts, or harness run turn events) has been recorded for at least 4 hours.",
      where_seen: "Cron tab → Anti-Standstill Watchdog built-in schedule (enabled by default); Clean (0 tokens) / Triggered · OK run rows, the pre-flight command and its staleness or stalled-P0 diagnostic in the Cron Run Log modal.",
      why_matters: "Overnight quiet and cross-project activity can hide real stalls. The probe combines a content-aware local JSONL tail scan with short-timeout local WolfeDen HTTP checks (/api/beads, /api/sessions, /api/projects, failing open offline), spending $0 LLM tokens until something looks stalled. After wp-bl9.11 excluded server telemetry and wp-bl9.12 added multi-provider roots, wp-4y0.52 replaced raw st_mtime with genuine turn-event filtering (stopping bridge-session mtime spoofing) and added per-project P0 stall detection.",
      see_also: ["absence-mode-cron-watchers", "task-recovery-watchdog", "zero-drop-health-kpi"]
    },
    {
      slug: "den-lead-sla-watchdog",
      term: "Den Lead SLA Watchdog",
      aliases: ["builtin-den-sla", "Den SLA Watchdog"],
      category: "Harness & Workflow Primitives",
      short_def: "The built-in zero-token watch (every 30 minutes) whose pre-flight probe (den_sla_watchdog.py) posts to the live Den Lead (#den) thread when a P0 bead stalls with 0 running sessions, a done Lead Alpha is stranded waiting on background work, or a Bridge memo goes stale unread (the #den inbox at 10+ minutes, high/urgent/CEO/Gate0 memos at 30+ minutes).",
      where_seen: "Cron tab → Den Lead SLA Watchdog built-in schedule (enabled by default); Clean (0 tokens) / Triggered · OK run rows, and the compact den-sla diagnostic rendered into the prompt posted to the #den thread and shown in the Cron Run Log modal.",
      why_matters: "The Den Lead thread is the one inbox that must never sit on unread work: P0 stalls, alphas frozen mid-wait and unacknowledged bridge memos all surface there within 30 minutes at zero token cost until something breaches. Its schedule targets the den sentinel instead of a frozen thread ID, so #den shift rotation and restarts never break it, and with no live #den thread yet the run skips cleanly.",
      see_also: ["absence-mode-cron-watchers", "anti-standstill-watchdog", "task-recovery-watchdog"]
    },
    {
      slug: "gate-0-autonomous-in-fence-vs-strict-allow-list",
      term: "Gate 0 Autonomous In-Fence vs. Strict Allow-List",
      aliases: ["Gate 0", "autonomous_in_fence", "strict_allowlist"],
      category: "Spend, Quotas & Safety",
      short_def: "Gate 0 is the per-project execution mode deciding which tool calls auto-run after the hard Tier-3 red-lines: autonomous_in_fence (default) allows safe in-fence dev chains; strict_allowlist keeps the legacy allow-list-only behaviour.",
      where_seen: "Project Drawer → Permissions → Gate 0 Execution Mode; resolved server-side by resolve_project_gate0_mode; every decision is audited to ~/.wolfepack/gate0-tool-audit.jsonl (secrets redacted).",
      why_matters: "Autonomous in-fence removes allow-list stalls for routine dev chains without weakening any Tier-3 wall, and strict allow-list stays one click away for sensitive projects — relaxing a strict project back requires Human/CEO approval.",
      see_also: ["absence-mode-cron-watchers"]
    },
    {
      slug: "kv-cache",
      term: "KV Cache",
      aliases: ["KV"],
      category: "Inference & GPU Metrics",
      short_def: "Short-term working memory stored in GPU VRAM (or provider memory) holding intermediate attention math so the model does not re-read the entire prompt on every new token.",
      where_seen: "Performance & Fleet Planner, Basalt local-slot diagnostics, and Pack Performance & Health (Cache Hit %).",
      why_matters: "A warm KV cache makes replies start in milliseconds and keeps token costs tiny. Evicting it forces slow, expensive re-computation.",
      see_also: ["kv-thrash-risk", "cache-hit", "ttft"]
    },
    {
      slug: "kv-thrash-risk",
      term: "KV Thrash Risk",
      aliases: ["Slot 2 KV Thrash", "basalt_kv_thrash"], // copy-hygiene:allow (glossary search alias)
      category: "Inference & GPU Metrics",
      short_def: "When too many parallel local workers fight over the same GPU VRAM KV-cache pool, evicting each other's context and causing constant prompt re-reads across every running worker.",
      where_seen: "Performance -> Fleet Scaling & KV Thrash Telemetry charts (click Expand (⤢) or any chart frame for the full-screen Chart Lightbox with tooltips & 0-N agent scale), What-If Fleet Playground, and Basalt local Pup cap warnings.",
      rule_of_thumb: "On a 32 GB local GPU running Qwen4 via Basalt, the safe cap is 4 concurrent local Pups (SAFE_BASALT_PUP_CAP = 4). Spill overflow to OpenRouter instead. Unavailable KV Hit % / tok/s display — while active agent counts stay plotted.",
      see_also: ["kv-cache", "slot-cap", "spillover"]
    },
    {
      slug: "tps",
      term: "TPS",
      aliases: ["tok/s", "Tokens per Second"],
      category: "Inference & GPU Metrics",
      short_def: "How fast a model generates output, measured in tokens per second (~1 token is roughly 3/4 of an English word, so 80 tok/s is ~60 words/second).",
      where_seen: "Performance -> Pack Performance & Health table (tok/s column), live turn decode footers (142 tok/s · 4.2s decode).",
      rule_of_thumb: "Above 40-60 tok/s feels snappy for interactive Alpha chat; 25-50 tok/s is plenty for background Pups writing code and running tests.",
      see_also: ["prefill-vs-decode", "ttft"]
    },
    {
      slug: "prefill-vs-decode",
      term: "Prefill vs. Decode",
      aliases: ["Prefill", "Decode"],
      category: "Inference & GPU Metrics",
      short_def: "Prefill reads your prompt, files, and history once before the first token (compute-bound). Decode generates the reply one token at a time (memory-bandwidth-bound, drives tok/s).",
      where_seen: "Live turn metrics (decode duration) and local GPU latency tuning.",
      why_matters: "Huge unindexed file reads blow up prefill latency and context usage—which is why WolfePack uses source-index and codeexec to read only needed lines.",
      see_also: ["tps", "ttft", "context-window"]
    },
    {
      slug: "ttft",
      term: "TTFT",
      aliases: ["Time to First Token"],
      category: "Inference & GPU Metrics",
      short_def: "How long you wait after hitting Enter (or dispatching a worker) before the first word starts streaming back.",
      where_seen: "Warm-thread responsiveness and provider benchmarks.",
      why_matters: "Cold starts and KV cache misses spike TTFT; warm threads and prompt caching keep TTFT near-instant.",
      see_also: ["kv-cache", "warm-thread", "prefill-vs-decode"]
    },
    {
      slug: "cache-hit",
      term: "Cache Hit %",
      aliases: ["Prompt Cache Hit"],
      category: "Inference & GPU Metrics",
      short_def: "Percentage of input tokens served straight from the provider's or local GPU's cached prefix instead of being re-processed at full price and latency.",
      where_seen: "Performance -> Pack Performance & Health (cache hit %).",
      why_matters: "High cache hit % (often 70-95% on warm threads) slashes cloud token spend by up to 5-10x and keeps multi-turn Alpha sessions responsive.",
      see_also: ["kv-cache", "warm-thread"]
    },
    {
      slug: "context-window",
      term: "Context Window",
      aliases: ["ctx", "Context %"],
      category: "Inference & GPU Metrics",
      short_def: "The total working memory budget (in tokens) a single thread can hold at once—system instructions, tool results, code snippets, and chat history combined.",
      where_seen: "Always-visible color-coded header context pill (#hdrContextInline) next to the Running/Done status bar (including 0% ctx and Fresh ctx post-compaction), Settings -> Thread Rotation, and Basalt slot configs. Click the pill for exact token counts and one-click Compact now.",
      rule_of_thumb: "At the 65% default auto-compact threshold: Green (<40%) healthy, Yellow (40-54%) compact nudge, Red (>=55%) imminent auto-compact—proportionally scaled when auto_compact_threshold_pct is customized (and nudged slightly earlier in Low-Spend Mode).",
      see_also: ["context-compaction-vs-shift-handoff-vs-clear", "warm-thread"]
    },
    {
      slug: "quantization",
      term: "Quantization",
      aliases: ["NVFP4", "FP8", "GGUF", "Q4_K_M"],
      category: "Inference & GPU Metrics",
      short_def: "Compressing model weights from 16-bit numbers into smaller 4-bit or 8-bit formats so a large model fits in local GPU VRAM and runs much faster with minimal quality loss.",
      where_seen: "Local Basalt/vLLM model names (e.g., qwen4-35b-a3b-nvfp4).",
      why_matters: "NVFP4 on Blackwell GPUs lets a 35B model run fast with room left over for 4 parallel KV-cache slots.",
      see_also: ["moe-active-parameters", "vram-oom", "basalt-vllm"]
    },
    {
      slug: "moe-active-parameters",
      term: "MoE / Active Parameters",
      aliases: ["35B-A3B", "Mixture of Experts"],
      category: "Inference & GPU Metrics",
      short_def: "Mixture of Experts: a model with many total parameters (e.g., 35B) that only activates a tiny slice (e.g., A3B = 3B active parameters) per token—big-model knowledge at small-model speed.",
      where_seen: "Default local & OpenRouter Pup model (qwen4-35b-a3b).",
      see_also: ["quantization", "tps"]
    },
    {
      slug: "vram-oom",
      term: "VRAM & OOM",
      aliases: ["VRAM", "OOM", "Out of Memory"],
      category: "Inference & GPU Metrics",
      short_def: "VRAM is your GPU's dedicated memory (e.g., 32 GB on a local GPU) holding model weights + KV cache. OOM means it ran out of VRAM, causing a crash or forced CPU offload that tanks tok/s.",
      where_seen: "Hardware Scan in Smart Pack Advisor, local Basalt/vLLM logs.",
      see_also: ["kv-cache", "slot-cap", "quantization"]
    },
    {
      slug: "slot-cap",
      term: "Slot Cap",
      aliases: ["Local Pup Cap"],
      category: "Inference & GPU Metrics",
      short_def: "The maximum number of concurrent local GPU requests (slots) WolfeDen schedules onto Basalt before spilling extra work to cloud APIs.",
      where_seen: "Performance -> GPU / Basalt Concurrency & What-If Playground (SAFE_BASALT_PUP_CAP = 4).",
      see_also: ["kv-thrash-risk", "spillover", "basalt-vllm"]
    },
    {
      slug: "performance-page",
      term: "Performance Page",
      aliases: ["#performanceView"],
      category: "Inference & GPU Metrics",
      short_def: "The dedicated WolfeDen page for watching the fleet work—who is running, how hard the GPU is working, and how your packs perform.",
      where_seen: "Command sidebar -> Performance (#command/performance), between Tasks and Usage (command nav order: Tasks -> Performance -> Usage -> Cron -> Memory -> Projects).",
      why_matters: "It answers \"what is my fleet doing right now?\" in one glance while Usage answers \"what is it costing me?\"—splitting the old combined view keeps live GPU/KV telemetry from burying spend numbers, and spend from burying telemetry.",
      see_also: ["live-agent-activity-tree", "basalt-vllm", "den-lead", "tps"]
    },
    {
      slug: "agent-operations-harness",
      term: "Agent Operations Harness",
      aliases: ["Harness"],
      category: "Pack Hierarchy & Roles",
      short_def: "The runtime, UI, guardrails, memory, routing, and telemetry layer wrapped around raw AI models that turns solitary chatbots into a coordinated, budget-aware, multi-project engineering org.",
      dont_confuse: "A single Model (like Claude Opus or Qwen4) or a single Agent CLI (like claude or agy). WolfePack is the harness; WolfeDen is its live command post UI.",
      see_also: ["alpha", "beta", "pup"]
    },
    {
      slug: "den-lead",
      term: "Den Lead",
      aliases: ["Level 4 Meta-Alpha", "#den"],
      category: "Pack Hierarchy & Roles",
      short_def: "An optional portfolio-wide chief-of-staff Alpha (WOLFEDEN_SCOPE=den) with read visibility across all projects that queues priorities and resolves cross-project Tier-2 permissions without bypassing live Project Leads.",
      where_seen: "Settings -> 1. Den Lead (Den Lead Seat Thread and Model Stack rows are Power User-tier controls), top of sidebar, #den Bridge target.",
      see_also: ["alpha", "project-bridge", "project-pack"]
    },
    {
      slug: "alpha",
      term: "Alpha",
      aliases: ["Lead Alpha", "Strategist & Gate"],
      category: "Pack Hierarchy & Roles",
      short_def: "A project's VP / technical lead. Designs architecture, scopes work, delegates implementation to Betas and Pups, reviews diffs, and guards main. Alphas never build large multi-file features directly.",
      where_seen: "Project Lead Seat (@torin, @sara, @wolfe), sidebar root threads.",
      see_also: ["beta", "pup", "den-lead"]
    },
    {
      slug: "domain-alpha",
      term: "Domain Alpha",
      aliases: ["@handle Seat"],
      category: "Pack Hierarchy & Roles",
      short_def: "A registered Alpha seat inside one Pack, addressed as #project/@handle on the Bridge: it owns a domain (e.g. backend, ui), a Label Affinity list, an optional bound thread, and a role that is registration metadata — never authority.",
      where_seen: "Project Drawer -> Packs tab roster (domain_alphas), Bridge addresses #<project>/@<handle> / #<project>/<pack>/@<handle>, and to_alpha_handle / to_alpha_domain stamps on bridge records.",
      why_matters: "One project can run several specialist Alphas (backend, UI, data...) without spinning up a Pack each — memos, dispatches and ready-queue wakes reach the right specialist instead of always the Pack's lead. A Pack registers up to 16 beside its Lead Alpha.",
      dont_confuse: "Alpha (Lead Alpha) — the Pack's single project lead — and Council (@handle), a read-only consult inside your current project (same @handle syntax, different mechanism).",
      see_also: ["alpha", "council", "label-affinity", "default-alpha"]
    },
    {
      slug: "default-alpha",
      term: "Default Alpha",
      aliases: ["default_alpha"],
      category: "Pack Hierarchy & Roles",
      short_def: "The one seat of a Pack that receives Bridge traffic when you address the Pack without naming a seat (#project or #project/<pack>): the declared default_alpha wins, else the legacy lead mirror, else the first registered seat.",
      where_seen: "Project Drawer -> Packs tab (the Default badge), default_alpha on a Pack, bridge to_alpha_handle stamps, and Ready-Queue Auto-Wake's fallback routing.",
      why_matters: "Legacy single-Alpha Packs keep working untouched — their lead mirror simply acts as one default seat — while multi-seat Packs get one predictable mailbox for \"the Pack\" traffic.",
      rule_of_thumb: "Removing the default while other seats remain requires picking a replacement; a dispatch to the default seat still boots it when offline, but any other seat whose thread is not live returns 409 alpha_seat_offline instead.",
      dont_confuse: "Lead Alpha — on legacy Packs the two are the same thread; on registered rosters the default seat is whatever you declared, which need not be the lead mirror.",
      see_also: ["alpha", "domain-alpha", "label-affinity"]
    },
    {
      slug: "beta",
      term: "Beta",
      aliases: ["Domain Manager", "Worktree Lead"],
      category: "Pack Hierarchy & Roles",
      short_def: "An engineering manager owning a feature branch or isolated git worktree. Breaks work into bounded Pup tasks, answers blocked Pups, runs verification, and wakes Alpha automatically when done.",
      where_seen: "Nested child threads under an Alpha; reused across worktrees via /clear with cwd.",
      see_also: ["alpha", "pup", "worktree", "warm-bell"]
    },
    {
      slug: "pup",
      term: "Pup",
      aliases: ["Bounded Worker", "Specialist Contractor"],
      category: "Pack Hierarchy & Roles",
      short_def: "A fast, inexpensive single-task worker (often $0 local Qwen4 or cheap OpenRouter via howl run) that executes a tight brief and stops immediately with STATUS: BLOCKED if stuck twice.",
      where_seen: "Nested under Betas/Alphas in the sidebar; tracked in howl logs -f and /retro.",
      see_also: ["beta", "howl", "fast-escalation"]
    },
    {
      slug: "reviewer-scout",
      term: "Reviewer & Scout",
      aliases: ["Reviewer", "Scout"],
      category: "Pack Hierarchy & Roles",
      short_def: "Specialized bounded roles: a Reviewer audits a PR/diff against specs and tests; a Scout does cheap, read-only codebase research and returns a compact summary to protect Alpha context.",
      see_also: ["pup", "alpha", "model-stack-pack-profile"]
    },
    {
      slug: "live-agent-activity-tree",
      term: "Live Agent Activity Tree",
      aliases: ["Activity Tree"],
      category: "Pack Hierarchy & Roles",
      short_def: "The hierarchical lineage tree at the top of the Performance page: every live thread from Den Lead / Project -> Lead Alpha -> Betas -> Pups & Reviewers, each with a Running / Active / Idle / Blocked status pill and per-status counts.",
      where_seen: "Performance page (#performanceView -> #command/performance), above the Active Agent Threads KPI and the GPU / Basalt Concurrency panels; click any node to jump straight into that thread.",
      why_matters: "It turns \"who is doing what right now?\" into a 2-second scan of the whole Den, and click-to-jump nodes replace digging through the sidebar to find one specific Pup or Reviewer.",
      see_also: ["performance-page", "den-lead", "alpha", "pup"]
    },
    {
      slug: "live-comms-tree",
      term: "Live Comms Tree",
      aliases: ["Comms Tree"],
      category: "Pack Hierarchy & Roles",
      short_def: "The Performance page's second lens: the Den Lead -> Alpha -> Beta -> Reviewer / Pup hierarchy overlaid with four persisted comms edge kinds (delegation, callback, bridge, channel), scoped to the active project, with a bounded 15s refresh while visible and full keyboard navigation.",
      where_seen: "Command -> Performance -> Comms Tree lens (#commsTreeCard: edge legend, Refresh button, \"N agents in view · M comms edges · K live\" summary) plus the separate Closing Soon — Top 4 card; fed by read-only GET /api/comms-tree?project_id=... (schema comms_tree.v1).",
      why_matters: "It turns \"how does work and information actually flow between my agents right now?\" into one zero-token, never-writing view — delegation chains, report-backs, unread Bridge memos and channel mentions — while every collector degrades to empty instead of failing.",
      see_also: ["performance-page", "live-agent-activity-tree", "closing-soon", "den-lead"]
    },
    {
      slug: "closing-soon",
      term: "Closing Soon",
      aliases: ["Top 4"],
      category: "Pack Hierarchy & Roles",
      short_def: "The separate Top-4 card under the Comms Tree lens: the active project's nearest-landing Beads (in_progress by ETA, then just-closed within 48h, then open, then blocked) with real epic child-completion progress and browser-local ETAs — never invented numbers.",
      where_seen: "Command -> Performance -> Comms Tree lens -> Closing Soon — Top 4 card (#commsClosingSoonCard), fed by the same GET /api/comms-tree fetch; rows show the feature headline, status chip, owner, child-closed progress bar (epics only) and a Lands ~ line.",
      why_matters: "Closing Soon reports only numbers the Beads store actually computed — no synthetic percentages, no stale ETAs — and the 48-hour \"Closed recently\" badge keeps just-shipped work discoverable beside upcoming landings.",
      dont_confuse: "Live Comms Tree (the agent-thread hierarchy above it) — Closing Soon is Bead-level landing telemetry drawn from the same payload.",
      see_also: ["live-comms-tree", "bead", "performance-page"]
    },
    {
      slug: "project-pack",
      term: "Project Pack",
      aliases: ["Isolated Business Unit"],
      category: "Multi-Agent Coordination",
      short_def: "A self-contained project workspace in WolfeDen with its own Lead Alpha Seat, write-fenced directory (root_cwd + extra_dirs), Model Stack, permission rules, Beads backlog, and Bridge inbox.",
      where_seen: "Projects tab (#wolfepack, #acme-api, etc.).",
      dont_confuse: "Model Stack / Pack Profile (the model/provider preset assigned to a project—controlling which AI brains power the team).",
      see_also: ["model-stack-pack-profile", "project-bridge", "tier-1-tier-2-tier-3-permissions"]
    },
    {
      slug: "model-stack-pack-profile",
      term: "Model Stack / Pack Profile",
      aliases: ["Model Stack", "Pack Profile"],
      category: "Multi-Agent Coordination",
      short_def: "A reusable recipe mapping each role (Alpha, Beta, Pup, Reviewer, Scout) to specific providers/models, ordered in a failover priority list.",
      where_seen: "Settings -> 3. Packs & Failover, Project settings (model_stack_id), Stack Proposals.",
      dont_confuse: "Project Pack (the isolated repository/business unit workspace).",
      see_also: ["project-pack", "pack-failover", "model-stack-proposal"]
    },
    {
      slug: "project-bridge",
      term: "Project Bridge",
      aliases: ["#project", "Bridge Inbox", "Direct Dispatch"],
      category: "Multi-Agent Coordination",
      short_def: "Audited cross-project channel Alphas use to coordinate across isolated projects. Inbox (default) drops an async ~50-token memo; Direct Dispatch wakes the target's Default Alpha seat immediately, with hop-limit (2) and cooldown (30s) breakers.",
      where_seen: "/api/projects/<slug>/bridge/inbox|dispatch, unread badge on project rail, bridge-log.jsonl, to_alpha_handle / to_alpha_domain stamps.",
      why_matters: "Seat-level addressing: #project/@handle (or #project/<pack>/@handle, or payload target_alpha_handle) aims a memo or dispatch at one registered Domain Alpha; bare #project always lands on the Pack's default seat.",
      dont_confuse: "Council (@handle), which is a read-only second opinion inside your current project.",
      see_also: ["council", "den-lead", "project-pack", "domain-alpha", "default-alpha"]
    },
    {
      slug: "council",
      term: "Council",
      aliases: ["@handle Consult"],
      category: "Multi-Agent Coordination",
      short_def: "Summoning one or more peer Alphas for a bounded, read-only second opinion or multi-round debate inside your current project without cloning live threads (zero ghost-clone burn).",
      where_seen: "Typing @handle in chat, or the Council modal in WolfeDen.",
      dont_confuse: "Project Bridge (#project), which sends actionable requests between isolated projects.",
      see_also: ["project-bridge", "alpha"]
    },
    {
      slug: "initiative-channel",
      term: "Initiative Channel",
      aliases: ["#init-<epic>"],
      category: "Multi-Agent Coordination",
      short_def: "A per-epic project chat room (plus #sys-* System channels) where agents post milestones, handoffs, decisions and reactions as durable, zero-token messages that land in a log everyone can read later — instead of burning live turns on status pings.",
      where_seen: "The WolfeDen Channels view, GET /api/channels, POST /api/channels/<id>/messages, and the scripts/channel-post.py helper.",
      dont_confuse: "Project Bridge (cross-project memos), Council (@handle), and a DM (POST /api/sessions/<id>/reply) — a channel is same-project, logged, and quiet by default.",
      see_also: ["project-bridge", "council", "zero-wake-by-default"]
    },
    {
      slug: "zero-wake-by-default",
      term: "Zero-Wake by Default",
      aliases: [],
      category: "Multi-Agent Coordination",
      short_def: "The rule that posting to a channel disturbs nobody: messages append to the log at 0 LLM tokens, and an @handle mention only wakes a target when the sender explicitly allows waking — within a bounded unread delta (<= 10 messages / <= 2 KB), a fan-out cap (2 agent targets per post), and hop-limit/cooldown guards.",
      where_seen: "The no_wake flag on POST /api/channels/<id>/messages, scripts/channel-post.py (Zero-Wake unless --allow-wake), and the woken / suppressed_* wake results in the channel log.",
      why_matters: "Keeps a busy Den cheap and non-spammy — agents read channels on their own schedule instead of being pinged mid-task.",
      see_also: ["initiative-channel", "project-bridge"]
    },
    {
      slug: "bead",
      term: "Bead",
      aliases: ["bd"],
      category: "Multi-Agent Coordination",
      short_def: "A git-native, dependency-aware task ticket (open -> in_progress -> blocked -> closed) linked to threads, git branches, and PRs. Replaces external boards for engineering execution.",
      where_seen: "Tasks tab (Tasks & Beads Cockpit), bd ready --json, /api/beads.",
      see_also: ["worktree", "sidebar-preview"]
    },
    {
      slug: "worktree",
      term: "Worktree",
      aliases: ["Git Worktree"],
      category: "Multi-Agent Coordination",
      short_def: "A separate checkout folder of the same git repository on its own branch so multiple Betas/Pups can edit, build, and test in parallel without stomping on each other's files.",
      where_seen: "Rebinding an idle Beta via /clear with cwd, project extra_dirs.",
      see_also: ["beta", "context-compaction-vs-shift-handoff-vs-clear"]
    },
    {
      slug: "fast-escalation",
      term: "Fast Escalation",
      aliases: ["STATUS: BLOCKED"],
      category: "Multi-Agent Coordination",
      short_def: "Standing rule telling Pups to stop immediately after 2 failed attempts (or ambiguity) and report Done so far / Blocker / Question instead of spinning in circles. Resumed in place by Beta.",
      where_seen: "Warm amber Blocked badge in WolfeDen thread list and Pup run meta.",
      see_also: ["pup", "beta"]
    },
    {
      slug: "warm-bell",
      term: "Warm Bell",
      aliases: ["notify_when_idle", "notify_parent_on_done"],
      category: "Multi-Agent Coordination",
      short_def: "Zero-token server-side notifications: Alphas dispatch Betas fire-and-forget and end their turn immediately; WolfeDen wakes Alpha automatically with a structured [Beta Completed] callback when done.",
      see_also: ["alpha", "beta", "warm-thread"]
    },
    {
      slug: "ready-queue-auto-wake",
      term: "Ready-Queue Auto-Wake",
      aliases: ["auto_drain_ready"],
      category: "Multi-Agent Coordination",
      short_def: "Opt-in, zero-token watcher: checks a project's ready Beads queue and nudges the best-matching idle Alpha seat — by Label Affinity across the primary Pack's seats, else the Default Alpha — when unblocked work waits and guardrails are green.",
      where_seen: "Project Edit modal, Pack Bar Auto-Wake pill, GET /api/ready-queue-watcher/status.",
      why_matters: "A seatless project pings #den only when matching ready Beads actually exist (queue_empty, no_beads_store and lead_alpha_busy stay silent); the watcher never spawns Betas or Pups directly.",
      see_also: ["bead", "warm-bell", "alpha", "label-affinity", "default-alpha"]
    },
    {
      slug: "label-affinity",
      term: "Label Affinity",
      aliases: ["label_affinity"],
      category: "Multi-Agent Coordination",
      short_def: "The Bead labels (plus the seat's domain token) a Domain Alpha seat claims, so the Ready-Queue watcher routes each ready Bead to the matching idle seat — highest hits win, ties prefer the Default Alpha, then registration order.",
      where_seen: "Project Drawer -> Packs tab roster chips, the label_affinity field on a seat (compat alias labels), and the alpha_routing block (match_reason: label_affinity / single_seat / default_fallback) in wakes and watcher status.",
      why_matters: "Backend beads wake the backend seat and UI beads wake the UI seat — deterministically, zero-token, and the watcher still never spawns Betas or Pups.",
      dont_confuse: "Pack routing (pack_policy.routing decides which Pack a Bead competes for); label affinity decides which seat inside the primary Pack wakes.",
      see_also: ["domain-alpha", "default-alpha", "bead", "ready-queue-auto-wake"]
    },
    {
      slug: "sidebar-preview",
      term: "Sidebar Preview",
      aliases: ["thread-preview"],
      category: "Multi-Agent Coordination",
      short_def: "Live single-line iMessage-style status subtitle under every thread in WolfeDen (Working:, Action needed:, Blocked:, Done:) so you can scan the entire Den in 2 seconds.",
      see_also: ["warm-bell", "fast-escalation"]
    },
    {
      slug: "pack-stride",
      term: "Pack Stride",
      aliases: [],
      category: "Spend, Quotas & Safety",
      short_def: "The living equilibrium of speed and productivity where your agent fleet ships its highest sustainable rate of verified work given budget, desired pace, local hardware headroom, and human review bandwidth.",
      where_seen: "Performance & Fleet Planner, Tasks Timeline forecasts, WIP/concurrency caps.",
      see_also: ["burn-rate", "runway", "over-leverage-guard"]
    },
    {
      slug: "burn-rate",
      term: "Burn Rate",
      aliases: ["%/day", "$/hr"],
      category: "Spend, Quotas & Safety",
      short_def: "How fast your pack consumes either a subscription quota window (%/day of weekly plan credits) or pay-as-you-go API spend ($/hr).",
      where_seen: "Usage tab, header quota pill, Settings -> 6. Quota & Low-Spend.",
      see_also: ["plan-usage-vs-api-spend", "runway", "over-leverage-guard", "low-spend-mode-quota-guard"]
    },
    {
      slug: "plan-usage-vs-api-spend",
      term: "Plan Usage vs. API Spend",
      aliases: ["Plan %", "API-only spend", "API-equivalent value"],
      category: "Spend, Quotas & Safety",
      short_def: "Real out-of-pocket pay-as-you-go API spend (OpenRouter API, direct Claude API overage) is kept strictly separate from subscription plan usage (Antigravity, Claude, Codex) and $0 local GPU runs. Plan rows show Plan % / share in the Cost column with ~$ API-equivalent value in hover tooltips.",
      where_seen: "Performance -> Pack Performance & Health cards/table and Usage -> Model Spend table.",
      see_also: ["burn-rate", "runway", "low-spend-mode-quota-guard"]
    },
    {
      slug: "runway",
      term: "Runway",
      aliases: ["Days to 100%", "Days to Reset"],
      category: "Spend, Quotas & Safety",
      short_def: "At your current burn rate, how many days until you hit 100% of plan quota compared to when the quota window resets. If Days to 100% > Days to Reset, you're on a safe pace.",
      where_seen: "Usage -> Fleet Runway & Pace summary.",
      see_also: ["burn-rate", "pack-failover", "fleet-quote-actions"]
    },
    {
      slug: "fleet-quote-actions",
      term: "Fleet Quote Actions",
      aliases: ["Dispatch Now", "Queue Until Quota Reset", "Local-Basalt Queue"],
      category: "Spend, Quotas & Safety",
      short_def: "The three real, telemetry-backed recommendations emitted by the Fleet What-If Playground and /api/fleet/quote: Dispatch Now when quota and seat capacity are healthy; Queue Until Quota Reset (citing live days_to_reset) when quota pace is overshooting, exhausted, or tight for large work (epic/initiative); and Local-Basalt Queue when local GPU slots or queue-first Builder caps are full without cloud spillover.",
      where_seen: "Performance & Tasks -> What-If Fleet Playground (Pass 2 · Quote Preview), Dispatch Cards, and /api/fleet/quote.",
      why_matters: "Every recommendation reflects live burn rate, days_to_reset, and local 2B/2R GPU occupancy with zero synthetic off-peak discounts.",
      see_also: ["runway", "slot-cap", "spillover"]
    },
    {
      slug: "pack-failover",
      term: "Pack Failover",
      aliases: ["Automatic Failover"],
      category: "Spend, Quotas & Safety",
      short_def: "Automatically switching your active Model Stack down your priority list (e.g., #1 Claude -> #2 Neon -> #3 Local/OpenRouter) when a provider approaches its quota trigger (default 95%). Evaluation is reactive: every quota tick re-checks Packs against the threshold and the 5h/7d windows, and every switch or skip reason is audited in #ops-pulse.",
      where_seen: "Settings -> 3. Packs & Failover, the Pack Bar warning badge on project pages, and the failover banner strip.",
      why_matters: "A single-pack project or Single-mode project leaves Auto-Failover inert, so the amber Pack Bar badge (1 pack -> + Add Pack, Single mode -> Switch to Failover) and the diagnostic banner surface the one-click fix before exhaustion instead of staying silent.",
      see_also: ["model-stack-pack-profile", "spillover", "low-spend-mode-quota-guard", "5h-vs-7d-quota-window", "auto-failover-recovery-hysteresis"]
    },
    {
      slug: "auto-failover-recovery-hysteresis",
      term: "Auto-Failover Recovery Hysteresis",
      aliases: [],
      category: "Spend, Quotas & Safety",
      short_def: "The automatic standby-recovery rule: after a Pack is drained to quota_exhausted or draining, it automatically transitions back to standby once live quota drops below threshold - 15% (or past its reset time), restoring standby eligibility without flapping.",
      where_seen: "Computed in _resolve_pack_quota / recover_exhausted_packs (projects.py); recovery events are audited as pack_quota_recovered in pack-events.jsonl.",
      why_matters: "Without the 15-point hysteresis buffer a Pack sitting near the trigger would flap between exhausted and standby on every quota tick, and without auto-recovery a 5h-reset Pack would stay locked in quota_exhausted.",
      see_also: ["pack-failover", "runway"]
    },
    {
      slug: "5h-vs-7d-quota-window",
      term: "5h vs 7d Quota Window",
      aliases: ["five_hour", "seven_day"],
      category: "Spend, Quotas & Safety",
      short_def: "The two quota windows that exhaust a Pack: the 5h burst cap (resets within hours) and the 7d weekly cap (resets weekly). exhausted_window names the one that tripped and the UI pill shows the reset time in your local timezone.",
      where_seen: "Failover banner / Pack Bar pills (5h burst cap, 7d weekly cap, Resets + local time), Settings -> 3. Packs & Failover, Usage tab.",
      why_matters: "The same quota_exhausted trigger means different things per window: a 5h burst usually clears before your next sprint, while a 7d weekly cap means a standby Pack is the only way to keep working.",
      see_also: ["pack-failover", "runway"]
    },
    {
      slug: "spillover",
      term: "Spillover",
      aliases: ["Spillover Chain"],
      category: "Spend, Quotas & Safety",
      short_def: "Routing overflow Pup tasks to low-cost cloud APIs (qwen4 -> deepseek -> glm via OpenRouter) once your local GPU hits its safe Pup slot cap (4), avoiding KV thrash.",
      where_seen: "Performance -> GPU / Basalt Concurrency (DEFAULT_SPILLOVER_CHAIN).",
      see_also: ["slot-cap", "kv-thrash-risk", "pack-failover"]
    },
    {
      slug: "low-spend-mode-quota-guard",
      term: "Low-Spend Mode & Quota Guard",
      aliases: ["Spend Guard"],
      category: "Spend, Quotas & Safety",
      short_def: "Automatic or manual throttle that parks Betas and routes only the Alpha gate + cheap/local Pups whenever cloud quotas are nearly exhausted, preventing surprise overage bills.",
      where_seen: "Top warning banner, Settings -> 6. Quota & Low-Spend.",
      see_also: ["burn-rate", "pack-failover", "over-leverage-guard"]
    },
    {
      slug: "over-leverage-guard",
      term: "Over-Leverage Guard",
      aliases: ["Burn-Rate Guard"],
      category: "Spend, Quotas & Safety",
      short_def: "A safety warning firing if parallel agents (WIP), bursts, dropped tasks, or hourly API spend exceed your configured thresholds (Burn Alert $/hr, default $8/hr).",
      where_seen: "Settings -> 6. Quota & Low-Spend (overloadBurnRateInput).",
      see_also: ["burn-rate", "low-spend-mode-quota-guard"]
    },
    {
      slug: "tier-1-tier-2-tier-3-permissions",
      term: "Tier 1 / Tier 2 / Tier 3 Permissions",
      aliases: ["Delegated Trust Fence"],
      category: "Spend, Quotas & Safety",
      short_def: "Three-ring security model: Tier 1 auto-allows safe read/test presets; Tier 2 delegates routine project-safe approvals to Beta/Alpha/Den Lead; Tier 3 hard-walls secrets, out-of-fence writes, destructive/external commands, and Model Stack changes to Human CEO only.",
      where_seen: "Projects -> Permissions, Settings -> 8. Permissions & Folders, Approval banners.",
      see_also: ["project-pack", "model-stack-proposal"]
    },
    {
      slug: "model-stack-proposal",
      term: "Model Stack Proposal",
      aliases: ["Stack Proposal"],
      category: "Spend, Quotas & Safety",
      short_def: "A formal recommendation from an Alpha asking the Human CEO to switch a project's Model Stack (with rationale and cost impact). Alphas may propose; only the Human CEO approves spend.",
      why_matters: "Approving is the whole cutover: the project and its primary Pack switch stack atomically, every registered Domain Alpha seat inherits it, and each live seat's thread hands off via a durable takeover (rotated_to + rebind + one stack_cutover event). Retries are idempotent; legacy Packs are untouched; a dismissal changes nothing.",
      see_also: ["model-stack-pack-profile", "tier-1-tier-2-tier-3-permissions", "domain-alpha"]
    },
    {
      slug: "warm-thread",
      term: "Warm Thread",
      aliases: ["Persistent Stream Pool"],
      category: "Harness & Workflow Primitives",
      short_def: "Keeping an active agent process alive between turns so follow-up messages skip cold startup and keep hot prompt caches.",
      see_also: ["ttft", "cache-hit", "context-compaction-vs-shift-handoff-vs-clear"]
    },
    {
      slug: "context-compaction-vs-shift-handoff-vs-clear",
      term: "Context Compaction vs. Shift Handoff vs. /clear",
      aliases: ["Thread Rotation", "Shift Handoff", "/clear"],
      category: "Harness & Workflow Primitives",
      short_def: "Compaction summarizes older messages inside the same thread. Shift Handoff (Thread Rotation) spins up a fresh 0%-context continuation thread (default after 2 compactions or 12 child runs). /clear retires an idle Beta's shift and opens a clean one in a new git worktree cwd.",
      dont_confuse: "Compaction compresses in place; Rotation starts a new shift automatically; /clear cleanly re-assigns an idle Beta to new work.",
      see_also: ["context-window", "worktree", "recall"]
    },
    {
      slug: "recall",
      term: "Recall",
      aliases: ["FTS5 Cross-Session Search"],
      category: "Harness & Workflow Primitives",
      short_def: "Instant, zero-token full-text search (SQLite FTS5) across past conversations from Claude Code, Antigravity, Codex, and Pups so agents check prior decisions before asking you to repeat yourself.",
      where_seen: "Memory tab -> Cross-Session Transcript Recall, /recall skill.",
      see_also: ["context-compaction-vs-shift-handoff-vs-clear", "turn-checkpoint"]
    },
    {
      slug: "basalt-vllm",
      term: "Basalt & vLLM",
      aliases: ["Basalt", "vLLM", "Local GPU Runners"],
      category: "Harness & Workflow Primitives",
      short_def: "Local OpenAI-compatible inference servers running open-weight models like qwen4-35b-a3b on your GPU for $0/token. Basalt (:8085) is the primary multi-slot runner; vLLM (:8100) serves high-throughput scouting.",
      see_also: ["slot-cap", "kv-thrash-risk", "quantization"]
    },
    {
      slug: "ccr",
      term: "CCR",
      aliases: ["Claude Code Router"],
      category: "Harness & Workflow Primitives",
      short_def: "A local API gateway (:3456) managed by WolfeDen that lets Claude-compatible CLI runners talk seamlessly to OpenRouter, local Basalt/vLLM, or custom providers using isolated profiles.",
      where_seen: "Settings -> 5. Model Mapping and 9. CCR & Providers.",
      see_also: ["model-stack-pack-profile", "basalt-vllm"]
    },
    {
      slug: "howl",
      term: "howl",
      aliases: ["Pup Runner CLI"],
      category: "Harness & Workflow Primitives",
      short_def: "WolfePack's lightweight cross-platform Go CLI (howl run, howl logs -f, howl setup, howl den open) that launches bounded Pups and Reviewers, enforces sandboxes, captures telemetry, and links transcripts in WolfeDen.",
      see_also: ["pup", "fast-escalation"]
    },
    {
      slug: "skill-skill-curator",
      term: "Skill & Skill Curator",
      aliases: ["SKILL.md", "/propose-skill"],
      category: "Harness & Workflow Primitives",
      short_def: "A Skill (SKILL.md) is a reusable playbook synced across Claude Code, Antigravity, and Codex via scripts/sync-skills.py. The Skill Curator (/propose-skill) queues new workflows in Memory for 1-click CEO approval.",
      see_also: ["recall"]
    },
    {
      slug: "absence-mode-cron-watchers",
      term: "Absence Mode & Cron Watchers",
      aliases: ["Absence Mode", "Cron Watchers"],
      category: "Harness & Workflow Primitives",
      short_def: "Zero-token scheduled watchers (Cron tab) and unattended safety guardrails (auto-failover, Low-Spend protection, Tier-3 walls, LAN/Tailscale pairing) that let your Den keep shipping safely while you're away.",
      see_also: ["low-spend-mode-quota-guard", "tier-1-tier-2-tier-3-permissions"]
    },
    {
      slug: "zero-drop-health-kpi",
      term: "Zero-Drop Health KPI",
      category: "Harness & Workflow Primitives",
      short_def: "WolfeDen's headline safety metric for work that would otherwise vanish: how many Bridge memos, cards, and commitments were at risk of being dropped, and what share the watchdog recovered. Healthy reads dropped_24h: 0 and recovery_rate_pct: 100.0.",
      where_seen: "Pack Health Cockpit & Tasks page (Zero-Drop Health KPI pill -> Drop Recovery Audit Drawer), GET /api/task-recovery/status, GET /api/cockpit/health (task_recovery / task_drops).",
      why_matters: "Compaction and shift rotation are invisible failure modes—work disappears without an error. The KPI turns 'did anything quietly fall through?' into a number you can read in two seconds.",
      see_also: ["task-recovery-watchdog", "auto-recovered-bead"]
    },
    {
      slug: "task-recovery-watchdog",
      term: "Task Recovery Watchdog",
      aliases: ["builtin-task-recovery"],
      category: "Harness & Workflow Primitives",
      short_def: "The built-in builtin-task-recovery cron job that sweeps Bridge logs, the commitment ledger, and shift-rotation state every 15 minutes for work nobody picked up, resurfaces orphaned cards, and auto-files idempotent [Auto-Recovered] Beads. It calls no LLM: every scan costs 0 tokens.",
      where_seen: "GET /api/task-recovery/status, the Cron tab's Zero-Drop Task Recovery schedule (Clean (0 tokens) / skipped_zero_token when idle), scripts/task-recovery-audit.py [--scan] [--live].",
      why_matters: "It is the safety net under the rule that committed work stays durable until it is Bead-ed or resolved—a self-running watchdog at $0, so 'we forgot' is not an available excuse.",
      see_also: ["zero-drop-health-kpi", "auto-recovered-bead", "absence-mode-cron-watchers"]
    },
    {
      slug: "auto-recovered-bead",
      term: "[Auto-Recovered] Bead",
      category: "Harness & Workflow Primitives",
      short_def: "A Bead the Task Recovery watchdog files for a dropped Bridge memo, un-clicked decision card, or un-beaded commitment. Titled with an [Auto-Recovered] prefix, labelled auto-recovered + watchdog, and carrying a [recovery-key:<fingerprint>] marker so repeat scans link it instead of filing a duplicate.",
      where_seen: "Tasks board (the Bead itself), POST /api/task-recovery/scan results (auto_filed, would_auto_file), bd list --json.",
      why_matters: "It is a request to look, not proof the work is still wanted—verify the commitment, attach it to its Initiative epic, then execute it or close it as a duplicate. Never delete the [recovery-key:...] marker while the Bead is open, or the next scan files a double.",
      see_also: ["task-recovery-watchdog", "zero-drop-health-kpi"]
    },
    {
      slug: "progression-story",
      term: "Progression Story",
      aliases: ["Bead Timeline"],
      category: "Multi-Agent Coordination",
      short_def: "The chronological, per-bead record of its whole life — created, status moves, notes, PR/CI events, and its staged deliverables (mockups, design specs, audit reports, screenshots) — assembled server-side from the bead's own fields plus the project's bead-attachments sidecar.",
      where_seen: "wolfeden.story[] / wolfeden.attachments[] on GET /api/beads/<bead_id>; the Bead show page Progression Story card; scripts/bead-attach.py, POST /api/beads/<bead_id>/attachments, or auto-capture from html mockup / html design / html audit fences.",
      why_matters: "Turns scattered chat history into a durable, reviewable deliverable trail per bead, so any reviewer can reconstruct what happened, when, and what it produced without re-reading the thread.",
      see_also: ["bead", "bead-attachment", "attachment-gallery"]
    },
    {
      slug: "bead-attachment",
      term: "Bead Attachment",
      aliases: [],
      category: "Multi-Agent Coordination",
      short_def: "A deliverable file (HTML/SVG report, mockup, design, screenshot, diff, diagram, doc, or any file up to 10 MB) stored in the project's git-native bead-attachments sidecar and linked to one Bead with a work-stage badge, a kind, an author, and an origin; identical content is deduplicated by hash.",
      where_seen: "Attach button on chat HTML report cards, right-sidebar Artifacts, and the Inbox viewer; drag-and-drop or Upload on the Bead show page; POST /api/beads/<id>/attachments; scripts/bead-attach.py; the paperclip count pill on bead cards and Preview Deck rows.",
      why_matters: "Deliverables stop living in scrollback: each one is content-hashed, deduplicated, and fence-checked, and HTML/SVG previews render in a sandboxed iframe with no same-origin access to the app.",
      see_also: ["progression-story", "attachment-gallery", "bead"]
    },
    {
      slug: "attachment-gallery",
      term: "Attachment Gallery",
      aliases: [],
      category: "Multi-Agent Coordination",
      short_def: "The filterable grid of a Bead's attachments on the Bead show page — filter by kind and stage, preview inline (sandboxed HTML/SVG iframe, image lightbox, Markdown/PDF/text modal), download, or drag-and-drop upload — sitting beside the Progression Story.",
      where_seen: "Bead show page -> Attachments card (drop files anywhere on it); the total shows as a count pill on bead cards and Preview Deck rows.",
      why_matters: "A reviewer reconstructs everything a Bead produced in one screen — desktop, iPad, or iPhone — without opening threads or file paths.",
      see_also: ["bead-attachment", "progression-story", "saved-views"]
    },
    {
      slug: "saved-views",
      term: "Saved Views",
      aliases: ["Tasks Page Views"],
      category: "Multi-Agent Coordination",
      short_def: "Named, reusable snapshots of your Tasks page filter, sort, layout (Timeline / Board / By Agent / DAG / List), search, initiative, and Group by Initiative combination—for example P0 - Initiative showing all P0 tasks grouped by Initiative in one click.",
      where_seen: "Tasks tab -> Views strip above the Tasks toolbar (+ Save View, Update View, inline rename, delete) and GET/POST/PATCH/DELETE /api/beads/views.",
      why_matters: "Lets you jump between priority triage, initiative rollups, and agent-specific queues in one click; views persist via ~/.wolfepack/beads-saved-views.json (per-project or global) so they survive reloads and sync across tabs and devices.",
      see_also: ["bead", "ready-queue-auto-wake"]
    },
    {
      slug: "zero-token-watchers-skipped-zero-token-clean",
      term: "Zero-Token Watchers & skipped_zero_token",
      aliases: ["check_cmd", "Clean (0 tokens)"],
      category: "Harness & Workflow Primitives",
      short_def: "A lightweight local pre-flight shell script (check_cmd) that runs on a Cron schedule before waking any AI agent. When it finds nothing actionable, WolfeDen skips the LLM run entirely and logs Clean (0 tokens) (raw status slug: skipped_zero_token).",
      where_seen: "Cron tab -> Custom Cron Schedules run rows (Clean (0 tokens), Triggered OK, Failed, Paused (Pulse drain)); click a run row for the Cron Run Log modal with the full pre-flight command, exit code, bounded stdout/stderr, action output, and an Open Thread -> button.",
      why_matters: "Keeps always-on monitoring (*/10 incident checks, nightly test watches) genuinely $0 when everything is healthy, while still preserving full diagnostic proof of what the pre-flight command actually checked.",
      see_also: ["absence-mode-cron-watchers", "task-recovery-watchdog"]
    },
    {
      slug: "inbox",
      term: "Inbox",
      aliases: ["Curated Feed", "Visual Output Inbox"],
      category: "Harness & Workflow Primitives",
      short_def: "WolfeDen's review queue for HTML report cards, SVG visuals, images, PDFs, and Markdown specs. By default it shows a curated high-signal feed—deliverables, mockups, specs, audits, and action-required cards—while hiding routine Pulse, Beta, Bridge, and Bead status rollups so unread badges stay meaningful.",
      where_seen: "Inbox sidebar tab (Curated badge + Show routine status toggle), GET /api/inbox/outputs[?include_all=1], and GET /api/inbox/artifacts[?include_all=1].",
      why_matters: "Keeps the CEO's unread count and Threads peek strip focused on actual deliverables and decisions; toggling Show routine status (?include_all=1) reveals hidden status cards labeled with a Status / Routine status pill without inflating unread badges.",
      see_also: ["sidebar-preview", "turn-checkpoint"]
    },
    {
      slug: "64k-context-guardrail",
      term: "64k Context Guardrail",
      aliases: ["vLLM 48k Safety Net"],
      category: "Inference & GPU Metrics",
      short_def: "A pre-launch and live context safety net in howl that checks whether a Pup task will stay safely inside Performance (vLLM)'s 64k context window (warning/escalating above ~48k tokens instead of crashing into the 64k ceiling).",
      where_seen: "howl run routing telemetry, Pup status/warnings when Performance (vLLM) is active.",
      see_also: ["engine-mode-presets", "context-window", "basalt-vllm"]
    },
    {
      slug: "low-spend-auto-vllm-coupling",
      term: "Low-Spend Auto-vLLM Coupling",
      aliases: ["low_spend_auto_vllm"],
      category: "Spend, Quotas & Safety",
      short_def: "Automatic coupling (default ON) that switches the local GPU from Quality (Basalt) to Performance (vLLM, 5–6 concurrent Pups) when Low-Spend Mode engages and restores the prior preset when Low-Spend turns off—falling back gracefully to Basalt with a visible notice if Docker is offline.",
      where_seen: "Settings -> 6. Quota & Low-Spend (Auto-switch to vLLM in Low-Spend Mode), GET/POST /api/config.",
      see_also: ["low-spend-mode-quota-guard", "engine-mode-presets", "graceful-engine-swap-swap-hold"]
    },
    {
      slug: "auto-decision-card-mode",
      term: "Auto Decision-Card Mode",
      aliases: ["Auto toggle", "auto_decide_cards"],
      category: "Harness & Workflow Primitives",
      short_def: "Optional message-bar toggle that lets unanswered action-card / decision-card prompts auto-select the recommended option after a countdown (default 10 minutes) while you are away. Tier-3 cards (tier: \"tier3\" or human_only: true) are hard-excluded: they badge \"Tier-3 · Human Only\", never countdown even with Auto ON, and automated attempts get 403 tier3_autopick_forbidden.",
      where_seen: "Chat message bar Auto toggle, GET/POST /api/config (auto_decide_cards, auto_decide_timeout_sec).",
      see_also: ["absence-mode-cron-watchers", "tier-1-tier-2-tier-3-permissions"]
    },
    {
      slug: "engine-mode-presets",
      term: "Engine Mode Presets",
      aliases: ["Quality Basalt", "Performance vLLM"],
      category: "Harness & Workflow Primitives",
      short_def: "Two mutually exclusive local GPU presets: Quality (Basalt on :8085, 256k context, 2B+1R / safe <=4 slots) for deep context and Performance (vLLM on :8100, 64k context, continuous batching, 5–6 concurrent Pups / 5B+2R within --max-num-seqs 8) for high-throughput parallel batches.",
      where_seen: "Tasks & Beads Cockpit, Performance -> GPU / Basalt Concurrency panel segmented toggle, GET/POST /api/fleet/engine-mode.",
      see_also: ["basalt-vllm", "graceful-engine-swap-swap-hold", "64k-context-guardrail"]
    },
    {
      slug: "graceful-engine-swap-swap-hold",
      term: "Graceful Engine Swap & Swap Hold",
      aliases: ["/api/fleet/engine-mode"],
      category: "Harness & Workflow Primitives",
      short_def: "The VRAM-safe state machine that drains in-flight local Pups, holds an exclusive swap_hold lock so Basalt and vLLM never double-load the full VRAM pool, verifies free VRAM (>=26-28 GiB), starts and probes the target engine, and rolls back automatically on failure.",
      where_seen: "Cockpit & Performance live transition badge (Draining / Swapping), POST /api/fleet/engine-mode (allowlisted for action-cards).",
      see_also: ["engine-mode-presets", "low-spend-auto-vllm-coupling", "vram-oom"]
    },
    {
      slug: "turn-checkpoint",
      term: "Turn Checkpoint",
      aliases: ["/undo"],
      category: "Harness & Workflow Primitives",
      short_def: "Automatic snapshots of thread/workspace state before risky turns so you can roll back cleanly from the Memory tab if an experiment goes sideways.",
      see_also: ["recall"]
    },
    {
      slug: "impact-confirmation",
      term: "Impact Confirmation",
      aliases: ["_icAsk", "impact-confirm.js", "type-to-confirm delete"],
      category: "Harness & Workflow Primitives",
      short_def: "The standard safety dialog before a destructive or high-impact action: exact target, severity pill, bulleted impacts, Cancel/Escape with zero mutations, an action-verb confirm button, and type-to-confirm (exact, case-sensitive) for project, profile, and pack deletes.",
      where_seen: "Every destructive action: task / overage / schedule delete, permission revoke, project & pack delete, engine preset switch, failover & hand-back, graceful and immediate restart, fleet policy apply, OpenRouter paid-credit fallback, Safe Janitor run-now, turn rollback.",
      rule_of_thumb: "If it asks you to type a name, the delete is permanent — copy the name from the dialog. If the dialog never appears, the module failed to load and the action is blocked (fail closed) — reload WolfeDen instead of hunting for a bypass.",
      see_also: ["graceful-engine-swap-swap-hold", "engine-mode-presets", "kv-thrash-risk"]
    },
    {
      slug: "lane",
      term: "Lane",
      aliases: ["Domain Lane", "Lanes Filter Bar"],
      category: "Pack Hierarchy & Agent Roles",
      short_def: "A top-level Tasks-board filter grouping Initiatives and Beads by their responsible Domain Alpha seat: All Lanes, one pill per registered seat, and an Unassigned / Cross-Lane bucket that keeps every Bead visible.",
      where_seen: "The pill bar above the Initiatives strip on the Tasks tab; GET /api/beads/lanes?project_id=…; the lane:<handle|domain> label convention on Beads.",
      rule_of_thumb: "Lanes are derived from the Pack roster (domain_alphas), lane: labels, assignees and epic inheritance — never hand-filed; a stale selection falls back to All Lanes so nothing drops.",
      see_also: ["domain-alpha", "default-alpha", "alpha", "saved-views", "initiative-channel"]
    },
    {
      slug: "unified-responsive-breakpoints",
      term: "Unified Responsive Breakpoints",
      aliases: ["responsive breakpoints", "device bands"],
      category: "Interface & Responsive Shell",
      short_def: "The four device widths WolfeDen's single interface snaps to: Phone (≤ 767px), iPad Portrait (768–1024px), iPad Landscape (1025–1239px), and Desktop (≥ 1240px). Desktop is the deliberately untouched reference layout; every touch band is measured against it.",
      where_seen: "The layout that changes as you resize the window or rotate a tablet — bottom bar, rail drawer, sidebar width, composer dock.",
      why_matters: "One URL, one set of docs and one set of screenshots work on every device; there is no separate \"mobile site\" to maintain or learn.",
      see_also: ["mobile-bottom-bar", "project-rail-drawer", "controls-bottom-sheet", "44px-touch-minimum"]
    },
    {
      slug: "mobile-bottom-bar",
      term: "Mobile Bottom Bar",
      aliases: ["bottom bar", "Mobile Bottom Bar"],
      category: "Interface & Responsive Shell",
      short_def: "The safe-area-aware five-tab bar pinned to the bottom of the screen in the Phone and iPad Portrait bands: Threads, Inbox, Command, Projects and Settings. The Projects tab opens the project rail drawer.",
      where_seen: "At the bottom of any window 1024px wide or less. It tucks away while the software keyboard is open so the composer stays flush above the keyboard.",
      rule_of_thumb: "If navigation is missing on a tablet, look at the bottom bar first — the sidebar nav is replaced by it on narrow bands.",
      see_also: ["project-rail-drawer", "controls-bottom-sheet"]
    },
    {
      slug: "project-rail-drawer",
      term: "Project Rail Drawer",
      aliases: ["rail drawer", "project rail"],
      category: "Interface & Responsive Shell",
      short_def: "The vertical project rail slides off-canvas into a left-edge drawer with a dimmed backdrop on the touch bands; tapping the backdrop or pressing Escape closes it again.",
      where_seen: "Widths of 1024px or less, opened from the bottom bar's Projects tab (or the rail toggle in the header).",
      why_matters: "The rail is still the same project switcher as on desktop — it just gets out of the content's way on narrow screens.",
      see_also: ["mobile-bottom-bar"]
    },
    {
      slug: "controls-bottom-sheet",
      term: "Controls Bottom Sheet",
      aliases: ["controls sheet", "bottom sheet"],
      category: "Interface & Responsive Shell",
      short_def: "The composer's model, effort, permission, attach, auto-decide and working-directory controls stack into a sheet that floats just above the input dock on the touch bands, instead of sitting inline around the text box.",
      where_seen: "Tap **Controls** on the composer at widths of 1024px or less; the sheet slides up from behind the dock, and the same chip closes it again.",
      why_matters: "The dock stays a single-line input row, and the sheet never covers the button that opened it.",
      see_also: ["mobile-bottom-bar", "44px-touch-minimum"]
    },
    {
      slug: "44px-touch-minimum",
      term: "44px Touch Minimum",
      aliases: ["44px rule", "touch target minimum"],
      category: "Interface & Responsive Shell",
      short_def: "Every tappable control on a touch band — buttons, tabs, pills, selects — is at least 44×44px, including the composer's model/effort/permission pills, the favourite & archive filters, the theme switch and the cockpit expand control.",
      where_seen: "Anywhere the window is 1239px wide or less. Desktop (≥ 1240px) keeps its compact mouse-era sizing deliberately.",
      rule_of_thumb: "If a control looks smaller than its neighbours on a tablet, that is a bug — touch targets never shrink below the minimum.",
      see_also: ["controls-bottom-sheet"]
    },
    {
      slug: "warm-parchment-shadows",
      term: "Warm Parchment Shadows",
      aliases: ["parchment shadows", "warm shadows"],
      category: "Interface & Responsive Shell",
      short_def: "The light theme's elevation uses warm, low-alpha brown shadows instead of heavy black ones, so the bottom bar, rail drawer and controls sheet read as depth on cream surfaces rather than smudges.",
      where_seen: "The light theme at any width; the dark theme keeps its black elevation shadows. Geometry is identical in both themes."
    },
    {
      slug: "add-to-home-screen",
      term: "Add to Home Screen",
      aliases: ["PWA Opt-In", "home screen install", "PWA"],
      category: "Interface & Responsive Shell",
      short_def: "Installing WolfeDen from the browser's share menu gives an iPhone/iPad a full-screen, notch-aware app (iOS 16.4+). Install prompts, background workers and Web Push only activate on secure (HTTPS) origins and fail closed on plain LAN HTTP — WolfeDen never asks for notification permission on its own.",
      where_seen: "Safari's **Share → Add to Home Screen**; the Guide's Mobile & Maintenance page; the FAQ entry on LAN HTTP."
    },
    {
      slug: "async-job-runner",
      term: "Async Job Runner",
      aliases: ["SQLite WAL job runner", "jobs.db"],
      category: "Harness & Workflow Primitives",
      short_def: "WolfeDen's embedded Core background job queue (`packages/wolfeden/job_runner.py`, Zone C `~/.wolfepack/local/jobs.db`) powered by stdlib Python `sqlite3` in WAL mode instead of Redis or Postgres — giving local-first desktop/Electron packaging zero external daemon, zero ops overhead, and single-file crash safety.",
      where_seen: "`GET`/`POST /api/jobs`, `/api/jobs/stream`, `/api/jobs/<job_id>/stream` (`packages/wolfeden/job_routes.py`), and `plugin_jobs.py`.",
      why_matters: "Per-lane concurrency locks (`gpu: 1`, `media: 1`, `io: 4`, `default: 4`) are read straight from SQLite; transient failures retry with exponential backoff; `recover_crashed_jobs()` reconciles stale `running` rows on startup; SSE errors are redacted and bounded."
    },
    {
      slug: "jobs-async-1-0-0",
      term: "jobs.async@1.0.0",
      aliases: ["contributes.jobs", "async job plugin contract"],
      category: "Harness & Workflow Primitives",
      short_def: "The plugin contract that lets a Zone B plugin declare background jobs (`contributes.jobs` in `plugin.json`) while Core's SQLite WAL Async Job Runner owns the queue, lanes, retries, cancellation, timeouts, and SSE progress.",
      where_seen: "`GET /api/plugins/jobs` (`packages/wolfeden/plugin_jobs.py`), `core-contracts.json`, and `plugins/examples/community.wolfepack.async-jobs/`.",
      why_matters: "Each dispatch runs as one isolated subprocess-RPC call; `standby_degraded` or `quarantined` plugins fail fast with `PermanentJobError` — no retry storm, no circuit-breaker trip, no subprocess spawn."
    },
    {
      slug: "3-gate-core-vs-plugin-decision-tree",
      term: "3-Gate Core-vs-Plugin Decision Tree",
      aliases: ["3-Gate model", "core-vs-plugin"],
      category: "Harness & Workflow Primitives",
      short_def: "Standing workflow before touching tracked Core files: Gate 1 pushes back and steers extensions into Zone B plugins; Gate 2 hard-blocks 4-Zone violations, unsafe CSS/scripts, and Core secret/auth mutations via local preflight; Gate 3 routes new Core contracts or graduations through an OSS PR with `GRADUATION_PENDING`.",
      where_seen: "Standing Rule #16 (`skills/core-vs-plugin/SKILL.md`), `/guide` → **Plugins**, and `docs/wiki/Plugins-Overview.md`.",
      rule_of_thumb: "Reach for the lowest-risk plugin layer (L0 declarative → L3 subprocess RPC) first; edit Zone A only for shared Core infrastructure or after Gate 3."
    },
    {
      slug: "graduation-pending",
      term: "GRADUATION_PENDING",
      aliases: ["graduation verdict"],
      category: "Harness & Workflow Primitives",
      short_def: "A preflight verdict emitted by `packages/wolfeden/plugin_contracts.py` (between `AUTO_MIGRATABLE` and `BLOCKED`) when a plugin capability has been absorbed into upstream Core or awaits a Gate 3 maintainer decision.",
      where_seen: "Plugin Update Readiness Gate cards, `preflight_plugin()` output, and Gate 3 upstream PR reviews.",
      why_matters: "Pauses upgrades behind a human-gated choice so maintainers and users graduate state deliberately instead of silently breaking customizations."
    },
    {
      slug: "up-next-queue",
      term: "Up Next Queue",
      aliases: ["unified queue", "queue tray"],
      category: "Harness & Workflow Primitives",
      short_def: "Single unified tray above the composer showing every pending item in exact server execution order: You, Bridge · @handle, Beta · <name>, and Child update. Human messages default ahead of equal-priority background wakes; drag ⋮⋮ or press Alt+Up/Down to reorder.",
      where_seen: "Directly above the composer (`#composerSendModeTray`, `packages/wolfeden/js/composer-send-mode.js`).",
      why_matters: "Shows the true next-turn takeoff order in one place and supports atomic Hold/Resume across the Held divider via `POST /api/sessions/<id>/queue/reorder`."
    },
    {
      slug: "interrupt-send-now",
      term: "Interrupt & Send Now",
      aliases: ["Send Now", "mid-turn interrupt"],
      category: "Harness & Workflow Primitives",
      short_def: "Honest mid-turn override button (⚡ Send Now, Ctrl/Cmd+Shift+Enter) that reserves the thread slot, stops the active turn, logs a clean interrupted marker, and delivers your message immediately.",
      where_seen: "Busy composer action bar beside ■ Stop and Queue #N, and on ready rows inside the Up Next Queue.",
      rule_of_thumb: "Plain Enter always queues safely (Queue #N); use ⚡ Send Now only when you intend to stop the running turn right now."
    }
  ];

  var FALLBACK_FAQ = [
    {
      slug: "why-did-my-old-custom-schedules-disappear-after-the-upgrade",
      category: "Projects, Worktrees & Git",
      question: "Why did my old custom schedules disappear after the upgrade?",
      quick_fix: "Nothing was lost. Open the **Cron** tab: the workflows you had hand-made schedules for now appear as built-ins (`builtin-sprint-retro`, `builtin-anti-standstill`, `builtin-task-recovery`, `builtin-den-sla`), enabled by default, with their run history and your enabled/disabled choice carried over.",
      answer_md: "**Why this happens:** WolfeDen upstreamed the Sprint Retro, Overnight Anti-Standstill, Zero-Drop Task Recovery, and Den Lead SLA watches as built-in default schedules. On upgrade, the legacy custom copies (matched by their known ids, or by a workflow name + cadence signature) are absorbed into the built-ins: run history merges (deduped by run id), counters sum, sidecar run logs move, and the custom record is removed so no cadence can fire twice. The migration is idempotent.\n\n**How to avoid it next time:** A legacy custom schedule whose name and cadence the reconciler does not recognize is deliberately left in place (reported as *unresolved*) rather than merged into the wrong built-in — disable or delete it yourself, or align its name/cadence with the built-in workflow and let the next startup reconcile it.",
      tags: ["cron", "schedules", "migration", "built-ins"]
    },
    {
      slug: "where-do-i-start-in-wolfeden",
      category: "Getting Started",
      question: "I've used ChatGPT and Claude before—where do I even start in WolfeDen?",
      quick_fix: "Open **Settings → Smart Pack Advisor**, click **Scan Hardware**, enter your monthly budget, and apply the recommended starter Pack. Then open **Command → Projects**, point one project at a repo folder, and chat with its **Lead Alpha** instead of launching raw workers yourself.",
      answer_md: "**Why this happens:** WolfeDen has powerful knobs (failover, local GPU slots, cron, Beads), which can look overwhelming if you try to configure everything on day one. The Smart Pack Advisor picks safe defaults for your exact machine and budget.\n\n**How to avoid it next time:** Start with **1 Project + 1 Lead Alpha + 1 reusable Beta**. Add local GPU Pups, Cron watchers, and a Den Lead only after your first feature ships cleanly.",
      tags: ["onboarding", "quickstart", "advisor"]
    },
    {
      slug: "why-didnt-my-alpha-edit-files-itself",
      category: "Getting Started",
      question: "Why didn't my Alpha just edit the files itself?",
      quick_fix: "That's intentional! Let your Alpha delegate multi-file work to a Beta or Pup—you'll get faster parallel progress and preserve your Alpha's frontier context for architecture and code review.",
      answer_md: "**Why this happens:** Standing Rule #1 (*Alphas Delegate*) keeps expensive frontier brains focused on high-leverage decisions while cheaper/local Pups absorb heavy edit-and-test loops (often offloading ~85–91% of token volume).\n\n**How to avoid it next time:** For a tiny 1–2 line tweak, tell your Alpha *\"go ahead and make this quick edit directly\"*—small fixes are an explicit exception.",
      tags: ["alpha", "delegation", "cost"]
    },
    {
      slug: "local-rtx-5090-pups-crawled-to-a-halt",
      category: "Speed, Local GPU & Performance",
      question: "Why did my local GPU Pups suddenly crawl to a halt?",
      quick_fix: "Check how many local Basalt Pups are running simultaneously and drop your **Local Pup Cap** back to **4** in **Command → Performance → GPU / Basalt Concurrency & What-If Playground**. Let overflow tasks spill to OpenRouter (`qwen4` / `deepseek` / `glm`).",
      answer_md: "**Why this happens:** **KV thrash risk** (see [Glossary: KV Thrash Risk](glossary.md#kv-thrash-risk)). More than 4 concurrent Pups on a 32 GB GPU fight over the same KV-cache VRAM pool, evicting each other's context and forcing constant prompt re-reads across *all* workers.\n\n**How to avoid it next time:** Keep `allow_unsafe_basalt_cap` **off** and configure a low-cost OpenRouter spillover chain (`qwen4 → deepseek → glm`, ~$0.03/task) for bursts above 4 parallel workers.",
      tags: ["gpu", "basalt", "kv-thrash"]
    },
    {
      slug: "where-do-i-see-which-agents-are-currently-running-vs-my-spend",
      category: "Speed, Local GPU & Performance",
      question: "Where do I see which agents are currently running vs. my spend and quotas?",
      quick_fix: "Open **Command → Performance** for the fleet: the **Live Agent Activity Tree** (`Running / Active / Idle / Blocked` pills with click-to-jump), the **Active Agent Threads** KPI, **GPU / Basalt Concurrency & Epic Pacing** (engine preset toggle + What-If Simulator), **Fleet Scaling & KV Thrash Telemetry**, and **Pack Performance & Health**. Open **Command → Usage** for the money: the Actual Claude API Overage hero, Live Provider Quotas, Spend/Weekly/Cache KPIs, Claude Cloud API Savings, the Daily Overage vs. Offload Savings trend, Token Offload Split, and the Model Spend table.",
      answer_md: "**Why this happens:** WolfeDen split the old combined Usage view into two focused pages. **Performance** answers \"what is my fleet doing right now?\" and **Usage** answers \"what is it costing me?\"—so live agent and GPU telemetry no longer bury spend numbers, and spend no longer buries telemetry. Command nav order is now **Tasks → Performance → Usage → Cron → Memory → Projects**.\n\n**How to avoid it next time:** Start at **Performance** when work feels slow or stuck (activity tree, KV thrash charts, pack comparisons); start at **Usage** before touching budgets or thresholds (quotas, overage, savings, Model Spend table).",
      tags: ["performance", "usage", "navigation"]
    },
    {
      slug: "activity-lens-vs-comms-tree-lens",
      category: "Speed, Local GPU & Performance",
      question: "What's the difference between the Activity lens and the Comms Tree lens on the Performance page?",
      quick_fix: "Use the segmented **Activity | Comms Tree** switch at the top of **Command → Performance**. **Activity** answers \"who is running, and how hard is the GPU?\"; **Comms Tree** answers \"who is talking to whom?\": the same Den Lead → Alpha → Beta → Reviewer / Pup hierarchy plus four persisted comms edge kinds — delegation, callback, bridge, and channel — with a separate **Closing Soon — Top 4** card underneath listing the active project's nearest-landing Beads.",
      answer_md: "**Why this happens:** Both cards are fed by one read-only `GET /api/comms-tree?project_id=...` call (schema `comms_tree.v1`) scoped to the **active project** — switching projects re-points the view and discards stale in-flight responses. The Comms Tree lens refreshes on a bounded **15s** cycle *only while the lens is visible and the browser tab is in the foreground* (a manual **Refresh** button is always there), stamps itself in your browser's local time (`Updated h:mm:ss`; `Stale — refresh failed` keeps the last good data), and is fully keyboard-driven: `↑`/`↓`/`Home`/`End` move, `←`/`→` collapse/expand or jump parent/child, `Enter`/`Space` toggles.\n\n**How to avoid it next time:** Read the summary line (`N agents in view · M comms edges · K live`) and the edge legend first; a `no status` chip means that session reports no status, not that it is broken. If Closing Soon shows `Leaf work — no child progress` or omits the `Lands ~` line, that is honest telemetry (leaf Beads and unavailable ETA engine), not a bug — just-closed Beads keep a `Closed recently` badge for 48 hours.",
      tags: ["performance", "comms-tree", "navigation"]
    },
    {
      slug: "long-chat-thread-slow-or-forgetful",
      category: "Speed, Local GPU & Performance",
      question: "Why does a long chat thread start getting slow or forgetful?",
      quick_fix: "Click **Compact & Handoff to Fresh Thread** (or let **Auto-Rotate** trigger) once context crosses **50–60%**, or use `/clear` when reassigning an idle Beta to a new task.",
      answer_md: "**Why this happens:** Every turn sends the accumulated conversation through prefill, raising TTFT and diluting model attention. WolfeDen's sweet spot is **45–55% context**; auto-rotation rotates automatically after `2` compactions or `12` child runs.\n\n**How to avoid it next time:** Keep Auto-Rotation enabled in Settings and use **Recall** (Memory tab / `/recall`) when you need facts from an older shift.",
      tags: ["context", "rotation", "ttft"]
    },
    {
      slug: "low-spend-or-over-leverage-warnings-still-firing",
      category: "Spend, Quotas & Warnings",
      question: "Why are Low-Spend Mode or Over-Leverage warnings still firing when my pace is totally safe?",
      quick_fix: "1. Open **Usage** and check your **active pack's** weekly `% used` vs. `days to reset` (don't confuse a parked standby provider's stale OAuth snapshot with your active pack).\n2. Open **Settings → 6. Quota & Low-Spend**: toggle **Low-Spend Mode** off if it stayed latched after switching packs, and adjust **Burn Alert ($/hr)** thresholds to match your sprint budget.",
      answer_md: "**Why this happens:** Two common causes: (a) **Low-Spend Mode** can remain latched after an earlier pack hit its limit even after you switch to a fresh pack with plenty of runway; (b) a standby provider (like a parked Claude subscription) may display an older OAuth snapshot until it resets.\n\n**How to avoid it next time:** Keep **Auto-enable Low-Spend Mode** set to trigger only when *both* the active pack and failover packs hit their limit, and review your **Runway** (`days to 100%` vs `days to reset`) on the Usage tab before changing thresholds.",
      tags: ["spend-guard", "quota", "warnings"]
    },
    {
      slug: "why-didnt-my-project-fail-over-when-auto-failover-is-on",
      category: "Spend, Quotas & Warnings",
      question: "Why didn't my project fail over when auto_failover is on?",
      quick_fix: "Open **Settings → 3. Packs & Failover** for that project and check the amber **Pack Bar warning badge**: (a) only 1 Pack — click **+ Add Pack** (failover needs a standby); (b) mode is `Single` — click **Switch to Failover**; (c) a cooldown or human-only guard is active — the diagnostic banner names the skip reason and you can still fail over manually with one click.",
      answer_md: "**Why this happens:** Auto-Failover is reactive but conditional: with fewer than 2 Packs, in `Single` mode, during a cooldown, blocked by a human-only policy, or with no standby Pack that has a Lead Alpha, the skip reason (`single_pack_no_standby`, `policy_mode_single`, `cooldown_active`, `human_only`, `standby_pack_has_no_lead`) is recorded in `failover_status` instead of a switch. When the primary hits its cap with no standby, the banner reads **Single-Pack Exhausted · + Add Pack**, and every attempt is audited in `#ops-pulse`.\n\n**How to avoid it next time:** Keep 2+ Packs in priority order with mode `Failover` and Auto-Failover ON (threshold `90–95%`). A 5h burst cap usually recovers on its own (hysteresis: under `threshold - 15%`); a 7d weekly cap means the standby is the only way to keep working — emergency standby promotes the highest-priority Pack with under `98%` headroom when nothing is below the threshold.",
      tags: ["failover", "quota", "standby"]
    },
    {
      slug: "paid-api-fallback-warning-plan-credits",
      category: "Spend, Quotas & Warnings",
      question: "Why did a paid API fallback warning pop up when I thought I was using plan credits?",
      quick_fix: "Open **Settings → 4. Routing & Fallback** and inspect **When Native CLI (Plan Credits) Unavailable**. Switch it to pause/failover to another subscription pack instead of falling back to pay-as-you-go API if you want strict `$0` overage.",
      answer_md: "**Why this happens:** When your primary CLI hits a rate limit or auth expiry, WolfeDen warns you before routing onto a metered API key so you never get surprised by API charges.\n\n**How to avoid it next time:** Configure a priority chain in **Settings → 3. Packs & Failover** (e.g., `#1 Neon → #2 Claude → #3 Local Qwen4`) with automatic failover at `90–95%`.",
      tags: ["failover", "billing", "api"]
    },
    {
      slug: "why-does-the-den-lead-only-get-alerted-about-ready-work",
      category: "Spend, Quotas & Warnings",
      question: "Why does the Den Lead only get alerted about ready work?",
      quick_fix: "Nothing is broken — the Ready-Queue watcher stays silent by design when there is no work to route: no `.beads` store (`no_beads_store`), zero matching ready Beads (`queue_empty`), or every live seat busy (`lead_alpha_busy`). It pings `#den` only when a project has no live Alpha seat **and** matching ready Beads are actually waiting, at most once per 30 minutes per project.",
      answer_md: "**Why this happens:** CEO decision brg_00663fd37f: a seatless project with an empty queue is not stalled, so alerting the Den Lead about it is noise. The alert exists for the one case that costs work — ready Beads sitting unrouted because no live, replyable seat can take them.\n\n**How to avoid it next time:** Read the per-project `skip_reason` from `GET /api/ready-queue-watcher/status` to see why a project stayed quiet, and boot or re-point the project's Lead Alpha seat when the `no_live_lead_alpha` alert does fire.",
      tags: ["den-lead", "alerts", "ready-queue"]
    },
    {
      slug: "blocked-with-403-human-approval-required",
      category: "Permissions, Safety & Fencing",
      question: "Why did an agent get blocked with `403 human_approval_required`?",
      quick_fix: "Approve or deny the pending card directly in WolfeDen's approval banner—agents intentionally cannot self-approve **Tier-3** actions.",
      answer_md: "**Why this happens:** The action touched a **Tier-3 Hard Wall**: secrets (`.env`, `.ssh`, API keys), a file write outside the project's `root_cwd` / `extra_dirs` fence, a destructive/external command (`git push --force`, production/billing mutations), or a Model Stack change.\n\n**How to avoid it next time:** If a project legitimately needs write access to a sibling folder (like a worktree parent directory), add it once under **Projects → Extra Dirs (`rw`)**. For routine test/build commands inside the repo, approve them with **Allow for Project (Tier 2)** so Betas and Alphas handle future runs automatically.",
      tags: ["permissions", "tier-3", "security"]
    },
    {
      slug: "den-lead-got-403-live-lead-seat-exists",
      category: "Permissions, Safety & Fencing",
      question: "Why did the Den Lead get `403 live_lead_seat_exists` when trying to talk to a project's Beta?",
      quick_fix: "Let the Den Lead route the request through that Pack's **default Alpha seat** via `#<project-slug>` **Bridge Inbox** (or **Direct Dispatch** if urgent).",
      answer_md: "**Why this happens:** **Project Sovereignty** prevents two bosses from giving conflicting orders to the same project's Betas and Pups. When a Pack has **any live registered Alpha seat** — its Lead Alpha or a domain-Alpha seat — the Den Lead steers through that seat rather than reaching around them; the `403` response names the live seat's `alpha_handle`.\n\n**How to avoid it next time:** Always coordinate cross-project work through `#project` Bridge memos (aim at `#project/@handle` when one seat owns the domain); reserve direct wakes for Packs that currently have no live seat.",
      tags: ["den-lead", "bridge", "sovereignty"]
    },
    {
      slug: "who-can-edit-a-projects-pack-domain-alpha-roster",
      category: "Permissions, Safety & Fencing",
      question: "Who can edit a project's Pack domain-Alpha roster?",
      quick_fix: "Only the **Human/CEO** in an authenticated WolfeDen browser session: open the **Project Drawer → Packs** tab, edit handles, domains, label affinity, bound threads and the default seat, and save. Demo mode, agent-identity sessions, unauthenticated viewers and the Den Lead's browser path all see a read-only roster (the gate fails closed).",
      answer_md: "**Why this happens:** The roster decides which Alpha leads which domain of a Pack and who receives its Bridge mail and ready-queue wakes, so `PATCH /api/projects/<id>/packs/<pack_id>` re-checks Human/CEO authority server-side. A seat's `model_stack_id` is deliberately not editable there — stack changes stay behind the Tier-3 **Model Stack Proposal** flow.\n\n**How to avoid it next time:** If the edit controls never appear, you are not in an authenticated browser session (the gate is the server-injected human-session token). Ask the Human/CEO for seat changes, and route stack changes through the stack-proposal flow.",
      tags: ["roster", "permissions", "packs"]
    },
    {
      slug: "comms-tree-cross-project-403",
      category: "Permissions, Safety & Fencing",
      question: "Why did my project-scoped token get `403 cross_project_denied` from `/api/comms-tree`?",
      quick_fix: "Nothing is broken — that is the intended fence. A project-scoped (Halo-style) token may only read its **own** project's tree, and `?scope=fleet` is refused for it outright. Portfolio-wide views come from `?scope=fleet` (Human browser session, strict-loopback caller or Den Lead-tier caller only), or from a cross-project single-project read: a Human browser session, a Den Lead-tier caller or an unscoped agent credential, each naming the target explicitly with `?project_id=<slug>`.",
      answer_md: "**Why this happens:** `GET /api/comms-tree` resolves the caller through the shared project fence. A credential-free request from **strict loopback** (no bearer / thread-id / human token, no proxy-hop header, loopback `Host`) is served read-only as a Human-shaped caller — the local terminal HUD path (e.g. `halo-voice hud`) — while every other unauthenticated caller gets `401`. Humans, Den Lead-tier callers and unscoped agents must name a `project_id` (`400 project_id_required` when missing) and may read **any** project; a project-scoped token that names a different project is refused with `403 cross_project_denied`, while naming its own (or omitting it) reads its own project. `?scope=fleet` merges the whole fleet (Den Lead + every project's live threads) into one `comms_tree.v1` payload (`scope: \"fleet\"`, a `projects[]` summary, per-row `closing_soon` attribution) and is limited to Human, strict-loopback and Den Lead callers — every other tier fails closed with `403 cross_project_denied`. The route is strictly read-only — no writes, no LLM calls — and every collector degrades to empty rather than failing.\n\n**How to avoid it next time:** For portfolio-wide views use `?scope=fleet` (Human, strict-loopback or Den Lead) or the Performance page's active-project lens; do not mint cross-project Halo tokens for the Comms Tree. A `404 project_not_found` means the slug itself is wrong — the fence resolves before the project lookup, so it only appears for callers already allowed to name that project.",
      tags: ["permissions", "comms-tree", "halo", "403"]
    },
    {
      slug: "pup-stopped-early-blocked-badge",
      category: "Permissions, Safety & Fencing",
      question: "Why did a Pup stop early with a warm amber `Blocked` badge?",
      quick_fix: "Open the Pup's `STATUS: BLOCKED` summary, answer its 1–2 concrete questions, and resume it **in place** (`howl run --resume <session_id> --run-id <run_id>`)—or let its parent Beta handle it.",
      answer_md: "**Why this happens:** **Fast Escalation** stops Pups after 2 failed attempts on the same fix/test so they preserve partial work instead of burning tokens spinning in circles.\n\n**How to avoid it next time:** Give Pups tight, concrete briefs (exact files, test command, acceptance criteria) so they rarely hit ambiguity.",
      tags: ["pup", "blocked", "escalation"]
    },
    {
      slug: "bridge-cooldown-or-hop-limit-429",
      category: "Projects, Worktrees & Git",
      question: "Why did I get `429 bridge_cooldown_active` or `429 bridge_hop_limit_exceeded`?",
      quick_fix: "Wait for `retry_after_sec` (default `30s`)—and if you're answering an incoming Bridge message, use the **Reply** endpoint instead of sending a new Dispatch.",
      answer_md: "**Why this happens:** Bridge Direct Dispatch has built-in circuit breakers (max `2` hops, `30s` cooldown) to stop two Alphas from triggering an expensive infinite ping-pong loop.\n\n**How to avoid it next time:** Default to **Bridge Inbox** (async, zero cooldown interruption) for FYIs, feature requests, and handoffs; use **Direct Dispatch** only when genuinely blocked right now.",
      tags: ["bridge", "rate-limit", "projects"]
    },
    {
      slug: "how-do-i-route-a-bridge-message-to-one-domain-alpha-seat",
      category: "Projects, Worktrees & Git",
      question: "How do I route a Bridge message to one domain Alpha seat?",
      quick_fix: "Address the seat explicitly: `#<project>/@<handle>` (add `/<pack>` before the handle when several Packs register the same one), or send `\"target_alpha_handle\": \"<handle>\"` in the payload. Bare `#<project>` / `#<project>/<pack>` always lands on the Pack's **Default Alpha** seat.",
      answer_md: "**Why this happens:** Registered **Domain Alpha** seats give one Pack several specialists, so the Bridge must know which seat a memo or dispatch is for. Handles are matched strictly (lowercase letters, digits, `-`/`_`, max 24 chars): malformed syntax is `400 bridge_target_invalid`, a handle that does not normalize is `400 alpha_target_invalid`, inline and payload handles that differ are `409 alpha_target_conflict`, an unknown handle is `404 alpha_target_not_found`, and a handle seated in several Packs without a Pack scope is `409 ambiguous_alpha_target`. There is never a silent fallback to another seat.\n\n**How to avoid it next time:** Prefer the **Inbox** for seat mail (it needs no live thread). A **Direct Dispatch** to a non-default seat whose thread is not live returns `409 alpha_seat_offline` — only the default seat still auto-boots when offline, so check the seat is running before spending someone else's stack.",
      tags: ["bridge", "domain-alpha", "routing"]
    },
    {
      slug: "what-happens-when-i-approve-a-model-stack-proposal",
      category: "Projects, Worktrees & Git",
      question: "What happens when I approve a Model Stack proposal?",
      quick_fix: "Nothing extra — the approval is the whole cutover. WolfeDen atomically switches the project and its **primary Pack** onto the approved stack, updates every registered seat of that Pack, then hands each **live** seat's thread onto the new stack's Alpha model: spawn `<handle> · Stack Cutover`, mark the old thread `rotated_to`, rebind the seat, and log one `stack_cutover` pack event with the per-seat results.",
      answer_md: "**Why this happens:** Stack changes are spend decisions (Tier-3, Human-only), and with registered **Domain Alpha** seats the approval must move every affected live seat, not just metadata. The run is idempotent — a seat already on the target stack is never re-spawned (`already_on_stack` repairs the binding) — legacy Packs without registered seats are untouched (their lead picks the new stack up at its next launch), and a dismissal changes nothing and wakes nobody.\n\n**How to avoid it next time:** Read the resolve response's `cutover` summary (`seats[].action`: `handed_off` / `already_on_stack` / `spawn_failed`) and the Pack's event log; a retry after a partial failure re-attempts only the seats that actually failed.",
      tags: ["stack", "cutover", "approval"]
    },
    {
      slug: "why-didnt-the-den-lead-switch-to-the-new-model-stack-i-saved",
      category: "Projects, Worktrees & Git",
      question: "Why didn't the Den Lead switch to the new Model Stack I saved?",
      quick_fix: "When a seat is **live**, **Save Den Lead** now opens a modal: **Save & Rotate Seat to the new stack** (writes `den-lead.json`, relaunches a fresh seat on it carrying the durable context and the seat's custom title; nothing running is killed) or **Save Metadata Only** (writes `den-lead.json`; the live seat keeps the old stack). **Cancel** changes nothing; no live seat or unchanged stack saves directly. Manual fallback:\n1. If **Model Stack** and **Den Lead Seat Thread** are missing, set UI Mode to **Power User** (Settings → **0. Appearance & UI Mode**) — both are Power-tier rows — then open Settings → **1. Den Lead**.\n2. Choose the new **Model Stack**.\n3. Set **Den Lead Seat Thread** to **(Auto - launch on demand)** — or archive the old Den Lead thread first.\n4. Click **Save Den Lead**: it only writes the new stack into `den-lead.json` and never rotates the live seat.\n5. Click **Launch / Focus Den Lead Seat** — with the binding cleared, WolfeDen boots a fresh Den Lead seat on the new stack's Alpha model and rebinds it. (API alt: `PATCH /api/den-lead` + `POST /api/den-lead/launch` with `{\"force_new\": true}`; both are Human/CEO-only.)",
      answer_md: "**Why this happens:** Three layers stack up. (a) The two controls sit behind `data-ui-tier=\"power\"`, so Standard mode hides them (Settings search still reveals them with a \"Power User\" pill). (b) **Save Den Lead** (`PATCH /api/den-lead`, Human-only) only updates `den-lead.json` metadata (`alpha_handle`, `thread_id`, `model_stack_id`, `direct_wake_policy`, …) — the currently live Den Lead thread keeps running on the old stack. Since wp-bl9.9, when a seat is live the save opens the Save & Rotate Seat vs Save Metadata Only modal instead of writing silently. (c) **Launch / Focus Den Lead Seat** (`POST /api/den-lead/launch`) *reuses* the live bound thread (`reused: true`) instead of spawning on the new stack — unless the seat-thread binding is cleared, the old thread is archived, or `force_new: true` is passed. Nothing is broken; the relaunch step is simply the switch.\n\n**How to avoid it next time:** This is the *manual* path only — project stacks never need it. When the seat is live, prefer the modal's **Save & Rotate Seat** — the same move in one click. Approving a Model Stack proposal runs the automatic `stack_cutover`, and a Global Failover that exhausts the Den Lead's own stack rotates it automatically (`_rotate_den_lead_on_failover` spawns a `den_lead`-role takeover on the promoted pack's Alpha model and rebinds `den-lead.json`). Related: Glossary **Den Lead** and **Model Stack / Pack Profile**, plus the Projects & #bridge (Feature 03) / Stacks & Failover (Feature 06) guide pages in `/guide`.",
      tags: ["den-lead", "model-stack", "settings", "failover"]
    },
    {
      slug: "beta-archived-and-opened-new-thread",
      category: "Projects, Worktrees & Git",
      question: "Why did my Beta thread archive and open a new one when I gave it work in another branch?",
      quick_fix: "Nothing was lost! Look for the fresh `0%`-context shift under the same Beta name—its previous transcript is safely archived and searchable in **Memory → Recall**.",
      answer_md: "**Why this happens:** WolfeDen reuses idle named Betas across git worktrees via `/clear` with `cwd`, automatically archiving the completed shift and its finished Pups so the sidebar stays clean and the new branch starts with fresh context.",
      tags: ["beta", "worktree", "clear"]
    },
    {
      slug: "why-did-an-auto-recovered-bead-suddenly-appear-in-my-tasks-board",
      category: "Projects, Worktrees & Git",
      question: "Why did an [Auto-Recovered] Bead suddenly appear in my Tasks board?",
      quick_fix: "Open the Bead, read its drop cause and the linked Bridge memo or source thread, confirm the work is still wanted, attach it to the right Initiative epic (`PATCH /api/beads/<id>` with `{\"parent\": \"<epic-id>\"}`), then either execute it or close it with a reason (duplicate / no longer needed).",
      answer_md: "**Why this happens:** The built-in **Task Recovery Watchdog** (`builtin-task-recovery`) swept Bridge logs, the commitment ledger, and shift-rotation state and found a request, decision card, or commitment that was never Bead-ed. After the grace window (`min_drop_age_minutes`, default `15`) it files an idempotent `[Auto-Recovered]` Bead so the work is not lost to a compaction or shift rotation.\n\n**How to avoid it next time:** Bead committed work before your thread rotates. If a card keeps coming back with a stale owner, raise `min_drop_age_minutes` (or disable `auto_file_beads`) under `PATCH /api/task-recovery/config`. Never delete the Bead's `[recovery-key:<fingerprint>]` marker while it is open — it is what stops the next scan filing a duplicate.",
      tags: ["beads", "recovery", "watchdog"]
    },
    {
      slug: "how-do-i-check-if-any-bridge-memos-or-cards-were-dropped-across",
      category: "Projects, Worktrees & Git",
      question: "How do I check if any Bridge memos or cards were dropped across a compaction or shift rotation?",
      quick_fix: "Open the **Zero-Drop Health KPI** pill in the Pack Health Cockpit or the Tasks page to open the **Drop Recovery Audit Drawer**, `GET /api/task-recovery/status`, or run `python <wolfepack-path>/scripts/task-recovery-audit.py --limit 50`. A healthy pack reads `dropped_24h: 0` and `recovery_rate_pct: 100.0`. To see what a sweep *would* do without writing anything, add `--scan` (or `POST /api/task-recovery/scan` with `{\"dry_run\": true}`).",
      answer_md: "**Why this happens:** Compaction and rotation are invisible failure modes — a thread can rotate with an un-beaded commitment and nothing errors. The watchdog reconciles Bridge replies and resurfaced cards against the drops ledger, so both the audit drawer and the CLI report what was at risk, per shift, with recovery latency.\n\n**How to avoid it next time:** Check the KPI before an Alpha goes idle or hands off a shift, and keep `GET /api/cockpit/health`'s `task_recovery` / `task_drops` counters in your drain pass. Every scan is zero-token, so there is no cost reason to skip the check.",
      tags: ["bridge", "recovery", "audit"]
    },
    {
      slug: "skill-visible-in-claude-not-neon-or-codex",
      category: "Skills, Providers & Remote Access",
      question: "I created a new skill, so why can Claude Code see it while Antigravity (Neon) or Codex can't?",
      quick_fix: "Run:\n```bash\npython C:/code/wolfepack/scripts/sync-skills.py\npython C:/code/wolfepack/scripts/sync-skills.py --check\n```\nThen start a fresh session (already-open sessions load their skill index at startup).",
      answer_md: "**Why this happens:** Each runtime reads skills from a different global directory (`~/.claude/skills/`, `~/.gemini/config/plugins/wolfepack/skills/`, `~/.codex/skills/`). Writing to only one directory leaves the other runtimes blind.\n\n**How to avoid it next time:** Always author skills in `C:/code/wolfepack/skills/<name>/SKILL.md` and run `sync-skills.py` (see `/create-skill`).",
      tags: ["skills", "sync", "providers"]
    },
    {
      slug: "why-does-deleting-a-project-make-me-type-its-exact-name",
      category: "Permissions, Safety & Fencing",
      question: "Why does deleting a project make me type its exact name?",
      quick_fix: "Copy the project name from the dialog and paste it into the type-to-confirm box — **Confirm** unlocks only on an exact, case-sensitive match. **Cancel** or **Escape** changes nothing.",
      answer_md: "**Why this happens:** Project, profile, and pack deletes are permanent — they take the resource's worktrees, sessions, and history with them — so WolfeDen shows an **Impact Confirmation** (see [Glossary: Impact Confirmation](glossary.md#impact-confirmation)) with bulleted impacts, plus type-to-confirm for names that no single click should destroy.\n\n**How to avoid it next time:** Nothing to fix: that is the intended guardrail. If the dialog ever fails to appear, the action is blocked (fail closed) rather than falling back to a one-click native prompt — reload WolfeDen and retry.",
      tags: ["safety", "confirm", "delete"]
    },
    {
      slug: "why-didnt-send-now-interrupt-the-agent",
      category: "Projects, Worktrees & Git",
      question: "Why didn't Send Now interrupt the agent?",
      quick_fix: "Plain `Enter` while the agent is streaming always clicks **Queue #N** (safe next-turn enqueue). To stop the running turn and send immediately, click **⚡ Send Now** or press `Ctrl+Shift+Enter` (`Cmd+Shift+Enter` on macOS).",
      answer_md: "**Why this happens:** Older versions showed a `Send Now | Send Later` toggle where Send Now only meant 'send on the next turn'. That toggle is now visually retired (`.sr-only`) so **Queue #N** and **⚡ Send Now** match their exact behavior via `POST /api/sessions/<id>/interrupt`.\n\n**How to avoid it next time:** Check the button label before sending; if an interrupt fails, your draft stays intact in the composer so you can retry.",
      tags: ["queue", "interrupt", "composer"]
    },
    {
      slug: "how-do-i-reorder-queued-messages",
      category: "Projects, Worktrees & Git",
      question: "How do I reorder queued messages?",
      quick_fix: "Drag any unlocked row in the **Up Next Queue** by its `⋮⋮` grip handle (mouse or touch), press **`Alt+ArrowUp`** / **`Alt+ArrowDown`** while focused on a row, or tap **`···`** → **↑ Move Up / ↓ Move Down** on mobile.",
      answer_md: "**Why this happens:** The unified Up Next Queue displays your messages, Bridge dispatches, Beta callbacks, and routine updates in true server order. Dragging across the **Held — won't auto-send** divider atomically holds or resumes items via `POST /api/sessions/<id>/queue/reorder`.\n\n**How to avoid it next time:** If a reorder fails, WolfeDen rolls back to the server order and displays a **Retry** button.",
      tags: ["queue", "reorder", "drag"]
    }
  ];

  var GLOSSARY_ALIAS_SLUGS = {};
  function registerGlossaryAlias(from, to) {
    if (from && to) GLOSSARY_ALIAS_SLUGS[String(from).toLowerCase()] = to;
  }

  function slugify(str) {
    return String(str || "")
      .toLowerCase()
      .replace(/[`'"]/g, "")
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "");
  }

  function escHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function firstSentence(txt) {
    var clean = String(txt || "").replace(/\s+/g, " ").trim();
    if (!clean) return "";
    var m = clean.match(/^(.+?[.!?])(\s|$)/);
    var out = m ? m[1] : clean;
    return out.length > 220 ? out.slice(0, 217) + "…" : out;
  }

  function normalizeGlossaryItem(raw) {
    if (!raw || typeof raw !== "object") return null;
    var term = String(raw.term || raw.title || raw.name || "").trim();
    if (!term) return null;
    var slug = String(raw.slug || raw.id || slugify(term)).trim().toLowerCase();
    var fullDef = String(raw.full_def || raw.definition || raw.plain_english || raw.description || "").trim();
    var shortDef = String(raw.short_def || raw.summary || firstSentence(fullDef)).trim();
    var aliases = Array.isArray(raw.aliases) ? raw.aliases.map(String).filter(Boolean) : [];
    var fields = raw.fields || raw.details || {};
    var whereSeen = String(raw.where_seen || raw.where_you_see_it || fields.where_you_see_it || fields["Where you see it"] || "").trim();
    var whyMatters = String(raw.why_matters || raw.why_it_matters || fields.why_it_matters || fields["Why it matters"] || "").trim();
    var ruleOfThumb = String(raw.rule_of_thumb || fields.rule_of_thumb || fields["Rule of thumb"] || "").trim();
    var dontConfuse = String(raw.dont_confuse || raw.dont_confuse_with || fields.dont_confuse_with || fields["Don't confuse with"] || fields["Don't confuse them"] || "").trim();
    var seeAlso = Array.isArray(raw.see_also)
      ? raw.see_also.map(function (ref) {
          return typeof ref === "string" ? ref : (ref && ref.slug ? String(ref.slug) : "");
        }).filter(Boolean)
      : [];
    var category = String(raw.category || "General").replace(/^\d+\.\s*/, "").trim();

    registerGlossaryAlias(slug, slug);
    registerGlossaryAlias(slugify(term), slug);
    aliases.forEach(function (a) {
      registerGlossaryAlias(slugify(a), slug);
    });
    if (raw.anchor) registerGlossaryAlias(String(raw.anchor).toLowerCase(), slug);

    return {
      slug: slug,
      term: term,
      aliases: aliases,
      category: category,
      short_def: shortDef || fullDef,
      full_def: fullDef || shortDef,
      where_seen: whereSeen,
      why_matters: whyMatters,
      rule_of_thumb: ruleOfThumb,
      dont_confuse: dontConfuse,
      see_also: seeAlso
    };
  }

  function normalizeFaqItem(raw) {
    if (!raw || typeof raw !== "object") return null;
    var question = String(raw.question || raw.title || raw.q || "").trim();
    if (!question) return null;
    var slug = String(raw.slug || raw.id || slugify(question)).trim().toLowerCase();
    var category = String(raw.category || "General").replace(/^\d+\.\s*/, "").trim();
    var quickFix = String(raw.quick_fix || "").trim();
    var answerMd = String(raw.answer_md || raw.answer || raw.body_md || "").trim();
    var whyTxt = raw.why_it_happens || raw.why_happens || "";
    var avoidTxt = raw.how_to_avoid || "";
    if (whyTxt || avoidTxt) {
      var structuredParts = [];
      if (whyTxt) structuredParts.push("**Why this happens:** " + whyTxt);
      if (avoidTxt) structuredParts.push("**How to avoid it next time:** " + avoidTxt);
      answerMd = structuredParts.join("\n\n");
    } else if (quickFix && answerMd) {
      // Strip duplicate leading Quick fix bullet if answer_md is the full body
      answerMd = answerMd.replace(/^\s*-\s+\*\*Quick fix:\*\*[\s\S]*?(?=\n-\s+\*\*|$)/i, "").trim();
    }
    var tags = Array.isArray(raw.tags) ? raw.tags.map(String).filter(Boolean) : [];
    return {
      slug: slug,
      category: category,
      question: question,
      quick_fix: quickFix,
      answer_md: answerMd,
      tags: tags
    };
  }

  var state = {
    glossary: [],
    glossaryBySlug: {},
    faq: [],
    faqBySlug: {},
    glossaryCategory: "All",
    glossaryQuery: "",
    faqCategory: "All",
    faqQuery: "",
    faqAllExpanded: false,
    hydratedFromApi: false,
    activeRoute: "home",
    searchIndex: [],
    searchSelectedIdx: 0,
    searchResults: []
  };

  function setGlossaryData(items) {
    var list = [];
    var bySlug = {};
    (items || []).forEach(function (raw) {
      var norm = normalizeGlossaryItem(raw);
      if (norm && !bySlug[norm.slug]) {
        bySlug[norm.slug] = norm;
        list.push(norm);
      }
    });
    if (list.length) {
      state.glossary = list;
      state.glossaryBySlug = bySlug;
    }
  }

  function setFaqData(items) {
    var list = [];
    var bySlug = {};
    (items || []).forEach(function (raw) {
      var norm = normalizeFaqItem(raw);
      if (norm && !bySlug[norm.slug]) {
        bySlug[norm.slug] = norm;
        list.push(norm);
      }
    });
    if (list.length) {
      state.faq = list;
      state.faqBySlug = bySlug;
    }
  }

  function resolveGlossarySlug(rawSlug) {
    var s = String(rawSlug || "").trim().toLowerCase();
    if (!s) return "";
    if (state.glossaryBySlug[s]) return s;
    if (GLOSSARY_ALIAS_SLUGS[s] && state.glossaryBySlug[GLOSSARY_ALIAS_SLUGS[s]]) {
      return GLOSSARY_ALIAS_SLUGS[s];
    }
    var keys = Object.keys(state.glossaryBySlug);
    for (var i = 0; i < keys.length; i++) {
      if (s.indexOf(keys[i]) === 0 || keys[i].indexOf(s) === 0) {
        return keys[i];
      }
    }
    if (s.indexOf("kv-thrash") !== -1) return "kv-thrash-risk";
    if (s.indexOf("tier-1") !== -1) return "tier-1-tier-2-tier-3-permissions";
    if (s.indexOf("compaction") !== -1 || s.indexOf("shift-handoff") !== -1) {
      return "context-compaction-vs-shift-handoff-vs-clear";
    }
    if (s.indexOf("low-spend") !== -1) return "low-spend-mode-quota-guard";
    if (s.indexOf("model-stack") !== -1 && s.indexOf("proposal") === -1) {
      return "model-stack-pack-profile";
    }
    if (s.indexOf("absence-mode") !== -1) return "absence-mode-cron-watchers";
    if (s.indexOf("skill-curator") !== -1) return "skill-skill-curator";
    if (s.indexOf("basalt") !== -1 || s.indexOf("vllm") !== -1) return "basalt-vllm";
    if (s.indexOf("moe") !== -1) return "moe-active-parameters";
    if (s.indexOf("vram") !== -1 || s.indexOf("oom") !== -1) return "vram-oom";
    if (s.indexOf("reviewer") !== -1) return "reviewer-scout";
    return s;
  }

  /* Safe escaped markdown renderer (no raw HTML injection). */
  function renderInlineMd(text) {
    var s = escHtml(text);
    // Inline code first via placeholders
    var codeSlots = [];
    s = s.replace(/`([^`]+)`/g, function (_m, code) {
      var idx = codeSlots.length;
      codeSlots.push("<code>" + code + "</code>");
      return "\u0000CODE" + idx + "\u0000";
    });
    // Markdown links [label](url)
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, function (_m, label, url) {
      var rawUrl = url.replace(/&amp;/g, "&");
      if (/glossary\.md#([a-zA-Z0-9._-]+)/i.test(rawUrl)) {
        var frag = rawUrl.split("#")[1] || "";
        var resolved = resolveGlossarySlug(frag);
        return '<a class="md-inline-link" href="#glossary/' + escHtml(resolved) + '">' + label + "</a>";
      }
      if (/^#(glossary|faq|feature|home)(\/|$)/i.test(rawUrl)) {
        return '<a class="md-inline-link" href="' + escHtml(rawUrl) + '">' + label + "</a>";
      }
      if (/^https?:\/\//i.test(rawUrl)) {
        return '<a class="md-inline-link" href="' + escHtml(rawUrl) + '" target="_blank" rel="noopener noreferrer">' + label + "</a>";
      }
      return label;
    });
    // Bold & italic
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    // Restore inline code
    s = s.replace(/\u0000CODE(\d+)\u0000/g, function (_m, idx) {
      return codeSlots[Number(idx)] || "";
    });
    return s;
  }

  function renderSafeMarkdown(md) {
    var src = String(md || "").replace(/\r\n/g, "\n").trim();
    if (!src) return "";
    var blocks = [];
    var fenced = [];
    // Extract fenced code blocks first
    src = src.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, function (_m, lang, code) {
      var idx = fenced.length;
      var trimmed = code.replace(/\n$/, "");
      var label = lang ? lang : "shell";
      fenced.push(
        '<div class="code-card md-code-card">' +
          '<div class="code-head">' +
            "<span>" + escHtml(label) + "</span>" +
            '<button class="copy-btn" type="button" data-copy="' + escHtml(trimmed) + '">Copy</button>' +
          "</div>" +
          "<pre><code>" + escHtml(trimmed) + "</code></pre>" +
        "</div>"
      );
      return "\n\u0000FENCE" + idx + "\u0000\n";
    });

    var lines = src.split("\n");
    var i = 0;
    while (i < lines.length) {
      var line = lines[i].trim();
      if (!line) {
        i++;
        continue;
      }
      var fm = line.match(/^\u0000FENCE(\d+)\u0000$/);
      if (fm) {
        blocks.push(fenced[Number(fm[1])] || "");
        i++;
        continue;
      }
      // Ordered list
      if (/^\d+\.\s+/.test(line)) {
        var oItems = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          oItems.push("<li>" + renderInlineMd(lines[i].trim().replace(/^\d+\.\s+/, "")) + "</li>");
          i++;
        }
        blocks.push("<ol>" + oItems.join("") + "</ol>");
        continue;
      }
      // Bullet list
      if (/^[-*]\s+/.test(line)) {
        var uItems = [];
        while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
          uItems.push("<li>" + renderInlineMd(lines[i].trim().replace(/^[-*]\s+/, "")) + "</li>");
          i++;
        }
        blocks.push("<ul>" + uItems.join("") + "</ul>");
        continue;
      }
      // Paragraph
      var pLines = [line];
      i++;
      while (i < lines.length) {
        var next = lines[i].trim();
        if (!next || /^\u0000FENCE\d+\u0000$/.test(next) || /^\d+\.\s+/.test(next) || /^[-*]\s+/.test(next)) {
          break;
        }
        pLines.push(next);
        i++;
      }
      blocks.push("<p>" + renderInlineMd(pLines.join(" ")) + "</p>");
    }
    return blocks.join("");
  }

  /* ---------- Theme Toggle ---------- */
  function readSavedTheme() {
    try {
      var stored = localStorage.getItem(THEME_KEY) || localStorage.getItem(LEGACY_THEME_KEY);
      if (stored === "light" || stored === "dark") return stored;
    } catch (e) { /* default light */ }
    return "light";
  }

  function currentTheme() {
    return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
  }

  function applyTheme(theme) {
    var isLight = theme === "light";
    var norm = isLight ? "light" : "dark";
    var root = document.documentElement;
    root.setAttribute("data-theme", norm);
    root.classList.toggle("theme-light", isLight);
    if (document.body) {
      document.body.classList.toggle("theme-light", isLight);
      document.body.classList.toggle("light", isLight);
    }
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", isLight ? "#f8f5ef" : "#0b0a09");
    Array.prototype.forEach.call(document.querySelectorAll("[data-wolfeden-theme-toggle]"), function (btn) {
      var isCompact = btn.id === "guideMobileThemeToggle";
      btn.innerHTML =
        (isLight ? MOON_SVG : SUN_SVG) +
        (isCompact
          ? '<span class="hide-xs">' + (isLight ? "Dark" : "Light") + "</span>"
          : "<span>" + (isLight ? "Dark Theme" : "Light Theme") + "</span>");
      btn.setAttribute("aria-label", isLight ? "Switch to dark theme" : "Switch to light theme");
      btn.setAttribute("aria-pressed", isLight ? "true" : "false");
      btn.setAttribute("title", isLight ? "Switch to Dark theme" : "Switch to Light theme");
    });
  }

  function persistTheme(theme) {
    try {
      localStorage.setItem(THEME_KEY, theme);
      localStorage.setItem(LEGACY_THEME_KEY, theme);
    } catch (e) { /* ignore */ }
  }

  /* ---------- Copy Buttons ---------- */
  function handleCopyClick(btn) {
    var raw = btn.getAttribute("data-copy") || "";
    var finish = function () {
      var prev = btn.textContent;
      btn.textContent = "Copied";
      btn.classList.add("copied");
      setTimeout(function () {
        btn.textContent = prev;
        btn.classList.remove("copied");
      }, 1500);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(raw).then(finish).catch(function () {
        fallbackCopy(raw, finish);
      });
    } else {
      fallbackCopy(raw, finish);
    }
  }

  function fallbackCopy(text, onDone) {
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      if (onDone) onDone();
    } catch (e) { /* ignore */ }
  }

  /* ---------- Routing & Navigation ---------- */
  function parseHash(rawHash) {
    var h = String(rawHash || "").replace(/^#/, "").trim();
    if (!h) return { route: "home", subSlug: "" };
    if (LEGACY_ROUTES[h]) return { route: LEGACY_ROUTES[h], subSlug: "" };
    if (h === "home") return { route: "home", subSlug: "" };
    if (h === "glossary") return { route: "glossary", subSlug: "" };
    if (h.indexOf("glossary/") === 0) {
      return { route: "glossary", subSlug: decodeURIComponent(h.slice(9)).trim().toLowerCase() };
    }
    if (h === "faq") return { route: "faq", subSlug: "" };
    if (h.indexOf("faq/") === 0) {
      return { route: "faq", subSlug: decodeURIComponent(h.slice(4)).trim().toLowerCase() };
    }
    if (PAGE_BY_ROUTE[h]) return { route: h, subSlug: "" };
    return { route: "home", subSlug: "" };
  }

  function updateRailCounts() {
    var gBadge = document.getElementById("glossaryCountBadge");
    var fBadge = document.getElementById("faqCountBadge");
    if (gBadge) gBadge.textContent = String(state.glossary.length);
    if (fBadge) fBadge.textContent = String(state.faq.length);
  }

  function updateBreadcrumb(page) {
    var bcGroup = document.getElementById("bcGroup");
    var bcTitle = document.getElementById("bcTitle");
    var bcStep = document.getElementById("bcStep");
    if (bcGroup) bcGroup.textContent = page.group;
    if (bcTitle) bcTitle.textContent = page.shortTitle;
    if (bcStep) bcStep.textContent = (page.index + 1) + " / " + PAGES.length;
  }

  function renderChapterNav(page) {
    var nav = document.getElementById("chapterNav");
    if (!nav) return;
    var prev = page.index > 0 ? PAGES[page.index - 1] : null;
    var next = page.index < PAGES.length - 1 ? PAGES[page.index + 1] : null;
    var html = "";
    if (prev) {
      html +=
        '<a class="chapter-card prev" href="#' + escHtml(prev.route) + '">' +
          '<span class="chapter-dir">&larr; Previous</span>' +
          '<span class="chapter-name">' + escHtml(prev.shortTitle) + "</span>" +
        "</a>";
    } else {
      html += "<div></div>";
    }
    if (next) {
      html +=
        '<a class="chapter-card next" href="#' + escHtml(next.route) + '">' +
          '<span class="chapter-dir">Next &rarr;</span>' +
          '<span class="chapter-name">' + escHtml(next.shortTitle) + "</span>" +
        "</a>";
    } else {
      html += "<div></div>";
    }
    nav.innerHTML = html;
  }

  function closeMobileToc() {
    var tocRail = document.getElementById("tocRail");
    var tocToggleBtn = document.getElementById("tocToggleBtn");
    if (!tocRail || !tocToggleBtn) return;
    tocRail.classList.remove("is-open");
    tocToggleBtn.setAttribute("aria-expanded", "false");
  }

  function highlightCard(el) {
    if (!el) return;
    Array.prototype.forEach.call(document.querySelectorAll(".is-highlighted"), function (node) {
      node.classList.remove("is-highlighted");
    });
    el.classList.add("is-highlighted");
    if (typeof el.scrollIntoView === "function") {
      try {
        el.scrollIntoView({ behavior: "smooth", block: "center" });
      } catch (e) {
        el.scrollIntoView();
      }
    }
  }

  function navigateToHash(rawHash, options) {
    var opts = options || {};
    var parsed = parseHash(rawHash);
    var route = parsed.route;
    var subSlug = parsed.subSlug;
    var page = PAGE_BY_ROUTE[route] || PAGE_BY_ROUTE.home;
    state.activeRoute = page.route;

    // Toggle visible page
    Array.prototype.forEach.call(document.querySelectorAll(".guide-page[data-page]"), function (sec) {
      var active = sec.getAttribute("data-page") === page.route;
      sec.classList.toggle("is-active", active);
      sec.setAttribute("aria-hidden", active ? "false" : "true");
    });

    // Update active rail link
    Array.prototype.forEach.call(document.querySelectorAll(".toc-link[data-route]"), function (link) {
      var active = link.getAttribute("data-route") === page.route;
      link.classList.toggle("is-active", active);
      if (active) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });

    updateBreadcrumb(page);
    renderChapterNav(page);
    hideTip();
    if (window.innerWidth <= 960) closeMobileToc();

    if (page.route === "glossary") {
      if (subSlug) {
        var resolved = resolveGlossarySlug(subSlug);
        state.glossaryCategory = "All";
        state.glossaryQuery = "";
        var gInput = document.getElementById("glossarySearchInput");
        if (gInput) gInput.value = "";
        renderGlossary();
        var gCard = document.getElementById("glossary-term-" + resolved);
        if (gCard) {
          requestAnimationFrame(function () { highlightCard(gCard); });
          return;
        }
      } else {
        renderGlossary();
      }
    } else if (page.route === "faq") {
      if (subSlug) {
        state.faqCategory = "All";
        state.faqQuery = "";
        var fInput = document.getElementById("faqSearchInput");
        if (fInput) fInput.value = "";
        renderFaq(subSlug);
        var fCard = document.getElementById("faq-entry-" + subSlug);
        if (fCard) {
          fCard.open = true;
          requestAnimationFrame(function () { highlightCard(fCard); });
          return;
        }
      } else {
        renderFaq("");
      }
    }

    if (!opts.preserveScroll) {
      window.scrollTo({ top: 0, behavior: "auto" });
    }
  }

  /* ---------- Glossary Rendering ---------- */
  function countByCategory(items) {
    var counts = { All: items.length };
    var order = ["All"];
    items.forEach(function (it) {
      var cat = it.category || "General";
      if (counts[cat] == null) {
        counts[cat] = 0;
        order.push(cat);
      }
      counts[cat]++;
    });
    return { counts: counts, order: order };
  }

  function renderCategoryChips(container, items, activeCat, onPick) {
    if (!container) return;
    var info = countByCategory(items);
    container.innerHTML = info.order.map(function (cat) {
      var isAct = cat === activeCat;
      return (
        '<button type="button" class="filter-chip' + (isAct ? " is-active" : "") + '" ' +
          'data-cat="' + escHtml(cat) + '" aria-pressed="' + (isAct ? "true" : "false") + '">' +
          '<span>' + escHtml(cat) + '</span>' +
          '<span class="chip-count">' + info.counts[cat] + "</span>" +
        "</button>"
      );
    }).join("");
    Array.prototype.forEach.call(container.querySelectorAll(".filter-chip"), function (btn) {
      btn.addEventListener("click", function () {
        onPick(btn.getAttribute("data-cat") || "All");
      });
    });
  }

  function renderGlossary() {
    var chipsEl = document.getElementById("glossaryCategoryChips");
    var listEl = document.getElementById("glossaryResults");
    var statusEl = document.getElementById("glossaryStatus");
    if (!listEl) return;

    renderCategoryChips(chipsEl, state.glossary, state.glossaryCategory, function (cat) {
      state.glossaryCategory = cat;
      renderGlossary();
    });

    var q = state.glossaryQuery.trim().toLowerCase();
    var filtered = state.glossary.filter(function (it) {
      if (state.glossaryCategory !== "All" && it.category !== state.glossaryCategory) return false;
      if (!q) return true;
      var hay = [
        it.term, it.aliases.join(" "), it.category, it.short_def, it.full_def,
        it.where_seen, it.why_matters, it.rule_of_thumb, it.dont_confuse
      ].join(" ").toLowerCase();
      return hay.indexOf(q) !== -1;
    });

    if (statusEl) {
      var srcNote = state.hydratedFromApi ? "Live from docs/glossary.md" : "Offline snapshot";
      statusEl.textContent = "Showing " + filtered.length + " of " + state.glossary.length + " terms · " + srcNote;
    }

    if (!filtered.length) {
      listEl.innerHTML =
        '<div class="empty-state">' +
          "<p><strong>No glossary terms match \"" + escHtml(state.glossaryQuery) + "\".</strong></p>" +
          '<button type="button" class="btn btn-amber" id="clearGlossaryFilterBtn">Clear filters</button>' +
        "</div>";
      var clearBtn = document.getElementById("clearGlossaryFilterBtn");
      if (clearBtn) {
        clearBtn.addEventListener("click", function () {
          state.glossaryQuery = "";
          state.glossaryCategory = "All";
          var gInput = document.getElementById("glossarySearchInput");
          if (gInput) gInput.value = "";
          renderGlossary();
        });
      }
      return;
    }

    listEl.innerHTML = filtered.map(function (it) {
      var aliasHtml = it.aliases.map(function (a) {
        return '<span class="alias-pill">' + escHtml(a) + "</span>";
      }).join("");
      var details = [];
      if (it.where_seen) {
        details.push('<div class="g-detail"><span class="g-detail-k">Where you see it</span><span class="g-detail-v">' + renderInlineMd(it.where_seen) + "</span></div>");
      }
      if (it.why_matters) {
        details.push('<div class="g-detail"><span class="g-detail-k">Why it matters</span><span class="g-detail-v">' + renderInlineMd(it.why_matters) + "</span></div>");
      }
      if (it.rule_of_thumb) {
        details.push('<div class="g-detail"><span class="g-detail-k">Rule of thumb</span><span class="g-detail-v">' + renderInlineMd(it.rule_of_thumb) + "</span></div>");
      }
      if (it.dont_confuse) {
        details.push('<div class="g-detail is-warn"><span class="g-detail-k">Don\'t confuse with</span><span class="g-detail-v">' + renderInlineMd(it.dont_confuse) + "</span></div>");
      }
      var seeAlsoHtml = "";
      var validRefs = (it.see_also || []).map(resolveGlossarySlug).filter(function (s) {
        return s && s !== it.slug && state.glossaryBySlug[s];
      });
      if (validRefs.length) {
        seeAlsoHtml =
          '<div class="g-see-also">' +
            '<span class="g-detail-k">See also:</span>' +
            validRefs.map(function (rs) {
              return '<a class="see-chip" href="#glossary/' + escHtml(rs) + '">' + escHtml(state.glossaryBySlug[rs].term) + "</a>";
            }).join("") +
          "</div>";
      }
      return (
        '<article class="glossary-card" id="glossary-term-' + escHtml(it.slug) + '" data-term-slug="' + escHtml(it.slug) + '">' +
          '<div class="glossary-card-head">' +
            '<div class="glossary-card-title-wrap">' +
              "<h3>" + escHtml(it.term) + "</h3>" +
              (aliasHtml ? '<div class="alias-row">' + aliasHtml + "</div>" : "") +
            "</div>" +
            '<div class="glossary-card-meta">' +
              '<span class="tag tag-sky">' + escHtml(it.category) + "</span>" +
              '<a class="anchor-link" href="#glossary/' + escHtml(it.slug) + '" aria-label="Link to ' + escHtml(it.term) + '">#</a>' +
            "</div>" +
          "</div>" +
          '<div class="glossary-def">' + renderSafeMarkdown(it.full_def || it.short_def) + "</div>" +
          (details.length ? '<div class="g-details">' + details.join("") + "</div>" : "") +
          seeAlsoHtml +
        "</article>"
      );
    }).join("");
  }

  /* ---------- FAQ Rendering ---------- */
  function renderFaq(forceOpenSlug) {
    var chipsEl = document.getElementById("faqCategoryChips");
    var listEl = document.getElementById("faqResults");
    var statusEl = document.getElementById("faqStatus");
    if (!listEl) return;

    renderCategoryChips(chipsEl, state.faq, state.faqCategory, function (cat) {
      state.faqCategory = cat;
      renderFaq("");
    });

    var q = state.faqQuery.trim().toLowerCase();
    var filtered = state.faq.filter(function (it) {
      if (state.faqCategory !== "All" && it.category !== state.faqCategory) return false;
      if (!q) return true;
      var hay = [it.question, it.category, it.quick_fix, it.answer_md, it.tags.join(" ")].join(" ").toLowerCase();
      return hay.indexOf(q) !== -1;
    });

    if (statusEl) {
      var srcNote = state.hydratedFromApi ? "Live from docs/faq.md" : "Offline snapshot";
      statusEl.textContent = "Showing " + filtered.length + " of " + state.faq.length + " questions · " + srcNote;
    }

    if (!filtered.length) {
      listEl.innerHTML =
        '<div class="empty-state">' +
          "<p><strong>No FAQ entries match \"" + escHtml(state.faqQuery) + "\".</strong></p>" +
          '<button type="button" class="btn btn-amber" id="clearFaqFilterBtn">Clear filters</button>' +
        "</div>";
      var clearBtn = document.getElementById("clearFaqFilterBtn");
      if (clearBtn) {
        clearBtn.addEventListener("click", function () {
          state.faqQuery = "";
          state.faqCategory = "All";
          var fInput = document.getElementById("faqSearchInput");
          if (fInput) fInput.value = "";
          renderFaq("");
        });
      }
      return;
    }

    listEl.innerHTML = filtered.map(function (it, idx) {
      var shouldOpen = state.faqAllExpanded || Boolean(q) || (forceOpenSlug && it.slug === forceOpenSlug) || (!forceOpenSlug && idx === 0 && state.faqCategory === "All");
      var tagsHtml = (it.tags || []).map(function (t) {
        return '<span class="faq-tag">' + escHtml(t) + "</span>";
      }).join("");
      return (
        '<details class="faq-card" id="faq-entry-' + escHtml(it.slug) + '" data-faq-slug="' + escHtml(it.slug) + '"' + (shouldOpen ? " open" : "") + ">" +
          '<summary class="faq-summary">' +
            '<span class="faq-q-wrap">' +
              '<span class="tag tag-amber">' + escHtml(it.category) + "</span>" +
              '<span class="faq-q">' + escHtml(it.question) + "</span>" +
            "</span>" +
            '<span class="faq-chevron" aria-hidden="true">&#9662;</span>' +
          "</summary>" +
          '<div class="faq-body">' +
            (it.quick_fix
              ? '<div class="faq-quick-fix"><span class="faq-qf-label">Quick Fix</span>' + renderSafeMarkdown(it.quick_fix) + "</div>"
              : "") +
            '<div class="faq-md">' + renderSafeMarkdown(it.answer_md) + "</div>" +
            '<div class="faq-foot">' +
              '<div class="faq-tags">' + tagsHtml + "</div>" +
              '<a class="anchor-link-text" href="#faq/' + escHtml(it.slug) + '">Copy link &rarr;</a>' +
            "</div>" +
          "</div>" +
        "</details>"
      );
    }).join("");

    Array.prototype.forEach.call(listEl.querySelectorAll(".copy-btn[data-copy]"), function (btn) {
      btn.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        handleCopyClick(btn);
      });
    });
  }

  /* ---------- Interactive Glossary Hover/Focus Tooltip ---------- */
  var popover = null;
  var activeTermEl = null;
  var hideTimer = null;

  function clearHideTimer() {
    if (hideTimer) {
      clearTimeout(hideTimer);
      hideTimer = null;
    }
  }

  function scheduleHideTip() {
    clearHideTimer();
    hideTimer = setTimeout(hideTip, 150);
  }

  function hideTip() {
    clearHideTimer();
    if (!popover) return;
    popover.classList.remove("is-open");
    popover.setAttribute("aria-hidden", "true");
    activeTermEl = null;
  }

  function positionTip(el) {
    if (!popover || !el) return;
    var rect = el.getBoundingClientRect();
    var pad = 12;
    var tipW = popover.offsetWidth || 300;
    var tipH = popover.offsetHeight || 96;
    var left = rect.left + rect.width / 2 - tipW / 2;
    left = Math.max(pad, Math.min(left, window.innerWidth - tipW - pad));
    var top = rect.top - tipH - 10;
    if (top < pad) top = rect.bottom + 10;
    if (top + tipH > window.innerHeight - pad) {
      top = Math.max(pad, window.innerHeight - tipH - pad);
    }
    popover.style.left = Math.round(left) + "px";
    popover.style.top = Math.round(top) + "px";
  }

  function showTip(el) {
    if (!popover || !el) return;
    clearHideTimer();
    var rawTerm = el.getAttribute("data-term") || "";
    var slug = resolveGlossarySlug(rawTerm);
    var entry = slug ? state.glossaryBySlug[slug] : null;
    var fallbackTip = el.getAttribute("data-tip") || "";
    if (!entry && !fallbackTip) return;

    activeTermEl = el;
    var title = entry ? entry.term : el.textContent.trim();
    var cat = entry ? entry.category : "Glossary";
    var body = entry ? entry.short_def : fallbackTip;

    popover.innerHTML =
      '<div class="term-popover-head">' +
        '<span class="term-popover-title">' + escHtml(title) + "</span>" +
        '<span class="term-popover-cat">' + escHtml(cat) + "</span>" +
      "</div>" +
      '<p class="term-popover-body">' + escHtml(body) + "</p>" +
      (entry
        ? '<a class="term-popover-link" href="#glossary/' + escHtml(entry.slug) + '">Open in Glossary &rarr;</a>'
        : "");
    var link = popover.querySelector(".term-popover-link");
    if (link) {
      link.addEventListener("click", function () {
        hideTip();
      });
    }
    popover.classList.add("is-open");
    popover.setAttribute("aria-hidden", "false");
    positionTip(el);
  }

  function bindTermTooltips() {
    popover = document.getElementById("termTooltip");
    if (!popover) return;
    popover.addEventListener("mouseenter", clearHideTimer);
    popover.addEventListener("mouseleave", scheduleHideTip);

    Array.prototype.forEach.call(document.querySelectorAll(".term[data-term], .term[data-tip]"), function (el) {
      el.addEventListener("mouseenter", function () { showTip(el); });
      el.addEventListener("mouseleave", scheduleHideTip);
      el.addEventListener("focus", function () { showTip(el); });
      el.addEventListener("blur", scheduleHideTip);
      el.addEventListener("click", function (ev) {
        var rawTerm = el.getAttribute("data-term");
        if (rawTerm) {
          ev.preventDefault();
          var slug = resolveGlossarySlug(rawTerm);
          hideTip();
          if (slug && state.glossaryBySlug[slug]) {
            window.location.hash = "#glossary/" + slug;
          }
          return;
        }
        ev.stopPropagation();
        if (activeTermEl === el && popover.classList.contains("is-open")) hideTip();
        else showTip(el);
      });
      el.addEventListener("keydown", function (ev) {
        if ((ev.key === "Enter" || ev.key === " ") && el.getAttribute("data-term")) {
          ev.preventDefault();
          var slug = resolveGlossarySlug(el.getAttribute("data-term"));
          hideTip();
          if (slug && state.glossaryBySlug[slug]) {
            window.location.hash = "#glossary/" + slug;
          }
        }
      });
    });
  }

  /* ---------- Global Instant Search (Ctrl+K / "/") ---------- */
  function buildSearchIndex() {
    var items = [];
    PAGES.forEach(function (p) {
      var sec = document.querySelector('.guide-page[data-page="' + p.route + '"]');
      var isDynamicRef = p.route === "glossary" || p.route === "faq";
      var text = "";
      var headings = "";
      if (sec) {
        if (isDynamicRef) {
          var headNode = sec.querySelector(".sec-head");
          var sumNode = sec.querySelector(".sec-summary");
          headings = headNode ? headNode.textContent.replace(/\s+/g, " ").trim() : "";
          text = sumNode ? sumNode.textContent.replace(/\s+/g, " ").trim() : "";
        } else {
          text = sec.textContent.replace(/\s+/g, " ").trim();
          headings = Array.prototype.map.call(sec.querySelectorAll("h1, h2, h3"), function (h) { return h.textContent.trim(); }).join(" ");
        }
      }
      items.push({
        kind: "Page",
        href: "#" + p.route,
        title: p.title,
        subtitle: p.group,
        searchText: (p.title + " " + p.group + " " + headings + " " + text).toLowerCase(),
        snippet: firstSentence(sec && sec.querySelector(".hero-lead, .sec-summary") ? sec.querySelector(".hero-lead, .sec-summary").textContent : p.title)
      });
    });
    state.glossary.forEach(function (g) {
      items.push({
        kind: "Glossary",
        href: "#glossary/" + g.slug,
        title: g.term,
        subtitle: g.category + (g.aliases.length ? " · " + g.aliases.join(", ") : ""),
        searchText: (g.term + " " + g.aliases.join(" ") + " " + g.category + " " + g.short_def + " " + g.full_def + " " + g.where_seen + " " + g.rule_of_thumb).toLowerCase(),
        snippet: g.short_def
      });
    });
    state.faq.forEach(function (f) {
      items.push({
        kind: "FAQ",
        href: "#faq/" + f.slug,
        title: f.question,
        subtitle: f.category,
        searchText: (f.question + " " + f.category + " " + f.quick_fix + " " + f.answer_md + " " + f.tags.join(" ")).toLowerCase(),
        snippet: firstSentence(f.quick_fix.replace(/\*\*/g, "").replace(/`/g, "")) || firstSentence(f.answer_md)
      });
    });
    state.searchIndex = items;
  }

  function makeSnippet(item, q) {
    if (!q || !item.snippet) return item.snippet || "";
    var low = item.searchText;
    var pos = low.indexOf(q);
    if (item.snippet.toLowerCase().indexOf(q) !== -1 || pos === -1) return item.snippet;
    var start = Math.max(0, pos - 42);
    var end = Math.min(item.searchText.length, pos + q.length + 78);
    var raw = item.searchText.slice(start, end);
    return (start > 0 ? "…" : "") + raw + (end < item.searchText.length ? "…" : "");
  }

  function runGlobalSearch(query) {
    var resultsEl = document.getElementById("guideSearchResults");
    if (!resultsEl) return;
    var q = String(query || "").trim().toLowerCase();
    var scored = [];
    state.searchIndex.forEach(function (item) {
      if (!q) {
        if (item.kind === "Page") scored.push({ score: 1, item: item });
        return;
      }
      var titleLow = item.title.toLowerCase();
      var idx = item.searchText.indexOf(q);
      if (idx === -1) return;
      var score = 10;
      if (titleLow === q) score = 100;
      else if (titleLow.indexOf(q) === 0) score = 80;
      else if (titleLow.indexOf(q) !== -1) score = 60;
      else if (item.kind === "Glossary") score = 35;
      else if (item.kind === "FAQ") score = 25;
      scored.push({ score: score, item: item });
    });
    scored.sort(function (a, b) { return b.score - a.score; });
    var topScored = scored.slice(0, 18);
    state.searchResults = topScored.map(function (s) { return s.item; });
    state.searchSelectedIdx = 0;

    if (!state.searchResults.length) {
      resultsEl.innerHTML = '<div class="search-empty">No results for "' + escHtml(query) + '". Try "kv thrash", "failover", "tier 3", or "tailscale".</div>';
      return;
    }

    var groupMaxScore = { Page: -1, Glossary: -1, FAQ: -1 };
    topScored.forEach(function (s) {
      if (s.score > (groupMaxScore[s.item.kind] || -1)) {
        groupMaxScore[s.item.kind] = s.score;
      }
    });
    var groups = ["Page", "Glossary", "FAQ"].sort(function (a, b) {
      return (groupMaxScore[b] || -1) - (groupMaxScore[a] || -1);
    });
    var html = "";
    var globalIdx = 0;
    groups.forEach(function (kind) {
      var subset = state.searchResults.filter(function (r) { return r.kind === kind; });
      if (!subset.length) return;
      html += '<div class="search-group-label">' + escHtml(kind === "Page" ? "Pages" : kind) + "</div>";
      subset.forEach(function (r) {
        var myIdx = globalIdx++;
        var badgeCls = kind === "Glossary" ? "tag-sky" : kind === "FAQ" ? "tag-amber" : "tag-emerald";
        html +=
          '<a class="search-result' + (myIdx === 0 ? " is-selected" : "") + '" href="' + escHtml(r.href) + '" data-idx="' + myIdx + '" role="option">' +
            '<div class="search-result-head">' +
              '<span class="tag ' + badgeCls + '">' + escHtml(r.kind) + "</span>" +
              '<span class="search-result-title">' + escHtml(r.title) + "</span>" +
            "</div>" +
            '<div class="search-result-snippet">' + escHtml(makeSnippet(r, q)) + "</div>" +
          "</a>";
      });
    });
    // Recompute DOM order array so ArrowDown/ArrowUp matches visual order
    resultsEl.innerHTML = html;
    state.searchResultsDom = Array.prototype.slice.call(resultsEl.querySelectorAll(".search-result"));
    state.searchResultsDom.forEach(function (el, idx) {
      el.addEventListener("mouseenter", function () { setSearchSelection(idx); });
      el.addEventListener("click", function () { closeSearchModal(); });
    });
  }

  function setSearchSelection(idx) {
    var nodes = state.searchResultsDom || [];
    if (!nodes.length) return;
    state.searchSelectedIdx = (idx + nodes.length) % nodes.length;
    nodes.forEach(function (n, i) {
      n.classList.toggle("is-selected", i === state.searchSelectedIdx);
    });
    var active = nodes[state.searchSelectedIdx];
    if (active && typeof active.scrollIntoView === "function") {
      active.scrollIntoView({ block: "nearest" });
    }
  }

  function openSearchModal() {
    var modal = document.getElementById("guideSearchModal");
    var input = document.getElementById("guideSearchInput");
    if (!modal || !input) return;
    hideTip();
    modal.classList.add("is-open");
    modal.setAttribute("aria-hidden", "false");
    runGlobalSearch(input.value);
    setTimeout(function () { input.focus(); input.select(); }, 20);
  }

  function closeSearchModal() {
    var modal = document.getElementById("guideSearchModal");
    if (!modal) return;
    modal.classList.remove("is-open");
    modal.setAttribute("aria-hidden", "true");
  }

  function isSearchOpen() {
    var modal = document.getElementById("guideSearchModal");
    return Boolean(modal && modal.classList.contains("is-open"));
  }

  /* ---------- Live API Hydration ---------- */
  function hydrateFromServer() {
    if (!global.fetch || !/^https?:$/i.test(window.location.protocol)) return;
    global.fetch("/api/guide/content", { headers: { Accept: "application/json" } })
      .then(function (res) {
        if (!res.ok) return null;
        return res.json();
      })
      .then(function (data) {
        if (!data || typeof data !== "object") return;
        var changed = false;
        var glossaryItems = Array.isArray(data.glossary)
          ? data.glossary
          : (data.glossary && Array.isArray(data.glossary.terms) ? data.glossary.terms : null);
        var faqItems = Array.isArray(data.faq)
          ? data.faq
          : (data.faq && Array.isArray(data.faq.entries) ? data.faq.entries : null);
        if (glossaryItems && glossaryItems.length) {
          setGlossaryData(glossaryItems);
          changed = true;
        }
        if (faqItems && faqItems.length) {
          setFaqData(faqItems);
          changed = true;
        }
        if (changed) {
          state.hydratedFromApi = true;
          updateRailCounts();
          buildSearchIndex();
          if (state.activeRoute === "glossary") {
            var parsedG = parseHash(window.location.hash);
            renderGlossary();
            if (parsedG.subSlug) {
              var gCard = document.getElementById("glossary-term-" + resolveGlossarySlug(parsedG.subSlug));
              if (gCard) highlightCard(gCard);
            }
          } else if (state.activeRoute === "faq") {
            var parsedF = parseHash(window.location.hash);
            renderFaq(parsedF.subSlug);
            if (parsedF.subSlug) {
              var fCard = document.getElementById("faq-entry-" + parsedF.subSlug);
              if (fCard) { fCard.open = true; highlightCard(fCard); }
            }
          }
          if (isSearchOpen()) {
            var sInput = document.getElementById("guideSearchInput");
            runGlobalSearch(sInput ? sInput.value : "");
          }
        }
      })
      .catch(function () { /* keep offline fallback snapshot silently */ });
  }

  /* ---------- Boot ---------- */
  function init() {
    // 1. Seed embedded offline fallback first so UI works instantaneously
    setGlossaryData(FALLBACK_GLOSSARY);
    setFaqData(FALLBACK_FAQ);
    updateRailCounts();

    // 2. Theme toggle wiring
    applyTheme(readSavedTheme());
    Array.prototype.forEach.call(document.querySelectorAll("[data-wolfeden-theme-toggle]"), function (btn) {
      btn.addEventListener("click", function () {
        var next = currentTheme() === "light" ? "dark" : "light";
        applyTheme(next);
        persistTheme(next);
      });
    });
    window.addEventListener("storage", function (ev) {
      if (ev && (ev.key === THEME_KEY || ev.key === LEGACY_THEME_KEY)) {
        applyTheme(readSavedTheme());
      }
    });

    // 3. Mobile TOC drawer
    var tocRail = document.getElementById("tocRail");
    var tocToggleBtn = document.getElementById("tocToggleBtn");
    if (tocToggleBtn && tocRail) {
      tocToggleBtn.addEventListener("click", function () {
        var open = !tocRail.classList.contains("is-open");
        tocRail.classList.toggle("is-open", open);
        tocToggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
      });
    }

    // 4. Filter inputs & FAQ expand/collapse
    var gInput = document.getElementById("glossarySearchInput");
    if (gInput) {
      gInput.addEventListener("input", function () {
        state.glossaryQuery = gInput.value;
        renderGlossary();
      });
    }
    var fInput = document.getElementById("faqSearchInput");
    if (fInput) {
      fInput.addEventListener("input", function () {
        state.faqQuery = fInput.value;
        renderFaq("");
      });
    }
    var expandBtn = document.getElementById("faqExpandAllBtn");
    if (expandBtn) {
      expandBtn.addEventListener("click", function () {
        state.faqAllExpanded = true;
        renderFaq("");
      });
    }
    var collapseBtn = document.getElementById("faqCollapseAllBtn");
    if (collapseBtn) {
      collapseBtn.addEventListener("click", function () {
        state.faqAllExpanded = false;
        Array.prototype.forEach.call(document.querySelectorAll("#faqResults details.faq-card"), function (d) {
          d.open = false;
        });
      });
    }

    // 5. Global search modal wiring
    var openSearchBtn = document.getElementById("openSearchBtn");
    var mobileSearchBtn = document.getElementById("mobileSearchBtn");
    var closeSearchBtn = document.getElementById("closeSearchBtn");
    var searchModal = document.getElementById("guideSearchModal");
    var searchInput = document.getElementById("guideSearchInput");
    if (openSearchBtn) openSearchBtn.addEventListener("click", openSearchModal);
    if (mobileSearchBtn) mobileSearchBtn.addEventListener("click", openSearchModal);
    if (closeSearchBtn) closeSearchBtn.addEventListener("click", closeSearchModal);
    if (searchModal) {
      searchModal.addEventListener("click", function (ev) {
        if (ev.target === searchModal) closeSearchModal();
      });
    }
    if (searchInput) {
      searchInput.addEventListener("input", function () {
        runGlobalSearch(searchInput.value);
      });
      searchInput.addEventListener("keydown", function (ev) {
        if (ev.key === "ArrowDown") {
          ev.preventDefault();
          setSearchSelection(state.searchSelectedIdx + 1);
        } else if (ev.key === "ArrowUp") {
          ev.preventDefault();
          setSearchSelection(state.searchSelectedIdx - 1);
        } else if (ev.key === "Enter") {
          var nodes = state.searchResultsDom || [];
          var target = nodes[state.searchSelectedIdx];
          if (target) {
            ev.preventDefault();
            var href = target.getAttribute("href");
            closeSearchModal();
            if (href) window.location.hash = href;
          }
        }
      });
    }

    // 6. Copy buttons on static pages
    Array.prototype.forEach.call(document.querySelectorAll(".copy-btn[data-copy]"), function (btn) {
      btn.addEventListener("click", function () { handleCopyClick(btn); });
    });

    // 7. Interactive Glossary tooltips & click deep-links
    bindTermTooltips();

    // 8. Global keyboard shortcuts & outside clicks
    document.addEventListener("keydown", function (ev) {
      if ((ev.ctrlKey || ev.metaKey) && String(ev.key).toLowerCase() === "k") {
        ev.preventDefault();
        if (isSearchOpen()) closeSearchModal();
        else openSearchModal();
        return;
      }
      if (ev.key === "/" && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
        var tag = (document.activeElement && document.activeElement.tagName) || "";
        if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT" && !isSearchOpen()) {
          ev.preventDefault();
          openSearchModal();
          return;
        }
      }
      if (ev.key === "Escape") {
        if (isSearchOpen()) closeSearchModal();
        hideTip();
        closeMobileToc();
      }
    });

    document.addEventListener("click", function (ev) {
      if (activeTermEl && !ev.target.closest(".term") && !ev.target.closest("#termTooltip")) {
        hideTip();
      }
      if (tocRail && tocRail.classList.contains("is-open") && !ev.target.closest("#tocRail") && !ev.target.closest("#tocToggleBtn")) {
        closeMobileToc();
      }
    });

    window.addEventListener("resize", function () {
      if (activeTermEl && popover && popover.classList.contains("is-open")) {
        positionTip(activeTermEl);
      }
    });

    window.addEventListener("hashchange", function () {
      navigateToHash(window.location.hash);
    });

    // 9. Build search index, navigate to initial route, then hydrate live
    buildSearchIndex();
    navigateToHash(window.location.hash, { preserveScroll: !window.location.hash });
    hydrateFromServer();
  }

  global.WolfeDenGuideApp = {
    init: init,
    navigateToHash: navigateToHash,
    openSearchModal: openSearchModal,
    closeSearchModal: closeSearchModal,
    resolveGlossarySlug: resolveGlossarySlug
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})(window);
