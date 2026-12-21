## At a Glance

**Command** is the unified operational control room inside WolfeDen's 4-page top shell (`Threads`, `Inbox`, `Command`, `Settings`). Instead of cramming seven wrapping tabs across a tiny sidebar, Command gathers **Tasks / Beads**, **Cron Watchers**, **Memory & Recall**, and **Usage & Fleet Telemetry** under one clean navigation rail with live counts and direct deep links.

## Mental Model & Story

Early agent dashboards fail the same way cluttered cockpits fail: they bolt every new feature onto the chat sidebar until the left rail wraps onto two awkward rows and leaves ~300 pixels of dead chat chrome stranded beside your task board or usage charts. When you want to check GPU pressure or approve a cron watcher from a laptop or iPad, you end up fighting layout noise instead of making decisions.

WolfeDen solved this by separating **conversation**, **review**, and **operations** into four crisp top-level rooms:
- **[Threads](/docs/concepts/threads)** for active dialogue and live workspace inspection.
- **[Inbox](/docs/concepts/inbox)** for calm review of human-facing HTML cards, images, PDFs, and Markdown deliverables.
- **Command** for running the engineering organization—backlogs, schedules, long-term memory, and fleet economics.
- **Settings** for configuring Model Stacks, permission fences, and quota thresholds.

Switching into **Command** cleanly swaps the left sidebar to the operational sub-views (`Tasks`, `Cron`, `Memory`, `Usage`), giving every chart, timeline, and Beads board the full canvas it deserves—even at `70ms` remote mobile load speeds.

## Visual Diagram

[[CONCEPT_VISUAL]]

## How to Use It

1. **Open `Command → Tasks`** to inspect Initiatives, ready Beads (`bd ready`), blocked dependencies, and linked PRs across your active project.
2. **Open `Command → Cron`** to inspect zero-token recurring watchers (such as alert monitors, Janitor workspace hygiene, and [Pulse](/docs/concepts/pulse) release windows).
3. **Open `Command → Memory`** to run instant `FTS5` cross-session **Recall** across Claude, Antigravity, Codex, and Pup transcripts, review drafted Skill proposals, or inspect `/undo` turn checkpoints.
4. **Open `Command → Usage`** to check real-time GPU [Performance](/docs/concepts/performance) and run what-if quota [Simulations](/docs/concepts/simulations).
5. **Jump straight via URL hashes** (`#tasks`, `#cron`, `#memory`, `#usage`, `#bead=<id>`)—deep links automatically open the exact Command view.

## Rules of Thumb

- **Start your morning in Command, not chat scrollback.** Check `Tasks` for blocked Beads and `Usage` for quota runway in 20 seconds before opening a single thread.
- **Keep Cron watchers zero-token.** Schedule deterministic checks that only wake an Alpha when something actually changed or drifted.
- **Use Recall before re-explaining.** Searching `Command → Memory` finds prior architectural decisions across providers in milliseconds without burning frontier tokens.
- **Check mobile ergonomics.** Command's single-row 4-page header is built so you can triage Approvals, Beads, and Runway comfortably on an iPad or phone.

## Related Concepts

Explore the neighboring workspaces—[Threads](/docs/concepts/threads), [Inbox](/docs/concepts/inbox), and [Tasks / Beads](/docs/concepts/tasks-beads)—or dive into the telemetry powering Command's Usage tab in [Performance](/docs/concepts/performance).
