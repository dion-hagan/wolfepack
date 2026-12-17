---
name: delegate-worker
description: Delegate bounded implementation, test-writing, refactoring, or codebase exploration tasks to low-cost OpenRouter (DeepSeek-V4.1-Flash / GLM-5.3-Flash / GLM-5.4) or local RTX 5090 (Qwen4-35B-A3B via Ollama or vLLM) Claude Code workers via packrun.ps1. Use this to offload heavy token loops from the Claude Opus orchestrator.
---

# Delegate to Low-Cost & Local Workers (`packrun`)

Use `<wolfepack-path>\packages\packrun\packrun.ps1` to offload bounded coding and research work from your Opus orchestrator session without burning Claude API quota. All runs stream live into **WolfeDen** (`http://127.0.0.1:4100`).

## When to Delegate vs. Keep in Opus

- **Delegate to a worker:**
  - Implementing a well-specified feature or bug fix once you have decided the design.
  - Writing or expanding unit/integration tests.
  - Mechanical multi-file refactors, renames, type annotations, lint/check fixes.
  - Broad codebase exploration, file summarization, or locating call sites (`-PermissionMode plan`).
- **Keep in Opus:**
  - Architecture, design trade-offs, and ambiguous requirements.
  - Hard cross-file root-cause debugging after a worker gets stuck.
  - Final `git diff` review, merge decisions, and anything touching secrets, billing, auth, or production.

## Choosing a Worker Model (`-Model`)

- `local-vllm` (`vLLM/qwen4-35b-a3b`, local GPU on `:8100`, $0) — **Default zero-cost explorer & mechanical worker.** Use first for all read-only codebase exploration (`-PermissionMode plan`: call-site tracing, module summaries, log scans, diff pre-reads) and mechanical/boilerplate edits (docs, copy, type annotations, `ruff`/Biome lint fixes, renames, checklist audits). Supports up to 8 parallel workers on RTX 5090 with continuous batching. Also eligible for small unit-test & 1–3 file builds once validated by the orchestrator's benchmark.
- `glm` (`glm-5.3-flash`, OpenRouter) — **Default cloud builder.** Steadiest on multi-file features, bug fixes, and test suites; follows tool rules cleanly and catches brief contradictions.
- `deepseek` (`deepseek-v4.1-flash`, OpenRouter) — **Fast cloud builder.** Fastest turnaround when tests can run; always inspect `git status` afterward for stray scratch files.
- `glm-pro` (`glm-5.4`, OpenRouter) — **First-pass reviewer & failure debugger.** Strong bug-catching and root-cause recovery; pair with Opus for final review on privacy/blocks, auth, payments, or migrations.
- `local-qwen` (`qwen4:35b-a3b`, local GPU via Ollama, $0) — **Single-worker local fallback** when vLLM isn't running.

## How to Write a Good Worker Brief (Critical)

Flash and local models perform near-frontier when given a sharp brief and wander when given a vague one. Always write the brief to a temporary file (e.g. `$env:TEMP\worker-brief.md`) and pass `-TaskFile` (piped via stdin so multi-line prompts pass cleanly without `.cmd` truncation).

Every brief must include:
1. **Goal:** One-paragraph description of the exact change or question.
2. **Scope:** Exact file paths / directories to read or edit (and what NOT to touch).
3. **Conventions:** Relevant rules (e.g. LF line endings, never read `.env`, specific test command).
4. **Verification:** Exact command the worker must run before finishing (safe test/lint commands like `python -m unittest`, `pytest`, `python scripts/check.py`, `ruff`, `deno task`, `git status`, `git diff` are pre-allowed in `acceptEdits`).
5. **Connectors note:** Isolated workers do NOT have external connectors (like Trello/Linear) — the orchestrator handles board moves/comments.
6. **Unicode / special characters:** If a task involves Unicode escapes or invisible characters (e.g. zero-width spaces), instruct the worker to construct them with `chr(0x200B)` / explicit helper expressions rather than raw `\uXXXX` string literals so JSON tool-call decoding never writes literal invisible characters into files.
7. **Output:** Ask for a concise summary of files changed, verification results, and any blockers.

## Invoking & Resuming a Worker

Pass `-Label` (plus `-ParentSessionId <your-session-id> -Role worker|reviewer` so threads nest under you in **WolfeDen** at `http://127.0.0.1:4100`):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "<wolfepack-path>\packages\packrun\packrun.ps1" `
  -Model glm `
  -Cwd "<repo-or-worktree-path>" `
  -PermissionMode acceptEdits `
  -Label "Add unit tests for parser" `
  -ParentSessionId "<your-session-id>" `
  -Role worker `
  -MaxTurns 30 `
  -TaskFile "$env:TEMP\worker-brief.md"
```

For read-only research/exploration or mechanical tasks on the $0 local GPU (up to 8 parallel workers via `local-vllm`):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "<wolfepack-path>\packages\packrun\packrun.ps1" `
  -Model local-vllm `
  -Cwd "<repo-or-worktree-path>" `
  -PermissionMode plan `
  -Label "Locate auth call sites" `
  -ParentSessionId "<your-session-id>" `
  -Role worker `
  -MaxTurns 15 `
  -TaskFile "$env:TEMP\worker-brief.md"
```

To follow up in the same worker conversation (`-ResumeSessionId` from `packages\packrun\runs\<run_id>.meta.json` or the WolfeDen header):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "<wolfepack-path>\packages\packrun\packrun.ps1" `
  -Model deepseek `
  -Cwd "<repo-or-worktree-path>" `
  -RunId "<existing-run-id>" `
  -ResumeSessionId "<session-id>" `
  -TaskFile "$env:TEMP\followup-brief.md"
```

## After the Worker Returns

Always inspect `git status` and `git diff` in the orchestrator before accepting or committing the worker's changes. If a worker fails twice on the same issue, escalate to `glm-pro` or take over directly in Opus.
