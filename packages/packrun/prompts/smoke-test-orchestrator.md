# Alpha Smoke-Test Prompt

Paste the prompt below into your **Alpha** agent (**Wolfe** / Claude Code Opus) to run a controlled, low-risk end-to-end test of `howl run` (with `packrun.ps1` as fallback) as a Pup and watch it live in **WolfeDen** (`http://127.0.0.1:4100`) without burning Anthropic API quota on the Pup leg.

Swap `--model deepseek` to `--model glm`, `--model glm-pro`, `--model local-basalt` (always add `--effort max`), or `--model local-vllm` in step 4 to compare Pup models head-to-head.

---

```text
We're running a controlled test of our hybrid Pup harness (`delegate-worker` skill / `howl run`).

Do NOT use the built-in Claude `Agent` tool for this test — invoke `howl run` directly via the terminal (or `packages\packrun\packrun.ps1` on Windows if `howl` isn't installed) so the Pup runs on `deepseek` (`deepseek-v4.1-flash` via CCR/OpenRouter) instead of Anthropic.

Here is the test protocol:
1. Pick one small, low-risk, well-scoped task (either a tiny ready bead with clear scope, or a small bounded test/docs improvement) that touches 1-2 files.
2. Create an isolated git worktree off `origin/main` for the Pup (do not touch the main checkout).
3. Write a tight Pup brief to `/tmp/pup-brief.md` (or `$env:TEMP\pup-brief.md` on Windows) with:
   - Exact goal and acceptance criteria
   - Exact files in scope (and remind it never to read `.env`)
   - Exact verification command it must run before finishing
   - Note that the Pup does NOT mutate Beads (`bd`) or WolfeDen Tasks links directly — you (the Alpha) will handle any bead status/link updates
   - Tell it NOT to push or open a PR yet (just make the edits and run the verification command so we can inspect first)
4. Run the Pup (pass `--label` and `--role pup` so it shows cleanly in WolfeDen):
   howl run --model deepseek --role pup --cwd "<worktree-path>" --permission-mode acceptEdits --label "packrun smoke test" --max-turns 25 --task-file "/tmp/pup-brief.md"
5. When it finishes, inspect `git status`, `git diff`, and its verification output yourself.
6. Report back to me with:
   - What task you gave it and how long it took
   - Code quality & adherence to repo conventions (compared to a Sonnet Pup)
   - Any friction, tool-calling hiccups, or places you had to intervene
   - Whether you'd trust this Pup tier for routine cards (and clean up the test worktree once I confirm, or tell me if it's worth turning into a real PR).
```
