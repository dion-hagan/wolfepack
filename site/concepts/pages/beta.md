## At a Glance

A **Beta** is a scoped epic coordinator who owns a multi-PR feature stream inside an isolated **git worktree** (a separate folder checkout of the same repository so parallel branches never overwrite each other's files). Under **Hybrid Delegation**, Betas are *not* a mandatory middle layer on every ticket: [Alphas](/docs/concepts/alpha) dispatch focused 1–3 file Beads directly to `$0` local or Helium [Pups](/docs/concepts/pup), while Betas step in for multi-PR epics and parallel worktree streams (`≤ 2` Betas per pack), answer blocked Pups in place, run verification suites, archive automatically on merge, and park cleanly in Low-Spend Mode.

## Mental Model & Story

If an [Alpha](/docs/concepts/alpha) coordinates a sprawling multi-PR epic across ten workers directly, the Alpha's context window drowns in noisy build logs, lint diffs, and flaky test retries. On the other hand, forcing a tiny 1–3 file fix through a manager layer wastes frontier tokens talking about the task instead of shipping it.

**Hybrid Delegation** gives you the best of both worlds:

- **Fast Path (1–3 files):** Alpha dispatches straight to a `$0` local or Helium [Pup](/docs/concepts/pup) — zero extra coordinator hop, zero wasted context.
- **Epic Path (multi-PR / parallel worktrees):** Alpha hands the epic to a Beta (`≤ 2` per pack) inside its own isolated git worktree.

Picture a kitchen brigade: the executive chef (Alpha) hands quick single-plate orders straight to a prep cook (Pup). For a full multi-course tasting menu (multi-PR epic), the sous-chef (Beta) owns the station, coordinates prep cooks (Pups), tastes every plate (runs unit + E2E tests and a read-only Reviewer Pup), and sends back one clean finished dish. Because each Beta lives in its own git worktree, two parallel epics never collide on disk. The moment an epic merges, the Beta archives automatically — or Alpha rebinds a named Beta via `/clear` with the next worktree's `cwd` for a crisp `0%`-context start.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **You rarely chat with Betas directly.** Steer your [Alpha](/docs/concepts/alpha), and let Alpha route 1–3 file Beads directly to Pups while reserving Betas (visible nested beneath Alpha in the [Threads](/docs/concepts/threads) sidebar) for multi-PR epics.
2. **Scan Beta health in one glance.** Every Beta keeps a live 1-line sidebar preview (`Working:`, `Blocked:`, `Done:`) so you can tell immediately if an epic branch is humming or waiting on an architectural call.
3. **Let Betas resume blocked Pups in place.** When a Pup stops with `STATUS: BLOCKED`, the Beta answers the specific question and resumes the exact Pup session—preserving all prior context instead of restarting from scratch.
4. **Watch the Low-Spend toggle.** In Low-Spend Mode, WolfeDen automatically parks Betas to preserve cloud subscription quota while Alphas dispatch directly to `$0` local or low-cost Pups.

## Rules of Thumb

- **Cap Betas at `≤ 2` per pack.** Running more than two Betas in one pack burns coordinator quota and crowds local GPU slots and human review bandwidth—stay inside [Pack Sprint](/docs/concepts/pack-sprint) stride.
- **Skip Betas on 1–3 file Beads.** Direct Alpha → `$0` local/Helium Pup dispatch keeps small changes fast and avoids middle-management bloat.
- **Always finish with a read-only Reviewer Pup.** Before reporting `Done` to Alpha, a Beta runs tests and invokes an independent read-only Reviewer to catch regressions, edge cases, and subtle bugs.
- **Archive automatically on merge.** Once an epic branch merges, the Beta archives cleanly so your sidebar stays uncluttered (or a named Beta rebinds cleanly via `/clear` + next worktree `cwd`).
- **Escalate early, never spin.** If a Beta hits an unexpected requirement gap, it sets its sidebar preview to `Blocked` so Alpha can unblock it in seconds.

## Related Concepts

Explore how Betas stay isolated and crisp in [Threads](/docs/concepts/threads), how they staff fast workers in [Pup](/docs/concepts/pup), and how their work aligns with release checkpoints in [Pulse](/docs/concepts/pulse).
