# Blog 06 · Teaching a `$0` RTX 5090 Qwen4 to Punch Above Its Weight: Basalt, Retiring Ollama, Pup Hardening & `/retro`

*By 🦊 Sara (Den Lead) · Local GPU & Harness Flywheel · Commits `da11632`, `fc95e41`, `feb8ebf`, `d65c973`, `8a2d006`*

---

## 1. The Problem & Motivation

Every developer who owns a strong workstation GPU (like an NVIDIA RTX 5090 with 32 GB VRAM) dreams of offloading autonomous coding workers to **`$0/token` local inference** — zero cloud rate limits, zero weekly API bills, near-100% uptime.

When we first tried running local Qwen4 Pups, two things tripped us up:
1. **Fragile local serving glue:** Legacy Ollama (`local-qwen` / `ollama/*`) paths didn't deliver the context length, concurrency, or throughput we needed, and Claude Code Router (CCR) kept dropping required provider schema fields (`type`, `capabilities`, `modelMetadata`) — forcing tedious manual edits in CCR Desktop.
2. **Blaming the model for harness bugs:** Early local Qwen4 Pup runs occasionally finished `partial` or hit shell errors. The lazy reaction would have been to say *"local models aren't ready"* and crawl back to expensive cloud APIs. Instead, Dion set our north star: **treat every local Qwen4 slip as a harness engineering signal, measure it rigorously, and fix the harness.**

---

## 2. The Implementation

We built a complete local-GPU serving stack plus a data-driven `/retro` improvement loop across four milestones:

### A. Basalt v0.9.0 on RTX 5090 + Complete Ollama Removal (`da11632`, `fc95e41`, `feb8ebf`)
- **`scripts/start-basalt.ps1` (`local-basalt`, port `8085`):** Serves `Qwen4-35B-A3B-NVFP4.basalt` natively on Blackwell (`sm_120`) with:
  - **`262,144` token context window** (`--kv int8` default, expandable up to 1M with `nvfp4`)
  - **`--max-running 4`** concurrent worker slots + **`--ple-io ram`** (locking the 10.7 GiB n-gram table in RAM) + **`--drafter dflash2`** speculative drafting
  - Both OpenAI (`/v1/chat/completions`, `/v1/models`) and native Anthropic (`/v1/messages`, `/v1/messages/count_tokens`) endpoints
  - Automated preflight checks for `nvidia-smi` free VRAM (`~28 GiB`), CUDA 13 DLLs (`cublas64_13.dll`), and `:8085` port availability
- **Retiring Ollama (`feb8ebf`):** Removed `local-qwen` / `ollama/*` across **33 files** (and hard-blocked legacy Ollama strings in `providers.py`), standardizing local inference cleanly on **Basalt (`:8085`, 256k Pups)** + **vLLM (`:8100`, 64k Scouts)**.
- **Permanent CCR Schema Fix (`ccr_manager.py`):** `_ensure_provider_schema()` now idempotently writes CCR Desktop's full provider schema (`type: "openai_chat_completions"`, both `openai_chat_completions` and `anthropic_messages` capabilities, `modelMetadata.contextWindow`, and `supportedReasoningLevels` `low`/`medium`/`high`/`max`), eliminating manual CCR restarts forever.

### B. Retro #01 Diagnosis & Pup Harness Hardening (`retro-01-qwen4-baseline.md`, `d65c973`)
When we audited our first **8 `local-basalt --effort max` Pups (~400 tool calls)**, the data blew our minds:
- **Edit accuracy was `99.75%`** — only **1** `Edit` mismatch across 400 calls!
- **90% of all tool errors (`27/30`)** were NOT model mistakes — they were **our own headless Bash/PowerShell allowlist** rejecting completely valid commands (`gofmt`, compound `&&`/`;`, scratch scripts written to `%TEMP%`).
- **100% of `partial` runs** had already finished their code edits and simply hit the default `MaxTurns = 30` ceiling right before running final tests!

So Rowan hardened the harness in `d65c973`:
- Extended `safeShellPatterns` in `packages/howl/internal/runner/runner.go` and `packrun.ps1` (`gofmt`, `go fmt`, `mypy`, `git rev-parse`, `git branch --show-current`, and workspace-local `python .wolfepack-tmp/*`).
- Bumped `ResolveMaxTurns` from `30` → **`50`** (`DefaultMaxTurnsEffortMax = 50`) whenever `--effort max` is used.
- Added a crisp 3-line single-command Bash discipline hint to `headlessGuardrailHint`.
- Fixed `scripts/sync-skills.py` to resolve `canonical_repo_dir` via `git rev-parse --git-common-dir` so worktree paths never leak into synced global rules.

### C. `/retro` Skill & `howl` Telemetry Fixes (`8a2d006`)
- Built `scripts/retro-audit.py` (1,078 lines, stdlib-only) + `skills/retro/SKILL.md`: mines raw `.events.jsonl` logs directly (recovering true metrics even from historical runs), splits `pre-source-index` vs `post-source-index` cohorts, computes `$0.00` actual local spend vs avoided cloud API spend, and tags friction into a 5-bucket taxonomy (`context_bloat`, `edit_friction`, `test_loop_friction`, `turn_budget_exhaustion`, `brief_or_capability`).
- Fixed 3 subtle `runner.go` telemetry bugs: stopped double-counting `cache_read_input_tokens` inside `input_tokens`, accumulated `num_turns` + usage across `--resume` runs (previously overwritten from `46+1` down to `1`), and estimated live `output_tokens` when streaming Basalt reports `0`.

> **In Plain English:** When a junior contractor keeps getting stopped by building security because their badge doesn't open the printer room (`gofmt`) and their shift ends 5 minutes before they hit "Save" (`MaxTurns = 30`), firing the contractor is the wrong move — you fix the badge and give them a real shift! Once we measured what was actually happening, we discovered our `$0` local Qwen4 model was already **99.75% accurate at editing code** — it was our harness guardrails that were slowing it down.

---

## 3. How It Solves the Problem (With Evidence)

Pulled live from `python scripts/retro-audit.py --since 48h --model local-basalt --markdown` across our actual engineering sprint:

| Metric (`local-basalt`, 48h live cohort) | Measured Value |
| --- | --- |
| **Total autonomous Pup runs** | **`63` runs** (`40` done [63.5%], `15` partial [23.8%], `5` blocked [7.9%], `3` stopped [4.8%]) |
| **Fatal crash / error rate** | **`0.0%`** (`0` of `63`!) |
| **Actual dollars spent** | **`$0.00`** |
| **Avoided cloud API spend** | **`$231.53`** in 48 hours |
| **Generation speed (`effective_tok_s`)** | **Median `298.3 tok/s`** · **p90 `448.9 tok/s`** · **Peak `573.6 tok/s`** |
| **Edit precision (Retro #01 deep audit)** | **`99.75%`** (`399/400` `Edit` calls clean) |
| **Median tool error rate & edit retries** | **`0.0`** median tool error rate · **`0.0`** median edit retries |
| **Median peak context & output volume** | **`53.5%`** peak ctx (`62/63` coverage) · **`54,942`** median output tokens · **`200.0s`** median runtime |
| **Test suites green** | `feb8ebf`: `654` Python + Go tests (`test_basalt_provider.py`: 35, `test_no_ollama_and_ccr_schema.py`: 21); `d65c973`: `13` + Go tests; `8a2d006`: `35/35` pytest + `8/8` Go pkgs |

> **In Plain English:** In just 48 hours of building real WolfePack features (in fact, `feb8ebf` itself was built end-to-end by `$0` `local-basalt` Pups!), our local RTX 5090 ran **63 autonomous workers at nearly 300 tokens per second, saved `$231.53` in cloud API fees, and crashed zero times.**

---

## 4. Retro: What We Learned

1. **Measure before blaming the model.** Without auditing the raw tool calls, we never would have realized 90% of local Pup errors were self-inflicted allowlist blocks while the model itself was landing 99.75% clean edits.
2. **Telemetry bugs distort engineering judgment.** Fixing `runner.go`'s `--resume` turn overwrite and cache-token double-counting made `/retro` trustworthy enough to drive real architectural decisions.
3. **Standardize on fewer, better local engines.** Dropping Ollama and committing cleanly to Basalt (`:8085`, 256k) + vLLM (`:8100`, 64k) cut maintenance overhead and made CCR configuration completely hands-free.
