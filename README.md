# wolfepack

![Wolves howling at the moon overlooking a cozy pine-valley cabin](docs/assets/wolves-howling.jpg)

> **Named in homage to Wolfe, the guy who taught me how to be a real engineer.**
>
> Most AI coding setups feel like texting one smart contractor—great until you hit a weekly quota wall, lose context, or need more than raw code. **WolfePack** is a cozy, multi-provider AI harness built to run like an actual company, coordinating **Alpha** directors, **Beta** domain managers, and **Pup** builders across cloud subscriptions, cheap APIs, and local GPUs:
>
> **The stack**
> - **WolfePack (root)** — The operating playbook, role briefs, Kanban/Beads workflows, cost discipline, token-frugal tools (`source-index` + `codeexec`), `/retro` harness flywheel, pre-release benchmarks, and safe-to-merge checklists across **Den Lead**, **Alpha**, **Beta**, and **Pup** tiers.
> - **[`howl`](packages/howl/)** — The cross-platform Go CLI (`howl setup`, `howl run`, `howl den`, `howl logs -f`, `howl doctor`, `howl update`, `howl glossary`) — one pre-compiled binary for **Linux, macOS, and Windows** with SemVer release channels (`stable`, `beta`, `latest`).
> - **[`packrun`](packages/packrun/)** — The multi-provider execution layer routing tasks across **Claude**, **Antigravity (Neon / Gemini)**, **Codex**, budget cloud models (**DeepSeek**, **GLM-5.4** via OpenRouter/CCR), and your local GPU (**Qwen4-35B-A3B** via **Basalt** `:8085` and **vLLM** `:8100`), cutting flagship API overages by ~70–90% (or to **$0/wk** locally).
> - **[`WolfeDen`](packages/wolfeden/)** — Your local web command center (`http://127.0.0.1:4100`) to run every **Project Pack** like a stand-alone team, watch **Alpha**, **Beta**, and **Pup** threads live, stream background tasks in the **Shared Terminal**, and jump straight into any conversation (with optional **LAN Hub / Tailscale** mobile companion access).
> - **[wolfepack.dev](https://wolfepack.dev)** ([Engineering Blog](https://wolfepack.dev/blog/) · [Docs](https://wolfepack.dev/docs/)) — Plain-English field guide, deep-dive **Harness Architecture**, and engineering blog posts with real before/after benchmarks (canonical Markdown sources live in `docs/wiki/` and compile into `wolfepack.dev` via `site/build.py`).
>
> **Built to run like a company**
> - **Isolated Project Packs (Stand-Alone Business Units) & `#bridge`** — Give each project its own Lead Alpha seat, write-fenced workspace (`root_cwd` + `extra_dirs`), Tier 1/2/3 delegated permissions, Model Stack & spend ledger, and async `#project` Bridge Inbox / Direct Dispatch — plus an optional **Level 4 Den Lead (Meta-Alpha)** overseeing the whole portfolio via `#den`.
> - **Live-Thread Councils & `/init` personas** — Forge named Alphas on different model families and convene read-only multi-round Councils or `@handle` consults without ghost-clone token burn.
> - **Spend guards, local Qwen4 & automatic Pack Failover** — Pair `$0` local RTX 5090 **Qwen4** Pups (Basalt/vLLM) with frontier Alphas, track daily/weekly limits per provider, and automatically shift packs before hitting quota walls.
> - **Zero-token coordination, warm threads & clean shift rotation** — Check any session's state for `$0` tokens (`/status`), fire-and-forget with `notify_when_idle`, search history instantaneously via SQLite FTS5 Recall, rotate long threads cleanly at the 45–55% context sweet spot (`/clear`), and keep sidebars tidy with cascade-archive.
> - **Shared Terminal, graceful self-restart & pre-release benchmarks** — Run builds/tests/daemons in the Background Task Manager (`/api/tasks/*`), upgrade WolfeDen safely with `POST /api/server/restart`, and gate releases on dual-tier **CoderEval + FrontierHarness** benchmarks (`scripts/benchmark.py`) and `/retro` telemetry.
> - **Cross-provider skill & standing-rule sync** — Author skills once and sync cleanly across **Claude Code**, **Antigravity (Neon)**, and **Codex** (`scripts/sync-skills.py`).
> - **24/7 incident watch & cross-functional teams** — Run round-the-clock alert watchers, isolated git worktrees, mandatory read-only security/runtime reviews, PR CI monitoring (`pr_monitor.py`), and confidential skip-level 1-1s with domain Beta managers.
>
> It is **project-neutral**: point it at any repository by filling in one config file and running `bd init` for git-native Beads task tracking.

---

## Quick Start: Three Easy Ways to Set Up

### 1. Pre-Built Cross-Platform CLI — `howl` (Recommended: Linux, macOS, Windows)

Download the pre-compiled binary from [GitHub Releases](https://github.com/dion-hagan/wolfepack/releases) (or build from source via `./scripts/build-howl.sh` / `.\scripts\build-howl.ps1`), then run:

```bash
howl setup       # Interactive cozy 7-act walkthrough + hardware advisor
howl doctor      # Check tools, GPU/VRAM, live ports (:4100/:3456/:8085/:8100)
howl den open    # Launch WolfeDen at http://127.0.0.1:4100
howl logs -f     # Stream live WolfeDen server logs
howl glossary    # Plain-English Jargon Decoder cards
```

### 2. Legacy Script Fallback (`setup.py` / `.ps1` / `.sh`)

Don't have the `howl` binary on PATH yet? The original script setup still works out of the box:

```powershell
git clone https://github.com/dion-hagan/wolfepack.git ~/code/wolfepack
cd ~/code/wolfepack

# Windows (PowerShell)
.\setup.ps1

# macOS / Linux
./setup.sh

# Or directly with Python 3
python setup.py
```

Handy flags: `howl setup --check` (`python setup.py --check`), `--glossary`, `--demo`.

### 3. For AI Agents — Agent-Native Setup

Already using Claude Code or another coding agent? Paste this straight to your agent and let it install everything automatically, pausing only when your login, API key, or `bd` CLI setup is required:

```text
Clone https://github.com/dion-hagan/wolfepack.git and run `howl setup --agent`
(or `python setup.py --agent` if `howl` isn't installed yet). It installs the base rules
and skills automatically and outputs JSON. Read `user_actions_required` in the JSON, help
me complete any human-only steps (GitHub login, OpenRouter key in CCR, optional `bd init`),
then re-run `howl setup --agent --dry-run` (or `howl doctor --json`) to verify.
```

Useful agent flags: `--agent --dry-run` (inspect without modifying files), `--agent --skip-install` (status JSON only). Exit code `0` = ready, `2` = automated steps done and waiting on `user_actions_required`.

---

## The Big Picture (How Everything Fits Together)

```text
  +------------------------------------------------------------------+
  |  YOU (Human Owner) -- set goals, approve PRs, answer hard calls  |
  +----------------------------------+-------------------------------+
                                     |
                                     v  (Claude Pro/Max subscription)
  +------------------------------------------------------------------+
  |  WOLFE (Alpha Agent / Claude Code Opus)                          |
  |  Plans work, writes tight briefs, reviews diffs, merges safe PRs |
  +-----------------+--------------------------------+---------------+
                    |                                |
     domain teams   |                                |  bounded tasks
                    v                                v  (packrun)
  +-------------------------+    +-----------------------------------+
  | Beta Agents             |    | packrun Pups (CCR / Basalt / vLLM)|
  | (Domain Managers)       |    | DeepSeek / GLM-5.4 / Local Qwen4  |
  +-------------------------+    +--+----------------+---------------+
                                    |                |
                                    v                v
                            [worktree-A]      [worktree-B]
                                    \                /
                                     v              v
                         WolfeDen UI (http://127.0.0.1:4100)
```

### Why Hybrid? (Weekly Spend Comparison)

```text
  Weekly spend for heavy multi-agent coding (beyond your Claude subscription):

  Raw Claude API (all agents) : ####################  ~$500/wk
  GLM-5.4 + DeepSeek Hybrid   : ##                    ~$15-45/wk
  Local GPU (RTX 5090 / Mac)  : $0                    $0/wk (electricity only)
```

---

## Jargon Decoder (Plain English for First-Timers)

- **Agent vs. Chat:** Chat answers one question. An **agent** has tools (`Read`, `Edit`, `Bash`, `git`) so it can explore code, make changes, run tests, and fix its own mistakes in a loop until verified.
- **Alpha / Beta / Pups:** Letting one expensive flagship model read 50 files burns quota fast. **Alpha (`Wolfe`)** leads strategy and merges, **Beta agents** manage domain streams, and **Pups** execute tight, well-scoped briefs cheaply via `packrun`.
- **Git Worktree:** A separate checked-out folder of your same git repo so 3 Pups can edit 3 branches simultaneously without colliding:
  ```text
  main checkout (clean!)     ~/code/my-app
     |
     +--> worktree-1         .claude/worktrees/fix-login   (Pup A)
     +--> worktree-2         .claude/worktrees/add-tests   (Pup B)
     +--> worktree-3         .claude/worktrees/docs-polish (Pup C)
  ```
- **CCR (Claude Code Router):** A local translator on port `3456`. Claude Code speaks Anthropic's API; CCR translates that so `packrun` Pups can run on **OpenRouter** (DeepSeek / GLM) or local **vLLM** — while leaving your vanilla `claude` command untouched on your Claude Pro/Max subscription.
- **Context / Quantization / MoE (for local GPUs):**
  - **Context Window:** Working memory size (agents need `64k–131k+` tokens; `packages/packrun/start-vllm.ps1` runs 64k and Basalt defaults to 256k).
  - **Quantization (`4-bit` / `NVFP4`):** Shrinks model weights ~4× so smart models fit in `32 GB` VRAM with minimal quality loss.
  - **MoE (Mixture-of-Experts):** E.g. `Qwen4-35B-A3B` stores `35B` parameters of knowledge, but only activates `~3.8B` per token — big-model smarts at small-model speed.

---

## How the Team Works

```text
  +--------------+--------------+--------------+--------------+
  |    Ready     | In Progress  |  In Review   |     Done     |
  +--------------+--------------+--------------+--------------+
  | [Bead #12]   | [Bead #11]   | [PR #44]     | [PR #43]     |
  | Add tests    | Fix auth     | DeepSeek ->  | Merged by    |
  |              | (GLM-5.4)    | GLM reviewed | Wolfe!       |
  +--------------+--------------+--------------+--------------+
```

- **You (<MANAGER_NAME>) are the human owner.** You set goals, report bugs in plain words, and answer the few questions only you can (money, accounts, secrets, pricing, legal).
- **Alpha (Wolfe)** is the top-level lead (`agents/wolfe.md`) that staffs the pack, runs the Beads task graph & WolfeDen Tasks cockpit, coordinates reviews, drives merges, and reports back with a status table.
- **Beta agents** (`agents/manager-brief.md`) lead domain teams at Director level, staffing Pups and managing their team's Beads.
- **Pups** (`agents/worker-brief.md` or `packrun`) each take one Bead or bounded task in an isolated git worktree, open a PR, and finish cleanly.
- **Reviewers** are read-only agents. Risky changes (migrations, billing, auth, security) get two reviewers plus a top-tier security reviewer.

**Watch the whole loop move.** WolfeDen hosts a live, interactive circle-node execution tree — a real feature ("Team Billing Export & Slack Spend Alerts") flowing from CEO prompt through Beads, Bridge, Beta worktree, $0 Pups, Gate-0 fence, reviews, CI and the Tier-3 CEO card to merge — at [http://127.0.0.1:4100/about#assembly-line](http://127.0.0.1:4100/about#assembly-line) and on the Start Here page of [http://127.0.0.1:4100/guide](http://127.0.0.1:4100/guide). GitHub strips `<script>` tags in Markdown, so the animated tree runs inside WolfeDen only.

| Tier / Role | Who | Reads | Writes |
| --- | --- | --- | --- |
| Human Owner | `<MANAGER_NAME>` | status tables, the Beads board | their own Beads, answers in chat |
| Alpha | Wolfe (`agents/wolfe.md`) | everything | Bead updates, notes, reviews, merges, reports. No feature code |
| Beta | Domain lead (`agents/manager-brief.md`) | team Beads, team diffs | team coordination, team PRs & merges |
| Pup | One task/Bead runner (`agents/worker-brief.md` or `packrun`) | its Bead/brief, the repo | one branch, one PR |
| Reviewer | Read-only agents (`agents/reviewer-briefs.md`) | one diff | one report |
| Docs reviewer | Sonnet / Flash reviewer | a docs-only diff | one short report |

---

## What Is in the Monorepo

```text
wolfepack/
  README.md                  this guide
  setup.py / setup.ps1 / .sh interactive & agent-native onboarding wizard
  CLAUDE.md                  global rules; installed to ~/.claude/CLAUDE.md
  config.example.yaml        placeholders you fill in (repo, boards, check command)
  install.ps1 / install.sh   installs CLAUDE.md, skills, and starter config
  LICENSE                    MIT
  packages/
    howl/                    cross-platform Go CLI (`howl run`, `setup`, `den`, `doctor`, `update`)
    packrun/                 Pup execution harness (OpenRouter + Basalt + vLLM)
      packrun.ps1            PowerShell Pup fallback (also driven via `howl run`)
      start-vllm.ps1         runs Qwen4-35B-A3B-NVFP4 on :8100 w/ 64k context
      docker-compose.vllm.yml
      assets/packrun-cover.jpg
      prompts/               smoke-test-orchestrator.md
    wolfeden/                warm, cozy local dashboard (http://127.0.0.1:4100)
      server.py              zero-dependency Python 3 stdlib backend (+ --demo-data, /guide & self-restart)
      index.html             Claude Desktop-inspired fireside dark UI + Shared Terminal & Live Focus bar
      guide.html             interactive visual architecture & operations guide (/guide)
      projects.py            Project Packs v2 (isolated teams, #slugs, write_fenced, Model Stack proposals, Den Lead)
      bridge.py              cross-project Alpha-to-Alpha #bridge Inbox, Direct Dispatch & #den escalation
      session_ops.py         zero-token /status, warm messaging, notify_when_idle, FTS5 Recall & fencing
      permissions.py         Tier 1/2/3 delegated permissions, project presets & secret/prod guards
      bg_tasks.py            Background Command Manager & Shared Terminal drawer (/api/tasks/*)
      pr_monitor.py          PR CI monitor with auto_fix & session-start context hooks
      beads_store.py         Track 2 Beads (bd) git-native DAG adapter & Health Cockpit engine
      providers.py           Claude, Neon (Antigravity), Codex, OpenRouter & local Basalt/vLLM adapters + Failover
      ccr_manager.py         CCR config & provider routing manager (OpenRouter, Basalt :8085, vLLM :8100)
      council.py             Alpha Roster, @<handle> live-thread routing & read-only Alpha Councils
      antigravity_store.py   Antigravity CLI session reader & Live Focus tool summaries
      thread_rotation.py     clean shift rotation (/clear) & compaction handoff
      recommender.py         hardware- & budget-aware Pack Advisor across frontier & local models
      start-wolfeden.ps1     one-command launcher (-OpenBrowser)
      assets/                pixel-art covers, wolf favicon/PWA icons & UI screenshots
  agents/                    wolfe.md, worker-brief.md, reviewer-briefs.md, manager-brief.md
  benchmarks/                dual-tier pre-release benchmark suite (CoderEval YAML tasks + FrontierHarness Harbor adapter)
  skills/                    code-execution, source-index, retro, project-bridge, wolfeden-sessions, create-skill, propose-skill, recall, init, thread-preview, delegate-worker, beads-tasks, incident-watch
  scripts/                   build-howl.ps1/.sh, start-basalt.ps1 (:8085), source-index.py, codeexec/, retro-audit.py, benchmark.py, sync-skills.py, set-preview.py, update.py, release.py
  docs/                      workflow, levels, teams-and-models, merging, beads-tasks, benchmarks/, specs/, wiki/, assets/
  knowledge/                 knowledge bank by area (management, operations, agent craft)
  hooks/                     block-python-stdin.py (Windows PreToolUse safety hook)
  templates/                 pull_request_template.md, status-report.md, acceptance.json
  templates/memory/          repo-default RULES.md, USER.md & MEMORY.md starter templates (reset targets)
```

---

## WolfeDen: Your Cozy Local Home Base

![WolfeDen — Warm Home Base for the Pack](packages/wolfeden/assets/wolfeden-cover.jpg)

```bash
# Preferred cross-platform launch:
howl den open
# Or fallback scripts:
powershell -NoProfile -ExecutionPolicy Bypass -File .\packages\wolfeden\start-wolfeden.ps1 -OpenBrowser
# python .\packages\wolfeden\server.py --port 4100
```

Open **`http://127.0.0.1:4100`** (or install it as a standalone desktop PWA) — and click **Guide** in the top bar (or open **`http://127.0.0.1:4100/guide`** / [`packages/wolfeden/guide.html`](packages/wolfeden/guide.html)) for an interactive visual walkthrough with hover-tooltipped terminology and architecture diagrams:
- **Isolated Project Packs, `#bridge` & Den Lead:** Run each repository as a stand-alone business unit with its own Lead Alpha seat, write-fenced workspace, Tier 1/2/3 permissions, Model Stack proposals, and async `#project` Inbox memos — plus an optional Level 4 Den Lead (`#den`).
- **Warm Conversations, Zero-Token Ops & Clean Shift Rotation:** Watch **Alpha, Beta,** and **`howl`/`packrun` Pup** threads live with readable **Live Focus** tool summaries, check session status for `$0` tokens (`/status`), coordinate with fire-and-forget `notify_when_idle`, keep sidebars tidy with cascade-archive, and rotate long threads cleanly at `45–55%` context (`/clear`).
- **Shared Terminal & Graceful Self-Restart:** Run builds, test suites, and daemons in the **Background Command Manager** (`/api/tasks/*`) streamed live to the Terminal drawer, and upgrade WolfeDen cleanly via `POST /api/server/restart`.
- **Multi-Provider Pack Profiles & Automatic Failover:** Switch seamlessly between **Claude**, **Neon (Antigravity)**, **Hybrid**, and **Codex (GPT)** packs with `Isolated` / `All packs` sidebar filtering, **$0 local RTX 5090 Qwen4** Pups (Basalt `:8085` / vLLM `:8100`), and automatic Limit Failover.
- **Alpha Roster, `/init` & Live-Thread Councils:** Spawn custom Alphas via `+ New Agent` or [`/init`](skills/init/SKILL.md), route read-only `@<handle>` consults cleanly without ghost-clone burn, and convene structured multi-Alpha **Councils**.
- **Smart Pack Advisor, `/retro` & Pre-Release Benchmarks:** Auto-detect GPU/VRAM/RAM/CPU, audit Pup efficiency via `/retro` (`scripts/retro-audit.py`), and gate SemVer releases (`stable`, `beta`, `latest`) with `scripts/benchmark.py` (**CoderEval + FrontierHarness**).
- **Full Docs & Engineering Blog:** Browse the plain-English guide, **Harness Architecture** deep dive, and milestone blog posts on **[wolfepack.dev](https://wolfepack.dev)** ([Blog](https://wolfepack.dev/blog/) · [Docs](https://wolfepack.dev/docs/); canonical Markdown sources live in [`docs/wiki/`](docs/wiki/) and compile via `site/build.py`).

![WolfeDen Threads & Pack Switcher view](docs/assets/guide-threads.png)

![WolfeDen Alpha-to-Alpha Council view](docs/assets/guide-council.png)

![WolfeDen Usage & Claude Cloud API Savings view](docs/assets/guide-usage.png)

See [`packages/packrun/README.md`](packages/packrun/README.md) ([cover art](packages/packrun/assets/packrun-cover.jpg)) and [`packages/wolfeden/README.md`](packages/wolfeden/README.md) (including [Settings & Smart Pack Advisor](docs/assets/guide-settings.png)).

---

## Bare Minimum vs. Full Setup

### Bare Minimum (5 minutes)

Clone the repo, run `howl setup` (or `.\setup.ps1` / `./setup.sh` / `./install.sh`), open Claude Code in your project folder, paste `agents/wolfe.md` below its line, and rename the session **Wolfe**.

Without the remaining full-setup steps:
- **No task graph, so no queue** (the `beads-tasks` skill and WolfeDen's `/api/beads` routes need `bd` installed and `bd init` run in your repo).
- **No self-merging** (requires CI + the eight PR labels in `docs/merging.md`).
- **Placeholders stay placeholders** in `~/.claude/wolfepack.config.yaml`.
- **No ops queue** for manual steps only you can do (`ops`-labelled Beads need the same `bd` setup).
- **Default app settings** (check `docs/desktop-app-settings.md` for auto-archive & permission modes).
- **No GitHub CLI login** (`gh auth login` is required for PRs and merges).

### Full Setup (15 minutes)

1. **Install tools:** `git`, `gh`, `python` (3.10+), and Claude Code (`claude.ai/download` or `npm install -g @anthropic-ai/claude-code`).
2. **Sign in to GitHub:** `gh auth login` (`gh auth status` must show `repo` scope).
3. **Run the setup wizard:** `howl setup` (cross-platform), `.\setup.ps1` (Windows), or `./setup.sh` (macOS/Linux) — or let your agent run `howl setup --agent`.
4. **Fill in `~/.claude/wolfepack.config.yaml`:** replace `<OWNER>/<REPO>` and your repo's check command (the Beads defaults work as-is).
5. **Install Beads and start the task graph:** `go install github.com/gastownhall/beads/cmd/bd@latest` (or `brew install beads`), run `bd init` in your repo, and watch tasks live in WolfeDen's **Visual Tasks & Health Cockpit** (`docs/beads-tasks.md`).
6. **Configure Claude Code Router (CCR) & optional Local GPU (`Basalt` / `vLLM`) for `howl` / `packrun` Pups:**
   - Add your **OpenRouter** provider (`deepseek/deepseek-v4.1-flash`, `z-ai/glm-5.3-flash`, `z-ai/glm-5.4`) and/or your local GPU provider (**Basalt** on `127.0.0.1:8085` via `scripts/start-basalt.ps1` serving `qwen4-35b-a3b` with 256k context, or **vLLM** on `127.0.0.1:8100` via `packages/packrun/start-vllm.ps1`).
   - Create an isolated profile named **`Open Router`** — **never** set Effect Scope to `System default` (so vanilla `claude` stays on your Claude subscription).
   - Map Default/Haiku/Sonnet/Opus/Fable slots explicitly and uncheck any `claude-*` models.
7. **Create the 8 PR labels** from `docs/merging.md` on your target repo.
8. **Start Wolfe & WolfeDen:** run `howl den open`, open `claude` in your project, paste `agents/wolfe.md`, and run `packages/packrun/prompts/smoke-test-orchestrator.md`!

---

## Updating

Switch channels anytime in **WolfeDen Settings -> WolfePack Auto-Updates** (`stable`, `beta`, or `latest`), or run `howl update` / `howl update --apply --channel stable` (or `python scripts/update.py --status`). Your `~/.claude/wolfepack.config.yaml` and `~/.claude/wolfeden-profiles.json` are never overwritten.

## Using It in a Project

The global rules are generic. Each project still needs its own `CLAUDE.md` with its build/check commands and never-touch rules, a PR template (`templates/pull_request_template.md`), and a CI workflow.

## Safety

- **No secrets live in this repo**, in `wolfepack.config.yaml`, or in memory. Neither `install.*` nor `setup.py` ever writes `settings.json` or reads `.env` files.
- Agents never touch production, push to `main`, force-push, or merge a PR that fails the checklist. Merges use `--squash --match-head-commit`, never `--admin` or `--auto`.
- `<MANAGER_NAME>`'s own Beads and notes are never rewritten; agents add notes beside them.

## License

MIT. See [`LICENSE`](LICENSE).
