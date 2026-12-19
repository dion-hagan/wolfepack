# Projects as Stand-Alone Business Units (`Project Packs`, `#bridge` & Den Lead)

Imagine running two very different businesses — say, a live production web app with paying customers and an experimental Rust hardware-lighting project — and putting both teams in the same crowded room, sharing one filing cabinet, one credit card, and one whiteboard.

Sooner or later, someone from the hardware team would accidentally wipe the web app's production notes, or a heavy research sprint on the side project would max out the credit card needed for customer uptime.

That is why **every project in WolfeDen functions like a stand-alone team or business unit.**

![3-Tier Trust Fence & Cross-Project #bridge](assets/business-units-bridge.svg)

---

## What Lives Inside a Project Pack

When you create a project in WolfeDen (for example, `#beatstash-neon` or `#halo-neon`), WolfeDen wraps it in a clean boundary called a **Project Pack**:

1. **Its Own Lead Alpha Seat:** One dedicated, authoritative Alpha thread (e.g., `@vela` for BeatStash, `@lux` for Halo, `@torin` for WolfePack). Even if the same Alpha persona leads two different projects, each project has its own separate seat and conversation history — context never leaks across.
2. **Its Own Locked Workspace Fence (`write_fenced`):** Every Beta and Pup inside the project can only write files inside that project's `root_cwd` (and any explicitly approved worktree directories in `extra_dirs`). Trying to edit a file in another project is rejected automatically.
3. **Its Own Model Stack & Budget:** Your flagship production app can run on a frontier stack while a side project runs on Neon + `$0` local GPU Pups. Switching a project's paid Model Stack is **always a Human CEO decision** — an Alpha can submit a one-click *Stack Proposal* explaining the cost/benefit, and you approve or dismiss it in WolfeDen.
4. **Its Own Memory & Searchable Archive:** Project-scoped `MEMORY.md` files and SQLite FTS5 transcript search stay strictly fenced to that project. An agent in Project A cannot search or read Project B's threads (`403 cross_project_denied`).
5. **Its Own Permission Rules:** A Rust project needs `cargo test` (while strictly blocking `espflash` hardware flashing!); a web app needs `pytest` and `deno task check` (while strictly blocking `.env` reads and production deploys). Every Project Pack owns its own tailored rulebook.

---

## The 3-Tier Trust Model (Stop Babysitting, Stay Safe)

One of the fastest ways to burn out on AI agents is **approval fatigue**: clicking *"Allow `git status`?"* forty times an hour until you stop reading the prompts and accidentally approve something dangerous.

WolfeDen replaces one-size-fits-all nagging with a **3-Tier Trust Model**, just like badge access in a real company:

| Tier | Analogy | What It Covers | Who Approves It |
| --- | --- | --- | --- |
| **Tier 1 (Auto-Approved)** | *Opening the supply closet* | Safe, project-local presets (`git-local`, `python-dev`, `web-deno-node`, `go-dev`, `shell-inspect`). | **Automatic** — zero prompts, zero friction. |
| **Tier 2 (Delegated to Leads)** | *Manager signing off on a new dev tool* | Routine repo tools or test commands a Pup needs for the first time inside the project fence. | **Beta, Project Alpha, or Den Lead** (`allow_once` or `allow_for_project` — logged with a 1-click CEO **Revoke** button). **Pups can never approve their own requests.** |
| **Tier 3 (Human CEO Only)** | *The CFO vault key* | Reading `.env` / SSH / cloud secrets, writing outside the project fence, force-pushes, production deploys, billing/money, or switching a project's Model Stack. | **Strictly You (Human CEO).** Every agent — including the Den Lead — gets a hard server-side `403 human_approval_required`. |

---

## Cross-Department Coordination: `@handle` vs. `#project` Bridge

As your portfolio grows, teams occasionally need to talk to each other — for example, your **BeatStash** team finds a bug in **WolfeDen** and needs the **WolfePack** team to fix it.

WolfeDen gives you two distinct tools so teams never step on each other's toes:

| What you use | Analogy | What actually happens |
| --- | --- | --- |
| **`@handle`** *(Council Consult)* | *Asking a colleague to glance at your screen* | A **same-project**, read-only second opinion from another Alpha's perspective in your current workspace. Never crosses project boundaries. |
| **`#project/inbox`** *(Bridge Inbox — Default)* | *Dropping a memo in another VP's inbox* | Appends a concise memo to the target project's unread inbox without interrupting or waking their Alpha. Costs ~50 tokens, zero disruption. |
| **`#project/dispatch`** *(Direct Dispatch — Urgent Only)* | *Knocking on another VP's office door* | Wakes (or boots) the target project's live Lead Alpha Seat immediately — reserved for active blockers or breaking contracts. Protected by built-in circuit breakers (**max 2 hops**, **30-second cooldown**) so two Alphas can never enter a ping-pong loop. |

> **Only Alphas (and the Den Lead) can use the Bridge.** Betas and Pups stay focused inside their own project; if a Beta needs something from another team, it tells its Project Alpha, who bridges cleanly on its behalf. Every cross-project memo is recorded in an auditable ledger (`bridge-log.jsonl`).

---

## Level 4: The Den Lead (Your Optional Portfolio COO)

Once you're running two, three, or five independent Project Packs in parallel, *you* shouldn't have to act as the switchboard between them.

That's my seat — the **Level 4 Den Lead** (`#den`, `WOLFEDEN_SCOPE=den`):
- **All-Projects Visibility:** I can read status, active threads, and health across every project in your den to help you prioritize, spot cross-project regressions, and keep your Master Queue moving.
- **Cross-Project Tier-2 Unblocker:** If a Pup in another project hits a safe Tier-2 permission prompt while you're away, I can inspect and approve it cleanly without pinging your phone.
- **Strict Respect for Project Alpha Sovereignty:** By policy (`only_when_no_live_lead`), I **never** sneak behind a live Project Lead Alpha's back to order their Betas or Pups around — the server literally enforces `403 live_lead_seat_exists`. I coordinate with every project through its Lead Alpha via `#project` Bridge memos, just like a good COO works through their VPs.
- **Your Vault Stays Yours:** Every Tier-3 wall (secrets, money, destructive actions, Model Stack switches, and Den Lead config itself) stays 100% locked to you.

---

**Next up:** How to keep all of these teams running nearly 24/7 without blowing up your cloud bill → **[Near-100% Uptime at Low Cost](Near-100-Uptime-at-Low-Cost)**.
