## At a Glance

A **Beta** is a domain engineering manager who owns one feature branch inside an isolated **git worktree** (a separate folder checkout of the same repository so parallel branches never overwrite each other's files). Betas break an Alpha's brief into bounded [Pup](/docs/concepts/pup) tasks, answer blocked Pups in place, run verification suites, and trigger a clean completion callback to Alpha when done.

## Mental Model & Story

If an [Alpha](/docs/concepts/alpha) delegates ten micro-tasks directly to ten workers, the Alpha's context window drowns in noisy build logs, lint diffs, and flaky test retries. A Beta absorbs that operational turbulence cleanly.

Picture a kitchen brigade: the executive chef (Alpha) calls the order; the sous-chef (Beta) owns the sauté station, coordinates prep cooks (Pups), tastes every plate (runs unit + E2E tests and a read-only Reviewer Pup), and sends back one clean finished dish. Because each Beta lives in its own git worktree, two or three Betas can refactor separate subsystems simultaneously without merge conflicts or dirty working trees. And when a branch merges, you do not throw the Beta away—Alpha runs `/clear` with the next worktree's `cwd`, archiving the finished shift and giving the same named Beta a crisp `0%`-context start on the next task.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **You rarely chat with Betas directly.** Steer your [Alpha](/docs/concepts/alpha), and let Alpha assign work to idle named Betas (visible nested directly beneath Alpha in the [Threads](/docs/concepts/threads) sidebar).
2. **Scan Beta health in one glance.** Every Beta keeps a live 1-line sidebar preview (`Working:`, `Blocked:`, `Done:`) so you can tell immediately if a branch is humming or waiting on an architectural call.
3. **Let Betas resume blocked Pups in place.** When a Pup stops with `STATUS: BLOCKED`, the Beta answers the specific question and resumes the exact Pup session—preserving all prior context instead of restarting from scratch.
4. **Watch the Low-Spend toggle.** In Low-Spend Mode, WolfeDen automatically parks Betas to preserve cloud subscription quota while Alphas dispatch directly to `$0` local or low-cost Pups.

## Rules of Thumb

- **2–3 concurrent Betas is the sweet spot.** Running more than three Betas on one workstation usually crowds local GPU slots and human review bandwidth—stay inside [Pack Sprint](/docs/concepts/pack-sprint) stride.
- **Always finish with a read-only Reviewer Pup.** Before reporting `Done` to Alpha, a Beta runs tests and invokes an independent read-only Reviewer to catch regressions, edge cases, and subtle bugs.
- **Rebind via `/clear`, archive temporary overflow Betas.** One live sidebar thread per named Beta keeps navigation effortless; any ad-hoc overflow Beta archives the moment its branch merges.
- **Escalate early, never spin.** If a Beta hits an unexpected requirement gap, it sets its sidebar preview to `Blocked` so Alpha can unblock it in seconds.

## Related Concepts

Explore how Betas stay isolated and crisp in [Threads](/docs/concepts/threads), how they staff fast workers in [Pup](/docs/concepts/pup), and how their work aligns with release checkpoints in [Pulse](/docs/concepts/pulse).
