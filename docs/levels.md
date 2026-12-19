# Levels of investment

wolfepack can run at four levels. Each adds structure, coordination cost and token spend, and
each buys more parallel output. Start at the lowest level that fits the work, and move up when the
signals in "When to move up" appear. Moving back down is fine too.

One rule holds at every level, for **every Alpha on every pack** (Claude Code, Antigravity/Neon,
Codex, OpenRouter, a local pack): **an Alpha delegates multi-file feature implementation rather than
building it directly.** Even at the lowest level an Alpha coordinates, designs, reviews and verifies,
handing bounded builds, tests and exploration to short-lived Pup helpers. Direct Alpha edits stay at a
1–2 line fix, a tiny doc/rule/memory tweak, or an emergency unblock after a Beta or Pup has failed
twice. Alphas also check idle Betas first and have **full authority to spawn additional Betas**
whenever parallel streams or splitting the workload speeds delivery — no need to ask the human owner
first.

| | **Individual Contributor** | **Pack Lead (Alpha + Pups)** | **Director (Alpha + Beta + Pups)** | **Den Lead (Meta-Alpha over Project Alphas)** |
| --- | --- | --- | --- | --- |
| Shape | Wolfe (Alpha) coordinates and reviews, with short-lived Pup helpers doing the builds | Alpha as team lead over Pup builders and reviewers | Alpha as Director over named teams, each led by a **Beta** agent | One **Den Lead** (`WOLFEDEN_SCOPE=den`) coordinating multiple isolated **Project Lead Alphas** across WolfeDen |
| Parallel streams | 1 (plus a Pup helper at a time) | 2–4 cards at once | 3–8 teams, each with 1–4 cards | Multiple independent repos / Project Packs in parallel |
| Board | One board | One board, the full workflow | A company board plus one board per team | Per-project boards plus cross-project queue & global `#bridge` log |
| Who merges | Alpha (Wolfe) | Alpha (Wolfe) | Beta agents; Alpha merges cross-team and production changes | Project Betas/Alphas merge within each repo; Den Lead coordinates cross-repo order & escalates CEO-only decisions |
| Reviews | Alpha reviews the diff; a top-tier reviewer for risky changes | By risk (CLAUDE.md §6) | One dual-lens top-tier reviewer per risky PR, run by the team's Beta (experiment v1) | Each Project Pack runs its own reviews; Den Lead resolves cross-project contract & Tier-2 permission blockers |
| Planning | A to-do list | Ready list order, the night queue | OKRs per team per cycle, the weekly operation review | Cross-project master queue, shared dependency sequencing, and global burn/quota balancing |
| Reporting to the human owner | The answer, in chat | A status table at checkpoints | Morning report, team health, weekly OKR review | Single unified cross-project status, burn/health rollup, and Tier-3 escalations to the Human CEO |
| Rough cost | Lowest: one context, few spawns | Moderate: Pups and reviewers per card | High: Beta contexts on top of Pups and reviewers | Scales across repos; saves CEO attention and prevents cross-repo deadlock |
| Main limit | Your own time | Alpha's context and review queue | Coordination: shared files, conflicts, the Alpha's attention | Cross-project coupling and CEO-only Tier-3/billing gates |

## Individual Contributor

**What it is.** The lowest level is still delegation, not lone building: an Alpha coordinates, designs,
reviews and verifies, and hands the multi-file work to short-lived Pup helpers to build, test and
explore. Alpha keeps direct edits to 1–2 line fixes, tiny doc/rule/memory tweaks, or an emergency
unblock after a Pup has failed twice. No Beta agents and no team boards.

**Use it when:**
- there is one stream of work, or the work is exploratory;
- the codebase is small or new to the agent;
- the budget is tight;
- the human wants to pair closely.

**Setup:**
1. `CLAUDE.md` (the global rules) and `wolfepack.config.yaml`;
2. the board, optional;
3. skills: `beads-tasks` for creating, claiming, and closing Beads.

**Rituals:** a PR per change, merged when green; memory kept current; a short answer per question.

## Pack Lead (Alpha + Pups)

**What it is.** Alpha (Wolfe) stops building and runs a pack: one background Pup builder per card, picked from
the Ready list; reviewers by risk; merges by the safe-to-merge checklist; the board kept in step.
This is the setup `agents/wolfe.md` describes.

**Use it when:**
- there are two or more independent cards ready at once;
- the human wants to hand off a backlog;
- incidents need a responder while building continues.

**Setup:** everything in Individual Contributor, plus:
1. the full Beads & WolfeDen Tasks workflow (`docs/beads-tasks.md`) and the PR labels (`docs/merging.md`);
2. skills: `beads-tasks`, `incident-watch`;
3. agents: `worker-brief.md` (Pup brief), `reviewer-briefs.md`, `incident-responder-brief.md`;
4. docs: `teams-and-models.md`, `incident-response.md`, and `absence-mode.md` if the human travels.

**Rituals:**
- a status table at checkpoints;
- a cost section when new Pups start;
- the morning report;
- every new rule mirrored to wolfepack.

## Director (Alpha + Beta + Pups)

**What it is.** Alpha runs a fleet of named teams. Each mission team has a **Beta agent** that
staffs Pups and reviewers, runs fix rounds and merges, and reports to Alpha at milestones.
Shared **services** (incident response, a review guild, the merge queue) work across teams. Alpha
owns priorities, cross-team calls, production, scaling, the OKRs and the human's reporting. The
operating system is `docs/management-system.md`.

The standing rule still applies: Alpha delegates multi-file implementation rather than building it,
and the Alpha here has **full authority to spawn additional Betas** whenever parallel streams or
splitting the workload speeds delivery — no need to ask the human owner first. Direct Alpha edits
stay at a 1–2 line fix, a tiny doc/rule/memory tweak, or an emergency unblock after a Beta or Pup
failed twice; in Low-Spend Mode Betas stay parked and Alpha still delegates to Pups.

**Use it when:**
- there are several product areas in flight at once;
- Alpha's context fills up with Pup handoffs;
- conflicts between parallel streams keep forcing rebuilds;
- the human wants to see work by team at a glance.

**Setup:** everything in Pack Lead, plus, for each new team (always, all of these):
1. a clever, relevant team name;
2. a coloured `team: <Name>` PR label;
3. a board "Team <Name>" with lists Backlog, Ready, In progress, In review, Done;
4. a Beta agent briefed from the Beta brief (`agents/manager-brief.md`), with the team's
   OKRs for the cycle;
5. a human name for the Beta that matches the team's theme (a night-watch team's Beta might
   be a raven-themed name), used to sign reports and Bead notes.
6. the Beta then chooses its own personality and speaks in it (voice only: the facts and the
   PR text stay plain).

**Rituals:**
- Beta agents send milestone hand-backs (their "one-on-ones");
- a cross-team digest for shared files and merge order;
- the morning report with team health;
- the weekly operation review with OKR scores and paired indicators;
- team reviews at each cycle's end, with lessons added to `knowledge/`.

## Den Lead (Meta-Alpha over Project Alphas)

**What it is.** Above individual Project Lead Alphas sits a single **Den Lead (Meta-Alpha)** operating
at WolfeDen's **All Projects** level (`WOLFEDEN_SCOPE=den`, stored in `~/.wolfepack/den-lead.json`)
rather than inside any one repository. The Den Lead has global read visibility across every project's
health, sessions, spend/burn, fence warnings, pending approvals, and Bridge Log, and delivers a single
unified status report to the Human CEO.

**Project Alpha sovereignty.** The Den Lead coordinates other projects **through their Project Lead
Alphas via `#<slug>` Bridge** — never bypassing a live Project Alpha to micromanage its Betas or Pups.
Direct cross-project replies or Beta/Pup launches are guarded by `only_when_no_live_lead`: if a project
has a live Lead Alpha seat, WolfeDen returns `403 live_lead_seat_exists`; direct wake is permitted only
when that project's Lead Alpha seat is offline (and is audited in `bridge-log.jsonl` as
`den_direct_wake`). Project Alphas escalate cross-project blockers or Tier-2 permission prompts upward
via the reserved **`#den`** Bridge target.

**Cross-project Tier-2 permission solver.** When a Project Alpha (or its Betas/Pups) hits a routine
**Tier-2** permission prompt, rule gap, or safe extra-directory need on a non-`human_only` project, the
Den Lead can inspect `GET /api/approvals` and resolve it without interrupting the Human CEO — while
**Tier-3 Human-Only guardrails** (secrets/credentials, safety checks, destructive/external commands,
`human_only` projects, and Model Stack switches) stay strictly CEO-only (`403 human_approval_required`).

**Skip-level privacy.** Just as Alphas never peek into private Human ↔ Beta skip-levels, the Den Lead
never peeks into private Human ↔ Project Alpha skip-levels unless invited.

**Use it when:**
- two or more independent repositories / Project Packs are active in parallel;
- cross-project dependencies or Tier-2 Alpha permission deadlocks keep pulling the Human CEO back in;
- you want a dedicated Project Lead Alpha for each repo (including `wolfepack` itself) without one
  Alpha dual-hatting repo execution and portfolio coordination.

**Setup:**
1. Configure Den Lead in WolfeDen **Settings → Den Lead** (or `PATCH /api/den-lead`) with an Alpha
   persona, live thread or auto-launch seat, and model stack;
2. Ensure each active repo has its own Project Pack and Lead Alpha seat;
3. Use `#<slug>` for Den Lead → Project Alpha steering and `#den` for Project Alpha → Den Lead
   escalations (`skills/project-bridge/SKILL.md`).

**Rituals:**
- unified cross-project status & burn/health rollup for the Human CEO;
- clearing cross-project Tier-2 approval queues (`GET /api/approvals`) so Project Alphas stay unblocked;
- sequencing cross-repo contract changes through `#<slug>` Bridge memos and dispatches.

## When to move up, and down

- **Individual Contributor to Pack Lead:** the Ready list grows faster than one stream can drain it,
  or you're waiting on CI or reviews while independent work sits idle.
- **Pack Lead to Director:**
  - Alpha's context is dominated by handoffs rather than decisions;
  - more than about 4 cards are in flight at once;
  - two streams keep touching the same files;
  - the human asks for per-team visibility.
- **Director to Den Lead:**
  - multiple independent Project Packs are active in parallel;
  - cross-project dependencies, quota balancing, or Tier-2 Alpha permission blocks need a portfolio-level
    coordinator above individual Project Alphas.
- **Moving back down:** a team's work is finished (hold its wrap party, below, then archive its Beta and keep its
  board for history); the budget tightens; or most remaining work touches one area (merge the teams).
  Structure should follow the work.

## Forming and dissolving teams

**Forming.** Alpha names the team *and* its Beta agent (a human name matching the team's
theme), creates the label and the board, sets the cycle's OKRs, and starts the Beta in its
**own session**: a one-click "spin-off" task whose prompt is the full Beta brief. A Beta agent
in its own session keeps Alpha's context small, and lets the human hold skip-level
one-on-ones with it.

Forming a team needs no permission slip: Alpha checks idle Betas first (`GET
http://127.0.0.1:4100/api/sessions`), and if none is free, spawns another
(`POST http://127.0.0.1:4100/api/runs/launch` with `"tier": "beta"`, `"parent_id": "<thread-id>"`)
on its own authority whenever parallel streams or splitting the workload speeds delivery.

**Skip-levels are confidential.** Alpha never reads or searches a Beta's conversations
with the human, and Betas don't relay them. Transcripts are files on the machine, so this is
a rule the agents keep, not a technical seal; say so to the human.

**Dissolving: the wrap party 🍾.** When a team's work is done, celebrate it before archiving:
1. the Beta sends a final report: PRs merged, OKR scores, wall time, cost, defects caught, and
   one lesson;
2. Alpha posts a "🍾 Wrap party: Team <Name>" card in Done on the company board: a
   highlights reel (the biggest wins by PR title, the best save, the numbers) and a thank-you to the
   Beta by name;
3. the lesson goes into `knowledge/`;
4. the human's next morning report opens with a short shout-out;
5. the team board is renamed "(alumni)" and kept, never deleted, and so is its label.

Teams that ship deserve a send-off; it also makes the record of what each team achieved easy to find.
