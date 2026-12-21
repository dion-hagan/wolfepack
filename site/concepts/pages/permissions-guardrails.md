## At a Glance

**Permissions & Guardrails** is WolfeDen's mechanical **3-Tier Delegated Trust Fence**. Safe read/test commands run silently (**Tier 1**); routine project-local edits and commands inside a repo's fence delegate cleanly to Betas, Alphas, or the Den Lead (**Tier 2**); and high-impact actions—secrets, out-of-fence writes, destructive/production deploys, and billing or Model Stack switches—hit a hard server-side **Human CEO Only** wall (**Tier 3**, returning `403 human_approval_required`).

## Mental Model & Story

Most AI agent harnesses force an unbearable trade-off: either approve every single `ls` and `pytest` click by hand (babysitting fatigue until you blindly click "Approve All"), or run with `--dangerously-skip-permissions` and pray an agent never reads `.env` or force-pushes `main`.

WolfeDen replaces that false binary with three mechanical rings enforced by the harness—not merely polite prompt suggestions:
- **Tier 1 (Auto-Allowed):** Read-only inspection, `source-index`, git status, and safe hermetic test suites execute automatically with zero human prompts.
- **Tier 2 (Delegated Inside the Fence):** Routine project actions—editing files inside `root_cwd` / worktrees, adding a local dev tool, or running scoped project commands—can be approved once (`allow_once`) or persisted for that project (`allow_for_project`) by a Beta, Project Alpha, or cross-project Den Lead without waking the Human CEO.
- **Tier 3 (Human CEO Hard Wall):** Touching `.env`, `.ssh`, API keys, writing outside the project's write fence, destructive git/production commands, `human_only` projects, or switching paid Model Stacks is **mechanically rejected for every agent** (`403 human_approval_required`). Only the Human CEO can approve Tier-3 actions.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Inspect project fences** under `Projects → Permissions` or `Settings → 8. Permissions & Folders` to see exact `root_cwd` and `extra_dirs` boundaries.
2. **Use `human_only` mode on sensitive repos** whenever you want even Tier-2 approvals held exclusively for human sign-off.
3. **Review Model Stack Proposals via Action Cards.** Alphas can *propose* switching to a different provider or tier with cost rationale, while final approval stays 100% yours.
4. **Keep test fixtures hermetic.** Standing Rule #7 enforces temporary sandboxes and ephemeral ports (`:0`) for automated tests so experiments never mutate live user state.

## Rules of Thumb

- **Mechanical walls beat prompt reminders.** Never rely on "please don't touch `.env`" alone—rely on server-side Tier-3 checks and fail-closed PreToolUse hooks.
- **Approve Tier 2 once for the project, never lower Tier 3.** Persisting safe project test commands removes repetitive clicks without weakening secret or deploy protection.
- **Alphas propose spend; only the Human CEO approves spend.** Fleet policy mutations (`/api/fleet/apply`, `PATCH /api/fleet/policy`) and Model Stack switches always require human action.
- **Confidence over babysitting.** Clear mechanical guardrails let you walk away from a running sprint knowing what an agent *cannot* do, even if it makes a mistake.

## Related Concepts

See how project boundaries work in [Project Packs & Bridge](/docs/concepts/project-packs-bridge), how the [Den Lead](/docs/concepts/den-lead) resolves cross-project Tier-2 approvals safely, and how [Skills & Standing Rules](/docs/concepts/skills-standing-rules) codify daily team habits.
