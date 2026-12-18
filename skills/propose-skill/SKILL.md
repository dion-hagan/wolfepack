---
name: propose-skill
description: Distill a hard-won recurring multi-step workflow, setup recovery, or domain playbook into a draft skill proposal in WolfeDen's review queue so the human owner can approve and sync it across Claude, Antigravity, and Codex in one click.
---

# Closed-Loop Skill Distillation (`propose-skill`)

Use this skill after solving a non-trivial, recurring problem (for example, a tricky multi-step debugging recovery, an environment quirk that bit you twice, or a repeatable operational procedure) when the lesson belongs in a reusable skill rather than buried in one thread.

## When to Propose vs. Skip

- **Propose** when the procedure is reusable across future sessions, took multiple steps or dead ends to discover, and is not already covered by an existing skill (or when an existing skill needs a concrete refinement).
- **Skip** for one-off bug fixes, ephemeral incident notes, or facts that belong in bounded `MEMORY.md`.

## How to Queue a Proposal

Write the draft `SKILL.md` body to a temporary scratch file (UTF-8, LF line endings) and queue it into WolfeDen's Skill Proposal Queue:

```bash
python C:/code/wolfepack/scripts/propose-skill.py \
  --name "<kebab-case-skill-name>" \
  --description "<clear trigger description, >= 10 chars>" \
  --reason "<why this skill is worth keeping>" \
  --by "<your agent name or role>" \
  --file "<path-to-draft.md>"
```

## Rules

1. **Proposals never overwrite live skills silently.** Queuing a proposal places it in `pending` state inside WolfeDen's **Memory -> Skill Proposal Queue**, where the owner can inspect, edit, and click **Approve & Sync** (which validates and fans out via `scripts/sync-skills.py`) or **Reject**.
2. **Keep skills crisp and actionable.** Lead with when to activate, exact commands/paths, and concrete guardrails — avoid narrative fluff.
3. **Updating an existing skill is supported.** Using an existing kebab-case skill name marks the proposal as an `UPDATE` for side-by-side review.
