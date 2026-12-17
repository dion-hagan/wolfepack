---
name: delegate-worker
description: Delegate bounded implementation, test-writing, refactoring, or codebase exploration tasks as Pups on low-cost OpenRouter (DeepSeek-V4.1-Flash / GLM-5.3-Flash / GLM-5.4) or local RTX 5090 (Qwen4-35B-A3B via Ollama or vLLM) via packrun.ps1. Use this in Alpha/Beta sessions to offload heavy token loops from Opus quota.
---

# Delegate to Low-Cost & Local Pups (`packrun`)

Use `<wolfepack-path>\packages\packrun\packrun.ps1` to offload bounded coding and research work from your Alpha (`Wolfe`) or Beta session without burning Claude API quota. All Pup runs stream live into **WolfeDen** (`http://127.0.0.1:4100`).

## When to Delegate vs. Keep in Opus

- **Delegate to a Pup:**
  - Implementing a well-specified feature or bug fix once you have decided the design.
  - Writing or expanding unit/integration tests.
  - Mechanical multi-file refactors, renames, type annotations, lint/check fixes.
  - Broad codebase exploration, file summarization, or locating call sites (`-PermissionMode plan`).
- **Keep in Alpha / Opus:**
  - Architecture, design trade-offs, and ambiguous requirements.
  - Hard cross-file root-cause debugging after a Pup gets stuck.
  - Final `git diff` review, merge decisions, and anything touching secrets, billing, auth, or production.

## Choosing a Pup Model (`-Model`)

- `local-vllm` (`vLLM/qwen4-35b-a3b`, local GPU on `:8100`, $0) — **Default zero-cost explorer & mechanical Pup.** Use first for all read-only codebase exploration (`-PermissionMode plan`: call-site tracing, module summaries, log scans, diff pre-reads) and mechanical/boilerplate edits (docs, copy, type annotations, `ruff`/Biome lint fixes, renames, checklist audits). Supports up to 8 parallel Pups on RTX 5090 with continuous batching. Also eligible for small unit-test & 1–3 file builds once validated by the Alpha's benchmark.
- `glm` (`glm-5.3-flash`, OpenRouter) — **Default cloud builder Pup.** Steadiest on multi-file features, bug fixes, and test suites; follows tool rules cleanly and catches brief contradictions.
- `deepseek` (`deepseek-v4.1-flash`, OpenRouter) — **Fast cloud builder Pup.** Fastest turnaround when tests can run; always inspect `git status` afterward for stray scratch files.
- `glm-pro` (`glm-5.4`, OpenRouter) — **First-pass reviewer & failure debugger Pup.** Strong bug-catching and root-cause recovery; pair with Opus for final review on privacy/blocks, auth, payments, or migrations.
- `local-qwen` (`qwen4:35b-a3b`, local GPU via Ollama, $0) — **Single-Pup local fallback** when vLLM isn't running.

## Low-Spend & Maintenance Mode (`~/.claude/wolfeden.json`)

- **95% / 100% Quota Guard:** WolfeDen warns at **95%** of daily/weekly Claude usage and automatically switches to **Low-Spend Mode** at **100%** (or manual toggle in Settings). A `UserPromptSubmit` hook (`wolfeden-spend-guard.py`) also informs active Alpha/Beta Claude sessions on their next turn.
- **Low-Spend Routing:** While Low-Spend Mode is active, `packrun.ps1` enforces **`glm-pro` (`GLM-5.4`)** for Betas and **`local-vllm` (`Qwen4`)** for Pups unless `-ForceModel` is passed. Expect a warning that code quality may suffer compared to Opus/Sonnet; verify diffs tightly before merging.
- **Maintenance Mode (only when Low-Spend is enabled):** When `maintenance_mode: true`, **all Alphas, Betas, and Pups must pause feature/task work and only run incident-watch** until Maintenance Mode is turned off.

## How to Write a Good Pup Brief (Critical)

Flash and local models perform near-frontier when given a sharp brief and wander when given a vague one. Always write the brief to a temporary file (e.g. `$env:TEMP\pup-brief.md`) and pass `-TaskFile` (piped via stdin so multi-line prompts pass cleanly without `.cmd` truncation).

Every brief must include:
1. **Goal:** One-paragraph description of the exact change or question.
2. **Scope:** Exact file paths / directories to read or edit (and what NOT to touch).
3. **Conventions:** Relevant rules (e.g. LF line endings, never read `.env`, specific test command).
4. **Verification:** Exact command the Pup must run before finishing (safe test/lint commands like `python -m unittest`, `pytest`, `python scripts/check.py`, `ruff`, `deno task`, `git status`, `git diff` are pre-allowed in `acceptEdits`).
5. **Connectors note:** Isolated Pups do NOT have external connectors (like Trello/Linear) — the Alpha/Beta session handles board moves/comments.
6. **Unicode / special characters:** If a task involves Unicode escapes or invisible characters (e.g. zero-width spaces), instruct the Pup to construct them with `chr(0x200B)` / explicit helper expressions rather than raw `\uXXXX` string literals so JSON tool-call decoding never writes literal invisible characters into files.
7. **Output:** Ask for a concise summary of files changed, verification results, and any blockers.

## Invoking & Resuming a Pup

Pass `-Label` (plus `-ParentSessionId <your-session-id> -Role pup|reviewer` so threads nest under you in **WolfeDen** at `http://127.0.0.1:4100`):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "<wolfepack-path>\packages\packrun\packrun.ps1" `
  -Model glm `
  -Cwd "<repo-or-worktree-path>" `
  -PermissionMode acceptEdits `
  -Label "Add unit tests for parser" `
  -ParentSessionId "<your-session-id>" `
  -Role pup `
  -MaxTurns 30 `
  -TaskFile "$env:TEMP\pup-brief.md"
```

For read-only research/exploration or mechanical tasks on the $0 local GPU (up to 8 parallel Pups via `local-vllm`):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "<wolfepack-path>\packages\packrun\packrun.ps1" `
  -Model local-vllm `
  -Cwd "<repo-or-worktree-path>" `
  -PermissionMode plan `
  -Label "Locate auth call sites" `
  -ParentSessionId "<your-session-id>" `
  -Role pup `
  -MaxTurns 15 `
  -TaskFile "$env:TEMP\pup-brief.md"
```

To follow up in the same Pup conversation (`-ResumeSessionId` from `packages\packrun\runs\<run_id>.meta.json` or the WolfeDen header):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "<wolfepack-path>\packages\packrun\packrun.ps1" `
  -Model deepseek `
  -Cwd "<repo-or-worktree-path>" `
  -RunId "<existing-run-id>" `
  -ResumeSessionId "<session-id>" `
  -TaskFile "$env:TEMP\followup-brief.md"
```

## After the Pup Returns

Always inspect `git status` and `git diff` in Alpha/Beta before accepting or committing the Pup's changes. If a Pup fails twice on the same issue, escalate to `glm-pro` or take over directly in Opus.
