# The Pack Model: Alphas, Betas, and Pups

Imagine hiring a Principal Architect at $300/hour and then paying them to spend six hours renaming CSS variables, fixing unit test typos, and formatting JSON files. You'd run out of budget before lunch — and your architect would be too tired to catch the real design bugs.

That is exactly what happens when people run a single frontier AI model on everything.

**WolfePack** fixes this by splitting work the same way a well-run engineering company does: **Alphas** set strategy and guard quality, **Betas** manage feature streams, **Pups** execute tightly scoped tasks in parallel, and **Reviewers** audit diffs with fresh eyes.

---

## Meet the Four Roles

### 1. Alpha — The VP of Engineering (Strategist & Gatekeeper)
- **Model brain:** Frontier reasoning model (e.g., Claude Opus, Gemini 4 Neon, or GPT-6.2 Sol).
- **What they do:** Understand your goal, design the architecture, break work into clean pieces, coordinate Betas/Pups, verify tests, and land safe changes.
- **Standing Rule #1:** **Alphas delegate — they never build big multi-file features directly.** By staying out of noisy 40-turn file-editing loops, your Alpha stays crisp, fast, and cheap to talk to.

### 2. Beta — The Engineering Manager (Domain Stream Lead)
- **Model brain:** Strong mid-to-top reasoning model.
- **What they do:** Own one feature stream end to end (for example, *Backend Storage* or *Health Cockpit UI*). A Beta writes tight, unambiguous briefs for Pups, answers their questions when they get stuck, runs the full test suite, and hands a clean, reviewed branch back to the Alpha.
- **Why Betas matter:** Your Alpha can oversee several parallel streams without losing track of the big picture, and you can even talk directly to a Beta if you want a deep dive into their subsystem.

### 3. Pup — The Specialist Contractor (Bounded Builder)
- **Model brain:** **$0 local GPU** (`Qwen4-35B-A3B` via Basalt/vLLM) or pennies-per-task cloud APIs (`DeepSeek V4.1 Flash`, `GLM-5.3 Flash`, `GLM-5.4 Pro`).
- **What they do:** Take **one** clear, bounded brief inside their own isolated **git worktree**, write the code and tests, run the checks, and report back.
- **Why Pups punch above their weight:** Because an Alpha or Beta already narrowed the exact files, contract, and acceptance criteria, a fast local or budget model doesn't have to guess — it just executes cleanly.

### 4. Reviewer — The Independent Auditor (Read-Only Gate)
- **What they do:** Read the finished diff with **zero edit permissions** and **without seeing the builder's internal rationalizations**.
- **Risk-tiered:** Docs or tiny fixes get one fast reviewer; migrations, auth, billing, or large diffs get **two** independent reviewers (runtime + structure) plus a top-tier **security reviewer** whose must-fixes block the merge.

---

## Why Separate Workbenches (Git Worktrees) Change Everything

If three human carpenters tried to saw three different boards on top of the exact same tiny workbench at the same time, someone would lose a finger. AI agents are no different: if two agents edit the same folder concurrently, they overwrite each other's files and corrupt `git status`.

WolfePack gives every active stream its own **git worktree** — a separate folder linked to the same repository history:

```mermaid
flowchart TB
    MAIN["Main Checkout (Clean!)<br/>~/code/my-app"]
    MAIN --> WT1["Worktree 1 · fix-auth<br/>Pup A (Local Qwen4)"]
    MAIN --> WT2["Worktree 2 · ui-polish<br/>Pup B (DeepSeek)"]
    MAIN --> WT3["Worktree 3 · add-tests<br/>Pup C (Local Qwen4)"]
    WT1 --> DEN["WolfeDen Dashboard (:4100)<br/>Live thread tree + tool cards + PR status"]
    WT2 --> DEN
    WT3 --> DEN
```

Each Pup works safely on its own branch, runs its own tests, and streams live progress straight back into **WolfeDen** so you see everything in one tidy nested tree — even though their folders live cleanly apart on disk.

---

## Fast Escalation: No Wheel-Spinning (`STATUS: BLOCKED`)

One of the biggest hidden costs in AI coding is a worker that hits an unexpected error and stubbornly retries the same broken command 15 times in a row, burning time and tokens.

WolfePack replaces stubborn retrying with a simple cultural rule baked into `howl`: **raise your hand early.**

- If a Pup hits a missing dependency, an ambiguous requirement, or **2 failed attempts on the same fix**, it stops immediately, preserves its work on disk, and writes a crisp `STATUS: BLOCKED` summary:
  1. *Done so far*
  2. *Exact blocker*
  3. *1–2 concrete questions for Beta*
- WolfeDen lights up a warm amber **`Blocked`** badge (not a scary red crash!).
- The Beta reads the question, gives the answer, and **resumes that exact Pup session in place** (`howl run --resume`) — keeping all of its prior context instead of throwing it away and starting over.

```mermaid
sequenceDiagram
    participant B as Beta Manager
    participant P as Pup ($0 Local Qwen4)
    participant W as WolfeDen (:4100)

    B->>P: Tight brief + worktree (howl run)
    Note over B: Turn ends immediately (zero polling!)
    P->>P: Attempt 1 fails, Attempt 2 fails
    P->>W: Emits STATUS: BLOCKED (warm amber badge)
    W-->>B: Auto-wakes Beta with blocker summary
    B->>P: Answers question & resumes in place (howl run --resume)
    P->>W: Tests green! Run completes cleanly (status: done)
    W-->>B: Auto-wakes Beta to run Reviewer
```

Notice the second superpower in that diagram: **nobody polls in a loop.** When an Alpha dispatches a Beta, or a Beta dispatches a Pup, the manager ends its turn immediately. WolfeDen wakes the manager automatically the instant the worker finishes or raises its hand (`notify_parent_on_done` / `notify_when_idle`).

---

## Scaling Up as You Need It (Levels 1 to 4)

You don't have to turn on every tier on day one:
- **Level 1 (Solo Pack):** You + one Alpha + Pups.
- **Level 2 (Project Team):** Alpha + 1–2 Betas + Pups + Reviewers on one repo.
- **Level 3 (Multi-Project Company):** Several isolated **Project Packs**, each with its own Lead Alpha and team.
- **Level 4 (Portfolio / Den Lead):** Add a singleton **Den Lead** (`#den`) overseeing all your projects as portfolio COO.

---

**Next up:** How WolfeDen keeps every project cleanly separated like an autonomous business unit → **[Projects as Business Units & `#bridge`](Projects-as-Business-Units)**.
