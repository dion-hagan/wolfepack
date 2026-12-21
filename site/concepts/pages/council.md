## At a Glance

A **Council** lets you summon one or more peer [Alphas](/docs/concepts/alpha) via live **`@handle`** routing (or the Council modal) for a bounded, **strictly read-only** second opinion inside your current project. You get genuine multi-model diversity—Claude critiquing a Gemini plan, or Codex stress-testing a schema migration—without duplicating threads or burning tokens on cold "ghost-clone" sessions.

## Mental Model & Story

Every frontier model has subtle blind spots. One model writes razor-sharp UI architecture but skims over SQLite lock contention; another spots subtle concurrency races immediately but over-engineers frontends. Asking a single model to "critique your own plan" often produces polite self-agreement.

Early multi-agent setups tried to fix this by spawning brand-new cloned sessions for every debate—re-uploading massive repository context from scratch ("ghost-clone token burn") and creating a messy trail of half-alive sidebar threads that sometimes accidentally tried to edit the same files.

WolfeDen's **Read-Only Council** eliminates both problems:
- **Zero Ghost Clones:** Tagging `@peer-alpha` routes a tight, structured consult prompt directly to a live peer Alpha or bounded read-only consult turn, returning a crisp critique without cloning your thread or duplicating worktrees.
- **Strictly Read-Only:** Consulting Alphas can read files, inspect specs, and challenge assumptions, but they **cannot edit files or launch workers**. Your Project Lead Alpha remains the single owner of the final decision and implementation plan.
- **Clean Synthesis:** After the Council weighs in, your Lead Alpha synthesizes the consensus and trade-offs into one clear Action Card or implementation Bead.

## Visual Diagram

[[CONCEPT_VISUAL]]

## How to Use It

1. **Mention `@handle` directly in chat** (for example, `@peer-alpha sanity-check this migration rollback plan`) or open the **Council** modal in WolfeDen to consult multiple peer Alphas at once.
2. **Ask sharp, decision-shaped questions.** Share the exact trade-off, constraints, and 2–3 concrete options so peer Alphas give high-signal critique instead of generic advice.
3. **Keep Council turns bounded.** Use Council before writing code on high-stakes architecture, security, schema, or UX decisions—not on trivial bug fixes.
4. **Convert the outcome into a [Bead](/docs/concepts/tasks-beads)** so the winning design is recorded cleanly for Betas and Pups to execute.

## Rules of Thumb

- **Council is for same-project second opinions; `#bridge` is for cross-project work.** Never use Council to ask another repository to build a feature—send a [Project Packs & Bridge](/docs/concepts/project-packs-bridge) memo instead.
- **One writer, many advisors.** Because Council turns are strictly read-only, you get multi-model rigor with zero file conflicts or competing branches.
- **Mix model families for real signal.** Pairing two different model providers (e.g., Claude + Gemini or Codex) catches far more blind spots than asking the same model twice.
- **Save Council for high-leverage forks.** When a mistake would cost hours of rework (migrations, auth boundaries, public APIs), a 30-second Council consult pays for itself ten times over.

## Related Concepts

Compare same-project read-only advisory in Council with cross-project execution in [Project Packs & Bridge](/docs/concepts/project-packs-bridge), leadership ownership in [Alpha](/docs/concepts/alpha), and portfolio oversight in [Den Lead](/docs/concepts/den-lead).
