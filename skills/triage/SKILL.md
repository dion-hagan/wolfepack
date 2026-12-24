---
name: triage
description: >-
  Periodic portfolio triage (/triage): audit the Beads backlog plus live sessions with
  <wolfepack-path>/scripts/triage-audit.py (P0/P1 priority inflation, zombie in_progress
  claims, broken DAG order, CLI-flag assignee typos, duplicate titles, initiative orphans),
  render a dark/light theme-safe HTML report card grouped Promote / Demote-Defer /
  Consolidate-Hygiene, ask for CEO confirmation on major strategic shifts with an
  action-card, then apply approved moves to the own project with bd (Mode 2) or bridge them
  to sovereign Project Alphas via the Bridge inbox.
roles: [den_lead, alpha]
---

# Triage (`/triage`)

Periodic portfolio triage: audit the Beads backlog and the live session roster, report a
themed report card, get <MANAGER_NAME> confirmation for strategic moves, then apply them.

The audit itself is **read-only** - `triage-audit.py` never writes. Mode 2 (Apply) changes
Beads, and only two things constrain it:

- A **Den Lead** has read visibility across sovereign projects but **never edits another
  project's Beads directly**; approved cross-project moves go through the Bridge inbox.
- **Never delete a Bead**, and never rewrite one <MANAGER_NAME> filed: consolidate means
  note the keeper, then `bd close <dup> --reason "Duplicate of ..."`. Every note an agent
  writes starts with `Claude (<session title>):`.

## When to run

| Role | Mode | Scope |
| --- | --- | --- |
| Den Lead (Sara) | Mode 1 (audit) across every sovereign project; Mode 2 bridge for approved cross-project moves | Weekly, after big merge waves, and whenever the queue bloats |
| Project Alpha | Mode 1 for its own project; Mode 2 (own Beads) for approved moves | Own project only |
| Beta / Pup | Do not run triage | Escalate findings to the Project Alpha |

## Mode 1 - Read-only Audit

### 1. Collect the audit

From the project repo root (the script runs `bd list --all --json` in the current
directory, so closed beads are included; if `bd` lives off PATH, set
`WOLFEPACK_BD_BIN`):

```bash
python <wolfepack-path>/scripts/triage-audit.py --json
```

Useful variants:

```bash
# Saved snapshots (hermetic, works offline)
python <wolfepack-path>/scripts/triage-audit.py --json --beads-file beads.json --sessions-file sessions.json

# Point at a non-default WolfeDen
python <wolfepack-path>/scripts/triage-audit.py --json --sessions-url http://127.0.0.1:4100/api/sessions
```

- `--beads-file` accepts a bare JSON list or an object carrying the list under
  `beads` / `data` / `issues` / `rows`. An explicitly passed file that is missing or
  unparseable exits `2` with a warning on stderr.
- `--sessions-file` wins over `--sessions-url`.
- **Offline fallback**: if WolfeDen is unreachable the script warns and continues with an
  empty session roster (`sessions_ok: false`); zombie detection then only flags unassigned
  `in_progress` claims. A missing `bd` degrades the same way. Exit `0` stands.
- Den Lead across projects: save a bead snapshot per project
  (`GET http://127.0.0.1:4100/api/beads?project_id=<id>&enriched=1`) and run the audit per
  project with `--beads-file` plus one shared `--sessions-file` or the default URL.
  `--json` is the machine-readable form the HTML card is built from.

### 2. The six detectors

| # | Key | Flags |
| --- | --- | --- |
| a | `priority_inflation` | P0/P1 **non-epic** beads over one third of the active (`open` + `in_progress`) backlog (epics never skew task inflation, matching (f)) |
| b | `zombie_in_progress` | `in_progress` with no assignee, or an assignee with no live session and no live linked thread |
| c | `broken_dag_order` | `in_progress` bead whose blocking dependency is still `open` / `in_progress` (`parent-child` grouping edges excluded) |
| d | `assignee_typos` | assignee starting with `-` (a `--notes` / `--json` CLI flag leaked into `bd update --assignee`); scanned on every bead |
| e | `duplicate_titles` | active beads whose normalized titles match exactly, or share >= 0.8 token Jaccard |
| f | `initiative_orphans` | non-epic active bead with no parent epic |

`moves` groups the same findings into the three report-card buckets: `promote`
(open, unblocked, non-epic, ready to claim), `demote_defer` (release zombie claims; review
inflated P1s for demotion to P2) and `consolidate_hygiene` (merges, typo fixes, re-parenting,
re-sequencing). Epics never enter the promote/demote buckets: they are containers, not work
to claim.

#### P2 Anti-Starvation Policy (apply on every `/triage` pass)

Alongside the six automated detectors, enforce the repo-global P2 anti-starvation guardrails:

- **3:1 Weighted Fair Drain (P0 preempts 100%):** When surfacing `promote` picks, weave in
  the oldest/highest-impact ready P2 (or a batch of 2–3 related small P2s for a `$0 local-basalt`
  polish sweep) after every ~3 P1s so small wins never starve behind endless P1 follow-ups.
- **48h P2 Aging (Up-or-Out) + Active P1 WIP Cap (`<=8`/project):** Flag ready unblocked P2s
  untouched `>48h` for an explicit call — **Promote to P1**, **Batch into a `$0` polish sweep**,
  or **Defer to P3** — and trim active non-blocked P1s back toward `<=8` per project when
  inflated.
- **No Unmounted Assignees:** Clear open/ready Beads assigned to handles not mounted as an
  active Lead or `domain_alphas` seat on the project's Pack, routing by labels (`ui`, `ux`,
  `polish`, `docs`) instead.

### 3. Render the HTML report card

Emit one fenced ```html``` block so WolfeDen renders it in the sandboxed iframe. Rules
(see `skills/wolfeden-cards-and-fleet/SKILL.md` for the full schema):

- Style with the injected CSS variables **only** - `var(--bg)`, `var(--surface)`,
  `var(--surface-2)`, `var(--border)`, `var(--text)`, `var(--muted)`, `var(--dim)`,
  `var(--accent)`, `var(--ok)`, `var(--warn)`, `var(--danger)`, `var(--font-sans)`,
  `var(--font-mono)`. No hard-coded colors: the card must read in both themes.
- Lead with a one-sentence summary line (Bead-First: cite Bead ids, not prose).
- Three sections in order - **Promote**, **Demote / Defer**, **Consolidate & Hygiene** -
  each with its count and one line per move: bead id in `var(--font-mono)`, detector
  evidence, suggested action.
- Flag the detector verdicts (e.g. "Priority inflation: FLAGGED, P0/P1 share 45% > 33%")
  with `var(--warn)` / `var(--danger)` when flagged, `var(--ok)` when clean.

Skeleton:

```html
<div style="font-family: var(--font-sans); color: var(--text); display: grid; gap: 10px;">
  <div style="font-size: 13px; color: var(--muted);">
    Triage 2026-12-22 - 14 beads (5 open, 4 in_progress, 2 closed), 3 live sessions.
    <span style="color: var(--warn);">Priority inflation FLAGGED: P0/P1 share 45% &gt; 33%.</span>
  </div>
  <div style="border: 1px solid var(--border); border-radius: 8px; padding: 10px; background: var(--surface);">
    <div style="font-weight: 600; color: var(--ok);">Promote (2)</div>
    <div style="font-size: 12px; margin-top: 6px; color: var(--text);">
      <code style="font-family: var(--font-mono); color: var(--accent);">wp-12a.3</code>
      ready and unblocked - claim or schedule
    </div>
  </div>
  <div style="border: 1px solid var(--border); border-radius: 8px; padding: 10px; background: var(--surface);">
    <div style="font-weight: 600; color: var(--warn);">Demote / Defer (3)</div>
    <div style="font-size: 12px; margin-top: 6px; color: var(--text);">
      <code style="font-family: var(--font-mono); color: var(--accent);">wp-09b.1</code>
      zombie claim - assignee has no live session
    </div>
  </div>
  <div style="border: 1px solid var(--border); border-radius: 8px; padding: 10px; background: var(--surface);">
    <div style="font-weight: 600; color: var(--muted);">Consolidate &amp; Hygiene (4)</div>
    <div style="font-size: 12px; margin-top: 6px; color: var(--text);">
      <code style="font-family: var(--font-mono); color: var(--accent);">wp-31c.2</code>
      duplicate title of wp-31c.1 - merge and close as duplicate
    </div>
  </div>
</div>
```

### 4. CEO confirmation for major strategic shifts

Not every move needs a card. **Minor** moves (report them in the HTML card, no action-card)
are reversible hygiene: fixing an assignee typo, re-parenting an orphan to an epic,
releasing a zombie claim, re-sequencing a DAG edge, merging a duplicate the report already
groups. **Major** moves need <MANAGER_NAME>'s confirmation via one fenced ```action-card```
block (schema: `skills/wolfeden-cards-and-fleet/SKILL.md`):

- bulk priority changes across an Initiative or milestone (e.g. demoting a wave of P1s);
- deferring or de-scoping a whole stream of work;
- consolidating or closing Beads <MANAGER_NAME> filed;
- anything that changes fleet work order, spend, or production behaviour.

Standing rule: **an unanswered action-card auto-picks its recommended option after ~10
minutes**, so every card MUST set `recommended_option_id` and a one-line `rationale` -
the auto-pick should do exactly what you would have recommended. A single-bead move may
carry an allowlisted `api_action` (e.g. `PATCH /api/beads/<id>`) so the button applies it
on confirmation.

## Mode 2 - Apply

### Own project (Project Alpha): `bd` recipes

Release a zombie claim (return it to `blocked`, not `open`, when work resumes only via
a woken worker; use `open` when it is genuinely claimable):

```bash
bd update <id> --status blocked --notes "Claude (<session title>): releasing stale in_progress claim, assignee has no live session (triage)" --json
```

Demote an inflated P1 after confirmation:

```bash
bd update <id> --priority 2 --notes "Claude (<session title>): demoted P1 -> P2, not gating this milestone (triage, per <MANAGER_NAME> confirmation)" --json
```

Fix a CLI-flag assignee typo:

```bash
bd update <id> --assignee "<real session title>" --notes "Claude (<session title>): assignee was '<flag>', corrected (triage)" --json
```

Re-parent an initiative orphan:

```bash
bd dep add <bead-id> <epic-id> --type parent-child --json
```

Consolidate duplicates - never delete, note the keeper, close the duplicate:

```bash
bd update <keeper-id> --notes "Claude (<session title>): duplicate <dup-id> consolidated here (triage)" --json
bd close <dup-id> --reason "Duplicate of <keeper-id> (triage consolidation)" --json
```

If the duplicate is <MANAGER_NAME>'s, do not close it: add a note beside it, quote their
title verbatim, and leave it to them.

### Sovereign projects (Den Lead): Bridge inbox

The Den Lead never runs `bd` against another project. Approved cross-project moves are
bridged to that project's Alpha:

Write the JSON payload to a scratch file (named by your branch slug), then post it:

```bash
curl.exe -s -X POST http://127.0.0.1:4100/api/projects/<slug>/bridge/inbox -H "Content-Type: application/json" --data-binary @triage-inbox-payload.json
```

Payload shape:

```json
{
  "kind": "request",
  "priority": "normal",
  "subject": "Triage: consolidate 2 duplicate beads",
  "body": "Audit flags: <bead-id> duplicates <bead-id> (same normalized title). Suggested: note the keeper, close the duplicate with reason 'Duplicate of <keeper> (triage)'. Reply via bridge when applied.",
  "refs": ["<bead-id>", "<bead-id>"]
}
```

`--data-binary @file` keeps long bodies and shell quoting out of the command line
(the Windows `curl` alias is PowerShell's `Invoke-WebRequest`; call `curl.exe` explicitly).

- `subject` <= 120 chars, `body` <= 4000 chars, `refs` = the Bead ids.
- `kind`: `question` | `bug_report` | `request` | `handoff` | `fyi`; `priority`:
  `low` | `normal` | `high` | `urgent`.
- The inbox is zero-wake by default (the Alpha reads it on its next turn); reserve
  dispatch for `urgent` items only.
- The target Alpha applies the moves with its own `bd` and replies on the bridge; track
  the reply rather than re-sending.

## Cadence & log

- The audit writes nothing. Run it weekly, after big merge waves, and when the queue
  bloats (the Portfolio Triage standing rule: Sara runs `/triage` periodically).
- After applying, re-run the audit and confirm the findings cleared; move the Beads you
  touched to their new statuses (`blocked` after a released claim, etc.) so the board and
  the audit agree.
- Systemic findings (zombie claims keep reappearing, inflation returns every week) go on a
  `tech-debt` Bead, not just this run's report card.