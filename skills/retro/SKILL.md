---
name: retro
description: >-
  Run the WolfePack harness engineering retrospective (`/retro`): audit local-basalt /
  Pup / Reviewer harness telemetry with `scripts/retro-audit.py`, inspect the qualitative
  evidence for every failed or high-friction run, classify each slip into the 5-bucket
  failure taxonomy, score production app pack readiness across 5 task classes, and convert the
  top systemic findings into concrete harness engineering fixes with verification criteria.
  Invoke after a milestone, a release round, or a cohort of Pup runs; the Alpha (Wolfe) or a
  Den Lead runs it and files the dated report under `docs/retros/`.
roles: [den_lead, alpha]
---

# /retro — Harness Engineering Retrospective

Use this skill to turn Pup/Reviewer run telemetry into harness improvements. The audit
script is **stdlib-only** (no pip install) and reads `<run_id>.meta.json` +
`<run_id>.events.jsonl` pairs from the runs directory (`packages/packrun/runs` by
default; override with `--runs-dir`).

## North Star

Iteratively engineer the WolfePack harness **bit by bit** until `local-basalt`
(`basalt/qwen4-35b-a3b`, local RTX GPU, $0) reliably executes tightly-scoped Pup tasks at
high quality for the upcoming **AcmeApp packs** — and keep cloud Pups lean and efficient.
Every retro must end in at least one concrete harness change that moves `local-basalt` up
a readiness class or cuts cloud Pup spend.

## When to run

- After a milestone, a release round, or a cohort of ~5+ Pup/Reviewer runs.
- Right after a `local-basalt` run fails, blocks, or burns its turn budget unexpectedly.
- Before opening a new AcmeApp pack task class to local Pups.

## Step 1 — Collect quantitative telemetry

```bash
python <wolfepack-path>/scripts/retro-audit.py --since 24h --markdown
```

Useful filter variants:

```bash
# Narrow to the local cohort
python <wolfepack-path>/scripts/retro-audit.py --since 12h --model local-basalt

# One Beta's whole Pup family
python <wolfepack-path>/scripts/retro-audit.py --parent <run-id>

# Roles and windows
python <wolfepack-path>/scripts/retro-audit.py --since 7d --role pup,reviewer
python <wolfepack-path>/scripts/retro-audit.py --since 2026-12-01T00:00:00Z --until 2026-12-15T00:00:00Z

# Machine-readable, for cohort comparisons and diffing against the last retro
python <wolfepack-path>/scripts/retro-audit.py --since 7d --json
```

Time specs accept relative values (`30m`, `6h`, `24h`, `7d`, `2w`) or ISO-8601 timestamps;
`--since` / `--until` are inclusive.

**Benchmark deltas.** Milestone and release-round retros should ingest the pre-release
benchmark gate alongside the Pup telemetry: see `docs/benchmarks/README.md` and run
`python <wolfepack-path>/scripts/benchmark.py --suite coder-eval` (scorecards land in
`benchmarks/results/`, baselines in `benchmarks/baselines/`) to compare capability trends
against the stored baseline.

**Metrics to read, in order:**

1. **Status mix** — completion / partial / blocked / stopped / error rates.
2. **Median & p90 turns**, wall time (duration), output tokens.
3. **`effective_tok_s`** (output tokens ÷ duration) — local throughput health.
4. **`max_context_pct`** — peak context-window usage; above ~50% is high friction.
5. **Tool error rate**, **`edit_retries`**, **`read_bloat_count`** (full-file Reads over
   300 lines / 15 KB).
6. **`pre-source-index` vs `post-source-index` cohort comparison** — the effect of
   `source-index` / `codeexec` discipline on turns, tok/s, ctx % and edit retries.
7. **Cost** — actual spend for local runs should read **$0.00**; report the avoided
   API-equivalent spend next to it.

## Step 2 — Inspect qualitative evidence

For **every** run that ended `partial`, `blocked`, `error`/`failed`, or high-turn
(>45 turns, i.e. hit the `--max-turns` budget) — plus Reviewer Pup findings and any Beta
rework commits on top of a Pup's branch:

1. Read the run's **`blocker_summary`** and its **top error signatures** from the audit's
   "Flagged / high-friction runs" section.
2. If the summary is not enough, tail the run's **`.events.jsonl`** (last ~200 lines; the
   `result` events carry the true turns/tokens).
3. Read the run's **git diff** and the **rework commits** the Beta had to make.
4. Check **Bash discipline**: one command per invocation (no `&&`/`;` chaining), scratch
   scripts written to `.wolfepack-tmp/` inside the worktree, and `source-index.py` run
   before Reading any Python file over 400 lines.

## Step 3 — Classify every slip into the failure taxonomy

Assign each failure or high-friction slip **exactly one primary bucket**. The audit's
`candidate_buckets` are triage hints, not verdicts — confirm or reassign them by reading
the evidence from Step 2:

1. **Brief ambiguity** — the brief lacked file paths or line anchors, acceptance criteria
   were vague, or scope spanned more than 3 files/subsystems. *(Audit hint:
   `brief_or_capability` with no other bucket firing.)*
2. **Context / file bloat** — reading whole multi-thousand-line files instead of
   `source-index`/`codeexec`; pushing peak context past 40–60%. *(Audit hint:
   `context_bloat`, high `read_bloat_count`, `max_context_pct > 50`.)*
3. **Edit / diff friction** — stale line numbers, `Edit` exact-match failures, CRLF/BOM
   issues, multi-hunk drift. *(Audit hint: `edit_friction`, `edit_retries >= 2`.)*
4. **Test / verification loop friction** — missing tool/shell permissions, running the
   full suite when a targeted unit test would do, PowerShell quoting traps. *(Audit hint:
   `test_loop_friction`, ≥4 Bash/PowerShell errors, or a blocked status mentioning
   test/permission keywords.)*
5. **Model capability boundary** — genuine reasoning/architecture slips that persist even
   with a clean brief, lean context, and clean tools. *(Audit hint:
   `turn_budget_exhaustion`, or `brief_or_capability` after ruling out buckets 1–4.)*

## Step 4 — Score AcmeApp pack readiness

Rate `local-basalt` (`basalt/qwen4-35b-a3b`) per task class:

- **Ready** — hand it to a local Pup unsupervised; expect a clean `done`.
- **Trial** — usable with a cloud builder paired in, or with expected Beta rework.
- **Not Yet** — keep on cloud Pups until the harness fixes land.

Trend compares against the previous retro: `↑` / `→` / `↓`.

| # | Task class | Rating | Trend | Evidence (runs, metrics) |
| --- | --- | --- | --- | --- |
| 1 | Targeted mechanical refactor (1–3 files) | Ready / Trial / Not Yet | ↑/→/↓ | |
| 2 | New isolated module + unit tests | Ready / Trial / Not Yet | ↑/→/↓ | |
| 3 | Large-file surgical edit (`server.py` / `index.html`) | Ready / Trial / Not Yet | ↑/→/↓ | |
| 4 | Cross-layer multi-file feature | Ready / Trial / Not Yet | ↑/→/↓ | |
| 5 | Code review / defect detection | Ready / Trial / Not Yet | ↑/→/↓ | |

## Step 5 — Convert the top 2–4 systemic findings into harness fixes

Pick the findings that recur across runs, drive metric outliers, or explain a cohort
delta. Every proposed fix **must** specify:

- **Target component** — `howl`, the `delegate-worker` brief template,
  `source-index`/`codeexec`, permissions/presets, `server.py`, or another named file.
- **Expected metric impact** — which retro metric it moves and by roughly how much
  (e.g. "median `edit_retries` 2 → 0 on class-3 tasks").
- **Verification criteria** — a hermetic test (which test file/command proves it) plus a
  live cohort check (re-run the audit on the next cohort and the expected delta).

## Persisting outputs

1. Save the dated report to **`docs/retros/YYYY-MM-DD-retro-<n>.md`** (`<n>` is the
   1-based retro number for that day, e.g. `docs/retros/2026-12-19-retro-1.md`). Create
   `docs/retros/` if it does not exist yet.
2. Append approved **P1/P2 harness items** directly into **`docs/specs/master-queue.md`**
   (create it with a `# Master Queue` heading if missing), one line each:
   `- [P<n>] <component>: <fix> — impact: <metric delta>; verify: <hermetic test + cohort check>`.
3. The retro itself is a docs-only change: file it through the normal PR flow with one
   reviewer, and let the team lead staff the approved fixes as separate cards.

## Report template

Keep every retro in this exact shape so reports stay diffable across cohorts:

```markdown
# Retro <YYYY-MM-DD> #<n> — <window, e.g. "last 24h" or "since <ISO> until <ISO>">

## Headline
<1–2 sentences: what got better or worse this cohort, and the one fix that matters most.>

## Telemetry summary
- Runs: <total> (done <n>, partial <n>, blocked <n>, stopped <n>, error <n>) | Completion: <pct>
- Median / p90 turns: <n> / <n> | Median wall time: <s> | Median output tokens: <n>
- Median effective tok/s: <n> | Median peak ctx %: <n> | Median tool error rate: <n>
- Median edit retries: <n> | Read-bloat runs: <n> | Hit-max-turns runs: <n>
- Actual cost: $<n> (local should be $0.00) | Avoided API spend: $<n>
- Cohorts: pre-source-index vs post-source-index (median turns / tok/s / ctx %): <numbers>

## Qualitative findings
| Run | Status | Bucket | Evidence (blocker / signatures / diff) | Fix idea |
| --- | --- | --- | --- | --- |

## Failure taxonomy tally
| Bucket | Count | Notes |
| --- | --- | --- |
| 1. Brief ambiguity | | |
| 2. Context / file bloat | | |
| 3. Edit / diff friction | | |
| 4. Test / verification loop friction | | |
| 5. Model capability boundary | | |

## AcmeApp readiness scorecard
| # | Task class | Rating | Trend | Evidence |
| --- | --- | --- | --- | --- |
| 1 | Targeted mechanical refactor (1–3 files) | | | |
| 2 | New isolated module + unit tests | | | |
| 3 | Large-file surgical edit (`server.py` / `index.html`) | | | |
| 4 | Cross-layer multi-file feature | | | |
| 5 | Code review / defect detection | | | |

## Harness fixes (P1/P2)
| Priority | Target component | Fix | Expected metric impact | Verification |
| --- | --- | --- | --- | --- |

## Next retro
- <metrics and task classes to re-check on the next cohort>
```
