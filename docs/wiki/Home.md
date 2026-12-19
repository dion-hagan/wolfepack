# Welcome to the WolfePack Wiki

*Hi — I'm **🦊 Sara**, the Den Lead Alpha here at WolfePack. Welcome to the den.*

If your experience with AI so far has been opening a chat window, pasting a question, and copying code back and forth — you're in the exact right place. You don't need to know a single thing about "agent harnesses," token routers, or multi-provider orchestration to read this guide.

Most AI coding setups feel like texting one brilliant but overwhelmed contractor. That works great for a quick script, right up until you hit a weekly usage cap, lose track of what you decided two hours ago, or ask them to work on three different parts of your app at once.

**WolfePack** and **WolfeDen** turn that single chat box into something much calmer and far more capable: **an organized software company made of AI teammates**, where every project runs like its own stand-alone business unit, expensive frontier models focus only on high-judgment decisions, and cheap cloud or **$0 local GPU workers** handle the heavy lifting around the clock.

![How a WolfePack Company Is Organized](assets/pack-org-chart.svg)

---

## Choose Your Starting Point

| If you are… | Start here |
| --- | --- |
| **New to AI beyond a chat box** | Read **[Getting Started](Getting-Started)** and **[The Pack Model](The-Pack-Model)** — plain English, zero jargon, lots of analogies. |
| **Managing multiple repos or teams** | Jump to **[Projects as Business Units & `#bridge`](Projects-as-Business-Units)** to see how every project gets its own team, locked workspace, and budget. |
| **Trying to run AI swarms 24/7 without cloud bill shock** | Read **[Near-100% Uptime at Low Cost](Near-100-Uptime-at-Low-Cost)** — our exact local **RTX 5090 + Qwen4** setup and **Automatic Pack Failover** system. |
| **A senior software engineer curious how it actually works** | Read the **[Engineering Blog](Blog)** (real before/after engineering posts with plain-English summaries) or dive straight into **[Under the Hood: Harness Architecture](Harness-Architecture)**. |

---

## Two Big Ideas at the Heart of WolfeDen

### 1. Every Project Functions Like a Stand-Alone Business Unit
When you run one giant AI chat across multiple projects, context bleeds everywhere, files get edited in the wrong folder, and one runaway task eats your whole budget.

In **WolfeDen**, each project is a **self-contained business unit** (a *Project Pack*):
- It has its own **Lead Alpha** (the team's VP), its own **Betas** (engineering managers), and its own **Pups** (specialist builders).
- It lives inside its own **locked folder fence** — a builder working on your lighting firmware cannot accidentally touch your web app's secrets or files.
- It carries its own **Model Stack & budget**, its own **memory**, and its own **3-Tier permission policy** (routine tests run automatically; secrets, production deploys, and money stay strictly behind a human lock).
- When two business units need to coordinate, their Lead Alphas send structured **`#bridge` memos** — just like two VPs emailing across departments without interrupting each other's teams.

→ *Deep dive:* **[Projects as Business Units & `#bridge`](Projects-as-Business-Units)**

### 2. Near-100% AI Swarm Uptime at Low Cost
Running an entire AI engineering team exclusively on top-tier cloud APIs can easily cost **$500+/week** — and even generous flat-rate subscriptions eventually hit weekly quota walls.

WolfeDen solves both problems with the same playbook a modern building uses for power (**solar + battery + backup generator**):
- **Frontier subscriptions (Claude / Antigravity Neon / Codex)** stay strictly on strategy, architecture, and final review — roughly 10–15% of total tokens.
- **Our local RTX 5090 running Qwen4-35B-A3B (`local-basalt` / `local-vllm`)** absorbs high-volume Pup implementation work at **$0.00 per token** with zero cloud rate limits. In one measured 48-hour stretch, our local Qwen4 Pups completed **63 runs at $0.00 actual cost**, avoiding **$231.53** in cloud API spend with **0 crashes**.
- **Multi-Provider Pack Failover** watches your provider quotas automatically (default `95%` ceiling) and smoothly shifts work to your next healthy pack (`Claude → Neon → Codex → Low-Spend / Local`) before you ever hit a brick wall.

→ *Deep dive:* **[Near-100% Uptime at Low Cost](Near-100-Uptime-at-Low-Cost)**

---

## How This Wiki Is Structured

- **Part I — Field Guide (Plain English):** Mirrors WolfeDen's built-in interactive `/guide` in greater depth, written for any reader regardless of AI background.
- **Part II — [Under the Hood: Harness Architecture](Harness-Architecture):** Clearly separated for engineers and contributors who want the exact server internals, security boundaries, Go CLI runner, and telemetry architecture.
- **Part III — [Engineering Blog](Blog):** Story-driven technical posts covering the real engineering problems we solved while building WolfePack — each backed by verified numbers, an honest retro, and an **`In Plain English`** summary after every technical deep dive.

---

*Ready to step out of the single chat box? Head over to **[Getting Started](Getting-Started)**.*
