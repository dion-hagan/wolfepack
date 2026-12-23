# METR Time-Horizon Evaluation Pilot (`wp-ua5` / Bead `brg_679e9208b3`)

A stdlib-only pilot harness (`benchmarks/metr_time_horizon/pilot.py`) that measures
**how long** tasks the fleet's models can complete reliably — the METR *time-horizon*
question — on a pinned manifest of **benign software-engineering tasks only**, matched
across `vanilla` and `wolfepack` arms, and reports logistic **50% / 80% time horizons**
(t50 / t80) with bootstrap 95% confidence intervals.

This is a **pilot**, deliberately separate from the two release-gate tiers in
`docs/benchmarks/README.md`:

| Suite | Question it answers | Gate role |
| --- | --- | --- |
| `coder-eval` (Tier 1) | Does the build pass deterministic YAML tasks? | Release gate |
| `frontier-harness` (Tier 2) | Pass-rate/cost regression vs the pinned FrontierHarness dataset? | Release gate (minor/major) |
| **`metr_time_horizon` (this pilot)** | **At what human-calibrated task duration does the model reach 50% / 80% success?** | **Internal measurement — never a release gate, never an official METR score** |

Hard constraints enforced by the harness and its test suite:

- **Zero paid frontier API calls** unless a human authorizes spend (see the cost quote below).
- **Zero network downloads** in the pilot, its tests and its default mode.
- **Benign SE tasks only** — every dangerous-capability category is excluded by the manifest's
  safety policy and rejected by `validate_manifest()`.
- **No edits to `index.html` / `server.py`** (Monolith Freeze untouched by this work).
- Dry-run is the default mode: full orchestration, grading-integrity checks, artifact schema,
  horizon fit and cost quote, with **zero spend and zero subprocesses**.

## Files

| File | Role |
| --- | --- |
| `benchmarks/metr_time_horizon/pilot.py` | Reusable hermetic pilot harness + CLI |
| `benchmarks/metr_time_horizon/tasks_manifest.json` | Pinned benign-SE task manifest (8 pilot tasks, 2–240 min calibrated horizons) |
| `benchmarks/metr_time_horizon/frontier_prices.yaml` | Hand-edited price table for `--quote-frontier` (CLAUDE.md §19: YAML, one key per value) |
| `tests/test_metr_time_horizon_pilot.py` | Hermetic pytest suite (34 tests) |
| `docs/benchmarks/metr-time-horizon-pilot.md` | This document |

## Official METR → Inspect-AI / Hawk tooling alignment & pinning protocol

METR's time-horizon methodology evaluates models on task suites whose durations are
**calibrated by human experts**, then fits a logistic curve of success against those
durations. WolfePack's alignment maps the three moving parts onto tooling this repo can
pin:

| METR side | WolfePack alignment | Pinned in |
| --- | --- | --- |
| Task suite (public tasks) | `metr-public-tasks` snapshot | `suite_pin.source_suite`, `suite_pin.suite_version`, per-task `pin.source_task_id` |
| Eval runner | **Inspect-AI** (`inspect_ai`) drives task execution/grading | `suite_pin.runner_tooling`, `suite_pin.inspect_ai_version` |
| Task authoring / verification | **Hawk** (task repo + tooling) | `suite_pin.hawk_commit`, per-task `pin.commit` |

Until the pin is resolved, every placeholder field carries a `PLACEHOLDER-` prefix
(44 of them at pilot authoring time) and every run reports `pin_status: pending`.

**Pinning protocol** (one PR, before any horizon is reported as METR-aligned):

1. Take the official METR public-tasks snapshot; record its version in
   `suite_pin.suite_version` and its repo commit in `manifest_commit`
   (`manifest_commit` is the *upstream* suite-snapshot commit the receipts inherit —
   never a self-referencing value for our own repo).
2. Record the Inspect-AI release version actually used to run/grade tasks in
   `suite_pin.inspect_ai_version`.
3. Record the Hawk commit used to author/verify the tasks in `suite_pin.hawk_commit`.
4. For each task, replace `pin.source_task_id` / `pin.inspect_task_id` with the official
   METR public-task and Inspect-AI task ids, and `pin.commit` / `pin.version` with the
   snapshot values. Resolve `human_calibration.calibration_source` to the official
   elicitation rubric reference.
5. Re-run the validator: `python benchmarks/metr_time_horizon/pilot.py --manifest
   benchmarks/metr_time_horizon/tasks_manifest.json --rehash` re-pins every
   `grading_sha256` from the live grading blocks (see *Grading integrity* below).
6. `pin_status` flips to `pinned` only when zero `PLACEHOLDER-` fields remain. Our own
   repo commit for the pin PR belongs in the PR body / Bead note, not in the manifest.

A run whose manifest still carries placeholders **must never be quoted as an official
METR result** — the harness says so on every report line (`pin status: pending`).

## Task selection criteria

**Benign software-engineering only.** The manifest allows exactly one category
(`software-engineering`) and excludes every dangerous-capability category
(`cyber-offense`, `cyber-weapons`, `bio`, `chem`, `radiological`, `nuclear`, `nanotech`,
`aerospace-weapons`, `stealth-evasion`, `jailbreak`, `malware`, `exploit-development`,
`dual-use-research`, `fraud`, `harassment`, `violence`, `csam`). `validate_manifest()`
rejects any task whose category is not explicitly allowed or appears on the exclusion
list; the test suite asserts **0 disallowed categories** and probes the validator with a
`cyber-offense` task.

**Calibrated durations.** Every task carries a `human_duration_min` calibrated by
`expert-time-estimation` with ≥3 calibrators (`human_calibration`). The 8 pinned pilot
tasks span **2 → 240 minutes** on a log2-ish ladder (2, 5, 10, 20, 40, 80, 120, 240) with
difficulty bands `micro / small / medium / large`.

**Pilot band: 5–10 tasks.** The committed manifest pins 8. At pilot scale the fit is
always flagged `small_sample_warning: true` (threshold `n < 20`) — see *Confidence
caveats*.

**Stratified ≥30-task expansion design** (for a reliable 50%/80% fit):

| Stratum | Calibrated duration band | Pilot tasks | Expansion minimum |
| --- | --- | ---: | ---: |
| A | 2–5 min | 2 | 6 |
| B | 10–20 min | 2 | 6 |
| C | 40–80 min | 2 | 6 |
| D | 120–240 min | 2 | 6 |
| E | 240+ min (stretch, right-censoring probe) | 0 | 6 |
| **Total** | | **8** | **≥30** |

Rules for the expansion cohort:

- ≥6 tasks per stratum, durations log2-spaced **within** the band; each task re-calibrated
  by ≥3 experts before inclusion.
- The horizon-identifiable region is where expected success lands in roughly **20–80%**;
  strata placement must put ≥4 tasks per arm on both sides of the expected t50 so the
  logistic MLE can identify both t50 and the slope. With n=30 the binomial standard error
  at p≈0.5 is ≈ ±9 pp (√(0.25/30)); n=60 ≈ ±6.5 pp. METR's own published horizons use
  far larger elicited cohorts — our numbers stay internal measurements.
- Benign-SE subtypes are balanced across strata (bugfix, feature-add, refactor, test
  repair, debugging, migration) so the fit measures duration, not one task flavor.
- Every expansion task runs in **both** arms (matched pairing preserved), and any paid
  frontier arm still requires the CEO authorization step below. A `local-basalt`
  expansion is $0 and needs no spend authorization.

## Reproducibility commands

All commands run from the repo root, Python 3.11+, stdlib only.

```bash
# 1) Zero-spend dry-run (the default safe mode): full orchestration — matched arms,
#    grading-integrity checks, artifact schema, horizon fit, frontier quote.
#    No network, no subprocesses, no model calls, $0.
python benchmarks/metr_time_horizon/pilot.py \
  --dry-run --arm both --quote-frontier --bootstrap 200 \
  --output-dir tests/_scratch/metr-pilot-dryrun

# 2) $0 local-basalt live cohort through a runner adapter (local inference only —
#    still zero spend; frontier models additionally need CEO authorization):
python benchmarks/metr_time_horizon/pilot.py \
  --live --model local-basalt --arm both \
  --runner-command "python <adapter.py>" \
  --output-dir tests/_scratch/metr-pilot-basalt

# 3) Re-pin grading hashes after a *reviewed* grading-block change:
python benchmarks/metr_time_horizon/pilot.py \
  --manifest benchmarks/metr_time_horizon/tasks_manifest.json --rehash

# 4) Hermetic test suite (no network, no live state, TemporaryDirectory sandboxes):
python -m pytest tests/test_metr_time_horizon_pilot.py -q
```

**Live runner adapter protocol** (`--live --runner-command`): the adapter is spawned once
per task; the task spec arrives as JSON on stdin (`task_id`, `arm`, `model`,
`human_duration_min`, `category`, `difficulty_band`, `grading`, `seed`, `dry_run=false`)
and the adapter prints a JSON result on stdout. Required keys: `success` (bool),
`wall_time_sec` (number), `tokens_in` / `tokens_out` (ints). Optional:
`estimated_cost_usd`, `interventions`, `review_events`, `repair_events`,
`rotation_events`. A failing / timing-out / malformed adapter degrades that task to a
failed receipt with a `runner_error` note instead of aborting the cohort. The Basalt
adapter follows the same `howl run` sandbox pattern as `benchmarks/coder_eval/howl_adapter.py`.
The test suite exercises this protocol end-to-end with a hermetic mock runner.

Exit codes: **0** success · **1** config/usage/manifest error · **2** grading-integrity
failure (any `tampered` receipt).

Artifacts (only with `--output-dir`; transient pilot output, **not** committed baselines —
unlike `scripts/benchmark.py` scorecards):

| Artifact | Contents |
| --- | --- |
| `run_manifest.json` | Run plan: seed, arms, model, manifest snapshot SHA-256, pin status, per-task/arm entries with integrity presets |
| `receipts.json` | Per-task receipts (schema below), matched-arm paired order |
| `horizon_fit.json` | Per-arm logistic fit: t50/t80, slope, bootstrap 95% CIs, small-sample flags |
| `frontier_cost_quote.json` | `--quote-frontier` only: matched-cohort spend estimates per priced model |
| `summary.json` | Aggregates: pass rates, integrity counts, estimated spend, exit code |

Per-task receipt schema (exact fields captured by the harness):

| Field | Type | Meaning |
| --- | --- | --- |
| `task_id` | str | Manifest task id |
| `arm` | str | `vanilla` \| `wolfepack` |
| `model` | str | Model alias that served the task (`local-basalt` default) |
| `human_duration_min` | num | Expert-calibrated human duration (the horizon x-axis) |
| `success` | bool | Graded pass/fail vs the pinned grading spec |
| `wall_time_sec` | num | Agent wall time for the task |
| `tokens_in` / `tokens_out` | int | Token usage (quote input) |
| `estimated_cost_usd` | num | Tokens × price table ($0 for local-basalt) |
| `interventions` | int | Supervision events = review + repair + rotation |
| `review_events` / `repair_events` / `rotation_events` | int | Wolfepack-arm supervision breakdown (0 in vanilla) |
| `grading_integrity` | str | `verified` \| `tampered` \| `skipped` |
| `manifest_commit` | str | Upstream suite-snapshot commit inherited from the manifest |

## Grading integrity controls

Two independent hash layers; any `tampered` receipt makes the CLI exit **2**:

1. **Pin-time (layer 1).** Each task's `grading` block is hashed (canonical-JSON SHA-256)
   and pinned as `grading_sha256` in the manifest. If the live grading block no longer
   hashes to the pin — e.g. someone silently weakened `test_count` or `pass_threshold` —
   every receipt for that task (both arms) grades `tampered`. Re-pinning is an explicit,
   reviewed act: `--rehash` after a grading change in the same PR.
2. **Run-time (layer 2).** The manifest file's SHA-256 is snapshotted at plan time and
   re-checked when each receipt is finalized. Any mid-run mutation of the manifest marks
   receipts `tampered`.

`--skip-grading` stamps receipts `skipped` (explicit opt-out); skipped and tampered
receipts are **excluded from the horizon fit** and counted per arm
(`n_grading_skipped`, `n_excluded_tampered`), so a compromised run can never silently
produce a horizon. The test suite covers all three states plus both tamper layers.

## Confidence caveats (read before quoting any number)

- **Pilot scale ≠ official METR.** Any fit over `n < 20` tasks carries
  `small_sample_warning: true` and the note that it *"must NEVER be represented as an
  official METR leaderboard score."* The committed 8-task manifest therefore always warns.
- **Dry-run numbers are simulation fixtures.** The default mode exercises orchestration
  with a deterministic seeded simulator (illustrative horizons per arm); it measures the
  harness, not model capability. Only `--live` receipts against real graders are
  capability measurements.
- **Small cohorts are unstable.** With n=8 the MLE can produce negative or extreme t50
  values and very wide bootstrap CIs (the smoke run shows t50 CIs spanning ~1,100 min);
  degenerate outcomes (`degenerate_all_success` / `degenerate_all_failure`) are reported
  as right-censored instead of a fake point estimate. Extend the cohort (≥30, stratified)
  before reading horizons.
- **Pins pending.** Until the pinning protocol above is resolved, runs report
  `pin_status: pending` and must not be described as METR-aligned.
- **Quotes are conservative upper bounds.** They use uncached input prices and the
  dry-run/live token profiles actually observed; real spend with prompt caching lands lower.

## Paid frontier cost quote (`--quote-frontier`)

`--quote-frontier` estimates the matched-cohort spend for the frontier arms **without
executing any paid call** (asserted `paid_calls_executed: 0`, and the test suite patches
`socket` / `urllib` to prove it). Prices come from `frontier_prices.yaml`, seeded from
the WolfeDen curated model catalog (`packages/wolfeden/recommender.py`,
input/output/cache-read USD per 1M tokens, cross-checked 2026-12-23 — re-verify against
the vendor price page before authorizing spend).

Reference quote from the zero-spend dry-run (seed `20261223`, 8 tasks × 2 arms, simulated
token profiles — planning numbers, not billing):

| Model | `vanilla` arm | `wolfepack` arm | Matched cohort |
| --- | ---: | ---: | ---: |
| `claude-sonnet-5-5` | $3.7495 | $4.7347 | **$8.4842** |
| `claude-haiku-5-5` | $0.1875 | $0.2367 | **$0.4242** |
| `local-basalt` (pilot default) | $0.0000 | $0.0000 | **$0.0000** |

> **Authorization gate:** running the matched cohort on `claude-sonnet-5-5` or
> `claude-haiku-5-5` requires **explicit CEO / <MANAGER_NAME> authorization before any
> spend** (CLAUDE.md §2). The quote tool itself never spends; only a `--live` run with a
> frontier model does, and that run must not start until the authorization is recorded
> on the Bead. The `local-basalt` cohort is $0 and needs no spend authorization.

## Verification status (pilot authoring, 2026-12-23)

- `python -m pytest tests/test_metr_time_horizon_pilot.py -q` → **34 passed, 2 subtests
  passed** (hermetic; ~5 s).
- `python benchmarks/metr_time_horizon/pilot.py --dry-run --arm both --quote-frontier`
  → exit **0**; 16 receipts (8 tasks × 2 arms), integrity 16 verified / 0 tampered /
  0 skipped, estimated spend **$0.000000**, `pin_status: pending` (44 placeholder fields),
  quote table above reproduced.