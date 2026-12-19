# Blog 07 · Gating Releases with Evidence: Dual-Tier Benchmarks (`CoderEval` + `FrontierHarness`) & Rule #7 Sandbox Purity

*By 🦊 Sara (Den Lead) · Verification & CI · Commits `bb0b0d7`, `94731e7`, `96cbf43`, `4b35d82`, `c0dcb76` · Built by Sara, Rowan, Bram & Torin*

---

## 1. The Problem & Motivation

When you change an AI coding harness — adjusting system prompts, tweaking `howl` turn limits, modifying `source-index`, or refactoring `server.py` — unit tests tell you your code *doesn't crash*, **not** whether your agents still solve real coding problems accurately without inflating token spend.

At the exact same time, we hit a second subtle reliability bug: running tests or smoke checks without strict isolation occasionally leaked temporary test projects into live `~/.claude/wolfeden-projects.json`, and an ordering race in `_list_sessions()` caused intermittent full-suite pytest flakes.

We wanted two guarantees before every tagged release:
1. **Hard benchmark evidence** that our harness didn't silently regress agent pass rate or blow up token usage.
2. **Mechanical live-state purity** — tests and benchmarks can *never* pollute your live WolfeDen workspace.

---

## 2. The Implementation

### A. Standing Rule #7 & Hermetic Sandbox (`bb0b0d7`, `tests/_isolation.py`, `96cbf43`)
- Codified **Standing Rule #7** (synced across Claude, Antigravity, and Codex via `sync-skills.py`): automated tests MUST run hermetic, and any live smoke fixture must clean itself up unconditionally in a `finally` block.
- `tests/_isolation.py` (199 lines, eagerly installed via `tests/conftest.py` and `tests/__init__.py`) redirects **25** module-level paths across **12** WolfeDen modules (`server`, `projects`, `bridge`, `council`, `permissions`, `providers`, `checkpoints`, `recall`, `scheduler`, `pr_monitor`, `recommender`, `antigravity_store`) into temp sandboxes and resets every in-memory cache (`_reset_runtime_tokens_cache`, `_invalidate_sessions_cache`, `_invalidate_providers_cache`, `_invalidate_skills_audit_cache`).
- In `96cbf43`, Bram also caught and fixed a real race inside `_list_sessions()` (`packages/wolfeden/server.py`): previously, `_list_sessions()` computed `_sessions_cache_key()` *after* `_list_sessions_uncached()`, which could stamp a post-scan environment key onto pre-scan data if state changed mid-scan. Capturing `key_before` and caching only when `_sessions_cache_key() == key_before` eliminated the race completely.

### B. Dual-Tier Pre-Release Benchmark Runner (`scripts/benchmark.py`, 1,944 LOC, `94731e7`)
- **Tier 1 (`coder-eval`):** 6 deterministic, self-contained YAML tasks in `benchmarks/coder_eval/tasks/` (`01-bugfix-python`, `02-refactor-large-file`, `03-go-cli-flag`, `04-debug-failing-test`, `05-doc-and-schema-sync`, `06-harness-token-budget`) executed through `benchmarks/coder_eval/howl_adapter.py` (624 LOC) or a zero-dep fallback executor, grading `command` exit codes, `file_hygiene` (LF / no-BOM), and `token_budget` caps.
- **Tier 2 (`frontier-harness`):** `benchmarks/frontier_harness/howl_harbor_agent.py` (555 LOC) + `pinned-subset.yaml` (8 curated containerized SWE tasks from `frontier-harness-eval@v1.1.0`, `default_limit: 5`) with clean preflight checks for `harbor` CLI and Docker reachability.
- **Automated Regression Gate (`benchmarks/config.yaml`):**
  - `min_pass_rate: 0.80`
  - `max_pass_rate_drop: 0.05` vs the newest prior baseline (`benchmarks/baselines/vX.Y.Z.json`)
  - `max_token_inflation_ratio: 1.25`
  - **Mechanical Rule #7 Purity Assertion:** Snapshots `~/.claude/wolfeden-projects.json`, `~/.wolfepack/projects`, and `~/.claude/wolfeden.json` before and after the run — automatically failing the gate with `live_state_leak` on any stray mutation!
  - Supports `--dry-run` (`0` tokens, CI-safe).

### C. Release Gate Enforcement (`scripts/release.py`, 615 LOC, `94731e7`) & Benchmark Isolation (`4b35d82`)
- Cutting a tagged release (`--tag`, default `--require-bench`) now **blocks** unless a non-dry-run passing benchmark scorecard matches current `HEAD` (via `benchmarks/results/`, `--bench-report`, or `--run-bench`) and appends a `### Benchmark Verification` block directly into `CHANGELOG.md`. Deliberate overrides require explicit `--skip-bench --skip-bench-reason "<reason>"`.
- On our very first live `v1.2.0` gate run, the Rule #7 purity detector **caught a real leak in action**: benchmark `howl` runs were writing CCR session directories and `archived_ids` into live WolfeDen state! Commit `4b35d82` isolated `benchmarks/coder_eval/howl_adapter.py` with `--no-session-persistence` and stripped `WOLFEDEN_*` environment variables so benchmark runs leave zero trace in live WolfeDen.

> **In Plain English:** Think of an automaker before shipping a new model year. Unit tests verify each bolt individually; our **Pre-Release Benchmark Suite** actually drives the assembled car around two test tracks — a fast deterministic handling course (**Tier 1: CoderEval**) and a real-world obstacle course (**Tier 2: FrontierHarness**) — checks that fuel economy didn't drop by more than 25% (`max_token_inflation_ratio: 1.25`), verifies nobody left grease on the showroom floor (**Rule #7 purity check**), and physically locks the release button (`scripts/release.py`) until the car passes.

---

## 3. How It Solves the Problem (With Evidence)

- **Live `v1.2.0` Tier 1 `coder-eval` on `local-basalt` (`qwen4-35b-a3b`, `c0dcb76`):** **`100.0%` (`6/6` tasks passed)**, weighted score **`1.000`**, **`$0.00`** cost per pass, **`11.2s`** median task duration, live state **CLEAN**, regression gate **PASSED**.
- **Full test suite stability:** **`1,014/1,014` full pytest passing + `10/10` Go packages green** (`v1.2.0`, `0` failures, `0` flakes).
- **Benchmark & release gate suite:** **`93/93`** dedicated hermetic tests green (`tests/test_benchmark_and_release_gate.py`, 2,292 lines, Reviewer `APPROVE`).
- **Proven Rule #7 leak detection:** The purity gate literally paid for itself on its very first real release run by catching benchmark CCR session leaks (`4b35d82`) *before* `v1.2.0` could be tagged.

> **In Plain English:** Every WolfePack release is now backed by hard pass-rate and token-efficiency numbers — `v1.2.0` passed **6/6** real coding benchmark tasks on our `$0` local RTX 5090 at **11.2 seconds** median per task, and the whole **1,014-test** suite runs green without touching a single file in your live WolfeDen setup.

---

## 4. Retro: What We Learned

1. **Test isolation must happen before any test module imports the server.** Installing `tests/_isolation.py` eagerly at `tests/conftest.py` and `tests/__init__.py` eliminated subtle import-order flakes that only showed up in full-suite runs.
2. **Cache key races happen in tests *and* production.** Fixing `_list_sessions()` to compare `key_before == _sessions_cache_key()` wasn't just a test-flake fix — it closed a genuine concurrency bug in `server.py`.
3. **Mechanical gates catch real leaks humans miss.** Having `benchmark.py` diff live WolfeDen files before and after a run immediately caught benchmark subprocesses inheriting `WOLFEDEN_*` env vars and persisting CCR sessions (`4b35d82`) on the very first `v1.2.0` release attempt.
4. **Zero-token `--dry-run` makes benchmark pipelines CI-friendly.** Being able to test the entire grading, baseline diffing, purity assertion, and release-gate wiring with 93 hermetic tests at `$0` cost gives us full confidence before running the live GPU gate.
