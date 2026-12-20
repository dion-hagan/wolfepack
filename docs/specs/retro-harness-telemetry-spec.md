# Queue #8 Spec: `/retro` Skill + Local-Basalt (Qwen4) Harness Engineering Telemetry

> **Author:** Den Lead (🦊 Sara) · **North Star (CEO 2026-12-18 10:29 PM PT):** Iteratively engineer the WolfePack harness bit by bit until `local-basalt` (`basalt/qwen4-35b-a3b`, $0 local GPU) reliably executes tightly-scoped Pup tasks at high quality for upcoming **AcmeApp packs**.

---

## 1. Live Telemetry Bugs Discovered in Tonight's Qwen4 Audit

Inspecting real `packages/packrun/runs/*.meta.json` and `.events.jsonl` from `#4` and `#1b` (2026-12-18) surfaced **three concrete telemetry bugs** that MUST be fixed alongside `#8` so retro numbers are trustworthy:

1. **`howl` double-counts `cache_read_input_tokens` inside `input_tokens` (`packages/howl/internal/runner/runner.go:1022-1031`, `1145-1155`):**
   - During streaming, Basalt/CCR sends `assistant.message.usage` with cumulative context tokens in `input_tokens` (without splitting `cache_read_input_tokens`).
   - `liveTokenTotals()` sums those across every turn (`~4.12M`), and `mergeLiveTokens()` raises `result.usage.input_tokens` (`149,735`) up to `4,120,192` **while also keeping** `cache_read_input_tokens: 3,849,075` — double-counting cache reads and wildly inflating apparent input tokens.
   - **Fix:** Once a `result` event arrives with authoritative `usage`, use `result.usage` (accumulated across multiple `result` events on `--resume` / max-turns handoff) rather than `max(live_sum, result)`. Reserve `liveTokenTotals()` strictly for in-flight/killed/stopped runs that never produced a `result`.
2. **`howl` overwrites `num_turns` on multi-result / `--resume` runs:**
   - Example: `20261218-223308-e85f75.events.jsonl` had `result #1` (`num_turns: 46, subtype: error_max_turns`) followed by `result #2` (`num_turns: 1, subtype: success`). Final `.meta.json` recorded `num_turns: 1` instead of `47`!
   - **Fix:** Accumulate `num_turns` and `usage` fields across `result` events within the same run/resume session (and cross-check `len(seenMessageIDs)` as floor).
3. **Live streaming `output_tokens == 0` on Basalt runs (`packages/howl/internal/runner/runner.go:1029`, `packages/wolfeden/server.py:3020-3075`):**
   - While a `local-basalt` Pup is running, intermediate `assistant` events report `output_tokens: 0` (real `output_tokens` only appears in the final `result` event, e.g., `55,828` / `61,140`).
   - Meanwhile `estimated_thinking_tokens` (and assistant text/tool_use char lengths) ARE available live.
   - **Fix:** While `output_tokens == 0` on an active run, estimate live output tokens from `estimated_thinking_tokens + est_text_tool_tokens` (marked `output_tokens_estimated: true`) so live `tok/s` and progress telemetry work during runs, then switch to authoritative `result.usage.output_tokens` upon completion.
   - Also note: Claude CLI emits synthetic Anthropic pricing in `usage.total_cost_usd` (e.g. `$4.90`) even on `$0` `local-basalt` runs; `retro-audit.py` MUST compute actual cost as `$0.00` for local providers (`local-basalt`, `local-vllm`) while optionally reporting "API-equivalent avoided spend" separately!

---

## 2. Deliverable 1: `scripts/retro-audit.py` (Stdlib-Only CLI)

Zero external dependencies (Python 3.11+ stdlib only, LF line endings, UTF-8 no BOM).

### CLI Interface
```bash
python scripts/retro-audit.py [options]
  --runs-dir PATH         # Default: packages/packrun/runs
  --since ISO_OR_REL      # e.g. "6h", "24h", "2026-12-18T20:00:00Z" (default: 24h)
  --until ISO             # Optional upper bound
  --model PATTERN         # Optional filter, e.g. "local-basalt"
  --parent RUN_ID         # Optional filter by parent Beta run_id
  --role ROLE             # Optional filter: pup, reviewer, beta, alpha (default: pup,reviewer)
  --json                  # Machine-readable JSON output
  --markdown              # Structured Markdown report (default)
```

### Per-Run Extraction (`.meta.json` + `.events.jsonl`)
For each matching run, extract:
1. **Identity & outcome:** `run_id`, `parent_id`, `label`/`auto_title`, `model`, `resolved_model`, `role`, `effort`, `status` (`done`, `partial`, `blocked`, `stopped`, `error`, `running`), `hit_max_turns`, `blocker_summary`, `duration_s`.
2. **True token & turn metrics (parsed directly from `.events.jsonl` `result` events when present, so historical buggy `.meta.json` files are STILL audited accurately!):**
   - `true_turns`: sum of `num_turns` across all `result` events (falling back to unique `assistant` message IDs if no `result`).
   - `result_count` (indicates resumes/handoffs within the run).
   - `input_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `output_tokens`, `thinking_tokens`.
   - `max_context_pct` (peak single-turn context / 262,144 for Basalt).
   - `effective_tok_s` (`output_tokens / duration_s`).
   - `actual_cost_usd` (`0.0` for local models) + `avoided_api_usd` (from `total_cost_usd` when local).
3. **Friction & error signals (mined from `.events.jsonl`):**
   - `tool_calls_total` and breakdown by tool name (`Read`, `Edit`, `Write`, `Bash`, `Grep`, `Glob`, etc.).
   - `tool_errors_total` (`tool_result` blocks with `is_error: true`) + top error signatures (e.g., `Edit` string-not-found mismatches, permission denials, command non-zero exits, `source-index`/`codeexec` usage counts!).
   - `edit_retries`: consecutive `Edit` calls targeting the same file after an `is_error: true` edit.
   - `read_bloat_count`: full-file `Read` calls on large files (>300 lines or >15KB) vs `source-index` / `codeexec` usage (lets Retro #1 directly measure **pre- vs post-`#1b` `source-index`/`codeexec` impact**!).
   - `used_source_index` / `used_codeexec` boolean flags so before/after cohorts split automatically.
4. **Aggregate Scorecard:**
   - Grouped by `model` and cohort (`pre-source-index` vs `post-source-index` when both exist):
     - Completion rate (`done / total`), `partial` rate, `blocked` rate, `error` rate.
     - Median & p90 turns, wall time, output tokens, peak context %, tool error rate, edit retry rate.
   - **Auto-tagged candidate failure buckets** per non-`done` or high-friction run (hints for `/retro` human/Alpha synthesis):
     - `context_bloat`: peak context > 50% or >5 large full-file reads without `source-index`.
     - `edit_friction`: `edit_retries >= 2` or >=3 `Edit` `is_error` events.
     - `test_loop_friction`: >=4 failed `Bash` test/verify calls or `blocked` on verification/permissions.
     - `turn_budget_exhaustion`: `hit_max_turns == true` without high error rate (task scope too broad for 1 Pup).
     - `brief_or_capability`: flagged for qualitative inspection of prompt/diff/Beta rework.

---

## 3. Deliverable 2: `skills/retro/SKILL.md` (Synced Across All Providers)

Author in `C:/code/wolfepack/skills/retro/SKILL.md` and sync via `python scripts/sync-skills.py` + `--check` (so Claude Code, Antigravity/Neon, and Codex all get `/retro`).

### Workflow Encoded in `SKILL.md`
When an Alpha or Den Lead runs `/retro` (after any milestone or round of features):
1. **Collect quantitative telemetry:** Run `python scripts/retro-audit.py --since <window> --markdown` (and `--json` if comparing cohorts).
2. **Inspect qualitative evidence:** For every `partial`, `blocked`, `error`, or high-turn (>45 turns) Pup run — plus any Reviewer Pup findings and Beta rework commits — inspect the run's `blocker_summary`, git diff, and top tool errors.
3. **Classify every slip into the 5-Bucket Failure Taxonomy:**
   1. **Brief ambiguity** — missing file paths, vague acceptance criteria, oversized multi-subsystem scope.
   2. **Context / file bloat** — reading whole multi-thousand-line files instead of `source-index`/`codeexec`, blowing past 40–60% context.
   3. **Edit / diff friction** — stale line numbers, `Edit` exact-match failures, CRLF/BOM issues, multi-hunk drift.
   4. **Test / verification loop friction** — missing permissions, slow full-suite runs instead of targeted unit tests, PowerShell quoting traps.
   5. **Model capability boundary** — genuine reasoning/architecture slips that persist even with clean brief + lean context + clean tools.
4. **Score AcmeApp Pack Readiness (by task class):**
   - Rate `local-basalt` (`qwen4-35b-a3b`) as **Ready / Trial / Not Yet** across 5 task classes:
     - *Targeted mechanical refactor (1–3 files)*
     - *New isolated module + unit tests*
     - *Large-file surgical edit (`server.py` / `index.html`)*
     - *Cross-layer multi-file feature*
     - *Code review / defect detection*
   - Record trend vs prior retro (`↑` / `→` / `↓`).
5. **Convert top 2–4 systemic findings into concrete Harness Engineering fixes:**
   - Every proposed fix must specify: target component (`howl`, `delegate-worker` brief template, `source-index`/`codeexec`, permissions/presets, `server.py`), expected metric impact, and verification criteria.
   - Append approved P1/P2 harness items directly into `docs/specs/master-queue.md` and save the dated retro report to `docs/retros/YYYY-MM-DD-retro-<n>.md`.

---

## 4. Verification & Hermetic Tests

1. **Go tests (`packages/howl/internal/runner/runner_test.go`):**
   - Test multi-`result` accumulation (`num_turns` summed, `usage` summed, no double-count of `cache_read_input_tokens` inside `input_tokens`).
   - Test live `output_tokens` fallback estimation when streaming `assistant` chunks carry `output_tokens: 0`.
2. **Python tests (`tests/test_retro_audit.py`):**
   - Synthetic `.meta.json` + `.events.jsonl` fixtures covering: clean `done` Pup, `error_max_turns` + `--resume` multi-result Pup (verifying true turns & non-double-counted input tokens), `blocked` Pup, `Edit` retry loops, `source-index`/`codeexec` cohort comparison, and `$0` local cost vs API-equivalent avoided spend.
   - Verify CLI `--markdown` and `--json` exit `0` and handle malformed/empty `.events.jsonl` gracefully.
3. **Skill sync check & worktree path fix (`scripts/sync-skills.py:42`):**
   - **Bug spotted tonight:** `sync-skills.py` sets `REPO_DIR = Path(__file__).resolve().parent.parent`, so whenever a Beta runs `sync-skills.py` inside a worktree (`C:/code/wolfepack-wt/<branch>`), it bakes the ephemeral worktree path into all three providers' global standing rules (`set-preview.py` / `sync-skills.py` paths).
   - **Fix:** For rendered template paths (`{{REPO_DIR}}`), resolve the canonical main repo root via `git rev-parse --git-common-dir` (falling back to `REPO_DIR` when not in a linked worktree) while still reading source skills/templates from the current `REPO_DIR`.
   - `python scripts/sync-skills.py --check` passes cleanly across Claude, Antigravity, and Codex.
4. **Live smoke test (Retro #1 dry run):**
   - Run `python scripts/retro-audit.py --since 12h --model local-basalt` against real `packages/packrun/runs/` and confirm sane numbers for tonight's `#4` and `#1b` Pups.
