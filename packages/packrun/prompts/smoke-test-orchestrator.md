# Orchestrator Smoke-Test Prompt

Paste the prompt below into your top-level orchestrator (**Wolfe** / Claude Code Opus) to run a controlled, low-risk end-to-end test of `packrun.ps1` and watch it live in **WolfeDen** (`http://127.0.0.1:4100`) without burning Anthropic API quota on the worker leg.

Swap `-Model deepseek` to `-Model glm`, `-Model glm-pro`, `-Model local-qwen`, or `-Model local-vllm` in step 4 to compare worker models head-to-head.

---

```text
We're running a controlled test of our hybrid worker harness (`delegate-worker` skill / `packages\packrun\packrun.ps1`).

Do NOT use the built-in Claude `Agent` tool for this test — invoke `packages\packrun\packrun.ps1` directly via PowerShell so the worker runs on `deepseek` (`deepseek-v4.1-flash` via CCR/OpenRouter) instead of Anthropic.

Here is the test protocol:
1. Pick one small, low-risk, well-scoped task (either a tiny Ready card with clear scope, or a small bounded test/docs improvement) that touches 1-2 files.
2. Create an isolated git worktree off `origin/main` for the worker (do not touch the main checkout).
3. Write a tight worker brief to `$env:TEMP\worker-brief.md` with:
   - Exact goal and acceptance criteria
   - Exact files in scope (and remind it never to read `.env`)
   - Exact verification command it must run before finishing
   - Note that the worker does NOT have external connectors (e.g. Trello) — you (the orchestrator) will handle any board updates
   - Tell it NOT to push or open a PR yet (just make the edits and run the verification command so we can inspect first)
4. Run the worker (pass `-Label` so it shows cleanly in WolfeDen):
   powershell -NoProfile -ExecutionPolicy Bypass -File "<wolfepack-path>\packages\packrun\packrun.ps1" -Model deepseek -Cwd "<worktree-path>" -PermissionMode acceptEdits -Label "packrun smoke test" -MaxTurns 25 -TaskFile "$env:TEMP\worker-brief.md"
5. When it finishes, inspect `git status`, `git diff`, and its verification output yourself.
6. Report back to me with:
   - What task you gave it and how long it took
   - Code quality & adherence to repo conventions (compared to a Sonnet worker)
   - Any friction, tool-calling hiccups, or places you had to intervene
   - Whether you'd trust this worker tier for routine cards (and clean up the test worktree once I confirm, or tell me if it's worth turning into a real PR).
```
