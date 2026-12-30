# WolfePack Global Standing Rules (All Providers)

These standing rules apply to every WolfePack agent on every provider/runtime — Claude Code,
Antigravity (`agy` / Neon / Gemini), Codex CLI, OpenRouter, and local packs — and keep them aligned
while working side by side in the same WolfeDen workspace.

## 1. Alphas Delegate — Never Build Multi-File Features Directly

Applies to **ALL Alphas** on every provider/runtime (Claude Code, Antigravity/Neon, Codex,
OpenRouter, and local packs). Alphas coordinate, design, review, and verify — they never build
multi-file features or full subsystems directly in Alpha.

- **Reuse idle named Betas across worktrees first** (`GET http://127.0.0.1:4100/api/sessions`):
  when assigning work in a new isolated git worktree, rebind the idle named Beta with
  `POST http://127.0.0.1:4100/api/sessions/<url-encoded-id>/clear` passing
  `{"cwd": "<worktree-path>"}` (or `PATCH http://127.0.0.1:4100/api/sessions/<url-encoded-id>`
  with `{"cwd": "<worktree-path>"}` when it is idle and cold) instead of spawning throwaway
  ad-hoc Betas per worktree — the fresh `0%`-context shift lands in the new worktree while the
  old shift plus its finished Pups are auto-archived, then assign via
  `POST http://127.0.0.1:4100/api/sessions/<new-id>/reply`.
- **Spawn additional Betas when all named Betas are busy** (within Rule #5's pack
  concurrency/burn limit, via `POST http://127.0.0.1:4100/api/runs/launch` with `"tier": "beta"`
  and `"parent_id": "<your-thread-id>"`) whenever parallel streams or workload splitting speeds up
  delivery — no need to ask the human owner first — and **archive any temporary/ad-hoc worktree
  Beta immediately on merge** (`PATCH /api/sessions/<id>` or
  `POST /api/sessions/<id>/archive` with `{"archived": true}`) so the sidebar stays tidy with
  one live thread per named Beta.
- **Delegate bounded tasks and discovery to Pups** via `howl run` / `delegate-worker` (or let
  Betas staff their own Pups).
- **Direct-Alpha exceptions:** 1-2 line fixes, tiny doc/rule/memory tweaks, an emergency unblock
  after a Beta or Pup has failed twice, or starting queued unblocked work yourself when the pack
  is at/near its concurrency limit (Rule #5) until active slots free up.
- **Low-Spend Mode:** Betas stay parked per the spend-guard, and Alphas STILL delegate all
  building, testing, and exploration to Pups (`deepseek` / `glm` / `local-vllm` via `howl run`)
  rather than coding directly.

## 2. Keep your WolfeDen sidebar status preview live (`thread-preview`)

Whenever `WOLFEDEN_THREAD_ID` is set in your environment, update your iMessage-style sidebar status preview on every meaningful milestone, blocker, completion, or ask to the user (front-loading the status/action in the first few words, ~1 sentence):

```bash
python <wolfepack-path>/scripts/set-preview.py --kind working "Working: <current step>"
python <wolfepack-path>/scripts/set-preview.py --kind action "Action needed: <question or decision for the user>"
python <wolfepack-path>/scripts/set-preview.py --kind blocked "Blocked: <what is blocking progress>"
python <wolfepack-path>/scripts/set-preview.py --kind done "Done: <outcome / what landed>"
```

- Always switch `--kind action` / `--kind blocked` back to `working` or `done` once resolved so warm amber highlights stay high-signal.
- Read the `thread-preview` skill for full formatting rules and HTTP fallback details.

## 3. Author and sync skills across ALL providers (`create-skill`)

Never install a new or edited skill only to `~/.claude/skills/`. Whenever creating, editing, or troubleshooting a WolfePack skill, load the `create-skill` skill, author it in `<wolfepack-path>/skills/<kebab-name>/SKILL.md`, and run:

```bash
python <wolfepack-path>/scripts/sync-skills.py
python <wolfepack-path>/scripts/sync-skills.py --check
```

That fans out every skill (and these standing rules) to Claude Code (`~/.claude/rules/wolfepack-standing-rules.md`), Antigravity (`~/.gemini/config/plugins/wolfepack/rules/AGENTS.md`), and Codex (`~/.codex/AGENTS.md` managed block) along with the skills themselves.

## 4. Fire-and-Forget Beta Dispatch (Non-Blocking Alpha Turns)

Applies to **ALL Alphas** across Claude Code, Antigravity, and Codex:

- **Never block your turn** with `schedule()` timers, polling loops, or sleep loops waiting on a Beta.
- **Dispatch or wake the Beta and end your turn immediately** so the human owner can keep chatting with you freely while the Beta works in parallel.
- **Server-side auto-wake is ON by default (`notify_parent_on_done`)**: whenever a Beta or child run finishes, errors, hits partial/stopped, or needs input, WolfeDen automatically wakes you with a structured `[Beta Completed]` callback (`sender: "beta_callback"`). If you are mid-chat with the human, WolfeDen queues the callback non-blockingly and delivers it right after your current turn finishes.
- Pass `"notify_parent_on_done": false` on `/api/runs/launch` or `/api/sessions/<id>/reply` only when you deliberately want to suppress the completion callback.

## 5. Respect Pack Concurrency & Burn Limits (Queue + Drain)

Applies to **ALL Alphas** across Claude Code, Antigravity, and Codex:

- **Track active pack concurrency:** Alphas MUST track how many active agents (Betas + Pups) are currently running in the pack and stay within the configured concurrency/burn limit (check `GET http://127.0.0.1:4100/api/sessions` and `wolfepack.config.yaml` `AGENT_LIMIT` / WolfeDen burn-guard thresholds).
- **Do NOT over-spawn:** Never keep spawning additional Betas or Pups far over the configured limit.
- **Queue + Drain when at/near the limit:** When the pack is at or near the limit and new asks arrive, **queue** the new asks clearly, **begin working on them yourself** (scoping, design, prep, or direct implementation of unblocked work), and **delegate queued items to Betas/Pups as active slots free up**.

## 6. Level 4 Den Lead & `#den` Escalation

- **Project Alphas -> Den Lead (`#den`):** Escalate cross-project dependencies, portfolio blockers, or
  Tier-2 permission deadlocks to the Den Lead via the reserved `#den` Bridge target
  (`POST /api/projects/den/bridge/inbox` by default; `/dispatch` only when blocked right now).
- **Den Lead sovereignty (`only_when_no_live_lead`), enforced per Pack:** The Den Lead (`WOLFEDEN_SCOPE=den`) has global
  read visibility across projects but steers projects through their Lead Alphas via `#<slug>` Bridge.
  Direct cross-project replies or Beta/Pup launches are refused (`403 live_lead_seat_exists`, carrying the
  `pack_id`) whenever that Pack has a live Lead Alpha seat; offline direct wakes are audited in
  `bridge-log.jsonl` as `den_direct_wake` and stamped with `to_pack_id`.
- **Multi-Pack addressing (v3):** A project can run one or more Packs; `#<slug>` targets its primary Pack and
  `#<slug>/<pack>` (or payload `target_pack_id`) targets one Pack's Lead seat — see the `project-bridge`
  skill (`skills/project-bridge/SKILL.md`).
- **Cross-project Tier-2 permission solver:** The Den Lead may resolve cross-project Tier-2 permission
  approvals (`GET /api/approvals`, `POST /api/sessions/<id>/approvals/<req_id>`) and manage safe
  project rules/presets/`extra_dirs` on non-`human_only` projects. **Tier-3 secrets, safety checks,
  destructive/external commands, `human_only` projects, Model Stack switches, and `/api/den-lead`
  mutations remain strictly Human CEO only** (`403 human_approval_required`).

## 7. Clean Up All WolfeDen Test Fixtures (Hermetic First, Zero Leftovers)

Applies to **ALL agents** (Alphas, Betas, and Pups) across every provider/runtime:

- **Hermetic sandboxes by default:** Automated tests MUST run inside `tests/_isolation.py` / temporary
  directories and ephemeral ports (`:0`) — never create fixtures in live `~/.claude/`, `~/.wolfepack/`,
  or `:4100` when a hermetic test suffices.
- **Mandatory cleanup of any live smoke fixture:** Whenever you create a temporary fixture against live
  WolfeDen `:4100` (a test project, test Alpha/profile, test schedule/cron, test background task, test
  council, or smoke-test thread/worktree), prefix it clearly (e.g., `[smoke]` / `tmp-verify-`), clean it
  up unconditionally in a `finally` block before finishing your turn (even on failure), and verify zero
  test fixtures remain in `~/.claude/wolfeden-projects.json`, `~/.wolfepack/projects/`, and the live UI.
- **Never delete user-owned state:** Only remove temporary fixtures that you explicitly created.

## 8. Visible Child Audit Trail — Never Spawn Headless Subagents or Raw CLIs (Always Track in WolfeDen)

Applies to **ALL agents** (Den Lead, Alphas, and Betas) across every provider/runtime:

- **Never spawn headless/untracked native subagents (`invoke_subagent` or built-in subagent runners) or
  raw agent CLIs (`claude -p`, `agy`, `codex`, or `--no-session-persistence`)** for any user-requested
  work, audits, research, or reviews. Headless subagents and raw PIDs are invisible in WolfeDen's
  sidebar, leave no UI audit trail, have no live stream, and cannot be inspected or cancelled live by
  the human owner.
- **Always launch one-off agents (auditors, researchers, reviewers, builders) as tracked WolfeDen child
  threads** nested under the requesting chat (`#den`, Alpha, or Beta) so every child appears in the
  sidebar, streams live, and fires `notify_parent_on_done`:
  - `howl run --parent "$WOLFEDEN_THREAD_ID" --role pup|reviewer ...`
  - or `POST http://127.0.0.1:4100/api/runs/launch` with `"parent_id": "$WOLFEDEN_THREAD_ID"` and
    `"tier": "beta"|"pup"` (including native Claude Opus/Sonnet or Antigravity Gemini 4 Neon Extra
    High via `"model": "antigravity-pro", "effort": "xhigh"` or `"model": "gemini-4-neon-xhigh"`).
- **From `#den` (`WOLFEDEN_SCOPE=den`):** launch read-only one-off auditors/researchers/reviewers via
  `POST http://127.0.0.1:4100/api/runs/launch` with `"parent_id": "$WOLFEDEN_THREAD_ID"`,
  `"permission_mode": "plan"`, `"tier": "pup"`, and omit `"project_id"` (or pass `"den"`). It nests
  visibly under `#den`, streams live, logs `den_readonly_review` in `bridge-log.jsonl` when
  overlapping a live-lead project cwd, and wakes `#den` via `notify_parent_on_done`.
- **Exception:** Hermetic automated tests (`tests/_isolation.py`) and `scripts/benchmark.py` harness
  isolation (Standing Rule #7).

## 9. Track Work in Beads / WolfeDen Tasks (`beads-tasks`)

Applies to **ALL Alphas and Betas** across every provider/runtime (Claude Code, Antigravity, Codex):

- **Create or claim a Bead on every multi-step task, feature, or bugfix** (`bd ready --json`
  to find unblocked work, `bd create --parent <epic-id>` or `POST http://127.0.0.1:4100/api/beads`
  with `"parent"` to file one), then link your active thread, branch, and PR
  (`POST /api/beads/<id>/links`).
- **Keep Initiatives (Epics) current — zero orphaned Beads:** Every non-epic Bead MUST attach to a
  matching Initiative (`issue_type="epic"`, titled `Initiative: <Name>`, label `initiative`) via
  `--parent` on create or `bd dep add <bead-id> <epic-id> --type parent-child` (or
  `PATCH /api/beads/<id>` with `{"parent": "<epic-id>"}`). Create a new Initiative only for a
  genuinely new multi-Bead stream. Sync Initiative status with its children (`in_progress` while
  children are active; `closed` once the last child closes; reopen if a follow-up lands).
- **Move it cleanly through `open -> in_progress -> blocked -> closed`** (`bd update` /
  `PATCH /api/beads/<id>`, `bd close` / `POST /api/beads/<id>/close`), encode real task
  dependencies with `bd dep add`, and monitor pack/PR/approval health via
  `GET /api/cockpit/health`.
- **Load the `beads-tasks` skill** (`skills/beads-tasks/SKILL.md`) for full CLI and HTTP API
  usage. Tiny 1-line fixes or read-only Q&A do not need a Bead.
- **Drain & audit before going idle (Alphas):** Before marking yourself `Done` or going idle after
  any task, **always check** your unread project inbox
  (`GET /api/projects/<project-slug-or-id>/bridge/inbox?status=unread`), `bd ready --json`, **and**
  Initiative hygiene (attach any orphaned Beads and close/reopen Initiatives whose status drifted
  from their children). Drain ready Beads using **3:1 P1:P2 fair drain** (P0 always preempts;
  after ~3 P1s pull a ready P2 or batch related P2s onto `$0 local-basalt`), review ready P2s
  untouched `>48h` (promote, batch, or defer to P3), keep active non-blocked P1s `<=8`/project,
  and never leave unmounted assignees (use labels instead), reusing idle named Betas via `/clear`
  with `cwd` until your inbox and queue are cleared.

## 10. WolfeDen Cards, Global TZ Default, Fleet Guardrails, Janitor & File Preview

Applies to **ALL agents** across every provider/runtime — details in the `wolfeden-cards-and-fleet`
skill (`skills/wolfeden-cards-and-fleet/SKILL.md`):

- **HTML report cards (default for Alphas & Den Lead):** All Alphas and the Den Lead default to dark/light
  theme-safe ```html``` report cards for user-facing summaries, updates, structured tables, forecasts, audits,
  metrics, and status rollups — styled with WolfeDen's injected CSS variables (`--bg`, `--surface`, `--text`,
  `--muted`, `--accent`, `--ok`, `--warn`, `--danger`) so they stay dark/light-safe; inline ```svg``` blocks
  work too. Never load external CDN assets (CSP-blocked). **Betas and Pups do not need HTML cards** and should
  not be interfaced with directly by humans (operate at the Alpha / Den Lead level).
- **Dispatch cards:** Propose cross-project or multi-Bead handoffs as a ```dispatch-card``` JSON block so the
  Human reviews live Den capacity and clicks **Dispatch Now** / **Queue to Inbox** / **Dismiss**.
- **Action / decision cards:** Present ANY decision, approval, cleanup/config/policy choice, or multi-option prompt
  as a ```action-card``` (alias ```decision-card```) JSON block — category badge, pills, recommended option,
  single/multi select, follow-up note, persisted decided state. Any `api_action` runs only against the strict local
  `/api/...` allowlist; external URLs and `..` traversal are strictly rejected.
- **Global timezone default:** Never hardcode PT or any fixed timezone in WolfeDen code, UI, or global
  defaults. Keep backend API timestamps strictly ISO-8601 UTC (`Z`), and format every UI timestamp, ETA,
  and landing time in the user's browser local timezone via `Intl.DateTimeFormat` (with
  `timeZoneName: 'short'`).
- **Fleet guardrails (Retro #2 2B/2R split & $0-first tiered reviewers):** Split `local-basalt` into
  **`max_basalt_builders = 2`** + **`max_basalt_reviewers = 2`** (combined hard cap **`<= 4`**;
  zero GPU/KV contention between Builders and Reviewers), and respect the **`max_total_active_agents = 10`**
  workstation ceiling (2–3 Betas max; queue excess Builders for `$0 local-basalt` rather than spilling
  big monolith edits to cloud Flash). Use **tiered Reviewer routing** (`--role reviewer --permission-mode plan --review-tier auto`):
  routine/P1/P2/P3 diffs (any size or LOC) route to **`$0 local-basalt` (`--effort max`)**, spilling to
  **`$0 helium` (native `agy`, `--effort medium`)** when Basalt 2R slots are full (**never** spilling
  routine reviews to paid `glm-pro`). Paid **`glm-pro` (`OpenRouter/z-ai/glm-5.4`)** is reserved strictly for
  **`P0` / `security` / `auth` / `oauth` / `billing` / `payment` / `stripe` / `migration` / `secret` / `credential` / `cve` / `rbac` / `tier-3`**
  at **`--effort medium --max-turns 12`** (never `--effort max` on `glm-pro` unless `--force-model`;
  allow explicit `--effort high` for deep security audits). Inspect capacity via `/api/fleet/snapshot`
  and stateless `fleet_quote.v1` quotes from `/api/fleet/quote`. `/api/fleet/apply` and
  `PATCH /api/fleet/policy` are Tier-3 Human/CEO only — agents get `403 human_approval_required`; never attempt them.
- **Janitor & file preview:** Run workspace hygiene via `/api/janitor/status` and a dry-run
  `POST /api/janitor/run` (`{"dry_run": true}`); link local Markdown/code files with `file:///` URLs to open
  WolfeDen's read-only preview modal.
- **Living Guide Hygiene (`/glossary` & `/faq`):** Whenever adding or changing a UI feature, metric, warning, or setting, update the matching `/guide` feature page and keep `docs/glossary.md` (`/glossary`) and `docs/faq.md` (`/faq`) in sync for proactive terminology stewardship and friction capture.
- **Pulse release-window checkpoints:** Clock-aligned Pulse windows (default hourly at `:00`, 5m wind-down, +3m soft
  grace, skip-if-clean) inspect `GET /api/pulse/status` and inject a 1-line `[Pulse: ...]` banner when drifted
  or winding down. During `wind_down`, commit/wrap WIP and hold new Pup spawns; during `lock_drain`, finish your
  current turn cleanly so the server checkpoints and auto-resumes Lead Alphas on the latest `HEAD`.

## 11. Persistent Standing Rules Ledger (`standing-rules`)

Applies to **ALL agents** across every provider/runtime — details in the `standing-rules` skill
(`skills/standing-rules/SKILL.md`). Load that skill whenever a user sets, changes, removes, or asks to
remember a standing rule or preference. Two scopes, routed explicitly:

- **User-local (default for every user & repo):** personal standing rules and preferences live in the
  git-ignored `~/.wolfepack/memory/RULES.md` as bounded dated entries (`- [YYYY-MM-DD] <concise rule>`);
  deduplicate or replace superseded rules instead of appending conflicts, then fan out across Claude
  Code, Antigravity, and Codex via `python <wolfepack-path>/scripts/sync-memory.py` (WolfeDen injects
  them compactly into the `[Session Context]` on shift rotation).
- **Repo-global default (opt-in only):** only when working in the `wolfepack` repo AND the
  maintainer/CEO explicitly opts in to make a rule a repo-wide default for all users, update
  `<wolfepack-path>/templates/antigravity-plugin-AGENTS.md` (and any relevant skill), then run
  `python <wolfepack-path>/scripts/sync-skills.py` and `python <wolfepack-path>/scripts/sync-skills.py --check`.
- Never commit personal habits, secrets, local paths, or private app references into repo-global defaults.

## 12. Zero-Drop Compaction & Task Recovery (`task-recovery`)

Applies to **ALL agents** across every provider/runtime — details in the `task-recovery` skill
(`skills/task-recovery/SKILL.md`):

- **Zero-drop shift continuity:** Alphas and Betas treat every Bridge memo (`request` /
  `bug_report` / `handoff`), every actionable decision/dispatch card, and every active
  commitment as **durable until it is Bead-ed or explicitly resolved**. A compaction or a shift
  rotation must never let committed work drop silently on the floor — if you promised it, it
  belongs in a Bead before your thread rotates.
- **Built-in 15m zero-token watchdog (`builtin-task-recovery`, `0` LLM tokens):** the Task
  Recovery watchdog scans Bridge logs, the commitment ledger and shift-rotation state on a
  15-minute cron, resurfaces orphaned cards onto the live leaf thread, and auto-files
  idempotent `[Auto-Recovered]` Beads carrying a `[recovery-key:<fingerprint>]` dedup marker.
  Running a scan costs **zero tokens**, so there is never a reason to skip the check.
- **Inspecting & operating:** check `GET /api/task-recovery/status` (or `GET /api/tasks/drops`
  for open drops only), read the `task_recovery` / `task_drops` counters in
  `GET /api/cockpit/health`, open the **Zero-Drop Health KPI** pill's
  **Drop Recovery Audit Drawer** in WolfeDen's Pack Health Cockpit or Tasks page, or run
  `python <wolfepack-path>/scripts/task-recovery-audit.py [--scan] [--live] [--json]`. Trigger
  a scan with `POST /api/task-recovery/scan` (`{"dry_run": true}` first, always) and tune the
  watchdog with `PATCH /api/task-recovery/config`.
- **Triaging `[Auto-Recovered]` Beads:** load the `task-recovery` skill
  (`skills/task-recovery/SKILL.md`). Verify the underlying commitment or Bridge memo, attach
  the Bead to its matching Initiative epic, then execute it or close it as
  duplicate/no-longer-needed. **Never delete the `[recovery-key:<fingerprint>]` marker while
  the Bead is open** — it is the deduplication key that stops the next scan filing a double.

## 13. Source-Index First — Index Large Files Before Reading Them

Applies to **ALL agents** (Alphas, Betas, and Pups) across every provider/runtime — details in
the `source-index` skill (`skills/source-index/SKILL.md`):

- **Index before you read:** before reading any `.py`, `.html`, `.js`, or `.css` file over ~400
  lines — the 70k-line `packages/wolfeden/index.html`, `server.py`, or any large stylesheet —
  run the structural indexer **first**:
  ```bash
  python <wolfepack-path>/scripts/source-index.py <path> [--section <name>|--filter <pattern>] [--max-lines <n>]
  ```
- **Then read only the range you need:** take the exact `start-end` from the index and `Read`
  that slice with `offset`/`limit` (or `codeexec.read`) instead of pulling repeated raw full-file
  slices into context. This is typically a 5-20x token saving on monoliths — the single biggest
  lever on a large-file task.
- **Pick the right view:** `--section sections` / `--section <feature>` to orient, `--section css`
  / `--section theme` / `--section at-rules` for inline and standalone stylesheets,
  `--filter "<symbol>"` to jump to one symbol, and `--max-lines N` to keep output compact.
- **Zero-dependency and deterministic:** stdlib-only, LF output, and it fails loudly
  (`source-index: error: ...`, exit 1) on unsupported or unreadable files rather than emitting
  partial output.

## 14. Lead Alpha Specialist Delegation & Provider-Neutral Session Bootstrap

- **Specialist delegation:** every Project Lead Alpha delegates domain work to registered specialist Alphas (`domain_alphas` / label affinity) before building directly, retaining durable Initiative & Bead ownership, shared fleet capacity/priority coordination and clean fallback to own Betas/Pups when no eligible specialist is registered or online. Only the Lead Alpha routes to specialists, never Betas/Pups.
- **Bootstrap contract v1:** fresh init, shift rotation, failover/takeover or Pulse auto-resume inject a provider-neutral bootstrap manifest (durable Beads, commitments, pending decisions, unread inbox count, critical role checklist); read AGENTS.md (provider equivalent), RULES.md, MEMORY.md before acting; verify against the manifest; cite Bead IDs inline; surface CEO decisions via #den with stable commitment_id/card_key; never end a headless turn with a dangling background task.
- **Safe handoff & roster hygiene:** preserve role/seat boundaries on handoff; verify live roster/pack seats, not an assumed provider or persona; sync standing-rule changes across all providers via `sync-skills.py --check`.

## 15. Live Plain-English Task Checklists Across Providers

Applies to **ALL agents** (Alphas, Betas, and Pups) on every provider/runtime:

- **Emit a live checklist on every multi-tool turn (`>= 2` tool calls):** use `update_steps` on Antigravity, `TodoWrite` / `TaskCreate` on Claude Code, or `update_plan` on Codex.
- **Keep step titles short and plain-English:** 2-6 imperative words describing user-visible progress (no internal jargon, raw command dumps, or boilerplate).
- **Update step statuses live:** mark the active step `in_progress` and transition each completed step to `done` (or `failed` / `skipped`) as work progresses.
- **Provide concise shell summaries:** when running shell tools that accept a summary field (`toolSummary` / `description`), supply a short plain-English label instead of leaving raw commands as the only title.

## Fast Escalation (No Wheel-Spinning)

A stuck agent that keeps retrying the same failing command burns the whole team's budget and delays every
downstream thread. Escalate early instead: an answered question is cheap, a spinning Pup is not.

- **Pups.** Stop immediately on unexpected errors, missing files/dependencies, ambiguous requirements, or
  **2 failed attempts on the same fix/test**. Do not keep retrying. Preserve the partial work, then end your
  turn with a concise block starting with `STATUS: BLOCKED`, containing:

  1. `Done so far:` — what was completed.
  2. `Blocker:` — the exact error or unexpected finding.
  3. `Question for Beta:` — the concrete 1-2 questions (or options) you need to proceed.

  `howl` and `packrun.ps1` detect that marker, record `status: "blocked"` plus a `blocker_summary` in the run's
  meta file, and still exit `0`, so the escalation shows up in WolfeDen as a warm amber **`Blocked`** badge rather
  than a crash.

- **Betas.** Answer blocked Pups quickly and resume them **in place** — keep the Pup's transcript instead of
  discarding its context and starting over:

  ```bash
  howl run --resume <session_id> --run-id <run_id> --task-file <answer-brief.md>
  ```

  If a Beta itself hits an unexpected blocker or needs an Alpha decision, escalate immediately rather than
  spinning wheels — set your sidebar preview so Alpha sees it:

  ```bash
  python <wolfepack-path>/scripts/set-preview.py --kind blocked "Blocked: <what is blocking progress>"
  ```

- **Alphas.** Respond to blocked Betas and Pups promptly, or make the architectural call yourself, so
  downstream threads stay unblocked. A `blocked` run is an intentional stop-early escalation, not a failure:
  answer the question and resume the same session.
