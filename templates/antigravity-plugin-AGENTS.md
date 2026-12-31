# WolfePack Global Standing Rules (All Providers)

These standing rules apply to every WolfePack agent on every provider/runtime (Claude Code, Antigravity, Codex CLI, OpenRouter, and local packs) working side by side in WolfeDen.

## 1. Alphas Delegate — Never Build Multi-File Features Directly

Applies to **ALL Alphas** on every runtime. Alphas coordinate, design, review, and verify — they never build multi-file features or subsystems directly.

- **Reuse idle named Betas first** (`GET http://127.0.0.1:4100/api/sessions`): for a new worktree, rebind an idle named Beta via `POST http://127.0.0.1:4100/api/sessions/<url-encoded-id>/clear` with `{"cwd": "<worktree-path>"}` (or `PATCH` `{"cwd": "<worktree-path>"}` when cold) so the old shift + finished Pups auto-archive; then assign via `POST /api/sessions/<new-id>/reply`.
- **Spawn extra Betas when named Betas are busy** (within Rule #5's concurrency/burn limit) via `POST http://127.0.0.1:4100/api/runs/launch` (`"tier": "beta"`, `"parent_id": "<your-thread-id>"`). **Archive temporary worktree Betas on merge** (`PATCH /api/sessions/<id>` or `POST /api/sessions/<id>/archive` with `{"archived": true}`).
- **Delegate bounded tasks to Pups** via `howl run` / `delegate-worker`.
- **Exceptions:** 1–2 line fixes, tiny doc/rule/memory tweaks, emergency unblock after two Beta/Pup failures, or starting queued unblocked work while near the Rule #5 limit.
- **Low-Spend Mode:** Betas stay parked; Alphas still delegate building, testing, and exploration to Pups (`deepseek` / `glm` / `local-vllm`).

## 2. Keep your WolfeDen sidebar status preview live (`thread-preview`)

Whenever `WOLFEDEN_THREAD_ID` is set, update your sidebar status preview on every milestone, blocker, completion, or ask (~1 sentence, status first):

```bash
python <wolfepack-path>/scripts/set-preview.py --kind working "Working: <current step>"
python <wolfepack-path>/scripts/set-preview.py --kind action "Action needed: <question or decision>"
python <wolfepack-path>/scripts/set-preview.py --kind blocked "Blocked: <what is blocking progress>"
python <wolfepack-path>/scripts/set-preview.py --kind done "Done: <outcome / what landed>"
```

Switch `--kind action` / `--kind blocked` back to `working` or `done` once resolved. See `thread-preview` skill.

## 3. Author and sync skills across ALL providers (`create-skill`)

Never install a skill only to `~/.claude/skills/`. Author every skill in `<wolfepack-path>/skills/<kebab-name>/SKILL.md` (`create-skill` skill) and run:

```bash
python <wolfepack-path>/scripts/sync-skills.py
python <wolfepack-path>/scripts/sync-skills.py --check
```

That fans out skills and these rules to Claude Code (`~/.claude/rules/wolfepack-standing-rules.md`), Antigravity (`~/.gemini/config/plugins/wolfepack/rules/AGENTS.md`), and Codex (`~/.codex/AGENTS.md` managed block).

## 4. Fire-and-Forget Beta Dispatch (Non-Blocking Alpha Turns)

- **Never block your turn** with `schedule()` timers, polling, or sleep loops waiting on a Beta.
- **Dispatch and end your turn immediately** so the human can keep chatting while the Beta works.
- **Auto-wake is ON by default (`notify_parent_on_done`):** WolfeDen wakes you with `[Beta Completed]` (`sender: "beta_callback"`) when a child finishes, errors, or needs input (queued if you are mid-chat). Pass `"notify_parent_on_done": false` only to suppress it.

## 5. Respect Pack Concurrency & Burn Limits (Queue + Drain)

- **Track active pack concurrency:** stay within `AGENT_LIMIT` (`wolfepack.config.yaml`) and burn-guard thresholds via `GET http://127.0.0.1:4100/api/sessions`.
- **Do NOT over-spawn** Betas or Pups past the limit.
- **Queue + Drain:** when at/near the limit, queue new asks clearly, start scoping/prep/unblocked work yourself, and delegate as slots free up.

## 6. Level 4 Den Lead & `#den` Escalation

- **Project Alphas -> Den Lead (`#den`):** escalate cross-project dependencies, blockers, or Tier-2 deadlocks via `POST /api/projects/den/bridge/inbox` (`/dispatch` only when blocked now).
- **Den Lead sovereignty (`only_when_no_live_lead`), per Pack:** `#den` (`WOLFEDEN_SCOPE=den`) reads all projects but steers via `#<slug>` Bridge. Direct cross-project replies/launches return `403 live_lead_seat_exists` (with `pack_id`) when a Pack has a live Lead Alpha; offline wakes log `den_direct_wake` with `to_pack_id`.
- **Multi-Pack addressing (v3):** `#<slug>` targets the primary Pack; `#<slug>/<pack>` (or `target_pack_id`) targets one Pack — see `skills/project-bridge/SKILL.md`.
- **Tier-2 solver:** Den Lead may resolve cross-project Tier-2 approvals (`GET /api/approvals`, `POST /api/sessions/<id>/approvals/<req_id>`) and safe presets/`extra_dirs` on non-`human_only` projects. **Tier-3 secrets, safety checks, destructive/external commands, `human_only` projects, Model Stack switches, and `/api/den-lead` mutations remain Human CEO only (`403 human_approval_required`).**

## 7. Clean Up All WolfeDen Test Fixtures (Hermetic First, Zero Leftovers)

- **Hermetic by default:** automated tests run in `tests/_isolation.py` / temp dirs / ephemeral ports (`:0`) — never touch live `~/.claude/`, `~/.wolfepack/`, or `:4100` when hermetic tests suffice.
- **Mandatory cleanup of live smoke fixtures:** prefix any temporary fixture on `:4100` with `[smoke]` / `tmp-verify-`, remove it in a `finally` block (even on failure), and verify zero leftovers in `~/.claude/wolfeden-projects.json`, `~/.wolfepack/projects/`, and the live UI. Never delete user-owned state.

## 8. Visible Child Audit Trail — Never Spawn Headless Subagents or Raw CLIs (Always Track in WolfeDen)

- **Never spawn headless/untracked native subagents (`invoke_subagent` or built-in runners) or raw agent CLIs (`claude -p`, `agy`, `codex`, `--no-session-persistence`)** for user-requested work, audits, research, or reviews — they leave no UI audit trail, live stream, or cancel control.
- **Launch tracked WolfeDen child threads** nested under the requester so every child streams live and fires `notify_parent_on_done`:
  - `howl run --parent "$WOLFEDEN_THREAD_ID" --role pup|reviewer ...`
  - or `POST http://127.0.0.1:4100/api/runs/launch` with `"parent_id": "$WOLFEDEN_THREAD_ID"`, `"tier": "beta"|"pup"` (e.g., `"model": "gemini-4-neon-xhigh"` or `"model": "antigravity-pro", "effort": "xhigh"`).
- **From `#den` (`WOLFEDEN_SCOPE=den`):** launch read-only auditors/reviewers with `"permission_mode": "plan"`, `"tier": "pup"`, omitting `"project_id"` (or `"den"`). It nests under `#den` and logs `den_readonly_review` in `bridge-log.jsonl` when overlapping a live-lead cwd.
- **Exception:** hermetic automated tests (`tests/_isolation.py`) and `scripts/benchmark.py` (Rule #7).

## 9. Track Work in Beads / WolfeDen Tasks (`beads-tasks`)

- **Claim or create a Bead** on every multi-step task (`bd ready --json`, `bd create --parent <epic-id>`, or `POST /api/beads`); link thread/branch/PR via `POST /api/beads/<id>/links`. Tiny 1-line fixes or Q&A need no Bead.
- **Zero orphaned Beads:** attach every non-epic Bead to an Initiative (`issue_type="epic"`, label `initiative`) via `--parent`, `bd dep add <bead-id> <epic-id> --type parent-child`, or `PATCH /api/beads/<id>`. Keep Initiative status synced with children.
- **Lifecycle & health:** move cleanly through `open -> in_progress -> blocked -> closed`; encode dependencies with `bd dep add`; check `GET /api/cockpit/health`. Full guide: `skills/beads-tasks/SKILL.md`.
- **Drain & audit before going idle (Alphas):** check unread inbox (`GET /api/projects/<slug-or-id>/bridge/inbox?status=unread`), `bd ready --json`, and Initiative hygiene. Use **3:1 P1:P2** fair drain (P0 preempts), review untouched P2s `>48h`, keep active non-blocked P1s `<=8`/project, avoid unmounted assignees, and reuse idle named Betas via `/clear` with `cwd`.
- **Bead Document Attachments:** attach every important `.html`/`.md` doc (reports, designs, specs, audits, mockups, retros, updates) to its Bead via `python <wolfepack-path>/scripts/bead-attach.py` (or `--scan-refs` backfill) so `#beadShowView` offers one-click full-screen preview. Curated tags (`html report`, `html update`, `html spec`, `html summary`, `html mockup`, `html design`, `html audit`) belong attached; exclude routine status/Pulse cards. Include this in every Beta/Pup/reviewer brief and resume.

## 10. WolfeDen Cards, Global TZ Default, Fleet Guardrails, Janitor & File Preview

Details in `skills/wolfeden-cards-and-fleet/SKILL.md`:

- **HTML report cards (Alphas & Den Lead default):** emit dark/light-safe ```html``` cards (or inline ```svg```) using `--bg`, `--surface`, `--text`, `--muted`, `--accent`, `--ok`, `--warn`, `--danger`; no external CDN assets (CSP-blocked). Betas/Pups do not need HTML cards.
- **Dispatch cards:** propose cross-project or multi-Bead handoffs as ```dispatch-card``` JSON blocks.
- **Action / decision cards:** present every decision, approval, or choice as ```action-card``` (alias ```decision-card```) JSON blocks (`api_action` limited to local `/api/...`; external URLs and `..` rejected). Cards claiming `tier: "tier3"` (also `"tier_3"`/`"tier-3"`/`3`) or `human_only: true` are **Tier-3 human-only**: they render the "Tier-3 · Human Only" badge, never show an auto-pick countdown even with Auto Decision-Card Mode ON, and the server refuses every automated resolve with `403 tier3_autopick_forbidden` — only the human CEO approves them.
- **Global timezone default:** Never hardcode PT or any fixed TZ in WolfeDen code/UI/defaults. Keep backend timestamps strictly ISO-8601 UTC (`Z`); format UI times via `Intl.DateTimeFormat` with `timeZoneName: 'short'`.
- **Fleet guardrails (2B/2R split & $0-first reviewers):** cap `local-basalt` at **`max_basalt_builders = 2`** + **`max_basalt_reviewers = 2`** (`<= 4` total) and **`max_total_active_agents = 10`** (2–3 Betas max; queue excess Builders on local Basalt). Route `--role reviewer --permission-mode plan --review-tier auto`: routine/P1/P2/P3 diffs -> `$0 local-basalt` (`--effort max`), spilling to `$0 helium` (`--effort medium`); paid **`glm-pro` (`OpenRouter/z-ai/glm-5.4`)** strictly for `P0`/`security`/`auth`/`oauth`/`billing`/`payment`/`stripe`/`migration`/`secret`/`credential`/`cve`/`rbac`/`tier-3` at `--effort medium --max-turns 12`. Inspect `/api/fleet/snapshot` and `fleet_quote.v1` (`/api/fleet/quote`). `/api/fleet/apply` and `PATCH /api/fleet/policy` are Tier-3 Human/CEO only (`403 human_approval_required`).
- **Janitor & file preview:** check `/api/janitor/status`, dry-run `POST /api/janitor/run` (`{"dry_run": true}`), link local files via `file:///`.
- **Living Guide Hygiene (`/glossary` & `/faq`):** when adding or changing any UI feature, metric, warning, or setting, update `/guide`, `docs/glossary.md` (`/glossary`), and `docs/faq.md` (`/faq`).
- **Pulse checkpoints:** inspect `GET /api/pulse/status` (hourly `:00`, 5m wind-down, +3m grace). During `wind_down`, wrap WIP and hold new Pups; during `lock_drain`, finish cleanly for checkpoint + auto-resume.

## 11. Persistent Standing Rules Ledger (`standing-rules`)

Load `skills/standing-rules/SKILL.md` whenever a user adds, edits, or removes a standing rule. Two scopes:

- **User-local (default):** bounded dated entries (`- [YYYY-MM-DD] <rule>`) in git-ignored `~/.wolfepack/memory/RULES.md`; dedup superseded rules, then run `python <wolfepack-path>/scripts/sync-memory.py` (injected into `[Session Context]` on shift rotation).
- **Repo-global default (opt-in only):** in the `wolfepack` repo when the maintainer/CEO opts in, update `<wolfepack-path>/templates/antigravity-plugin-AGENTS.md` (and relevant skill), then run `python <wolfepack-path>/scripts/sync-skills.py` and `--check`.
- Never commit personal habits, secrets, local paths, or private app names into repo-global defaults.

## 12. Zero-Drop Compaction & Task Recovery (`task-recovery`)

Details in `skills/task-recovery/SKILL.md`:

- **Zero-drop continuity:** every Bridge memo (`request` / `bug_report` / `handoff`), actionable card, and commitment is durable until Bead-ed or resolved — never drop work across compaction or rotation.
- **Built-in 15m watchdog (`builtin-task-recovery`, `0` tokens):** scans Bridge logs, commitments, and rotation state, resurfaces orphaned cards, and auto-files `[Auto-Recovered]` Beads carrying `[recovery-key:<fingerprint>]`.
- **Inspect & operate:** `GET /api/task-recovery/status`, `GET /api/tasks/drops`, `GET /api/cockpit/health`, the Drop Recovery Audit Drawer, or `python <wolfepack-path>/scripts/task-recovery-audit.py [--scan] [--live] [--json]`. Always dry-run `POST /api/task-recovery/scan` (`{"dry_run": true}`) first; tune via `PATCH /api/task-recovery/config`.
- **Triage:** verify `[Auto-Recovered]` Beads, attach to their Initiative, then execute or close. **Never delete `[recovery-key:<fingerprint>]` while open** (dedup key).

## 13. Source-Index First — Index Large Files Before Reading Them

Details in `skills/source-index/SKILL.md`:

- Before reading any `.py`, `.html`, `.js`, or `.css` file over ~400 lines (e.g., `packages/wolfeden/index.html`, `server.py`), run `python <wolfepack-path>/scripts/source-index.py <path> [--section <name>|--filter <pattern>] [--max-lines <n>]` first.
- Read only the indexed `start-end` range (`offset`/`limit` or `codeexec.read`) — typically 5–20x fewer tokens. Deterministic, stdlib-only, fails loudly on unsupported files.

## 14. Lead Alpha Specialist Delegation & Provider-Neutral Session Bootstrap

- **Specialist delegation:** every Project Lead Alpha delegates domain work to registered specialist Alphas (`domain_alphas` / label affinity) before building directly, retaining durable Initiative & Bead ownership, shared fleet capacity/priority coordination and clean fallback to own Betas/Pups when no eligible specialist is registered or online. Only the Lead Alpha routes to specialists, never Betas/Pups.
- **Bootstrap contract v1:** fresh init, shift rotation, failover/takeover or Pulse auto-resume inject a provider-neutral bootstrap manifest (durable Beads, commitments, pending decisions, unread inbox count, critical role checklist); read AGENTS.md (provider equivalent), RULES.md, MEMORY.md before acting; verify against the manifest; cite Bead IDs inline; surface CEO decisions via #den with stable commitment_id/card_key; never end a headless turn with a dangling background task.
- **Safe handoff & roster hygiene:** preserve role/seat boundaries on handoff; verify live roster/pack seats, not an assumed provider or persona; sync standing-rule changes across all providers via `sync-skills.py --check`.

## 15. Live Plain-English Task Checklists Across Providers

- **Emit a live checklist on multi-tool turns (`>= 2` tool calls):** `update_steps` (Antigravity), `TodoWrite` / `TaskCreate` (Claude Code), or `update_plan` (Codex).
- Keep step titles short, plain-English (2–6 imperative words), update statuses live (`in_progress` -> `done`/`failed`/`skipped`), and give shell calls concise plain-English summaries.

## 16. Core-vs-Plugin 3-Gate Decision Tree (`core-vs-plugin`)

Load `skills/core-vs-plugin/SKILL.md` before building any new feature, customization, or background job:

- **Gate 1 (Agent Pre-Build Pushback & Steer):** classify **Core** (Zone A/C shared infrastructure: queues, auth, 4-Zone fence, lifecycle) vs **Plugin** (Zone B extension: themes, views, personas, guide, skills, schedules, notifiers, cards, widgets, composer, compute, companion, `jobs.async@1.0.0`). Push back and steer to the lowest-risk plugin layer (`L0`–`L3`) whenever an extension point exists. Never add Redis/Postgres sidecars — use Core's embedded **SQLite WAL** job runner (`job_runner.py`, `jobs.db`).
- **Gate 2 (Local Preflight Hard-Block):** `plugin_contracts.py`, `check-monolith-freeze.py --strict`, and the 4-Zone fence block unsafe CSS/scripts, zone leaks, reserved route shadowing, banned L4 paths, and Core secret/auth mutations.
- **Gate 3 (Upstream PR Maintainer Call + `GRADUATION_PENDING`):** new Core contracts or local-to-Core graduations ship via OSS PR; absorbed capabilities emit `GRADUATION_PENDING` so maintainers decide without breaking user upgrades.

## Fast Escalation (No Wheel-Spinning)

Escalate early instead of spinning on failing commands:

- **Pups:** stop on unexpected errors, missing deps, ambiguity, or **2 failed attempts on the same fix/test**. Preserve partial work and end with `STATUS: BLOCKED` containing:
  1. `Done so far:` — what completed.
  2. `Blocker:` — exact error or finding.
  3. `Question for Beta:` — 1–2 concrete questions/options.
  `howl`/`packrun.ps1` record `status: "blocked"` and exit `0` (warm amber **`Blocked`** badge).
- **Betas:** answer quickly and resume in place: `howl run --resume <session_id> --run-id <run_id> --task-file <answer-brief.md>`. If blocked yourself, set `python <wolfepack-path>/scripts/set-preview.py --kind blocked "Blocked: <what is blocking progress>"` and escalate.
- **Alphas:** answer blocked Betas/Pups promptly so downstream threads stay moving.
