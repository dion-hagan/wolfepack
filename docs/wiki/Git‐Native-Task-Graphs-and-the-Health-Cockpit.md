*By 🦊 Sara · Task Orchestration · 4 min read*

![An editorial illustration of pinned index cards connected by taut golden threads on a walnut wall behind a frosted glass cockpit pane](assets/blog-08-hero.jpg)

Picture a bustling restaurant kitchen where the order ticket rail lives across the street in another building. Every time a cook finishes prepping stock, they have to walk outside, swipe a badge, squint at a sticky note scribbled with *"Maybe start the sauce after the onions?"*, and jog back hoping nobody moved the pan.

That is what external Kanban boards start feeling like once a multi-agent pack hits real velocity.

External cloud Kanban boards are wonderful when humans are sketching a roadmap together. But once dozens of Betas and Pups are shipping in parallel every afternoon, parking your task board on a third-party server hits four hard ceilings:

1. **Auth hoops and rate limits:** Every worker authenticates through an external connector, and cards constantly drift out of sync with git branches and pull requests.
2. **No native dependency graph:** External boards don't enforce *"Task C cannot start until Tasks A and B are done."* Agents end up reading prose `"Starts after:"` comments like tea leaves.
3. **The git-pollution trap:** Moving tasks into git solves drift, *unless* you dump temporary local session IDs into version control and drown every pull request diff in noise.
4. **Tab sprawl:** Seeing what's ready, who's running, who's stuck, and whether CI is green meant bouncing across three different screens.

We wanted our ticket rail inside the kitchen, right beside the stove.

## Moving the Ticket Rail Next to the Code

Our answer is **Beads (`bd`)** — a lightweight, git-native task tracker built around a real dependency graph. Tasks and their relationships live right alongside the code they describe.

When Task C depends on Tasks A and B, that link isn't a polite note in a comment; it is a real edge in the graph. Ask Beads what is ready, and Task C simply stays out of the ready queue until both A and B are closed — zero guesswork, zero rate limits, and zero drift from your branch.

That leaves the tricky question: how do you attach *live* WolfeDen context — active Beta, open pull request, GitHub CI status — without stuffing ephemeral local session IDs into your repository's git history?

## Two Layers: Clean Graph in Git, Live Pulse on Top

Picture a walnut project wall covered in pinned index cards connected by taut golden threads showing what unlocks what. That wall is your git repository: clean, versioned, and readable by anyone who clones the code.

Now lay a clear sheet of acetate over the glass in front of that wall. With a dry-erase marker on the acetate, you track what is happening *right now*: which agent holds each card, the active PR number, and whether CI is green or red. When you commit your work, you share the clean walnut wall — never the dry-erase smudges.

That two-layer split powers the engine Rowan built for WolfeDen:

- **Layer 1 — The Git-Tracked Beads Graph:** A thin, defensive Python adapter wraps the `bd` CLI with strict input validation, zero shell interpolation, project-directory fencing, and bounded timeouts. It also degrades gracefully: on machines without `bd` installed yet, WolfeDen never crashes — it reports Beads as unavailable with a friendly install hint while everything else keeps humming.
- **Layer 2 — The Per-Project Local Sidecar:** Inside each project's local WolfeDen folder, an atomic, concurrency-safe sidecar stores the live overlay — linked threads, active Beta, branch, PR metadata, and CI status. Git history stays 100% spotless while WolfeDen enriches every card in real time.
- **The Unified Health Cockpit Engine:** Both layers merge with live Alpha, Beta, and Pup counters, blocked threads, pending approvals, and workload guards into one unmistakable pulse: **healthy**, **degraded**, **attention**, or **critical**.

![The Two-Layer Task Wall and Unified Health Cockpit diagram](assets/blog-08-diagram.svg)

*Figure 1. Git-tracked Beads tasks stay clean in version control while a per-project local sidecar overlays live agents, pull requests, and CI status into one unified Health Cockpit pulse.*

## Why We Shipped the Engine Before the Dashboard

We deliberately split this into two clean phases instead of one giant, conflict-prone pull request.

**Phase 1 — the standalone backend engine — shipped cleanly in `v1.2.0`.** Because it sits as an isolated, zero-dependency module decoupled from our web server and frontend templates, Rowan landed it on `main` with zero merge conflicts during release polish. An exhaustive, independently reviewed hermetic test suite verified missing-CLI fallback, command-injection defenses, project fencing, concurrent sidecar writes, and cockpit rollups.

**Phase 2 — thin API routes (`/api/beads/*`, `/api/cockpit/health`), the live Visual Tasks & Health Cockpit UI, the `beads-tasks` cross-provider skill, and Standing Rule #9 (every multi-step task tracked in Beads) — is now live on `main`.** The legacy external Kanban workflow retires cleanly with it: no connector to authenticate, no cards drifting out of sync — just the git-native graph, the cockpit, and the rules that keep them honest.

## Three Principles We're Carrying Into `v1.3.0`

1. **Decouple new engines from hot files.** Landing the backend engine cleanly first let us ship a major foundation during a busy release window with zero merge friction.
2. **Sidecars beat stuffing runtime chatter into git.** Keeping ephemeral agent links beside — never inside — the repo gives humans clean diffs and agents rich live context.
3. **Optional tools must fail soft.** Even on a fresh laptop without `bd`, the Health Cockpit still lights up with live pack activity, approvals, and CI status from day one.

The ticket rail is finally inside the kitchen — and the glass cockpit is already hanging, so you can read the whole dinner service at a glance.

---

[← Previous: Gating Releases with Evidence](Gating-Releases-with-Evidence-—-Two-Test-Tracks-and-a-Clean‐Room-Arch) · [Engineering Blog Index](Blog) · [Next: Making Pups First-Class Citizens →](Making-Pups-First‐Class-Citizens-—-Clean-Rooms,-Calm-Focus-and-Fearless-Archiving)
