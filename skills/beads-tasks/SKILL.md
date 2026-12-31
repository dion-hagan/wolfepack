---
name: beads-tasks
description: >-
  Track, claim, link, and close multi-step work in Beads (`bd`) and WolfeDen's
  Visual Tasks & Health Cockpit (`/api/beads`, `/api/cockpit/health`). Use on
  every multi-step task, feature, bugfix, or dependency-ordered backlog item.
---

# Beads Tasks & Health Cockpit (`beads-tasks`)

Beads is the git-native task DAG behind every multi-step WolfePack task. WolfeDen's
Visual Tasks & Health Cockpit layers live session, PR, and approval telemetry on top,
so Alphas, Betas, and the human owner see one picture of what is claimed, blocked,
in review, and ready.

Skip Beads for tiny one-line fixes or read-only Q&A — file a bead for every
multi-step task, feature, bugfix, or dependency-ordered backlog item.

## Two-layer model

1. **Git-native DAG (source of truth):** tasks and real dependency edges live in the
   project repo's `.beads/` directory and are managed with the `bd` CLI. They commit,
   branch, and merge like code.
2. **WolfeDen sidecar (live overlay):** a per-project `beads-links.json` (in the
   WolfeDen projects state dir) overlays live Beta/Pup thread IDs, branches, PR
   numbers, and CI status onto beads. It never pollutes git history and dies with
   the session.

## Status lifecycle

`open -> in_progress -> blocked -> closed`

| Status | Meaning |
| --- | --- |
| `open` | Filed, unclaimed — available for anyone to pick up |
| `in_progress` | Claimed; work is actively underway |
| `blocked` | Waiting on a dependency or a human decision — the note says which |
| `closed` | Done (merged/shipped); the close reason records the PR or outcome |

- **Priority:** `0`..`4` (or `P0`..`P4`; WolfeDen's HTTP API accepts `P0`..`P4` case-insensitively).
- **Labels:** free-form tags such as `bug`, `feature`, `tech-debt`, `docs`, `ops`,
  `needs-decision` (comma-separated list).
- Never leave a stalled bead silent: set `blocked` with a one-line note naming the
  dependency or the question waiting on a human.

## Canonical Bead Display Naming

The bead `id` (for example `wp-3mv`) stays the canonical machine identifier: use it in
`bd` CLI commands, API routes, `Bead: <id>` lines in PR bodies, and git branch names.
WolfeDen never rewrites or replaces it.

Enriched bead rows (`GET /api/beads?...&enriched=1`, `GET /api/beads/<bead_id>`, and
the epic/cockpit views) also carry display fields for humans:

| Field | Meaning |
| --- | --- |
| `short_uuid` | The id suffix after the first hyphen: `wp-3mv` -> `3mv`, `wp-7q0.1` -> `7q0.1` |
| `epic_id` | Parent Epic id, or `null` when the bead is standalone |
| `epic_name` | Resolved title of the parent Epic with any leading `Initiative:` prefix stripped (`""` when standalone) |
| `display_name` | `"<Epic Name> / <Task Name> · <short_uuid>"` when attached to an Epic, else `"<Task Name> · <short_uuid>"` |

## `bd` CLI quick commands

Run inside the project repo whose `.beads/` DAG you mean:

```bash
bd ready --json                                    # only unblocked tasks ready to claim
bd list --json                                     # all beads (add --status open|in_progress|blocked|closed)
bd show <bead-id> --json                           # one bead with its dependencies
bd create --title "<effect in plain words>" \
  --description "<what + done when>" \
  --priority 1 --labels feature --json
bd update <bead-id> --status in_progress --assignee "<agent>" --notes "<branch/context>" --json
bd update <bead-id> --status blocked --notes "<question or blocker>" --json  # add --force if overwriting existing notes
bd dep add <bead-id> <depends-on-id> --json        # <bead-id> waits on <depends-on-id>
bd dep remove <bead-id> <depends-on-id> --json
bd close <bead-id> --reason "Merged PR #N (<sha>)" --json
```

## WolfeDen HTTP APIs (`http://127.0.0.1:4100`)

Use these from sessions that cannot shell into the repo. Every route takes a
`project_id` (query param or JSON body) and degrades gracefully when `bd` is absent.

| Route | Use |
| --- | --- |
| `GET /api/beads/status` | `bd` CLI availability, path, version, install hint |
| `GET /api/beads?project_id=<id>&ready=1&enriched=1` | List beads. Filters: `ready`, `status`, `assignee`, `label`, `epic_id`, `initiative`, `pack_id`, `limit`; `enriched=1` adds live thread/PR links and the canonical display fields |
| `GET /api/beads/<bead_id>?project_id=<id>` | One bead with its WolfeDen thread & PR links |
| `POST /api/beads` | Create: `project_id`, `title`, `description`, `priority`, `labels`, `deps`, `issue_type`, `assignee`, `parent` (Epic id; `parent_id`/`epic_id` also accepted) |
| `PATCH /api/beads/<bead_id>` | Update: `status`, `assignee`, `notes`, `priority`, `title`, `description`, `add_labels`, `remove_labels`, `parent` (re-parent to an Epic) |
| `POST /api/beads/<bead_id>/claim` | Atomic Pack + assignee claim (`thread_id`, `assignee`, `pack_id`, `force`); moves the bead to `in_progress`; 409 with `claimed_by` on collision |
| `POST /api/beads/<bead_id>/close` | Close with optional `reason` |
| `POST /api/beads/<bead_id>/deps` | Add dependency: `depends_on_id`, optional `dep_type` |
| `DELETE /api/beads/<bead_id>/deps/<depends_on_id>?project_id=<id>` | Remove a dependency |
| `POST /api/beads/<bead_id>/links` | Link an active Beta/Pup `thread_id` (`role`, `set_active_beta`) and/or a PR (`pr_number`, `pr_url`, `branch`, `pr_repo`, `ci_status`) |
| `DELETE /api/beads/<bead_id>/links/threads/<thread_id>?project_id=<id>` | Unlink a thread |
| `POST /api/beads/sync-prs` | Auto-link open/merged PRs citing `Bead: <id>` (plus known-id branch/title/body mentions); returns `prs_scanned`, `linked_count`, `links` |
| `GET /api/cockpit/health?project_id=<id>` | Unified snapshot: `dag`, `pack`, `pr_ci`, `pending_approvals`, `workload_guard`, `health.status` |

## Initiatives (Epics) Upkeep

Initiatives are `issue_type="epic"` Beads titled `Initiative: <Name>` (with label
`initiative`) that group related tasks into coherent streams so WolfeDen's cockpit
rollups, canonical display names (`<Epic> / <Task> · <short_uuid>`), and Initiative
ETAs stay accurate.

1. **No orphaned Beads:** Before creating any Bead, check existing Initiatives with
   `bd list --type epic --all --json` (or `GET /api/beads?project_id=<id>&enriched=1`)
   and attach the new Bead via `--parent <epic-id>` (CLI) or `"parent": "<epic-id>"`
   (HTTP API). If the work starts a genuinely new multi-Bead stream, create an
   `issue_type="epic"` Initiative first (`title: "Initiative: <Name>"`,
   `labels: ["initiative", ...]`) and attach children to it.
2. **Re-parenting existing Beads:** `bd update` has no `--parent` flag; attach an
   existing Bead with `bd dep add <bead-id> <epic-id> --type parent-child` (or
   `PATCH /api/beads/<bead-id>` with `{"parent": "<epic-id>"}`).
3. **Keep Initiative status synced with children:** Move an Initiative to
   `in_progress` when its first child starts, **close it** when its last open child
   closes, and reopen it (`in_progress` / `open`) if a follow-up bug or phase is
   attached later.
4. **Audit during every Alpha drain pass:** Before going idle, check for orphaned
   Beads (`epic_id == null` on non-epics) and stale Initiatives whose status disagrees
   with their children, and reconcile them on the spot.

## Mandatory Duplicate-Bead Pre-Check (Before Filing P0 / P1 Bugs)

Parallel Alphas, Betas, and incident responders often spot the same regression at the
same time. **Before filing ANY P0 or P1 bug Bead** (`bd create` or `POST /api/beads`),
you MUST inspect active Beads first:

```bash
bd list --status open,in_progress --json
```

(Or over HTTP: `GET /api/beads?project_id=<id>&status=open` and `status=in_progress`.)

1. **Scan for matching symptoms:** compare titles, error signatures, routes, and
   affected files against every active `open` and `in_progress` Bead.
2. **Never file a duplicate:** if an active Bead already tracks the bug, do **not**
   call `bd create`. Instead, append your repro details or evidence to the existing
   Bead (`bd update <existing-id> --notes "..."` or `PATCH /api/beads/<existing-id>`)
   and link your thread (`POST /api/beads/<existing-id>/links`).
3. **Create only when genuinely distinct:** once confirmed absent from `open` and
   `in_progress`, create the Bead with `--parent <epic-id>` (matching Initiative) and
   descriptive symptom keywords so subsequent agents find it on their pre-check.

## Standard Alpha & Beta workflow

1. **Check ready work** — `bd ready --json` or
   `GET /api/beads?project_id=<id>&ready=1&enriched=1`.
2. **Duplicate pre-check, then claim or create (with Initiative)** — before filing any
   P0/P1 bug Bead, run `bd list --status open,in_progress --json` to confirm no active
   Bead already tracks it; attach every new Bead to its matching Initiative
   (`--parent <epic-id>` / `"parent"`), move the bead `open -> in_progress`
   (`bd update` / `PATCH /api/beads/<id>`), ensure the parent Initiative is
   `in_progress`, and link your thread, branch, and later PR
   (`POST /api/beads/<id>/links`).
3. **Encode real dependencies** — `bd dep add <bead-id> <depends-on-id>` for true
   ordering; set `blocked` with a one-line note when waiting on a dependency or a
   human decision.
4. **Reference the bead in the PR** — put `Bead: <bead-id>` in the PR body and link
   the PR via `POST /api/beads/<id>/links` (`pr_number`, `pr_url`, `branch`,
   `ci_status`).
5. **Close on merge & sync Initiative** — `bd close <bead-id> --reason "Merged PR #N (<sha>)"`
   (or `POST /api/beads/<id>/close`), close the parent Initiative too if no open
   children remain, re-check `bd ready --json` for newly unblocked work, and refresh
   your sidebar preview:
   `python <wolfepack-path>/scripts/set-preview.py --kind done "Done: ..."`.

## P2 Anti-Starvation & Fair Drain

Strict `P0 -> P1 -> P2` queues starve P2 work whenever active P1s keep spawning new P1
follow-ups. Alphas prevent P2 purgatory with three lightweight guardrails:

1. **3:1 Weighted Fair Drain (P0 always preempts):** P0s interrupt immediately. Otherwise,
   after roughly every 3 completed P1s on a project, schedule the oldest/highest-impact
   ready P2 — or batch 2–3 related small P2s into one `$0 local-basalt` polish sweep —
   instead of waiting for P1 to hit zero.
2. **48h P2 Aging + Active P1 WIP Cap (`<=8`/project):** During drain passes and `/triage`,
   any ready unblocked P2 untouched for `>48h` gets an explicit **Up-or-Out** call
   (promote to P1, batch into a polish sweep, or defer to P3). Keep active non-blocked P1s
   at or below `~6–8` per project so P1 stays a real priority tier.
3. **No Unmounted Assignees:** Never leave open/ready Beads assigned to a handle that is
   not a mounted Lead or `domain_alphas` seat on the project's active Pack — clear
   unmounted assignees and route by labels (`ui`, `ux`, `polish`, `docs`) instead.

## Pups & graceful degradation

- **Pups stay on code.** Isolated Pups (`howl run` / `delegate-worker`) focus on
  implementation and tests and do not mutate bead status or task links; Alphas and
  Betas own the `bd` lifecycle and link updates for their card.
- **No `bd` installed yet?** `GET /api/beads/status` reports `available: false` plus
  an install hint. WolfeDen then degrades gracefully: the cockpit still surfaces live
  pack, PR/CI, and approval telemetry, and bead routes return clear errors instead of
  crashing.

## PACK-SITREP Description Format & Bead Show Page

WolfeDen's **Bead Show Page** (`#beadShowView`, deep link `#bead=<bead-id>`) opens when
you click a bead card or a DAG row in the Tasks cockpit. It renders the bead's
description as a **PACK-SITREP** dossier, plus dependency chips (Blocked By / Unblocks),
a timeline with notes, and a sticky fleet rail: LOGSTAT spend and tokens, the local-vs-
cloud split, Basalt slots, pups running/completed, cycle time, thread jump buttons, and
the branch + PR + CI card.

### The four-section description template

File bead descriptions with these exact `###` headings so the show page can parse them.
The **Insert SITREP Template** button in the New/Edit Bead modal appends the template to
the description (and fills an empty description outright):

| Heading | Contents |
| --- | --- |
| `### 1. MISSION` | One line: the effect this bead delivers, in plain words |
| `### 2. ACCEPTANCE` | One `- [ ]` checklist line per checkable outcome |
| `### 3. FLEET & SCOPE` | `Agent: <session title>`, files touched, what stays out of scope |
| `### 4. RISKS & BLOCKERS` | The risk or blocker and what unblocks it, or `None.` |

Acceptance `- [ ]` / `- [x]` boxes are **interactive on the show page**: ticking one
persists immediately through `PATCH /api/beads/<bead_id>` with
`{ "project_id", "description" }` (the full description with only that box flipped);
the progress bar updates optimistically and rolls back on failure. Agents should update
boxes the same way instead of rewriting the description wholesale. Descriptions without
the headings still render as a legacy card, and their checkboxes stay interactive.

### Enriched single-bead reads

`GET /api/beads/<bead_id>?project_id=<id>` returns the bead plus two optional blocks
that feed the show page (both are zero-LLM rollups; the UI degrades to placeholders
when they are missing):

- `dependents[]` — beads this one unblocks, rendered as clickable chips beside the
  Blocked By list (which comes from `dependencies`, minus parent-child edges).
- `wolfeden.logstat` — fleet telemetry for the bead's threads: spend and total tokens,
  local vs cloud percent, Basalt slots used/cap, pups running and completed, cycle
  time, and estimated-vs-actual calibration.

The show page never rewrites a bead's id, title, or `Bead: <id>` conventions; it is
read-mostly and only mutates the description checkbox boxes (or status via Close /
Reopen) as above.

## Bead Document Attachments (Mandatory) & Progression Story (`scripts/bead-attach.py`)

Every Bead MUST carry its important `.html` and `.md` context documents (reports, design
docs, specs, audits, mockups, retros, and major updates) in the per-project sidecar
store so opening the Bead in `#beadShowView` lists every deliverable in its
**Attachment Gallery** and **Progression Story** (`wolfeden.story[]`, interleaved with
status, notes, and PR/CI events) with one-click **full-screen preview**.

### What belongs attached vs. excluded

- **Attach (required):** important `.html` and `.md` deliverables — reports, design
  docs, specs, audits, mockups, retros, and major updates — plus curated HTML cards
  tagged `html report`, `html update`, `html spec`, `html summary`, `html mockup`,
  `html design`, or `html audit`. Screenshots, diffs, and diagrams are also supported.
- **Exclude:** routine status cards, Pulse checkpoint cards, and plain untagged
  ` ```html ` rollups or routine summaries.
- **Delegation rule:** Alphas and Betas include this attachment requirement in every
  Beta, Pup, and reviewer assignment and resume brief (Pups report doc paths clearly
  in their completion summary; Alphas/Betas run `bead-attach.py`).

### Attach, list, and zero-token backfill

```bash
# List a bead's attachments (id, kind, stage, title, mime, size, storage mode)
python <wolfepack-path>/scripts/bead-attach.py --list wp-ew5.3

# Attach a workspace file as a pointer (fence-checked server-side on every read)
python <wolfepack-path>/scripts/bead-attach.py --bead wp-ew5.3 --file mockups/layout.html --kind mockup --stage design

# Attach file bytes or inline text as a durable snapshot
python <wolfepack-path>/scripts/bead-attach.py --bead wp-ew5.3 --inline-file shot.png --kind screenshot --stage verification
python <wolfepack-path>/scripts/bead-attach.py --bead wp-ew5.3 --content '<!doctype html>...' --kind design --title 'Spec v2' --dedupe

# Zero-token discovery & backfill of referenced .html/.md docs (always --dry-run first)
python <wolfepack-path>/scripts/bead-attach.py --scan-refs --dry-run
python <wolfepack-path>/scripts/bead-attach.py --scan-refs --bead wp-ew5.3
```

- **Pointer vs. snapshot:** `--file` stores a live workspace **pointer** (fence-checked
  server-side on every read; deleting the attachment never touches the file on disk).
  `--inline-file` and `--content` store a durable **snapshot** (base64/text bytes,
  deduplicated with `--dedupe` on sha256 match).
- **`--scan-refs` backfill:** use `--scan-refs` for zero-token discovery/backfill of
  referenced docs; always preview with `--dry-run` before attaching.
- Env (CLI flags override): `WOLFEDEN_URL`, `WOLFEDEN_THREAD_TOKEN` (Bearer — never
  printed), `WOLFEDEN_PROJECT_ID`, `WOLFEDEN_THREAD_ID`.
- `--kind`: `mockup|design|report|screenshot|diff|diagram|other` (server default `doc`);
  `--stage`: `scoping|design|build|review|verification|closed` (server default `build`).
- `--title` is derived from the file name when omitted (required with `--content`);
  `--dedupe` returns the existing attachment on a sha256 hit; `--json` / `--dry-run`
  for scripts and previews. Exit codes: `0` ok · `2` usage · `1` HTTP/network.
- REST equivalents: `GET|POST /api/beads/<id>/attachments`,
  `GET /api/beads/<id>/attachments/<att_id>/content` (HTML/SVG served with
  `Content-Security-Policy: sandbox`), `DELETE /api/beads/<id>/attachments/<att_id>`
  (never touches a pointer's workspace file).

### Viewing attached docs full-screen (`#beadShowView`)

Open any Bead (`#bead=<bead-id>` or click a card/row in the Tasks cockpit) to inspect
its **Attachment Gallery** and **Progression Story** timeline inside `#beadShowView`,
where HTML/SVG reports, specs, mockups, and Markdown docs open in one-click full-screen
preview.

**Curated deliverable auto-capture.** Fenced blocks tagged `html mockup`,
`html design` or `html audit` (case-insensitive) in thread output are currently
auto-captured onto the bead as sha256-deduped `text/html` snapshots by
`beads_attachments.capture_curated_deliverables_from_text` (kinds mockup/design/report,
`source.origin="auto_capture"`). Attach other curated deliverables (`html report`,
`html update`, `html spec`, `html summary`, and `.md` docs) explicitly with
`scripts/bead-attach.py`. Plain ` ```html ` status rollups, Pulse cards and routine
summaries are **never** auto-captured — the curation rule keeps the Visual Output Inbox
and the Bead story high-signal (see `skills/wolfeden-cards-and-fleet/SKILL.md`).
