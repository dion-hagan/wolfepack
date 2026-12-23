---
name: cascade-order
description: >-
  Send an authorized operational instruction to all working Project Alphas and
  have them cascade it to their active Betas, Pups, and reviewers. Use when the
  owner requests a pack-wide reminder, immediate policy reinforcement, or a
  coordinated announcement across the active portfolio.
roles: [den_lead, alpha]
---

# Cascade an Operational Instruction (`/cascade-order`)

Use the existing Project Bridge and session-management workflows to distribute a
concise instruction to the actual working team, including agents whose Lead Alpha
is idle. Keep ownership with each Project Alpha and preserve in-flight work.

## Workflow

1. Confirm the scope and exact instruction from the owner's request or existing
   authorized standing rule. If the owner changes a persistent rule, use the
   `standing-rules` skill to persist and sync it first.
2. Read `GET /api/projects/directory` and `GET /api/sessions` using your bearer
   thread identity. Identify projects and packs with running, unarchived Alpha,
   Beta, Pup, or reviewer sessions. Include a project with active children even
   when its Alpha is idle or the project is paused. Deduplicate by project and
   Pack; skip your own Den Lead seat. Respect any explicit audience restriction.
3. As Den Lead, use `project-bridge` and address each affected Lead Alpha via
   its project and Pack. Use `/bridge/inbox` for normal async reminders or
   `/bridge/dispatch` when the owner requests immediate delivery. Do not send
   direct cross-project child replies or create sessions solely to relay a
   message. An Alpha cascades the order inside its own authorized Pack via
   documented session reply/queue APIs at safe turn boundaries.
4. Include the rule in plain language, its rationale if useful, relevant skill
   or Bead references, and the instruction to cascade to every active Beta, Pup,
   and reviewer. Ask recipients to add it to future assignment and resume briefs
   and report receipt once. Preserve working context, avoid interrupting risky
   operations, and respect Pulse drain and fleet limits. Acknowledge incoming
   Bridge orders via the reply endpoint instead of loop-dispatching.
5. Record delivery results per project/Pack, distinguishing accepted delivery,
   queued delivery, and confirmed cascade. Avoid duplicate dispatches. For
   recipients that cannot be reached, report the reason and queue the same memo
   through the permitted inbox if available. Return to idle so the owner can
   keep chatting while acknowledgements arrive.

## Example: source-index-first reminder

Send a compact Bridge payload with subject `Cascade source-index-first` and
body `Before reading supported source files (.py/.html/.js/.css), use the
source-index skill and <wolfepack-path>/scripts/source-index.py (the portable
canonical path — a bare relative scripts/source-index.py does not exist
outside the wolfepack checkout), especially for files over 400 lines; read
only indexed relevant ranges. On init, shift, failover, or Pulse resume, read
applicable agent instructions, RULES.md and MEMORY.md first.
Cascade to active Betas/Pups/reviewers and reinforce in future briefs. Confirm
receipt at a safe turn boundary.`

Use the current standing rule as the source of truth for exact thresholds and
scope. This skill performs delivery and acknowledgement tracking; it does not
change permissions, spend policy, or the rule itself.
