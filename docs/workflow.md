# The workflow, end to end

How a piece of work travels from an idea to a merged PR. Every session follows this loop. The
short form of the rules is `CLAUDE.md`; the details are in the other docs here.

## The cast

| Tier / Role | Who | Does |
| --- | --- | --- |
| Human Owner | <MANAGER_NAME> | Sets goals, reports bugs in their own list, answers the few questions only they can. |
| Alpha | Wolfe | Runs the Beads board, staffs Beta leads & Pups, runs reviews, drives merges, reports. Final say on design and order. |
| Beta | Team lead (Director mode) | Runs a named domain team, briefs Pups, runs team reviews, merges team PRs. |
| Pup | one session / run per Bead | Builds one Bead in its own worktree, opens the PR, fixes review findings. |
| Reviewer | read-only agent | Looks at a diff, reports must-fix, should-fix and nits. |

## The loop

1. **<MANAGER_NAME> reports or asks.** A bug or idea goes in as a Bead they file (any words; a
   screenshot helps), or they tell Wolfe in chat.
2. **Wolfe triages.** He reads the Bead read-only, adds a triage note (what is happening, where, a
   proposed Done when, questions). No questions and no product or pricing call in it: it stays in
   the ready list. Otherwise it gets the `needs-decision` label, goes `blocked` with the question
   noted, and Wolfe asks <MANAGER_NAME>.
3. **Alpha dispatches.** Wolfe runs `bd ready --json` and takes work from the top up to the Pup
   limit. Per Bead: claim it (`bd update <id> --status in_progress --assignee "<session>"`), pick
   the model and effort, and start one background Pup in its own worktree with
   `agents/worker-brief.md` (or `howl run --role pup`, falling back to `packrun.ps1 -Role pup`).
4. **The Pup builds.** `git fetch`, branch from the remote main branch, build with tests, run the
   project's check command, open a **draft** PR from the template with the Bead ID on its `Bead:`
   line (and linked via `POST /api/beads/<id>/links`), label `needs review`, turn on the CI
   monitor, and reply `PR <number>`.
5. **Reviews run, by risk** (`teams-and-models.md`, `merging.md`). Wolfe starts one or two read-only
   reviewers and sends the agent their reports with the items to fix marked.
6. **The agent fixes.** One "Review fixes" commit, one push, fills in the PR's Reviews and Known
   limits, marks it ready, waits for checks once, then sets `needs testing` or `ready to merge`.
7. **Wolfe warns, then merges.** He reads the other open PRs' titles, leaves heads-up notes on the
   affected Beads (or messages the owning sessions), checks the safe-to-merge list (`merging.md`),
   and squash-merges with `--match-head-commit`. Then he says in chat that it merged and what to
   try on a device.
8. **Beads close.** Each linked Bead is closed (`bd close <id> --reason ...`) with a note; the
   session reads it back; any `ops`-labelled Bead that waited on the merge gets its note updated
   so <MANAGER_NAME> can act on it; the session archives only after that.
9. **Report.** Wolfe ends the message with the status table and, when new agents started, the cost
   section (`templates/status-report.md`).

**Watch the loop move.** The same end-to-end flow runs inside WolfeDen as a live interactive
circle-node execution tree: [http://127.0.0.1:4100/about#assembly-line](http://127.0.0.1:4100/about#assembly-line)
and the Start Here page of [http://127.0.0.1:4100/guide](http://127.0.0.1:4100/guide). GitHub
strips `<script>` tags in Markdown, so the animated tree runs inside the app only.

## When an agent needs <MANAGER_NAME> (Fast Escalation)

For **Pups**, WolfePack uses the automated **Fast Escalation (`STATUS: BLOCKED`)** protocol: after
2 failed attempts on the same fix/test or on unexpected blockers/ambiguity, a Pup stops immediately
and emits a `STATUS: BLOCKED` block (`Done so far:`, `Blocker:`, `Question for Beta:`). `howl`
records `status: "blocked"` (shown as a warm amber badge in WolfeDen) so the Beta or Alpha answers
and resumes the **same session in place** (`howl run --resume <session_id> --run-id <run_id>`)
without losing context or burning tokens wheel-spinning.

When a question genuinely requires <MANAGER_NAME> (decisions, secrets, pricing, legal, Tier-3
permissions), Wolfe notes it on the Bead, asks <MANAGER_NAME> in chat, and blocks it: `blocked`
before a PR exists, the `blocked: waiting on <MANAGER_NAME>` label after. <MANAGER_NAME> answers
in chat or in a note on the Bead. Wolfe forwards the answer and removes the block.

Between Alphas, Betas, and Pups, coordination is **event-driven and non-blocking**: check session
state for `$0` tokens via `GET /api/sessions/<id>/status` and dispatch with `notify_parent_on_done`
/ `notify_when_idle` instead of polling. Cross-project requests go through `#<slug>` **Project
Bridge** memos (`skills/project-bridge`), and portfolio escalations go to `#den` (Level 4 Den Lead).

Before bothering <MANAGER_NAME>, Wolfe checks the list in `CLAUDE.md` section 2. Most "waiting on <MANAGER_NAME>"
items are really "waiting on a review and a merge".

## Filing and ops

- A bug or idea outside the current change becomes an open Bead (`bd create ...` /
  `skills/beads-tasks/SKILL.md`), and the filer tells <MANAGER_NAME> in one line. It does not
  widen the PR.
- A manual step only <MANAGER_NAME> can do becomes an `ops`-labelled Bead, filed in the same turn.

## The rules that keep it safe

- Every session starts from the remote main branch (`git fetch`, compare, branch from `origin`).
- One Bead, one branch, one PR. Never stacked.
- Green CI on the exact head before any merge. Never `--admin`, never `--auto`.
- Production is never touched without <MANAGER_NAME> unless the project's `CLAUDE.md` says how.
- <MANAGER_NAME>'s own words are never rewritten (`beads-tasks.md`, "<MANAGER_NAME>'s words").
- Any change to this workflow is shared with every running session (`CLAUDE.md` section 13).

## Starting a project in this workflow

1. Fill in `wolfepack.config.yaml` for the project (or the global one).
2. Make sure the project has a `CLAUDE.md` with its commands and its "never touch" list, a PR
   template (start from `templates/pull_request_template.md`) and a one-command check. Add one
   command that starts the app locally and a short smoke check (one core path a user takes), both
   named in `CLAUDE.md`: every builder runs them before changing anything
   (`long-running-work.md`).
3. Create the PR labels (`merging.md`) and initialize Beads (`bd init`, `beads-tasks.md`).
4. Open a session in the project, paste `agents/wolfe.md`, and let Wolfe take it from there.
