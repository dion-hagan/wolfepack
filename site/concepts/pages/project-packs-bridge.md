## At a Glance

A **Project Pack** turns each repository into an isolated, write-fenced business unit—complete with its own Lead [Alpha](/docs/concepts/alpha) seat, `root_cwd` disk boundary, Beads backlog, permission rules, and Model Stack. When two projects need to collaborate, they never reach across directories; they exchange structured messages across the audited **`#bridge`** (async Inbox memos by default, or urgent Direct Dispatches protected by hop limits and cooldowns).

## Mental Model & Story

If you put three repositories into one giant agent session, two nasty things happen immediately: first, a stray script or refactor in Project A can silently edit files in Project B; second, every prompt carries bloated context from unrelated codebases.

WolfeDen borrows the cleanest organizational primitive in software companies: **isolated business units with a formal inter-team API**. Each Project Pack has a mechanical write fence (`root_cwd` + explicit `extra_dirs` for its worktrees). Project A's Alpha literally cannot write to Project B's files. Instead, Project A drops a compact `#project-b` **Bridge Inbox memo** (`~50 tokens`, zero interruption, logged in `bridge-log.jsonl`). Project B's Alpha picks up that memo on its next natural turn, files a Bead, and replies with the Bead ID.

Only when Project A is actively *blocked right now* does it send a **Direct Async Dispatch**, waking Project B's Lead Alpha seat immediately—guarded by a **2-hop limit** and **30-second cooldown** so two autonomous Alphas can never trigger an infinite ping-pong loop. And when a single repo runs multiple parallel packs (Multi-Pack addressing), `#slug` targets the primary pack while `#slug/pack` routes straight to a specific pack's Lead seat.

## Visual Diagram

[[CONCEPT_VISUAL]]

## How to Use It

1. **Create one Project Pack per repository** in WolfeDen's Projects panel, configuring its `root_cwd`, Model Stack (e.g., Neon, Claude, or Local/OpenRouter), and project-scoped permission presets.
2. **Use `#<slug>` Inbox memos by default** (`POST /api/projects/<slug>/bridge/inbox`) for async requests, spec handoffs, or follow-ups that do not need immediate interruption.
3. **Reserve Direct Dispatch (`/bridge/dispatch`) for urgent blockers**, or escalate portfolio-wide dependencies to `#den` (the [Den Lead](/docs/concepts/den-lead)).
4. **Always cite Bead IDs in Bridge acknowledgments** so cross-project handoffs stay traceable from request to merged PR.

## Rules of Thumb

- **Do not confuse Project Pack with Model Stack.** A *Project Pack* is your isolated repo business unit; a *Model Stack* is the provider/model recipe assigned to power its roles.
- **Inbox first, Dispatch only when blocked right now.** Async Inbox memos cost ~50 tokens and preserve the receiving Alpha's prompt cache and focus.
- **Use `#bridge` across projects, [Council](/docs/concepts/council) inside one project.** Bridge crosses write fences between repos; Council consults peer models inside the *same* repo.
- **Every cross-project touch is audited.** `bridge-log.jsonl` records sender, target pack, mode, and timestamp so the Human CEO always has a complete paper trail.

## Related Concepts

Compare cross-project `#bridge` routing with same-project [Council](/docs/concepts/council), see who governs multi-project priorities in [Den Lead](/docs/concepts/den-lead), and inspect the disk fences in [Permissions & Guardrails](/docs/concepts/permissions-guardrails).
