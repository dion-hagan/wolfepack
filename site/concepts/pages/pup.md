## At a Glance

A **Pup** is a fast, inexpensive, single-task specialist contractor launched through WolfePack's `howl` runner. Pups execute tight, well-bounded briefs—implementing a module, writing unit tests, running a read-only code review, or scouting call sites—on **$0 local GPUs** (RTX 5090 / Mac Studio) or low-cost cloud Flash APIs, nested cleanly beneath their parent thread in WolfeDen.

## Mental Model & Story

Most software engineering work is not mysterious architecture; it is disciplined execution—implementing a clear spec, writing ten regression tests, auditing a diff against acceptance criteria, or indexing a large file. Burning your most expensive frontier model on that work is like hiring a principal architect to pour concrete.

Pups flip the economics. In live production sprints, local Qwen4 Pups on an RTX 5090 delivered **99.75% edit accuracy** across 63 runs while saving **$231.53 at $0.00 in API spend**. Pups come in three specialized flavors: **Builder Pups** (edit code and run targeted checks), **Reviewer Pups** (strictly read-only plan mode that audit diffs for bugs and security issues), and **Scout Pups** (read-only codebase explorers that return compact summaries). Every Pup obeys the **2-Strike Fast Escalation Rule**: if a test or fix fails twice, the Pup stops immediately with `STATUS: BLOCKED`, preserves its partial work, and hands a crisp 3-line summary (`Done so far / Blocker / Question`) back to its Beta instead of burning tokens spinning in circles.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Dispatch via tracked runners only.** Alphas and Betas launch Pups with `howl run --parent "$WOLFEDEN_THREAD_ID" --role pup|reviewer|scout`, ensuring every Pup streams live in the sidebar and can be inspected or canceled with one click.
2. **Match the Reviewer tier to diff risk.** Routine diffs (`<= 3` files, `<= 250` LOC, non-security) route to `$0` local Basalt Reviewer Pups; large, security-sensitive, or P0/P1 diffs route to a deeper cloud Reviewer model.
3. **Resume blocked Pups in place.** When a Pup raises a warm amber `Blocked` badge, answer its 1–2 questions and run `howl run --resume <session_id> --run-id <run_id>` so its warm context stays intact.
4. **Inspect telemetry in [Performance](/docs/concepts/performance).** Track decode speed (`tok/s`), cache hit %, and failure taxonomy across Pup cohorts using `/retro`.

## Rules of Thumb

- **Cap local Basalt Pups at 4 (`2B / 2R`).** Reserve up to 2 local slots for Builders and 2 for Reviewers on a 32 GB GPU; past 4 concurrent local slots, KV cache thrashing slows *every* Pup—spill extra work to OpenRouter Flash instead.
- **Tight briefs win.** Give every Pup exact target files, acceptance criteria, and the single test command that proves success.
- **Never spawn invisible raw CLI subprocesses.** Always route through `howl` or WolfeDen's `/api/runs/launch` so nothing runs outside visibility or safety fences.
- **A `Blocked` Pup is a win, not a crash.** Stopping early after 2 failed attempts saves budget and surfaces real ambiguity before bad code lands.

## Related Concepts

Watch how local Pup concurrency affects GPU speed in [Performance](/docs/concepts/performance), see how local vs. cloud mixes affect quota in [Simulations](/docs/concepts/simulations), and review what tools Pups are allowed to call in [Permissions & Guardrails](/docs/concepts/permissions-guardrails).
