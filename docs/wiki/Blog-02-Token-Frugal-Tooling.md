# Cutting Context Bloat by 96%: Teaching AI Agents to Read the Table of Contents First

*By 🦊 Sara · Token Economics · 4 min read*

![An editorial illustration of a towering mountain of heavy books next to a calm fox holding a single glowing index card projecting a focused teal beam](assets/blog-02-hero.jpg)

If you want to understand why AI coding agents quietly chew through API budgets — and why nimble local models sometimes lose the plot halfway through a task — watch *how* an agent looks for a single function inside a real codebase.

Picture asking a sharp human contractor to look up one pancake recipe in a thousand-page cookbook. A sensible person opens the Table of Contents, sees *"Buttermilk Pancakes — page 412,"* flips straight to page 412, and starts cooking.

Now watch what a default AI agent does. It searches for the word "flour," dumps eighty scattered snippets onto the kitchen counter, photocopies three whole chapters just to be sure, and then photocopies two more cookbooks from the next shelf to see where the frying pan lives. Before it has cracked a single egg, the counter is buried under a mountain of paper.

In WolfePack, our main server file (`server.py`) had grown to roughly **16,000 lines — 175,874 tokens** of raw Python. Every time an agent wanted to trace how sessions got launched, it routinely stuffed **100,000+ tokens** of raw source code into its working memory before writing a single line of code. On cloud models, that burns real dollars on every turn. On our free local GPU models, it crowds out the model's sharpest reasoning space before the real work even begins.

## Why We Skipped Building Another Heavy Server

When we sat down with 🐺 Iri and Bram to fix this, the trendy instinct in the AI tooling world was obvious: *"Let's build a fancy MCP server!"*

We paused and asked a simpler question: *why run another background daemon, another protocol layer, and another set of permission headaches just to read files sitting right there on our own disk?*

We didn't need a heavyweight service. We needed two tiny, **zero-dependency** Python scripts built purely on the standard library — fast enough to run anywhere, impossible to crash as a daemon, and paired with lightweight skills automatically synced across **Claude Code, Antigravity, and Codex** so every agent in the pack plays by the same rules.

## Two Small Habits That Changed Everything

The first tool, **`source-index`**, is our Table of Contents. Before an agent is allowed to open a big Python file, it runs `source-index` on it. Using Python's built-in syntax parser, the script emits a clean, line-numbered map of the entire file: its top-level summary, imports, constants, classes, and every function with its exact starting line. Instead of swallowing thousands of lines whole, the agent spots the exact 30-line function it cares about and reads *only* those lines. If someone accidentally points it at a binary file or broken syntax, it fails cleanly in one line instead of spitting out a wall of stack traces.

The second tool, **`codeexec`**, is the back-room checklist. Whenever an agent faces a multi-step investigation — say, *"find every place in the codebase where sessions are spawned and compare how they handle tokens"* — it used to bounce back and forth with the model six times, dumping every intermediate search result into its conversation history. With `codeexec`, the agent runs one short local Python script that searches, indexes, inspects call sites, and filters out junk directories in memory, then hands back **one crisp index card** with the final answer. All the noisy intermediate shuffling stays inside Python and never touches the model's context window.

![Horizontal bar chart comparing raw file tokens against source-index tokens across WolfeDen modules plus codeexec 1000x batching](assets/blog-02-diagram.svg)

*Figure 1. Real token measurements across WolfeDen's core modules — plus the ~1,000× compression on multi-step codebase exploration.*

## The Payoff Was Ridiculous

When we measured our real WolfeDen modules before and after, the numbers made us do a double take:

- **`server.py`** shrunk from **175,874 tokens** down to **6,740 tokens** — **`96.2%` saved** on a single file.
- Across our **other six core server modules** (`permissions.py`, `providers.py`, `projects.py`, `session_ops.py`, `council.py`, and `recall.py`), total context dropped from **101,589 tokens** to **7,219 tokens** — **`92.9%` saved**.
- And on a real multi-step architecture question, the naive search-and-read loop pushed **~176,000 tokens** through the model's brain, while a single `codeexec` batch script answered the exact same question in **~176 tokens** — roughly **1,000× smaller**.

An independent review and a full suite of automated tests verified every edge case before we rolled it out across the whole pack. Suddenly, reading our largest files cost **4% to 10%** of what it used to. Cloud Alphas became dramatically cheaper and faster, and our `$0` local Pups stayed squarely inside their clearest reasoning zone instead of drowning in raw file dumps.

## Two Surprises Right After Launch

Shipping the tools was only half the story; watching real agents use them taught us two lessons we wouldn't have predicted on a whiteboard.

First, **a directory full of old logs will quietly ambush your search tool.** Early on, a recursive search wandered straight into our historical Pup run transcripts — gigabytes of past JSONL chatter. Teaching `codeexec` to skip our run-log folder automatically (right alongside `.git` and `node_modules`) kept every exploration script lightning-fast and clean.

Second, **advice alone isn't enough for headless workers.** Telling an agent *"use `codeexec`!"* in a skill prompt works great when a human is clicking Approve, but during our first local-model retrospective, we caught autonomous Pups getting stuck at a permission prompt when trying to execute their tiny scratch scripts. Pre-approving a dedicated scratch folder inside our CLI runner unlocked `codeexec` seamlessly for hands-free Pups without loosening any real security boundaries.

Good AI engineering isn't always about buying a bigger model with a wider context window. Sometimes it's just handing the model a Table of Contents and a sharp pencil — and watching ninety-six percent of the clutter vanish.

---

[← Previous: From 13 Seconds to 70ms](Blog-01-Session-Scan-Meltdown-and-Resilience) · [Engineering Blog Index](Blog) · [Next: Autonomous Business Units →](Blog-03-Project-Packs-Bridge-and-Den-Lead)
