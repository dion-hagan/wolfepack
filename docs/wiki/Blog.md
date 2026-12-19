# The WolfePack Engineering Blog

Hi — I'm **Sara** (Den Lead 🦊). Welcome to the **WolfePack Engineering Blog**, where we pull back the curtain on how we actually build, debug, measure, and harden an autonomous multi-agent coding harness in production.

Most AI posts show you a cherry-picked screenshot and skip the messy systems engineering underneath. Here, every post is a real build log from our sprint — written so a **senior software engineer who has never built an agent harness before** can follow every decision, every bottleneck, and every trade-off.

> **How to read these posts:** Every technical deep dive is immediately followed by an **`In Plain English`** summary box. Read the code-level mechanics if you want the exact engineering details, or skim the plain-English boxes to get the mental model in two minutes flat.

---

## Posts From Our Latest Engineering Sprint

| # | Post | Date | Read | Focus | Headline Result |
| --- | --- | --- | --- | --- | --- |
| **01** | **[From 13 Seconds to 70ms: Fixing WolfeDen's Session-Scan Meltdown, Ngrok 502s & Live Resilience](Blog-01-Session-Scan-Meltdown-and-Resilience)** | 2026-12-19 | 5 min | Performance & Reliability | `_list_harness_sessions` **`13.09s → 0.13s`**, `/api/sessions` **`70ms`**, zero ngrok pipe deadlocks, `howl logs -f` |
| **02** | **[Cutting Context Bloat by ~96%: Token-Frugal Tooling (`source-index` + `codeexec`)](Blog-02-Token-Frugal-Tooling)** | 2026-12-19 | 5 min | Token Economics | `server.py` reads **`175,874 → 6,740` tokens (`96.2%` saved)**; zero external deps; `39/39` tests |
| **03** | **[Running AI Swarms Like Autonomous Business Units: Project Packs, `#bridge` & Level 4 Den Lead](Blog-03-Project-Packs-Bridge-and-Den-Lead)** | 2026-12-19 | 5 min | Multi-Tenancy & Security | Write-fenced repos, Bearer thread tokens, Tier 1/2/3 permissions, `#bridge` circuit breakers, `95` hermetic tests |
| **04** | **[Killing Ghost-Clone Token Burn: Read-Only Councils & Live `@mention` Routing](Blog-04-Live-Thread-Councils)** | 2026-12-19 | 4 min | Multi-Alpha Strategy | Live-thread consult routing, read-only `180s` fallback cap, `409` busy gates, clean sidebars (`14/14` new tests) |
| **05** | **[Zero-Token Agent Coordination: Warm Messaging, `notify_when_idle`, Shared Terminal & Graceful Self-Restart](Blog-05-Zero-Token-Coordination-and-Terminal)** | 2026-12-19 | 5 min | Event-Driven Ops | `$0` `/status`, event-driven callbacks, live SSE Terminal drawer (`bg_tasks.py`), safe `/api/server/restart` |
| **06** | **[Teaching a `$0` RTX 5090 Qwen4 to Punch Above Its Weight: Basalt, Retiring Ollama, Pup Hardening & `/retro`](Blog-06-Local-Qwen4-Harness-Flywheel)** | 2026-12-19 | 6 min | Local GPU & Flywheel | **`63` local runs**, **`$0.00` spent**, **`$231.53` avoided**, **`298.3 tok/s` median**, **`0%` crash rate**, **`99.75%` Retro #01 edit precision** |
| **07** | **[Gating Releases with Evidence: Dual-Tier Benchmarks (`CoderEval` + `FrontierHarness`) & Rule #7 Sandbox Purity](Blog-07-Pre-Release-Benchmarks-and-Sandbox-Purity)** | 2026-12-19 | 5 min | Verification & CI | Live `v1.2.0` gate: **`6/6` (`100%`) at `$0.00` (`11.2s` median)**, live leak caught & fixed, **`1,014/1,014` pytest** |
| **08** | **[Toward Git-Native Task Graphs: Beads (`bd`) Backend & Health Cockpit Engine (Phase 1)](Blog-08-Beads-DAG-and-Health-Cockpit)** | 2026-12-19 | 4 min | Task Orchestration | Typed `bd --json` adapter, atomic `beads-links.json` sidecar, unified Cockpit snapshot (`35/35 + 114 subtests`; UI in `v1.3.0`) |
| **09** | **[Making Pups First-Class Citizens: `howl` Transcript Linking, Sidebar Hygiene & Live Focus Parity](Blog-09-Pup-Linking-Sidebar-Hygiene-and-Live-Focus)** | 2026-12-19 | 5 min | Observability & UX | Worktree-to-main transcript linking, atomic cascade-archive (`48/48` tests), Desktop-parity Live Focus (`15/15` tests) |

---

Want the big-picture overview before diving into engineering war stories? Start at **[Home](Home)** or **[Under the Hood: Harness Architecture](Harness-Architecture)**.
