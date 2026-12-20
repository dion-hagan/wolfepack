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

## Standard Alpha & Beta workflow

1. **Check ready work** — `bd ready --json` or
   `GET /api/beads?project_id=<id>&ready=1&enriched=1`.
2. **Claim or create** — move the bead `open -> in_progress` (`bd update` /
   `PATCH /api/beads/<id>`) and link your thread, branch, and later PR
   (`POST /api/beads/<id>/links`).
3. **Encode real dependencies** — `bd dep add <bead-id> <depends-on-id>` for true
   ordering; set `blocked` with a one-line note when waiting on a dependency or a
   human decision.
4. **Reference the bead in the PR** — put `Bead: <bead-id>` in the PR body and link
   the PR via `POST /api/beads/<id>/links` (`pr_number`, `pr_url`, `branch`,
   `ci_status`).
5. **Close on merge** — `bd close <bead-id> --reason "Merged PR #N (<sha>)"` (or
   `POST /api/beads/<id>/close`), re-check `bd ready --json` for newly unblocked
   work, and refresh your sidebar preview:
   `python <wolfepack-path>/scripts/set-preview.py --kind done "Done: ..."`.

## Pups & graceful degradation

- **Pups stay on code.** Isolated Pups (`howl run` / `delegate-worker`) focus on
  implementation and tests and do not mutate bead status or task links; Alphas and
  Betas own the `bd` lifecycle and link updates for their card.
- **No `bd` installed yet?** `GET /api/beads/status` reports `available: false` plus
  an install hint. WolfeDen then degrades gracefully: the cockpit still surfaces live
  pack, PR/CI, and approval telemetry, and bead routes return clear errors instead of
  crashing.
