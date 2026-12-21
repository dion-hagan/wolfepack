---
name: task-recovery
description: >-
  Inspect and operate the Zero-Drop Task Recovery watchdog: drop-health KPIs,
  dry-run and live recovery sweeps, the Drop Recovery Audit Drawer, and
  triage of [Auto-Recovered] Beads. Use when a compaction, shift rotation, or
  dropped Bridge memo may have lost work, or when an [Auto-Recovered] Bead
  appears and needs disposition.
---

# Zero-Drop Task Recovery (`task-recovery`)

WolfeDen runs a built-in **Task Recovery Watchdog** (`builtin-task-recovery`) every
15 minutes at **zero LLM tokens**. It scans Bridge logs, commitment ledgers, and
shift rotations for commitments that were dropped by a context compaction, a
`/clear`, or a shift handoff, then either resurfaces the dropped action card or
auto-files an idempotent `[Auto-Recovered]` Bead so nothing silently disappears.

Use this skill when:

- a compaction, shift rotation, or session restart may have dropped a Bridge memo,
  decision card, or commitment;
- you want the current drop-health picture (dropped in the last 24h, recovery
  rate, zero-drop streak) before or after an incident;
- an `[Auto-Recovered]` Bead appears on the board and needs triage;
- you need to trigger a recovery sweep on demand (dry-run or live).

## Inspect drop health

### CLI (no server needed)

```bash
# Human-readable report from the local drops ledger
python <wolfepack-path>/scripts/task-recovery-audit.py

# Machine-readable: one clean JSON object on stdout
python <wolfepack-path>/scripts/task-recovery-audit.py --json

# Scan first, report the delta (dry-run: zero disk writes, zero tokens)
python <wolfepack-path>/scripts/task-recovery-audit.py --scan --json

# Live sweep (persists the ledger, may auto-file [Auto-Recovered] Beads;
# pass --yes when writing default ~/.wolfepack paths locally, or prefer --url)
python <wolfepack-path>/scripts/task-recovery-audit.py --live --yes

# Narrow to one project / limit recent rows
python <wolfepack-path>/scripts/task-recovery-audit.py --project <slug-or-id> --limit 50

# Query a running WolfeDen server instead of local files
python <wolfepack-path>/scripts/task-recovery-audit.py --url http://127.0.0.1:4100 --scan
```

Flags: `--json` (clean JSON, no banner), `--scan` (run a dry-run sweep before
reporting; default mode is read-only status with no scan), `--live` (real sweep,
`dry_run=false`, implies `--scan`; requires `--yes` when writing default
`~/.wolfepack` paths locally), `--yes` / `-y` (confirm local `--live` writes to
default `~/.wolfepack` paths), `--limit N` (recent-drop rows, 1..500, default 25),
`--project <slug-or-id>` (display filter / scan scope), `--min-age-minutes FLOAT`
(override the watchdog's `min_drop_age_minutes`), `--url BASE_URL` (HTTP mode,
`http://` or `https://` without `?`/`#`), plus `--ledger/--summary/--config/--intake PATH`
explicit local-path overrides. Exit codes: `0` success, `2` bad arguments,
`1` runtime/HTTP error. An empty or missing ledger is healthy: `dropped_24h: 0`,
`recovery_rate_pct: 100.0`.

### HTTP (running WolfeDen)

| Route | Use |
| --- | --- |
| `GET /api/task-recovery/status?limit=N` | Full status snapshot: `summary` KPIs, `config`, `schedule`, `recent_drops`, `open_drops`, `orphaned_cards`, `last_run` |
| `GET /api/tasks/drops?project_id=<id>&status=open` | Raw drops ledger rows; filter by `status` (`open`/`recovering`/`recovered`), `project_id`, or project slug |
| `GET /api/cockpit/health?project_id=<id>` | Unified cockpit snapshot; the zero-drop section feeds the Zero-Drop Health KPI pill |

## Trigger a sweep

```bash
# Dry-run: reports what would happen, writes nothing
curl -s -X POST http://127.0.0.1:4100/api/task-recovery/scan \
  -H "Content-Type: application/json" \
  -d '{"dry_run": true}'

# Live sweep: persists detected drops, may auto-file [Auto-Recovered] Beads
curl -s -X POST http://127.0.0.1:4100/api/task-recovery/scan \
  -H "Content-Type: application/json" \
  -d '{"dry_run": false}'
```

`POST /api/task-recovery/scan` accepts these body keys: `dry_run`, `trigger`,
`project_id`, `thread_id`, `min_age_minutes` (0..1440). Unknown keys return
`400`. Every result carries `llm_tokens_used: 0` — the watchdog is
deterministic, stdlib-only, and never calls a model.

## Tune the watchdog

`PATCH /api/task-recovery/config` with any subset of:

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Master switch for the built-in 15-minute schedule |
| `interval_minutes` | `15` | Scan cadence |
| `cron` | `*/15 * * * *` | Explicit cron for the schedule |
| `auto_file_beads` | `true` | Auto-file `[Auto-Recovered]` Beads for unrecovered drops |
| `resurface_cards` | `true` | Resurface orphaned decision/dispatch action cards |
| `dry_run_default` | `false` | Default for scheduled sweeps |
| `min_drop_age_minutes` | `15.0` | Ignore drops newer than this (avoids racing the writer) |
| `lookback_hours` | `48.0` | How far back scans look |

## Drop Recovery Audit Drawer

In WolfeDen's cockpit, the **Zero-Drop Health KPI** pill (green/amber/red by
recovery rate and open drops) opens the **Drop Recovery Audit Drawer**: per-shift
attribution of drops and recoveries, the recent-drops list (status, cause,
project, `recovered_bead_id`, `detected_at`), orphaned cards, and a one-click
dry-run/live scan button. Use it as the first stop after any compaction or
handoff incident.

## Triage an `[Auto-Recovered]` Bead

The watchdog files Beads titled `[Auto-Recovered] <what was dropped>` carrying a
dedup marker `[recovery-key:<fingerprint>]` in the description, labelled
`auto-recovered` and `watchdog`. The fingerprint makes filing idempotent: a
recurring drop never files twice while the marker Bead is open.

When you find one:

1. **Read the marker** — the `[recovery-key:<fingerprint>]` line and the drop
   summary tell you which commitment was lost (Bridge memo `request` /
   `bug_report` / `handoff`, an unclicked decision/dispatch card, or an
   unbeaded commitment).
2. **Verify the underlying work** — check the original Bridge memo or commitment
   ledger entry (and `GET /api/tasks/drops` for its row: `drop_cause`,
   `source_shift`, `bridge_id`, `commitment_id`). Confirm it is genuinely still
   owed to the user.
3. **Attach it to the right Initiative epic** — `bd update <bead-id> ...` /
   `PATCH /api/beads/<bead_id>` with the parent epic, so cockpit rollups and
   display names stay correct.
4. **Execute or close with a reason** — claim it and do the work (`open ->
   in_progress`), or close as a duplicate of an existing Bead / no-longer-needed
   with `bd close <bead-id> --reason "..."`.
5. **Never delete the marker while the Bead is open** — the `[recovery-key:...]`
   line is the idempotency anchor. Removing it re-arms duplicate filing; if the
   Bead is closed instead, the watchdog may file again for a genuinely recurring
   drop, which is the intended behaviour.

## Zero-drop rules the watchdog enforces

- Bridge memos of kind `request`, `bug_report`, and `handoff` are commitments:
  they stay durable until Bead-ed, executed, or explicitly resolved.
- Actionable decision and dispatch cards must be clicked or expire visibly —
  never vanish silently.
- Active commitments survive compaction and shift rotation; if one is orphaned,
  the watchdog resurfaces its card or files the recovery Bead.
- Every scan is zero-token and fail-open: a missing ledger, log, or config
  degrades to a clean empty state instead of crashing the server.