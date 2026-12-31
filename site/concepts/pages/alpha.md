## At a Glance

An **Alpha** is a project's technical VP and architectural gatekeeper. Each [Project Pack](/docs/concepts/project-packs-bridge) has a Lead Alpha seat that scopes features, maintains the [Tasks / Beads](/docs/concepts/tasks-beads) backlog, delegates multi-file implementation to [Betas](/docs/concepts/beta) and [Pups](/docs/concepts/pup), verifies diffs, and protects `main`.

## Mental Model & Story

In a normal AI chat window, one expensive frontier model does *everything*: grepping fifty files, writing boilerplate tests, fixing a typo, waiting on a test suite, and re-reading the same files ten minutes later. By turn twenty, its working memory is bloated and your weekly subscription quota is half gone.

WolfePack splits thinking from grinding. Your Alpha runs on your sharpest frontier model (Claude, Gemini / Antigravity, or Codex), but spends only **~10–15% of total project tokens**. Under **Hybrid Delegation**, when you ask for a focused 1–3 file Bead, the Alpha dispatches directly to a free local or Helium [Pup](/docs/concepts/pup); for a multi-PR epic or parallel worktree stream, it assigns an isolated git worktree to a [Beta](/docs/concepts/beta) (`≤ 2` Betas per pack) and immediately ends its turn—zero blocking, zero polling loops. You can keep talking to your Alpha about the next idea while the Pup or Beta builds in parallel. The instant work finishes or hits a blocker, WolfeDen rings the Alpha automatically with a zero-token warm bell.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Give your Alpha outcomes, not micromanaged keystrokes.** Describe what should change, who it serves, and what verification proves it works.
2. **Let Alpha stay non-blocking.** After Alpha dispatches a Beta or Pup, keep chatting freely—never ask Alpha to "wait and check every 30 seconds."
3. **Convene a [Council](/docs/concepts/council) on high-stakes calls.** Tag `@peer-alpha` inside the thread whenever you want a second frontier model to poke holes in a migration or architecture plan before any code is written.
4. **Expect clean visual summaries.** Alphas present decisions as interactive Action Cards and status updates as theme-safe HTML report cards you can review in [Inbox](/docs/concepts/inbox).

## Rules of Thumb

- **Alphas delegate—never build multi-file features directly.** Direct Alpha edits are reserved for 1–2 line fixes, tiny doc tweaks, or an emergency unblock after a worker fails twice.
- **Right-size delegation (`Hybrid Delegation`).** Send 1–3 file Beads straight to free local or Helium Pups; reserve Betas (`≤ 2` per pack) for multi-PR epics, and archive them automatically on merge.
- **Drain before going idle.** Before marking a sprint `Done`, an Alpha audits unread `#bridge` memos, `bd ready` tasks, and Initiative status hygiene so nothing silently drops.
- **Respect pack concurrency ceilings.** When active agents hit your configured cap, Alpha queues new tasks in Beads and drains them as slots open up.

## Related Concepts

See who executes the Alpha's plans in [Beta](/docs/concepts/beta) and [Pup](/docs/concepts/pup), how Alphas debate safely in [Council](/docs/concepts/council), and how they track every unit of work in [Tasks / Beads](/docs/concepts/tasks-beads).
