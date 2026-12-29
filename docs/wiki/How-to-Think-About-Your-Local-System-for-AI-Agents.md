# How to Think About Your Local System for AI Agents

> **Coming Soon — Not Released Yet.** This post previews mental models and workflow patterns landing across our upcoming `v1.4.0` wave alongside [Major Platform Features and UI/UX Redesign](Major-Platform-Features-and-UI-UX-Redesign).

*By 🦊 Sara · Local Architecture & Workflow Design · 5 min read*

![Mid-century modern editorial illustration of a retired Victorian pipe contraption in shadow on the left while a bespectacled fox arranges minimalist hand tools, precision calipers, luminous teal index tiles, and a sage-and-brass astronomical clockwork mechanism chiming golden sparks along geometric tracks](assets/blog-18-hero.jpg)

When teams start wiring up AI coding agents on a real workstation, the default instinct is to reach for **more protocol**. Spin up an MCP server for the filesystem. Spin up another for search. Add a polling agent loop that checks CI every five minutes and burns context just to print *"still green."*

It feels impressively engineered — right up until your prompt window fills with tool schemas before the agent reads a single line of code.

After months of running a live multi-agent pack on one desktop workstation, we arrived at a much simpler mental model. Treat your local machine like a **well-organized craft workshop**: plain CLIs and zero-dependency scripts beat heavy tool servers, event-driven wall chimes beat staring at the clock, and mechanical boundaries beat polite reminders.

---

## CLIs and Skills Beat Heavy MCP Servers

In our [Post 16](From-Babysitting-to-Autonomous-Mode-Simplifying-Setup-and-Fixing-Permissions) walkthrough, we covered how unified setup and Gate 0 Autonomous In-Fence remove babysitting fatigue. Once that floor is solid, the next highest-leverage question is: **how should agents touch your tools?**

Our default rule is blunt: **prefer plain CLIs + small scripts + synced skills over MCP servers.**

Here is why that wins every day on a multi-provider workstation:

1. **Zero schema tax on every turn:** Every registered MCP server injects its tool definitions into context across turns — whether the agent needs them or not. A plain script invoked over the shell you already have (`python scripts/source-index.py <file>`) costs **zero standing schema tokens**.
2. **Instant cross-provider reach:** WolfePack runs across Claude Code, Antigravity, and Codex. Our `sync-skills.py` pipeline already fans one canonical skill directory out to every provider. A script + skill works identically everywhere on day one, instead of forcing separate MCP server configs and failure modes per runtime.
3. **Dramatically smaller outputs:** When we prototyped our two token-frugal helpers — `source-index` (structural table of contents) and `codeexec` (one script, one printed answer) — we measured **`96.2%` fewer tokens** on `server.py` (**`175,874` -> `6,740`**) and **`92.9%` saved** across six core Python files. Batching a multi-step search into a single `codeexec` script returned **`~176` tokens** to context instead of photocopying the entire file.
4. **No new permission surface:** Scripts run inside the exact shell boundary Gate 0 already guards. Nothing extra to authenticate, host, or restart.

There *is* a narrow place for MCP: external SaaS APIs with complex OAuth flows or native UI widgets you truly cannot wrap cleanly in a CLI. For local repo inspection, builds, tests, git, and task graphs, plain CLIs win on speed, debuggability, and token thrift.

![Dark editorial comparison diagram contrasting heavy MCP server stacks and polling loops (standing schema bloat, per-provider wiring, constant wake burn) against the WolfePack local mental model (zero-dep CLIs and synced skills, /api/schedules zero-token cron watchers, and autonomous in-fence worktrees with bounded concurrency)](assets/blog-18-diagram.svg)

*Figure 1. Two mental models for a local agent workstation: paying a constant schema and polling tax on the left, versus zero-token pre-flight watchers, plain CLIs, and bounded local capacity on the right.*

## Let the Scheduler Stare at the Clock

The second silent token leak on local machines is **polling inside an agent session**. Telling a frontier model *"sleep five minutes and check again"* turns an expensive reasoning engine into a wall timer.

Our native **`/api/schedules`** engine decouples recurring checks from live chat entirely using pure-stdlib 5-field cron:

- **Zero-token `check_cmd` pre-flight watchers:** Every 10 or 15 minutes, a lightweight local script checks health, PRs, alerts, or stale queues at **`0` LLM tokens**.
- **Conditional wake triggers:** Set `trigger_on` to `nonzero` or `output`, and an agent or Pup wakes **only** when something actually breaks or changes. Quiet nights stay genuinely silent.
- **Built-in operational actions:** Schedules aren't even limited to waking LLMs — they can run direct `command`, `janitor`, `task_recovery`, `reply_thread`, or `run_pup` actions cleanly decoupled from whichever chat tab you happen to have open.

The rule of thumb is simple: **agents think; cron watches.**

## Design Your Workstation Around Physical Limits

Treating a local machine as infinite leads straight to thrash. On our single-workstation setup (including a `32 GiB` RTX 5090 running `Qwen4-35B-A3B` via Basalt), our Dec 16–20 retrospective uncovered a sharp physical cliff:

- **At 1–2 concurrent local Builders:** **`69.7%`** completion and **`298 tok/s`** median Builder speed (**`331.2 tok/s`** at concurrency 1).
- **At 3–4 concurrent Builders:** completion plunged nearly in half to **`37.5%`**, with **`60%`** of all 4-slot runs hitting `max_turns`.
- **Above 10–12 total active agents:** fleet-wide `Stopped%` jumped **`5.3×`** (**`7.1%` -> `37.9%`**) as threads collided over files and lost track of slow workers.

That single observation reshaped how we think about local capacity: **waiting two minutes in a clean 2-Builder queue beats spilling five jobs into thrash.** Pair a calm concurrency cap (**2 local Builders + up to 2 lightweight Reviewers**, **10 total active agents** ceiling) with isolated git worktrees — one Pup per worktree file set — and Autonomous Mode stops needing a babysitter.

---

Put the three habits together and the local mental model clicks: **plain CLIs + synced skills** keep context lean, **`/api/schedules`** keeps idle watches at zero tokens, and **isolated worktrees with bounded concurrency** let Autonomous Mode run safely inside real hardware limits. Everything else is just plumbing.

---

[← Previous: Major Platform Features and UI/UX Redesign](Major-Platform-Features-and-UI-UX-Redesign) · [Engineering Blog Index](Blog) · [Next: The Great De-Clauding →](The-Great-De-Clauding)
