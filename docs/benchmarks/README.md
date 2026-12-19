# Pre-Release Benchmarks

WolfePack's dual-tier benchmark suite and the regression gate that `scripts/release.py`
enforces before a tagged cut. One stdlib CLI — `scripts/benchmark.py` — drives both tiers,
writes a single scorecard schema, and exits non-zero when the gate fails.

## The two tiers

| Tier | Suite | What runs it | Cost / prerequisites |
| --- | --- | --- | --- |
| 1 | `coder-eval` | Deterministic YAML tasks in `benchmarks/coder_eval/tasks/`, executed through `benchmarks/coder_eval/howl_adapter.py` (`howl run` in a throwaway sandbox) | Python 3.11+ only; fast enough for every candidate build |
| 2 | `frontier-harness` | The FrontierHarness Eval dataset `frontier-harness-eval/frontier-harness-eval@v1.1.0` driven through `benchmarks/frontier_harness/howl_harbor_agent.py` | `harbor` + Docker; preflight-checked before any live run; reserved for minor/major release comparison |

Both tiers normalise every task into one scorecard, so a release gate can compare any
suite against the stored baseline. Every run snapshots the live WolfeDen state that a
benchmark must never touch (Standing Rule #7) before and after execution; any created,
deleted or mutated path becomes a `live_state_leak` gate failure.

## Quickstart

```bash
# Tier 1 — the fast gate (default suite; runs on any dev box)
python scripts/benchmark.py --suite coder-eval

# Tier 2 — pinned frontier subset, capped at 5 tasks (needs harbor + Docker)
python scripts/benchmark.py --suite frontier-harness --limit 5

# Both tiers, and record this run as the new baseline for the current VERSION
python scripts/benchmark.py --suite all --record-baseline

# CI-safe validation only: config, task schemas, adapter wiring (no model, no
# howl, no grading subprocesses; 0 tokens)
python scripts/benchmark.py --suite all --dry-run
```

Useful extras: `--model <alias>` (default `local-basalt` from `benchmarks/config.yaml`),
`--full` (frontier tier runs the full dataset instead of the pinned subset), and `--json`
(print the raw scorecard JSON instead of the table).

## Outputs and scorecard schema

Every live run writes three artifacts:

- `benchmarks/results/<stamp>-<shortsha>-<suite>.json` — the scorecard for this run.
  **Transient and git-ignored**; it exists so the release gate can find it.
- `benchmarks/baselines/v<VERSION>.json` — only with `--record-baseline`. **Committed**;
  this is what future runs are compared against (the newest baseline strictly prior to
  the current VERSION, for the same suite).
- `docs/benchmarks/v<VERSION>-<date>.md` — the human-readable Markdown report.

Scorecard JSON (top level):

| Key | Meaning |
| --- | --- |
| `version`, `suite` | Repo VERSION and the suite that ran |
| `git_sha`, `git_short_sha`, `git_dirty` | Commit the run was produced at (the release gate matches `git_sha` against `HEAD`) |
| `timestamp_utc` | Run timestamp |
| `model_alias`, `resolved_model` | Requested model alias and what actually served the tasks |
| `dry_run` | Always `false` for live runs; dry-run scorecards never satisfy the gate |
| `summary` | `tasks_total`, `tasks_passed`, `pass_rate`, `weighted_score`, token totals and medians, `total_cost_usd`, `cost_per_pass_usd`, `median_duration_s`, `p95_duration_s` |
| `tasks[]` | Per-task results (id, category, passed, score, weight, tokens, cost, duration) |
| `baseline_diff` | The gate verdict (below) |

`baseline_diff` keys: `baseline_version`, `pass_rate_delta`, `score_delta`,
`tokens_ratio`, `duration_ratio`, `live_state_clean`, `live_state_mutations`,
`gate_passed`, `gate_failures[]`.

## Regression gate

Thresholds live in `benchmarks/config.yaml` under `gate:`:

| Threshold | Default | Fails when |
| --- | --- | --- |
| `min_pass_rate` | 0.80 | This run's pass rate is below the floor |
| `max_pass_rate_drop` | 0.05 | Pass rate dropped more than this vs the newest prior baseline |
| `max_token_inflation_ratio` | 1.25 | Median tokens per task grew more than this × vs baseline |

Plus the Standing Rule #7 purity check: any live-state mutation during the run fails the
gate regardless of scores. `benchmark.py` exits `1` and prints each `gate_failures` entry
when the gate fails.

## Pre-release gating with `scripts/release.py`

Tagged release cuts require a passing scorecard for the current `HEAD` before `VERSION`
or `CHANGELOG.md` are written and before the `vX.Y.Z` tag is created:

```bash
# Run the fast tier and gate the cut on its scorecard
python scripts/release.py --bump minor --tag --run-bench coder-eval

# Gate on a scorecard you already have for HEAD
python scripts/release.py --bump patch --tag --bench-report benchmarks/results/<stamp>-<sha>-coder-eval.json

# Deliberate bypass for docs-only or emergency hotfix cuts (reason is required
# and is recorded in the changelog's Benchmark Verification block)
python scripts/release.py --bump patch --tag --skip-bench --skip-bench-reason "docs-only fix"
```

Flag semantics:

- `--require-bench` / `--no-require-bench` — default: **on** when `--tag` is given
  without `--dry-run`, off otherwise. An explicit flag always wins.
- `--run-bench {coder-eval,frontier-harness,all}` — runs
  `python scripts/benchmark.py --suite <choice>` first and gates on the scorecard it
  writes. Never runs under `--dry-run`.
- `--bench-report <path>` — use an existing scorecard; it must match `HEAD` (exact or
  ≥7-char prefix), must not be a dry run, and must have `gate_passed: true`.
- `--skip-bench` — escape hatch; **requires** a non-empty `--skip-bench-reason`, which is
  recorded in the changelog as `**Bypassed** (--skip-bench): <reason>`.
- `--dry-run` stays non-destructive: it previews the changelog entry (including the
  benchmark section when `--skip-bench` or `--bench-report` was passed) and never runs
  the benchmark, writes files, or touches git.

When the gate blocks, `release.py` prints `[release] Benchmark gate blocked: <reason>`
to stderr and exits `1` without writing anything.

## Adding a `coder-eval` task

Drop a new YAML file into `benchmarks/coder_eval/tasks/` (sorted by filename; see
`01-bugfix-python.yaml` for a full example). Required fields:

- `id`, `title`, `category`, `weight` (> 0), `prompt`, `files` (list of `{path, content}`),
  `checks` (non-empty list; every check needs a `type`; check weights must sum to ~1.0).
- Optional: `timeout_s`, `max_turns`, `token_budget`, `setup_script`.

Checks support `type: command` (with a `command` list run inside the sandbox — the
tests are the grading oracle), `type: file_hygiene` (LF-only, no BOM), or
`type: token_budget` (enforces `max_total_tokens` on `input_tokens + output_tokens`).
Validate before spending tokens:

```bash
python scripts/benchmark.py --suite coder-eval --dry-run
```

## Updating the frontier pinned subset

`benchmarks/frontier_harness/pinned-subset.yaml` pins the dataset
(`frontier-harness-eval/frontier-harness-eval@v1.1.0`), `default_limit`, and the curated
list of task ids (`id`, `category`, `description`) used for reproducible minor/major
release comparisons. To change the subset, edit that file's `tasks:` list — keep the
dataset pin in sync with the version the dataset actually ships, and re-run
`--suite frontier-harness --dry-run` to validate wiring. A dataset version bump is a
baseline-breaking change: record a fresh baseline with `--record-baseline` in the same PR.