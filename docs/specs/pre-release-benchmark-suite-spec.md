# Queue #10 Spec: Pre-Release Benchmark Suite (FrontierHarness Eval + CoderEval)

> **Author:** Den Lead (🦊 Sara) · **Requested by:** CEO (2026-12-18 11:49 PM PT)  
> **Goal:** Run a repeatable, sandboxed agent-harness benchmark suite before cutting and releasing any new WolfePack version (`scripts/release.py`), catching regressions in **pass rate**, **token/cost efficiency ("Harness Tax")**, and **wall-clock speed** across our harness (`howl`), skills, and models (`local-basalt` $0 GPU + frontier models).

---

## 1. Architecture: Dual-Tier Pluggable Benchmark Suite

Rather than locking into a single runner with awkward trade-offs on Windows, build a clean unified CLI (`scripts/benchmark.py`) with **two complementary backends** that share one normalized scorecard schema (`benchmarks/baselines/vX.Y.Z.json`):

| Tier | Backend | What It Measures | Runtime & Deps | When Required |
|---|---|---|---|---|
| **Tier 1 (Fast Gate)** | **UiPath `coder_eval`** (`coder-eval`, native Python/YAML, no Docker required) | WolfePack-native end-to-end harness & skill evals: `howl run` coding tasks, `source-index` + `codeexec` token efficiency, `wolfeden-sessions`, multi-file edits, and test-fix loops on **continuous 0.0–1.0 weighted scoring** + token telemetry. | ~2–5 min locally on `local-basalt` ($0) or frontier alias; works natively on Windows/macOS/Linux. | **Every release** (`patch`, `minor`, `major`, `beta`) before `scripts/release.py --tag`. |
| **Tier 2 (Industry Standard)** | **FrontierHarness Eval** (`frontier-harness-eval/frontier-harness-eval@v1.1.0` via `harbor` CLI + Docker) | Standardized external SWE / terminal tasks running a custom **WolfePack `howl` Harbor adapter** inside isolated Docker containers — tracks **Pass Rate**, **Cost-per-Pass ("Harness Tax")**, and **Duration** on an apples-to-apples industry leaderboard benchmark. | ~10–30 min (curated pinned subset of 5–10 tasks for `minor`, full/expanded slice for `major`); requires Docker Desktop + `uv tool install harbor`. | **Before `minor` / `major` cuts** (or on demand via `--suite frontier-harness`). |

---

## 2. Deliverables

### A. Unified Runner & Regression Gate (`scripts/benchmark.py`)
Stdlib-first Python CLI orchestrating both backends and comparing against saved version baselines:

```bash
# Fast local pre-release gate (CoderEval YAML suite on $0 local-basalt by default)
python scripts/benchmark.py --suite coder-eval --model local-basalt

# Industry standard FrontierHarness Eval via Harbor (pinned subset)
python scripts/benchmark.py --suite frontier-harness --model local-basalt --limit 5

# Full pre-release run (both tiers) + write baseline for current VERSION
python scripts/benchmark.py --suite all --model local-basalt --record-baseline

# Dry-run / validate task definitions & adapter wiring (0 tokens, CI-safe)
python scripts/benchmark.py --suite all --dry-run
```

**Core features:**
1. **Normalized Scorecard Schema (`benchmarks/results/<timestamp>-<git-sha>-<suite>.json` & `benchmarks/baselines/vX.Y.Z.json`):**
   - `version`, `git_sha`, `git_dirty`, `timestamp_utc`, `suite` (`coder-eval` | `frontier-harness` | `all`), `model_alias`, `resolved_model`
   - `summary`: `tasks_total`, `tasks_passed`, `pass_rate` (`0.0–1.0`), `weighted_score` (`0.0–1.0`), `total_input_tokens`, `total_output_tokens`, `total_cost_usd`, `cost_per_pass_usd`, `median_duration_s`, `p95_duration_s`
   - `tasks[]`: per-task `{id, category, passed, score, turns, input_tokens, output_tokens, cost_usd, duration_s, error}`
   - `baseline_diff`: delta vs. previous version baseline (`pass_rate_delta`, `score_delta`, `tokens_ratio`, `duration_ratio`, `gate_passed`, `gate_failures[]`)
2. **Regression Gate Rules (configurable in `benchmarks/config.yaml`):**
   - Fail if `pass_rate` drops below `min_pass_rate` (default `0.80`) OR drops more than `max_pass_rate_drop` (default `0.05`) vs. baseline.
   - Fail if median token usage increases more than `max_token_inflation_ratio` (default `1.25`, catching harness context-bloat regressions!).
   - Fail if any live WolfeDen fixture leaks (enforces **Standing Rule #7** — snapshots `~/.claude/wolfeden-projects.json` & `~/.wolfepack/projects/` before and after the run and fails if modified!).
3. **Markdown Report Generator:**
   - Writes a concise human-readable summary to `docs/benchmarks/v<VERSION>-<date>.md` (and prints a terminal table) suitable for pasting into release notes or `/retro`.

### B. Tier 1 — `coder_eval` Suite (`benchmarks/coder_eval/`)
- `benchmarks/coder_eval/config.yaml` + custom `howl` agent adapter (`benchmarks/coder_eval/howl_adapter.py`) wrapping `howl run --model <alias> --cwd <sandbox> --effort max --permission-mode acceptEdits` with isolated temp `RUNS_DIR` / `CLAUDE_HOME` so live WolfeDen state is **never** touched.
- **Starter Suite of 6 Deterministic, Self-Contained Benchmark Tasks (`benchmarks/coder_eval/tasks/*.yaml`):**
  1. `01-bugfix-python.yaml`: Multi-file Python bug fix + unit test verification (measures edit accuracy + test loop).
  2. `02-refactor-large-file.yaml`: Targeted surgical edit inside a 1,500-line Python file (measures `source-index` + `codeexec` token savings vs. raw file-dump).
  3. `03-go-cli-flag.yaml`: Small Go subcommand flag addition + `go test ./...` (tests WolfePack's Go `howl` workflow).
  4. `04-debug-failing-test.yaml`: Diagnose & fix a subtle race/path bug from test failure output (measures reasoning & fast-escalation discipline).
  5. `05-doc-and-schema-sync.yaml`: Update a schema + validation test + markdown table consistently without breaking formatting (LF, no BOM).
  6. `06-harness-token-budget.yaml`: Answer a codebase lookup + apply a 3-line patch within a strict token ceiling (directly tracks "Harness Tax").
- Supports `coder-eval plan` / `coder-eval run` when `coder-eval` CLI is installed (`uv tool install coder-eval`), plus a **zero-dependency built-in fallback executor** in `scripts/benchmark.py` that parses the exact same declarative YAML task format so the suite works out-of-the-box even on fresh machines before `coder-eval` is installed!

### C. Tier 2 — `FrontierHarness Eval` Adapter (`benchmarks/frontier_harness/`)
- `benchmarks/frontier_harness/howl_harbor_agent.py`: Custom Harbor agent adapter exposing WolfePack's `howl` harness to `harbor run -d frontier-harness-eval/frontier-harness-eval@v1.1.0`.
- `benchmarks/frontier_harness/pinned-subset.yaml`: Curated deterministic subset of 5–10 FrontierHarness Eval v1.1.0 task IDs for reproducible `minor`/`major` release comparisons (plus `--full` flag for full suite runs).
- Clear preflight check in `scripts/benchmark.py`: checks `harbor` on PATH (prints exact `uv tool install harbor` install command if missing) and `docker info` reachability (gives actionable error instead of stack trace if Docker Desktop is stopped).

### D. Release Gate Integration (`scripts/release.py`)
Update [scripts/release.py](file:///C:/code/wolfepack/scripts/release.py):
- Add flags:
  - `--require-bench` (default `True` when `--tag` is specified, `False` on `--dry-run`)
  - `--run-bench [coder-eval|frontier-harness|all]` (automatically runs `scripts/benchmark.py` before bumping/tagging)
  - `--bench-report <path>` (explicitly point to a passing scorecard JSON for current `HEAD`)
  - `--skip-bench` + `--skip-bench-reason "<reason>"` (explicit escape hatch for docs-only or emergency hotfix cuts; logs the bypass reason in `CHANGELOG.md`)
- Before creating an annotated `vX.Y.Z` tag:
  1. Verifies a passing benchmark scorecard exists for `HEAD` (from `benchmarks/results/` or `--bench-report`, matching current `git rev-parse HEAD` and `gate_passed: true`).
  2. Appends a compact `### Benchmark Verification` line to the generated `CHANGELOG.md` entry (suite, model, pass rate, cost/pass, median duration, delta vs. previous version).
  3. Refuses to tag (exit `1`) if the gate failed or no passing benchmark exists for `HEAD` (unless `--skip-bench --skip-bench-reason ...` was explicitly supplied).

---

## 3. Standing Rule #7 Compliance (Zero Live WolfeDen Pollution)

- Every benchmark invocation MUST pass isolated temp workspace paths (`tempfile.mkdtemp(prefix="wolfepack-bench-")`), isolated `RUNS_DIR` / `CLAUDE_HOME` / `WOLFE_DIR` env overrides, and clean up all temp directories and Docker containers in a `finally` block.
- `scripts/benchmark.py` includes a built-in **live-state purity assertion** before & after execution verifying `~/.claude/wolfeden-projects.json`, `~/.wolfepack/projects/`, and `~/.claude/wolfeden.json` are untouched.

---

## 4. Verification & Hermetic Tests

Add `tests/test_benchmark_and_release_gate.py` (using `tests/_isolation.py`, zero network calls, zero LLM spend):
1. **YAML task schema & `--dry-run` validation:** All 6 tasks under `benchmarks/coder_eval/tasks/*.yaml` parse cleanly and validate under `--dry-run`.
2. **Fallback executor & scorecard generation:** Run `scripts/benchmark.py` with a mock/stub `howl` command against a synthetic temp task → verify normalized JSON scorecard, weighted scoring, and markdown report generation.
3. **Regression gate logic:** Verify gate passes within tolerance, fails on pass-rate regression > `0.05`, fails on token inflation > `1.25x`, and fails if a live-state snapshot file is mutated during a run.
4. **FrontierHarness preflight:** Verify graceful actionable error when `harbor` or Docker is unavailable, and correct `harbor run` CLI invocation construction when mocked.
5. **`scripts/release.py` gate integration:**
   - `--tag` without a passing scorecard for `HEAD` exits non-zero with a clear message.
   - `--tag` with a passing scorecard for `HEAD` succeeds and appends the `### Benchmark Verification` summary to `CHANGELOG.md`.
   - `--tag --skip-bench` without `--skip-bench-reason` fails; with a reason succeeds and records the bypass note.
6. **Docs update:** Document pre-release benchmarking in `docs/workflow.md` (or `docs/benchmarks/README.md`) and link it from `/retro` so milestone retros can ingest benchmark deltas alongside live Pup telemetry.
