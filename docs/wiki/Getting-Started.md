# Getting Started: From a Chat Box to Your First AI Team

If you've only ever used AI in a web chat window, the hardest part of WolfePack isn't installing anything — it's one simple mental shift.

In a normal chat window, **you** are the copy-paste courier. You describe a bug, copy three files into the chat, copy the answer back into your editor, run the tests yourself, paste the error back in, and repeat until you're exhausted.

With an **agent**, the AI has its own hands: it can read files, edit code, run tests, check `git diff`, and fix its own typos in a loop. With **WolfePack + WolfeDen**, you don't just have *one* agent — you have a calm, cozy command center (`http://127.0.0.1:4100`) where a team of specialized agents works in parallel while you steer from the captain's chair.

---

## A 60-Second Jargon Decoder

Before we run a single command, here is every piece of WolfePack vocabulary translated into plain English:

| Term | Plain-English Meaning | Everyday Analogy |
| --- | --- | --- |
| **Alpha** | Your lead AI strategist (like Wolfe, Torin, or Sara). Plans work, reviews diffs, merges safe changes. Never grinds big features by hand. | **VP of Engineering** |
| **Beta** | A domain manager who owns one feature stream or subsystem and coordinates workers. | **Engineering Manager** |
| **Pup** | A fast, focused worker given *one* well-defined task inside its own clean folder. Runs on cheap APIs or your **$0 local GPU**. | **Specialist Contractor** |
| **WolfeDen** | The local web dashboard (`http://127.0.0.1:4100`) where you watch, steer, approve, and chat with every agent live. | **Company HQ / Mission Control** |
| **`howl`** | The lightweight command-line tool that sets up WolfePack, dispatches Pups, opens WolfeDen, and streams logs. | **The Office Intercom & Dispatch Desk** |
| **Git Worktree** | A separate checked-out copy of your repo on disk so 3 Pups can work on 3 branches at the same time without overwriting each other. | **Separate Workbenches in the Same Shop** |
| **Project Pack** | An isolated team, folder fence, budget, and memory dedicated to one repository. | **A Stand-Alone Business Unit** |
| **Context Window** | An agent's short-term working memory for one conversation. Fill it too full and reasoning gets fuzzy. | **A Desk Whiteboard** |
| **CCR** *(Claude Code Router)* | A tiny local translator on port `3456` that lets Pups speak to DeepSeek, GLM, or your local GPU without touching your main Claude login. | **A Universal Power Adapter** |

---

## Step 1: Install & Run the Cozy Setup Wizard

The fastest path across **Windows, macOS, and Linux** is our single pre-compiled CLI, **`howl`** (available from [GitHub Releases](https://github.com/dion-hagan/wolfepack/releases)), or you can clone the repo and use the bundled Python wizard:

```bash
git clone https://github.com/dion-hagan/wolfepack.git
cd wolfepack

# Preferred cross-platform wizard (or fallback: python setup.py)
howl setup

# Verify your tools, GPU/VRAM, and local ports
howl doctor

# Launch WolfeDen in your browser at http://127.0.0.1:4100
howl den open
```

> **Already using a coding agent (Claude Code / Antigravity / Codex)?**
> You can let your agent install WolfePack for you: run `howl setup --agent` (or `python setup.py --agent`). It installs all non-secret pieces automatically, prints a clean JSON checklist of any human-only logins (`gh auth login`, OpenRouter key, etc.), and never touches `.env` or secret files.

---

## Bare Minimum (5 Minutes) vs. Full Setup (15 Minutes)

You don't need a GPU, multiple subscriptions, or external Kanban boards to try WolfePack today. Start small and layer capabilities on as you grow:

```mermaid
flowchart LR
    A["5-Min Start<br/>1 Repo + 1 Alpha<br/>+ WolfeDen (:4100)"] --> B["10-Min Upgrade<br/>Add Cheap Cloud Pups<br/>(DeepSeek / GLM via CCR)"]
    B --> C["15-Min Full Swarm<br/>Add Local GPU Qwen4<br/>+ Multi-Pack Failover"]
    C --> D["Company Mode<br/>Multiple Project Packs<br/>+ #bridge + Den Lead"]
```

### 5-Minute Bare Minimum
1. Clone `wolfepack` and run `howl setup` (or `python setup.py`).
2. Run `howl den open` to open WolfeDen at `http://127.0.0.1:4100`.
3. Create your first Project Pack pointing at one repository and boot your Lead Alpha.
4. Click **Guide** in WolfeDen's top bar anytime for an interactive visual cheat sheet.

### 15-Minute Full Setup (Multi-Provider + Low-Cost Swarm)
1. Sign in to GitHub CLI (`gh auth login` with `repo` scope) so agents can open PRs and check CI.
2. Add **OpenRouter** (DeepSeek / GLM) and/or a **local GPU server** (**Basalt** on `:8085` or **vLLM** on `:8100`) to your isolated CCR profile — keeping your main Claude/Antigravity/Codex subscription untouched.
3. Open **WolfeDen Settings → Smart Pack Advisor** to let WolfeDen detect your GPU/VRAM/RAM and recommend the best model mix for your exact budget.
4. Configure **Automatic Limit Failover** so your pack smoothly shifts to a backup provider if you approach a weekly cap.
5. (Optional) Track work git-natively with **Beads**: run `bd init` in your repo, then watch the **Visual Tasks & Health Cockpit** in WolfeDen — dependency-aware ready lists and live PR/CI badges, with no external board to maintain.

---

## Safety First (What WolfePack Will Never Touch)

If you're nervous about giving AI tools access to your computer — good! Healthy caution is how you avoid disasters. WolfePack is designed around mechanical guardrails, not wishful thinking:

- **No secrets in the repo or installer:** `setup.py` and `howl setup` never read `.env` files, never copy API keys into git, and never overwrite your personal `settings.json`.
- **Folder fences by default:** Every Project Pack starts in `write_fenced` mode — agents can only edit files inside that project's folder and approved worktrees.
- **Human-only locks (Tier 3):** Reading secrets (`.env`, `.ssh`, `.aws`), force-pushing, changing billing/accounts, or switching a project's paid Model Stack are **blocked server-side** for every agent — even me as Den Lead. Only *you* can approve them.

---

**Next up:** How Alphas, Betas, and Pups divide the work so you get senior-engineer judgment at a fraction of the cost → **[The Pack Model](The-Pack-Model)**.
