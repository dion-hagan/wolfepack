## At a Glance

**Pack Sprint** is WolfePack's operating rhythm for shipping inside **Pack Stride**—the sustainable homeostasis of speed and verification quality where your fleet delivers its highest rate of clean, tested, reviewed code without GPU thrash, dropped tasks, or human review burnout.

## Mental Model & Story

When people first unlock parallel AI workers, they almost always swing between two extremes:
- **Below Stride:** Working in a single serial chat box, watching one blinking cursor while great ideas sit forgotten in sticky notes.
- **Above Stride (Over-Leverage):** Firing off eight parallel agents at once, saturating local GPU memory into KV thrash, piling up six half-reviewed pull requests with overlapping edits, and spending the evening untangling merge conflicts and subtle bugs.

**Pack Stride** is the sweet spot in the middle—borrowed directly from eight years of production CI/CD discipline translated into the Agent Development Lifecycle (ADLC): *less babysitting, more confidence*. Every idea is captured immediately as an `open` [Bead](/docs/concepts/tasks-beads) so nothing gets lost, while active sprint WIP stays bounded to your real constraints: **2–3 concurrent Betas**, **`<= 4` local Basalt slots (`2B / 2R`)**, and **`<= 10` total active agents** on one workstation. Every branch runs through two evidence tracks (unit + Playwright/E2E verification) and a read-only Reviewer Pup before landing on `main` ahead of the next [Pulse](/docs/concepts/pulse) checkpoint.

## Visual Diagram

[[CONCEPT_VISUAL]]

## How to Use It

1. **Triage the ready queue (`bd ready`).** Pick 1–3 independent, non-overlapping Beads (e.g., separate worktrees touching disjoint files) so Betas never collide.
2. **Assign work to reusable Betas** inside isolated git worktrees and keep your Alpha turn non-blocking.
3. **Gate every branch with real evidence:** targeted unit/integration tests, headless Chromium E2E across Dark + Light themes for UI changes, and an independent read-only Reviewer Pup verdict.
4. **Land cleanly on `main` and drain.** Close the Bead, sync the parent Initiative, archive any temporary overflow Beta, and let [Pulse](/docs/concepts/pulse) roll the studio forward on the hourly `:00` window.
5. **Run `/retro` after a sprint cohort** to inspect Pup telemetry, classify any friction into the 5-bucket failure taxonomy, and turn recurring rough edges into harness fixes.

## Rules of Thumb

- **Queue + Drain beats Over-Spawning.** When active slots hit your concurrency ceiling, queue new asks cleanly in Beads and drain them as running Betas finish.
- **Zero-overlap file boundaries double velocity.** Giving Beta A `packages/backend/` and Beta B `site/` eliminates rebase loops and flaky merges.
- **Every sprint ends with a Reviewer Pup and clean `git status`.** Unreviewed code is unfinished work, no matter how fast it compiled.
- **Honest timelines beat frantic bursts.** Inside Pack Stride, you finish more verified milestones per week with calmer oversight than any all-out agent burst achieves.

## Related Concepts

Tune the inputs that define your Pack Stride in [Performance](/docs/concepts/performance), [Simulations](/docs/concepts/simulations), [Pulse](/docs/concepts/pulse), and [Tasks / Beads](/docs/concepts/tasks-beads).
