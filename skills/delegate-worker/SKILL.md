---
name: delegate-worker
description: Delegate bounded implementation, test-writing, refactoring, or codebase exploration tasks as Pups on native Antigravity Gemini 4 Helium (`helium`), local RTX 5090 (Qwen4-35B-A3B via Basalt or vLLM), or low-cost OpenRouter (Qwen4-35B-A3B `qwen4` / DeepSeek-V4.1-Flash / GLM-5.3-Flash / GLM-5.4 / Codex / Gemini) via `howl run` (cross-platform Go CLI; falls back to packrun.ps1). Use this in Alpha/Beta sessions to offload heavy token loops from Opus quota.
---

# Delegate to Low-Cost & Local Pups (`howl run` / `packrun`)

Use **`howl run`** (our cross-platform Go CLI for Linux, macOS, and Windows; falls back to `<wolfepack-path>\packages\packrun\packrun.ps1` if `howl` isn't built/installed) to offload bounded coding and research work from your Alpha (`Wolfe`) or Beta session without burning Claude API quota. All Pup runs stream live into **WolfeDen** (`http://127.0.0.1:4100`).

## Visible Child Audit Trail (Standing Rule #8)

**Never spawn headless/untracked native subagents (`invoke_subagent` or built-in subagent runners) or raw agent CLIs (`claude -p`, `agy`, `codex`, or `--no-session-persistence`)** for any user-requested work, research, audits, or reviews. They leave no visible thread, live stream, or cancel control in WolfeDen.

Always launch one-off agents (auditors, researchers, reviewers, builders) as tracked WolfeDen child threads nested under the requesting chat (`#den`, Alpha, or Beta):

- CLI: `howl run --parent "$WOLFEDEN_THREAD_ID" --role pup|reviewer ...`
- HTTP: `POST http://127.0.0.1:4100/api/runs/launch` with `"parent_id": "$WOLFEDEN_THREAD_ID"`

**`#den` / Alpha one-off tracked child launch ergonomics** (example — read-only Gemini 4 Neon Extra High; `"model": "gemini-4-neon-xhigh"` also works):

```json
{
  "parent_id": "$WOLFEDEN_THREAD_ID",
  "tier": "pup",
  "permission_mode": "plan",
  "model": "antigravity-pro",
  "effort": "xhigh",
  "cwd": "<repo-or-worktree-path>",
  "label": "Read-only audit",
  "prompt": "..."
}
```

From `#den` (`WOLFEDEN_SCOPE=den`), omit `"project_id"` (or pass `"den"`). The child nests visibly under `#den` in the sidebar, streams live, records `den_readonly_review` in `bridge-log.jsonl` when overlapping a live-lead project cwd, and wakes the parent via `notify_parent_on_done`.

## When to Delegate vs. Keep in Opus

- **Delegate to a Pup:**
  - Implementing a well-specified feature or bug fix once you have decided the design.
  - Writing or expanding unit/integration tests.
  - Mechanical multi-file refactors, renames, type annotations, lint/check fixes.
  - Broad codebase exploration, file summarization, or locating call sites (`--permission-mode plan`).
- **Keep in Alpha / Opus:**
  - Architecture, design trade-offs, and ambiguous requirements.
  - Hard cross-file root-cause debugging after a Pup gets stuck.
  - Final `git diff` review, merge decisions, and anything touching secrets, billing, auth, or production.

## Choosing a Pup Model (`--model`)

- `local-basalt` (`basalt/qwen4-35b-a3b`, local GPU on `:8085`, $0, **always run with `--effort max`**) — **Default zero-cost explorer, routine reviewer & mechanical Pup.** Role-aware GPU slot budget splits the 4-slot cap into **`max_basalt_builders = 2` + `max_basalt_reviewers = 2`** (combined hard cap `<= 4`; stay within the **10-agent** workstation ceiling). Under the default queue-first Builder policy (`builder_spillover_policy: "queue"`), a 3rd Builder refuses spillover instead of burning cloud tokens on monolith edits — pass `--basalt-wait <sec>` (or set `WOLFE_LOCAL_BASALT_WAIT_SECONDS`) to queue cleanly for a free `$0 local-basalt` Builder slot, or pass `--force-model` / `builder_spillover_policy: "spillover"` to opt into spillover. Quota-aware spillover order is **`local-basalt -> helium (while Antigravity quota < 95% and agy CLI available) -> qwen4 -> deepseek -> glm`** (gate configurable via `ANTIGRAVITY_SPILLOVER_MAX_PCT`). 256k context on the RTX 5090.
- `helium` / `gemini-helium` / `antigravity-helium` (`gemini-helium-high`, native **`agy` CLI**, $0 API cash / shared Antigravity Plan credits) — **Sonnet-tier native Antigravity Pup/Beta & default spillover ahead of OpenRouter.** Invokes `agy` directly with zero CCR/OpenRouter dependency; `--effort low|medium|high|xhigh` maps to `gemini-helium-<effort>` (default `high` for Pups/Betas, or `medium` for `--role reviewer`), and `--permission-mode plan` runs read-only reviews cleanly. When Antigravity quota is `>= 95%` (`ANTIGRAVITY_SPILLOVER_MAX_PCT`) or `agy` CLI is unavailable, local-basalt spillover skips `helium` automatically and falls through to OpenRouter (`qwen4 -> deepseek -> glm`) without failing hard.
- `qwen4` (`OpenRouter/qwen/qwen4-35b-a3b`, OpenRouter, ~$0.02/1M input / $0.15/1M output) — **Default OpenRouter cloud fallback Pup (`qwen4 -> deepseek -> glm`).** Exact same Qwen4-35B-A3B MoE model without needing a local RTX 5090; automatically falls through to `deepseek` (`deepseek-v4.1-flash`) and `glm` (`glm-5.3-flash`) if Qwen4 fails.
- `glm` (`glm-5.3-flash`, OpenRouter) — **Steady cloud builder Pup.** Steadiest on multi-file features, bug fixes, and test suites; follows tool rules cleanly and catches brief contradictions.
- `deepseek` (`deepseek-v4.1-flash`, OpenRouter) — **Fast cloud builder Pup.** Fastest turnaround when tests can run; always inspect `git status` afterward for stray scratch files.
- `glm-pro` (`glm-5.4`, OpenRouter) — **Deep security/P0 reviewer & failure debugger Pup.** Strong bug-catching and root-cause recovery; for `--role reviewer`, `howl run` defaults to **`--effort medium --max-turns 12`** (clamping `--effort max -> medium` unless `--force-model` is passed; use explicit `--effort high` for deep security audits). Reserved strictly for P0, security, auth, oauth, billing, payment, stripe, migration, secret, credential, cve, rbac, or tier-3 reviews; pair with Opus for final review on those high-risk paths.
- **Tiered Reviewer routing (`--role reviewer --review-tier auto` or `--model auto`):** Inspects changed paths and label/task title keywords. All routine/P1/P2/P3 diffs (regardless of file count or LOC) route to **`$0 local-basalt` (`--effort max`)**, spilling over to **`$0 helium` (native `agy`, `--effort medium`)** when Basalt 2R slots are full (**never** spilling routine reviews to paid `glm-pro`). Paid **`glm-pro` (`--effort medium --max-turns 12`)** is triggered strictly by `P0` / `security` / `auth` / `oauth` / `billing` / `payment` / `stripe` / `migration` / `secret` / `credential` / `cve` / `rbac` / `tier-3` keywords or paths. Pass `--review-tier routine` or `--review-tier deep` to pick explicitly. Telemetry lands in `review_tier` and `review_route_reason` in `<run_id>.meta.json`.
- `antigravity-pro` / `antigravity-carbon` / `antigravity-helium` / `antigravity-flash` / `antigravity-flash-lite` — Gemini 4 Neon / Carbon / Helium (native `agy` CLI) / Argon / Hydrogen.
- `codex-gpt` / `codex-mini` — GPT-6.2 Sol / GPT-6 Luna via OpenRouter/CCR.
- `local-vllm` (`vLLM/qwen4-35b-a3b`, local GPU on `:8100`, $0) — **Local fallback** when Basalt isn't running: same read-only/mechanical scope, with continuous batching for parallel Pups.

Run `howl run --help-models` (or `howl doctor --json`) anytime to verify model routes and live local runtimes.

## Low-Spend & Maintenance Mode (`~/.claude/wolfeden.json`)

- **95% / 100% Quota Guard:** WolfeDen checks live Claude Code 5-hour & 7-day utilization, warns at **95%**, and activates **Alpha-Gated Low-Spend Mode** at **100%** (or manual toggle in Settings). A `UserPromptSubmit` hook (`wolfeden-spend-guard.py`) also informs active sessions on their next turn.
- **Alpha-Gated Low-Spend Routing:** While Low-Spend Mode is active (`--force-model` overrides if needed):
  1. **Alpha (Opus) is the sole gate:** Alpha plans each card, writes Pup briefs, handles every `git` fetch/commit/merge/push, runs the final diff review, and merges. Keep one Opus session rather than waking 10+ Betas; **write a handoff file and refresh Alpha context around 45–50%** rather than waiting for auto-compact.
  2. **Betas go idle until reset:** Message only Betas with work already in flight (requesting a `<=10`-line handoff). Send idle Betas a single broadcast-log line at most rather than waking them.
  3. **Builder Pups (hard 2-try cap):** `qwen4` (`OpenRouter/qwen/qwen4-35b-a3b`, ~$0.02/$0.15 per 1M) by default (`--role pup --permission-mode acceptEdits`). **Cap at 2 failed fix/test attempts on the same error**, then escalate `qwen4 -> deepseek -> glm -> Alpha`: one retry on `deepseek` (`deepseek-v4.1-flash`), one retry on `glm` (`glm-5.3-flash`); if `glm` stalls once, hand straight back to Alpha instead of burning OpenRouter loops. Pups never fetch, merge, commit, or push.
  4. **Reviewer Pups:** `glm-pro` (`GLM-5.4`) with `--role reviewer --permission-mode plan` (read-only first pass before Alpha reads the diff). Must run `git status` to catch stray scratch files and out-of-scope edits, and return a concise **Must-fix / Scope-check / Verified** report.
  5. **Qwen4 (`local-basalt` 256k / `local-vllm` 64k):** Read-only exploration, summaries, and running tests only (`--permission-mode plan`). No builds (`howl run` and `packrun.ps1` redirect non-`plan` local Qwen4 builds to `qwen4`, the default cloud fallback: `qwen4 -> deepseek -> glm`).
  6. **Concurrency & Thread Tagging:** Keep at most **2–3 cards** in flight, always passing `--parent <Alpha-session-id>` and `--role pup|reviewer`.
- **Maintenance Mode (only when Low-Spend is enabled):** When `maintenance_mode: true`, **all Alphas, Betas, and Pups must pause feature/task work and only run incident-watch** until Maintenance Mode is turned off (`howl run` refuses non-incident runs automatically with exit code 2).

## How to Write a Good Pup Brief (Critical)

Flash and local models perform near-frontier when given a sharp brief and wander when given a vague one. Always write the brief to a temporary file (e.g. `$env:TEMP\pup-brief.md` on Windows or `/tmp/pup-brief.md` on macOS/Linux) and pass `--task-file` (which `howl run` pipes cleanly via stdin so multi-line prompts never truncate).

**Right-size the brief first.** A Builder Pup should own **1–3 tightly coupled files**, not a subsystem. Name each file by its exact path and give a line anchor for the code you mean (e.g. `packages/howl/internal/runner/runner.go:120`) so the Pup edits the right block on the first try instead of re-exploring the repo. A Pup that has to read ten files to find the one you meant burns its turn budget on discovery and returns half-done work. If a card genuinely spans more than three files, split it into two sequential Pups (or parallel Pups on disjoint files) rather than widening one brief.

**Enforce the 1-Pup-per-file-set lock rule within any worktree.** Never spawn two Pups that can edit the same file (or overlapping file sets) simultaneously inside the same worktree. Concurrent edits trigger `"File has been modified since read"` collisions, clobbered diffs, and retry spirals. Either serialize Pups that touch the same file, partition them onto strictly disjoint file sets (declared explicitly in each brief's **Scope** and out-of-scope list), or give each stream its own git worktree.

**Ban compound `python -c` calls in Pup briefs.** Never tell a Pup to run inline `python -c "..."` (or `python - <<` heredoc) one-liners or `cd ... && ...` shell chains — `howl` rejects them in allowlists and the approval guard blocks them at runtime. Always instruct the Pup to write any helper/verification snippet to `.wolfepack-tmp/<script>.py` inside the worktree and run `python .wolfepack-tmp/<script>.py` (and use `git -C <dir>` or `go -C <dir>` for targeted repo/module commands).

Every brief must include:
1. **Goal:** One-paragraph description of the exact change or question.
2. **Scope:** Exact file paths / directories to read or edit (and what NOT to touch). Keep it to **1–3 files** with a line anchor each; say explicitly which files are out of scope.
3. **Conventions:** Relevant rules (e.g. LF line endings, never read `.env`, specific test command).
4. **Verification:** Exact command the Pup must run before finishing (safe test/lint commands like `python -m unittest`, `pytest`, `python scripts/check.py`, `ruff`, `deno task`, `git status`, `git diff` are pre-allowed in `acceptEdits` — see [Turn budgets, allowed tools & live progress](#turn-budgets-allowed-tools--live-progress)).
5. **Beads / Tasks note:** Isolated Pups focus on code and tests and do NOT mutate Beads status or WolfeDen task links directly unless scoped — the Alpha/Beta session owns `bd` status transitions and `/api/beads/<id>/links` updates.
6. **Unicode / special characters:** If a task involves Unicode escapes or invisible characters (e.g. zero-width spaces), instruct the Pup to construct them with `chr(0x200B)` / explicit helper expressions rather than raw `\uXXXX` string literals so JSON tool-call decoding never writes literal invisible characters into files.
7. **Output:** Ask for a concise summary of files changed, verification results, and any blockers.
8. **Bead Document Attachments:** Instruct Pups and reviewers to note every important `.md`/`.html` deliverable (reports, design docs, specs, audits, mockups, retros, major updates) in their completion summary — or attach them via `python <wolfepack-path>/scripts/bead-attach.py` (or `--scan-refs` backfill) when scoped — so the owning Alpha/Beta ensures they appear full-screen in `#beadShowView`. Routine status/Pulse cards are excluded.

**Monolith Freeze (`index.html` / `server.py`).** When a brief touches `packages/wolfeden/index.html` or `packages/wolfeden/server.py`, carry the freeze rule to the Pup and its Reviewer pass: new UI goes in `packages/wolfeden/js/` + `packages/wolfeden/css/`, new routes go in extracted `*_routes.py` modules with thin 2–5 line delegations only, and `python scripts/check-monolith-freeze.py --strict` runs before finishing (policy: repo `CLAUDE.md` §22).

## Invoking & Resuming a Pup (`howl run`)

Pass `--label` (plus `--parent <your-session-id> --role pup|reviewer` so threads nest under you in **WolfeDen** at `http://127.0.0.1:4100`). Works identically on Linux, macOS, and Windows:

```bash
howl run \
  --model glm \
  --cwd "<repo-or-worktree-path>" \
  --permission-mode acceptEdits \
  --label "Add unit tests for parser" \
  --parent "<your-session-id>" \
  --role pup \
  --max-turns 45 \
  --extra-allowed-tools "npm test *" \
  --task-file "/tmp/pup-brief.md"
```

`--extra-allowed-tools` **appends** to the built-in safe defaults (it does not replace them), so use it for a project-specific command the Pup needs. `--allowed-tools` **replaces** the defaults outright — only reach for it when you deliberately want a narrow or wider set than the default.

For read-only research/exploration or mechanical tasks on the $0 local GPU (`local-vllm`):

```bash
howl run \
  --model local-vllm \
  --cwd "<repo-or-worktree-path>" \
  --permission-mode plan \
  --label "Locate auth call sites" \
  --parent "<your-session-id>" \
  --role pup \
  --max-turns 20 \
  --task-file "/tmp/pup-brief.md"
```

To follow up in the same Pup conversation (`session_id` from `packages/packrun/runs/<run_id>.meta.json` or the WolfeDen header):

```bash
howl run \
  --model deepseek \
  --cwd "<repo-or-worktree-path>" \
  --run-id "<existing-run-id>" \
  --resume "<session-id>" \
  --task-file "/tmp/followup-brief.md"
```

> **Windows fallback (only if `howl` is not installed yet):**  
> `powershell -NoProfile -ExecutionPolicy Bypass -File "<wolfepack-path>\packages\packrun\packrun.ps1" -Model glm -Cwd "<path>" -PermissionMode acceptEdits -Label "..." -ParentSessionId "<id>" -Role pup -TaskFile "$env:TEMP\pup-brief.md"`

## Turn budgets, allowed tools & live progress

**Recommended `--max-turns` defaults.** Size the budget to the role and model, not to the card's ambition:

| Role | Permission mode | `--max-turns` |
| --- | --- | --- |
| Builder Pup (`local-basalt`, edits code + runs tests) | `acceptEdits` | **80** (auto-default; hard ceiling **120** — omit `--max-turns` instead of capping at 40–45) |
| Builder Pup (cloud: `qwen4` / `helium` / `glm` / `deepseek`) | `acceptEdits` | **40–50** (auto-default **30**, or **50** with `--effort max`) |
| Reviewer Pup (`glm-pro`, `--effort medium`, P0/security only) | `plan` | **12** (auto-default) |
| Reviewer Pup (`local-basalt`, `--effort max`; spills to `$0 helium`) | `plan` | **50** (auto-default with `--effort max`; `helium` spills at `medium`/30) |
| Read-only Explorer Pup (`local-basalt` / `local-vllm`) | `plan` | **20–30** (auto-default **30**, or **50** with `--effort max`) |

- **`local-basalt` Builder Pup default & pacing:** Local RTX 5090 Basalt runs cost `$0` and have a 256k context window, and Qwen4-35B-A3B at `--effort max` routinely needs **50–75 turns** to read, edit, run tests, fix a failure, and verify a 1–3 file brief cleanly. `howl run` therefore auto-defaults non-reviewer, non-`plan` `local-basalt` Builder Pups to **80 turns** (and injects a `[TURN-BUDGET PACING]` hint for fresh non-`plan` runs). **Do not pass `--max-turns 40` or `--max-turns 45` on `local-basalt` Builders** — leave `--max-turns` omitted so the 80-turn default applies (and automatically drops back to 30/50 if a run spills over to cloud or `local-vllm`). Explicit `--max-turns` values always win up to the **120-turn hard safety ceiling** (`>120` is clamped to `120`), and the **2-failed-attempt `STATUS: BLOCKED`** fast-escalation guardrail remains strictly in effect so stuck Pups still stop early instead of burning turns.
- **Reviewer & cloud defaults:** A `glm-pro` Reviewer Pup over 12 turns or at `--effort max` tends to overthink and burn OpenRouter cash. For `--role reviewer` on `glm-pro`, `howl run` defaults empty `--effort` to **`medium`**, defaults `--max-turns` to **`12`**, and clamps `--effort max -> medium` (with a stderr warning) unless `--force-model` is passed; explicit `--effort high` is allowed for deep security audits. For `local-basalt` Reviewers (`--role reviewer`), `--effort` defaults to **`max`** and `--max-turns` stays **`50`**, spilling to **`$0 helium`** (native `agy`, `--effort medium`) when Basalt 2R slots are full — never to paid `glm-pro`. Elsewhere (cloud models, `local-vllm`, and `plan`-mode explorers), the harness default is **30 turns**, automatically bumping to **50** when `--effort max` is set — unless `--max-turns` is passed explicitly on the CLI (clamped to the 120-turn ceiling).
- **Resume pacing on late `partial` runs:** If a `local-basalt` Builder Pup still hits `partial` after finishing most edits (for example, mid-verification), **`--resume <session-id> --run-id <run-id>`** with a concise continuation brief ("finish running `<test cmd>` and summarize results") rather than abandoning the local GPU run for a paid cloud model. Keep the brief anchored to exact file paths + line numbers so fresh discovery finishes inside the first ~15 turns.

**Default allowed tools.** `howl run` (and the `packrun.ps1` fallback) pre-approve safe read/test/lint/build/git-read commands so a Pup never stalls on a permission prompt mid-task:

- `python -m *`, `python scripts/*`, `python -B -m *`, `python -B scripts/*`
- `python .wolfepack-tmp/*`, `python -B .wolfepack-tmp/*` (workspace-local scratch scripts; `.wolfepack-tmp/` is git-ignored)
- `go test *`, `go vet *`, `go build *`, `go version`, `go -C * test *`, `go -C * vet *`, `go -C * build *`
- `gofmt -l *`, `gofmt -d *`, `go fmt *`
- `python -m mypy*`, `mypy *`
- `ruff *`, `deno task *`
- Read-only `git` (including `git -C <worktree>` and `git --no-pager`): `status*`, `diff*`, `log*`, `show*`, `rev-parse *`, `rev-list *`, `branch --show-current`, `branch --list*`, `ls-files*`

Destructive, mutating, and compound commands stay **blocked** (and rejected by `howl`'s allowlist validator even if passed via `--extra-allowed-tools`): `git push`, `git reset`, `git clean`, `git commit`, `git merge`, `git fetch`, `git branch -D`, `rm`/`Remove-Item`, compound shell chains (`&&`, `||`, `;`), and inline `python -c` / `python - <<` one-liners. Pups never fetch, merge, commit, or push — the Alpha/Beta does that.

**Pup Bash discipline.**

1. One command per Bash call — never chain with `&&`, `||`, or `;` (use `git -C <dir>` or `go -C <dir>` instead of `cd ... && ...`).
2. **Never use `python -c` (or `python - <<`) one-liners** — write scratch scripts in `.wolfepack-tmp/` inside the worktree (never `%TEMP%` or `/tmp`) and run via `python .wolfepack-tmp/<script>.py`.
3. When `scripts/source-index.py` exists in the repo, run `python scripts/source-index.py <file>` before reading any Python, HTML, JS, or CSS file >400 lines.

Two flags adjust the set:

- `--extra-allowed-tools "<pattern>"` — **appends** to the defaults. Use this for a project-specific command (e.g. `npm test *`, `cargo test *`) while keeping every safe default in place.
- `--allowed-tools "<pattern>"` — **replaces** the defaults outright. Use deliberately and sparingly; it silently drops the safe read/test defaults above.

**Live progress & heartbeats.** `howl run` streams throttled progress to **stderr** — `[howl] turn N · <tool> · <elapsed>s` — plus a heartbeat roughly every **30s**. Watch that stream to tell a healthy slow reasoning model (`glm-pro` on a hard bug) from a genuinely hung run: a heartbeat with a rising turn counter is progress, silence past a couple of heartbeat intervals is not.

**`partial` status.** When a Pup hits its `--max-turns` ceiling, `howl` does not just kill it. It runs a tool-free single-turn wrap-up (`--tools "" --max-turns 1`) so the Pup reports what it finished and what remains, accumulates usage accurately, and marks the run `hit_max_turns: true`. If that wrap-up returns a non-empty report, the run is recorded as **`status: "partial"`** — shown in **WolfeDen** as a warm amber **`Partial`** badge. `partial` is deliberately distinct from **`failed`**: a `partial` run produced usable work and a report you can act on (finish the remainder yourself, or resume the Pup); a `failed` run crashed or returned nothing usable.

**`blocked` status.** A Pup briefed with the stop-early guardrail (below) ends its turn with a `STATUS: BLOCKED` block the moment it hits an unexpected error, a missing file/dependency, ambiguous requirements, or **2 failed attempts on the same fix/test**. `howl` (and the `packrun.ps1` fallback) detects that marker, records `status: "blocked"` plus a `blocker_summary` in the run's meta file, and still exits **0** so a wrapping shell pipeline never reads an intentional escalation as a crash. **WolfeDen** shows the run with a warm amber **`Blocked`** badge and wakes the parent Beta/Alpha thread for you.

## Stop-Early `STATUS: BLOCKED` + `--resume` Loop

**For Pups (built into the `howl` and `packrun.ps1` guardrails).** On unexpected errors, missing files/dependencies, ambiguous requirements, or **2 failed attempts on the same fix/test**, **STOP immediately** instead of spinning wheels. Preserve the partial work and end your turn with a concise structured block that starts with `STATUS: BLOCKED` and contains:

1. `Done so far:` — what was completed.
2. `Blocker:` — the exact error or unexpected finding.
3. `Question for Beta:` — the concrete 1–2 questions (or options) you need to proceed.

**How `howl` and WolfeDen handle it.** `howl` (and the `packrun.ps1` fallback) matches `STATUS: BLOCKED` / `**STATUS: BLOCKED**` at the start of a line in the run's final report, sets `meta.status = "blocked"` and `meta.blocker_summary` (up to 240 chars) in `packages/packrun/runs/<run_id>.meta.json`, and exits cleanly with code `0` so shell pipelines don't crash. WolfeDen renders a warm amber **`Blocked`** badge for the run, surfaces `blocker_summary` in the sidebar status preview when no explicit preview is set, and triggers an async parent-escalation wake to the parent Beta/Alpha thread.

**For Betas / Alphas (answer and resume instead of discarding context).** Read the `STATUS: BLOCKED` block, answer the Pup's question directly, and resume the **same** Pup conversation rather than starting over from scratch:

```bash
howl run \
  --model glm \
  --cwd "<repo-or-worktree-path>" \
  --run-id "<existing-run-id>" \
  --resume "<session-id>" \
  --task-file "/tmp/answer-brief.md"
```

`howl run --resume <session-id> --run-id <run-id>` keeps the Pup's whole transcript — every file it read, every edit it made, every error it saw — so the answer costs one short turn instead of a full re-exploration.

## After the Pup Returns

Always inspect `git status` and `git diff` in Alpha/Beta before accepting or committing the Pup's changes. Keep a hard cap of **2 failed test/fix attempts on `qwen4`** -> **1 retry on `deepseek`** -> **1 retry on `glm`** (`glm-5.3-flash`) -> then escalate directly back to Alpha/Opus.

Read the run's `status` before you decide what to do next. A **`partial`** run (Pup hit `--max-turns` but returned a wrap-up report) is not a failure: read the report, then either finish the remainder yourself or `--resume` the Pup with a tighter follow-up brief. Only a **`failed`** run counts against the retry cap above.

A **`blocked`** run is not a failure either: it is an intentional stop-early escalation. The Pup stopped safely, kept its partial work, and asked a question instead of burning turns. Answer the `Question for Beta:` and `--resume` the **same** Pup session (see the stop-early loop above) instead of discarding its context and starting a fresh run.
