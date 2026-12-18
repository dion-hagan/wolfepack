# wolfepack

![Wolves howling at the moon overlooking a cozy pine-valley cabin](docs/assets/wolves-howling.jpg)

> **Named in homage to Wolfe, the guy who taught me how to be a real engineer.**
>
> Most AI coding setups feel like texting one smart contractor—great until you hit a weekly quota wall, lose context, or need more than raw code. **WolfePack** is a cozy, multi-provider AI harness built to run like an actual company, coordinating **Alpha** directors, **Beta** domain managers, and **Pup** builders across cloud subscriptions, cheap APIs, and local GPUs:
>
> **The stack**
> - **WolfePack (root)** — The operating playbook, role briefs, Trello kanban workflow, cost discipline, and safe-to-merge checklists across **Alpha**, **Beta**, and **Pup** tiers.
> - **[`howl`](packages/howl/)** — The cross-platform Go CLI (`howl setup`, `howl run`, `howl den`, `howl doctor`, `howl update`, `howl glossary`) — one pre-compiled binary for **Linux, macOS, and Windows** with SemVer release channels (`stable`, `beta`, `latest`).
> - **[`packrun`](packages/packrun/)** — The multi-provider execution layer routing tasks across **Claude**, **Antigravity (Gemini)**, **Codex**, budget cloud models (**DeepSeek**, **GLM-5.4** via OpenRouter/CCR), and your local GPU (**Qwen4** via Ollama / vLLM), cutting flagship API overages by ~70–90%.
> - **[`WolfeDen`](packages/wolfeden/)** — Your local web command center (`http://127.0.0.1:4100`) to organize work by **Project**, watch every **Alpha**, **Beta**, and **Pup** thread live, and jump straight into any conversation (with optional remote access).
>
> **Built to run like a company**
> - **Multi-Alpha Councils & `/init` personas** — Forge named Alphas on different model families and convene multi-round Councils with auto-seeded workspace, git, and thread context to debate architecture, UX, and trade-offs.
> - **Spend guards & automatic quota failover** — Track daily and weekly limits per provider, enable low-spend mode, and automatically shift work across packs before burning surprise API overage.
> - **Seamless in-place Auto-Compact** — Long-running threads automatically rotate to fresh context at turn boundaries without losing scrollback or spawning messy chat forks.
> - **Live approval prompts & unified permissions** — Manage allowed tools and folders directly in WolfeDen with interactive mid-turn approval prompts and built-in `.env`/secret deny guardrails.
> - **24/7 incident watch & cross-functional teams** — Run round-the-clock alert watchers, isolated git worktrees, mandatory read-only security/runtime reviews, and confidential skip-level 1-1s with domain Beta managers (engineering, design, finance, security, legal, ops).
>
> It is **project-neutral**: point it at any repository and any pair of Trello boards by filling in one config file.

---

## Why I Built WolfePack

I recently started building a self-funded startup. Scaling a live site is already an expensive problem—servers, storage, vendor after vendor—but the hardest cost to pin down was token spend. Every time I blew past my plan limit, API usage started ticking up like a gas pump in the middle of Big Sur. Worse, the work didn't pause just because my quota did.

Very quickly, my setup outgrew a single chat window:

- **24/7 operations:** I needed a harness that stayed online around the clock watching alerts—keeping the site up, and making sure if something broke, it didn't stay down.
- **Beyond engineering:** I needed legal, finance, trust & safety, and security perspectives grounded directly in my actual codebase, not generic advice from a blank chat.
- **Earlier quota walls:** As the workload grew, I started hitting my weekly Claude limits earlier and earlier in the week.
- **Rising complexity and spend:** My local desktop setup got harder to wrangle, and the bill got harder to predict.
- **Granular cost control:** I needed a way to tune an entire fleet of agents financially, as we pivoted to spending frontier tokens on high-level decision-making and architecture, leaving lower-level tasks to more cost-efficient models.

**WolfePack is the answer I built for myself:** a multi-provider agent harness where different models run side by side and coordinate as a single org. Route UI/UX to whichever frontier model leads that month, hand routine builds to cheaper or local models, fail over cleanly before hitting overage, and avoid weekly quota walls and single-provider lock-in. It's designed from the ground up to be token-efficient, reliable, durable, and safe.

WolfePack is for the engineer who wants their AI harness to actually function less like a team of engineers, and more like a company.

---

## Quick Start: Three Easy Ways to Set Up

### 1. Pre-Built Cross-Platform CLI — `howl` (Recommended: Linux, macOS, Windows)

Download the pre-compiled binary from [GitHub Releases](https://github.com/dion-hagan/wolfepack/releases) (or build from source via `./scripts/build-howl.sh` / `.\scripts\build-howl.ps1`), then run:

```bash
howl setup       # Interactive cozy 7-act walkthrough + hardware advisor
howl doctor      # Check tools, GPU/VRAM, live ports (:4100/:3456/:8100/:11434)
howl den open    # Launch WolfeDen at http://127.0.0.1:4100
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

Already using Claude Code or another coding agent? Paste this straight to your agent and let it install everything automatically, pausing only when your login, API key, or Trello URL is required:

```text
Clone https://github.com/dion-hagan/wolfepack.git and run `howl setup --agent`
(or `python setup.py --agent` if `howl` isn't installed yet). It installs the base rules
and skills automatically and outputs JSON. Read `user_actions_required` in the JSON, help
me complete any human-only steps (GitHub login, OpenRouter key in CCR, Trello board links),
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
  | Beta Agents             |    | packrun Pups (CCR / Ollama / vLLM)|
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
  - **Context Window:** Working memory size (agents need `64k–131k+` tokens; Ollama defaults to `4k–8k` unless configured via `packages/packrun/start-ollama-64k.ps1`).
  - **Quantization (`4-bit` / `NVFP4`):** Shrinks model weights ~4× so smart models fit in `32 GB` VRAM with minimal quality loss.
  - **MoE (Mixture-of-Experts):** E.g. `Qwen4-35B-A3B` stores `35B` parameters of knowledge, but only activates `~3.8B` per token — big-model smarts at small-model speed.

---

## How the Team Works

```text
  +--------------+--------------+--------------+--------------+
  |    Ready     | In Progress  |  In Review   |     Done     |
  +--------------+--------------+--------------+--------------+
  | [Card #12]   | [Card #11]   | [PR #44]     | [PR #43]     |
  | Add tests    | Fix auth     | DeepSeek ->  | Merged by    |
  |              | (GLM-5.4)    | GLM reviewed | Wolfe!       |
  +--------------+--------------+--------------+--------------+
```

- **You (<MANAGER_NAME>) are the human owner.** You set goals, report bugs in plain words, and answer the few questions only you can (money, accounts, secrets, pricing, legal).
- **Alpha (Wolfe)** is the top-level lead (`agents/wolfe.md`) that staffs the pack, runs the Trello board, coordinates reviews, drives merges, and reports back with a status table.
- **Beta agents** (`agents/manager-brief.md`) lead domain teams at Director level, staffing Pups and managing team boards.
- **Pups** (`agents/worker-brief.md` or `packrun`) each take one card or bounded task in an isolated git worktree, open a PR, and finish cleanly.
- **Reviewers** are read-only agents. Risky changes (migrations, billing, auth, security) get two reviewers plus a top-tier security reviewer.

| Tier / Role | Who | Reads | Writes |
| --- | --- | --- | --- |
| Human Owner | `<MANAGER_NAME>` | status tables, the boards | their list on the board, answers in chat |
| Alpha | Wolfe (`agents/wolfe.md`) | everything | board moves, comments, reviews, merges, reports. No feature code |
| Beta | Domain lead (`agents/manager-brief.md`) | team board, team diffs | team coordination, team PRs & merges |
| Pup | One task/card runner (`agents/worker-brief.md` or `packrun`) | its card/brief, the repo | one branch, one PR |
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
    packrun/                 Pup execution harness (OpenRouter + Ollama + vLLM)
      packrun.ps1            PowerShell Pup fallback (also driven via `howl run`)
      start-ollama-64k.ps1   sets 64k context + q8_0 KV cache for Ollama
      start-vllm.ps1         runs Qwen4-35B-A3B-NVFP4 on :8100 w/ 64k context
      docker-compose.vllm.yml
      assets/packrun-cover.jpg
      prompts/               smoke-test-orchestrator.md
    wolfeden/                warm, cozy local dashboard (http://127.0.0.1:4100)
      server.py              zero-dependency Python 3 stdlib backend (+ --demo-data & /guide)
      index.html             Claude Desktop-inspired fireside dark UI
      guide.html             interactive visual architecture & operations guide (/guide)
      providers.py           Claude, Neon (Antigravity), Codex, OpenRouter & local adapters
      council.py             Alpha Roster, @<handle> routing & Alpha-to-Alpha Councils
      recommender.py         hardware- & budget-aware Pack Advisor across frontier models
      start-wolfeden.ps1     one-command launcher (-OpenBrowser)
      assets/                pixel-art covers, wolf favicon/PWA icons & UI screenshots
  agents/                    wolfe.md, worker-brief.md, reviewer-briefs.md, manager-brief.md
  skills/                    trello-dispatch, trello-card, incident-watch, delegate-worker, init
  scripts/                   build-howl.ps1/.sh (6-target Go builds), update.py, release.py
  docs/                      workflow, trello-board, merging, teams-and-models, assets/guide-*.png
  knowledge/                 knowledge bank by area (management, operations, agent craft)
  hooks/                     block-python-stdin.py (Windows PreToolUse safety hook)
  templates/                 pull_request_template.md, card.md, status-report.md, acceptance.json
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
- **Warm Conversations & 1-Click Handoff:** Watch **Alpha, Beta,** and **`packrun` Pup** threads live over persistent warm streams with prompt caching, live **`% ctx` meter**, and 1-click **Compact & Handoff** when context approaches `45-55%`.
- **Multi-Provider Pack Profiles:** Switch seamlessly between **Claude**, **Neon (Antigravity)**, **Codex (GPT)**, or custom mixed packs with `Isolated` / `All packs` sidebar filtering and automatic Limit Failover.
- **Alpha Roster, `/init` & Alpha-to-Alpha Councils:** Spawn custom Alphas via `+ New Agent` or [`/init`](skills/init/SKILL.md) (with manual or self-chosen identity), route cross-Alpha checks with `@<handle>`, and convene multi-round **Councils**.
- **Smart Pack Advisor & Usage Economics:** Auto-detect your GPU/VRAM/RAM/CPU and pick the best frontier models across your entire CCR / OpenRouter catalog + local Ollama / vLLM runtime for your weekly or monthly budget (`python setup.py --recommend`), while comparing live savings vs. raw Cloud API costs in **Usage**.
- **SemVer Release Channels:** Choose **`stable`**, **`beta`**, or **`latest`** release channels in **Settings** (`v1.0.0`).

![WolfeDen Threads & Pack Switcher view](docs/assets/guide-threads.png)

![WolfeDen Alpha-to-Alpha Council view](docs/assets/guide-council.png)

![WolfeDen Usage & Claude Cloud API Savings view](docs/assets/guide-usage.png)

See [`packages/packrun/README.md`](packages/packrun/README.md) ([cover art](packages/packrun/assets/packrun-cover.jpg)) and [`packages/wolfeden/README.md`](packages/wolfeden/README.md) (including [Settings & Smart Pack Advisor](docs/assets/guide-settings.png)).

---

## Bare Minimum vs. Full Setup

### Bare Minimum (5 minutes)

Clone the repo, run `howl setup` (or `.\setup.ps1` / `./setup.sh` / `./install.sh`), open Claude Code in your project folder, paste `agents/wolfe.md` below its line, and rename the session **Wolfe**.

Without the remaining full-setup steps:
- **No board, so no queue** (`/trello-dispatch` and `/trello-card` require Trello boards + connector).
- **No self-merging** (requires CI + the eight PR labels in `docs/merging.md`).
- **Placeholders stay placeholders** in `~/.claude/wolfepack.config.yaml`.
- **No ops board** for manual steps only you can do.
- **Default app settings** (check `docs/desktop-app-settings.md` for auto-archive & permission modes).
- **No GitHub CLI login** (`gh auth login` is required for PRs and merges).

### Full Setup (15 minutes)

1. **Install tools:** `git`, `gh`, `python` (3.10+), and Claude Code (`claude.ai/download` or `npm install -g @anthropic-ai/claude-code`).
2. **Sign in to GitHub:** `gh auth login` (`gh auth status` must show `repo` scope).
3. **Run the setup wizard:** `howl setup` (cross-platform), `.\setup.ps1` (Windows), or `./setup.sh` (macOS/Linux) — or let your agent run `howl setup --agent`.
4. **Fill in `~/.claude/wolfepack.config.yaml`:** replace `<OWNER>/<REPO>`, `<BOARD_URL>`, `<OPS_BOARD_URL>`, and your repo's check command.
5. **Make the Trello boards:** agent board + private ops board per `docs/trello-board.md`, and connect **Trello** in `claude.ai` → Settings → Connectors.
6. **Configure Claude Code Router (CCR) for `packrun` Pups:**
   - Add your **OpenRouter** provider (`deepseek/deepseek-v4.1-flash`, `z-ai/glm-5.3-flash`, `z-ai/glm-5.4`).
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
- `<MANAGER_NAME>`'s own cards and notes are never rewritten; agents comment beside them.

## License

MIT. See [`LICENSE`](LICENSE).
