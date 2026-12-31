# Under the Hood: Real Harness Architecture

> **Heads-up for newcomers:** Everything you need to *use* WolfePack and WolfeDen is covered in plain English in Part I of the Guide (Pages 1–8). This page is the **advanced systems architecture deep dive** for senior engineers, harness builders, and contributors who want to see how the actual machinery works under the hood.

![Under the Hood: WolfePack & WolfeDen Harness Architecture](assets/harness-architecture.svg)

> **See the architecture move.** This end-to-end flow — CEO prompt → Beads → Bridge → Beta worktree → $0 Pups → Gate-0 fence → reviews → CI → Tier-3 CEO card → merge — runs inside WolfeDen as a live interactive circle-node execution tree: [http://127.0.0.1:4100/about#assembly-line](http://127.0.0.1:4100/about#assembly-line) and the Start Here page of [http://127.0.0.1:4100/guide](http://127.0.0.1:4100/guide). GitHub strips `<script>` tags in Markdown, so the animated tree runs inside the app only.

---

## 1. Design Philosophy: Zero-Dependency Core, Mechanical Enforcement

Three engineering principles shape the entire codebase:

1. **Zero third-party server dependencies:** WolfeDen (`packages/wolfeden/`) runs on **pure Python 3 stdlib** (`http.server.ThreadingHTTPServer`, `sqlite3`, `subprocess`, `threading`, `json`) plus a single-file frontend (`index.html`, zero bundler). That eliminates dependency rot, speeds cold boot to milliseconds, and runs identically on Windows, macOS, and Linux.
2. **Mechanical guardrails beat prompt rules:** Prompts advise; the server and CLI enforce. Project fences, Tier-3 human-only walls, Den Lead sovereignty (`only_when_no_live_lead`), Bridge hop/cooldown circuit breakers, and Rule #7 sandbox purity are all enforced in code — never trusted solely to model obedience.
3. **Coordination must be `$0` tokens and non-blocking:** Reading state (`/status`), searching history (`/search` FTS5), and waiting on children (`notify_parent_on_done` / `notify_when_idle` / `notify_on_done`) never burn an LLM turn or hold an agent loop open.

---

## 2. WolfeDen HTTP/SSE Server & Concurrency Model (`packages/wolfeden/server.py`)

### High-Concurrency Stdlib Serving & Resilience
- **`WolfeDenServer(ThreadingHTTPServer)`:** Sets `request_queue_size = 128` (overriding Python's tiny stdlib default of `5`, which caused Windows `listen(5)` TCP RSTs and intermittent ngrok `502` bursts during HTTP/2 boot stampedes).
- **Single-Flight TTL Caches:**
  - `_list_sessions()` uses `_SESSIONS_SCAN_LOCK` + `_SESSIONS_CACHE_TTL_SECONDS = 3.0` with a before/after cache-key check (`key_before == _sessions_cache_key()`) to prevent stale-scan races when environment state mutates mid-scan.
  - Incremental byte-offset JSONL readers (`_harness_usage_inc_cache`), bounded LRU transcript caches (`_SESSION_ITEMS_CACHE`, max 24), and `mtime_ns`/size tail reads (`256 KB` model tail, `64 KB` snippet tail) dropped `_list_harness_sessions` from **`13.09s` → `0.13s`** and `/api/sessions` to **`~70ms`**.
  - Boot probes are TTL-cached (`_get_providers_cached` 15s, `_get_skills_audit_cached` 30s) and staggered in `index.html` (`+200ms` / `+350ms`).
- **Real-Time SSE Hub (`_SIDEBAR_SSE_HUB`):** Broadcasts lightweight state pushes (`sessions`, `tasks`, `approvals`, `server_restarting`) so the UI never hammers polling endpoints.
- **Ngrok Process Lifecycle:** Launched *after* `:4100` binds; stdout is drained continuously by a daemon thread (`_drain_ngrok_stdout`) into a 5 MB rotating log (`~/.claude/wolfeden-ngrok.log`) to prevent Windows' 4 KB pipe deadlock; orphaned `ngrok.exe` processes are cleaned via PID tracking; a watchdog thread restarts transient drops with exponential backoff `(2, 5, 15, 30s)` while halting permanently on fatal auth errors (`ERR_NGROK_105`/`108`).

### Warm Process Pool (`_WARM_POOL`) & Non-Blocking Callback Queue
- Active Claude Code sessions stay resident as persistent `stream-json` subprocesses with configurable idle TTL (default 20 min), preserving provider **Prompt Caches** across turns.
- **Busy-State Serialization:** Replies to a mid-turn thread return `409 session_busy` instead of cold-spawning a competing process.
- **Non-Blocking Callback Queue (`_enqueue_parent_callback`):** Structured system callbacks (`[Beta Completed]`, `[Session Idle]`, `[Background Task Completed]`, `[Background Task Match]`, `[Council Finished]`, `mention_consult`) enqueue cleanly if the target is currently mid-turn and drain immediately when it settles.

---

## 3. Multi-Tenant Isolation, Security & Project Bridge

### Identity & Bearer Authentication
Every launched agent receives environment-injected identity:
- `WOLFEDEN_THREAD_ID` — canonical session ID (`harness:<ts>-<hex>` or `claude:<uuid>`).
- `WOLFEDEN_PROJECT_ID` (or `WOLFEDEN_SCOPE=den` for Den Lead).
- `WOLFEDEN_THREAD_TOKEN` — 32-byte cryptographic Bearer token persisted in `~/.wolfepack/runtime-tokens.json`, binding `(thread_id, tier, project_id)` server-side.
- Mutating routes (`PATCH`, `/archive`, `/clear`, `/reply`, `/bridge/*`, `/api/tasks/start`, `/approvals/*`) **require** `Authorization: Bearer $WOLFEDEN_THREAD_TOKEN` (`401 auth_token_required` otherwise). Bare `X-WolfeDen-Thread-Id` works only for read-only same-project endpoints.

### Project Store (`projects.py`) & Fencing (`session_ops.py`, `permissions.py`)
- **Authoritative Storage:** `~/.wolfepack/projects/<id>/project.json` (`PROJECT_SCHEMA_VERSION = 2`) + lightweight index `~/.claude/wolfeden-projects.json`.
- **Safe vs. Protected In-Repo Overrides:** A repo's `.wolfepack/project.{json,yaml}` may only override `SAFE_IN_REPO_OVERRIDE_FIELDS = ("description", "repo_slug", "check_cmd")`. Security-sensitive fields (`root_cwd`, `extra_dirs`, `isolation_mode`, `model_stack_id`, `lead_alpha_handle`, `bridge_policy`, `permission_delegation`) are in `PROTECTED_PROJECT_FIELDS` and can **never** be overridden by untrusted repo files.
- **Access Matrix:**
  - `Human` → unrestricted across all projects.
  - `den_lead` (`WOLFEDEN_SCOPE=den`) → global read + cross-project Tier-2 solver; refused (`403 live_lead_seat_exists`) on direct replies/launches into any project with a live Lead Alpha Seat; refused (`403 human_approval_required`) on Tier-3, `human_only` projects, `model_stack_id` mutations, stack proposal resolution, and `/api/den-lead` mutations.
  - `alpha` / `beta` → fenced strictly to `caller.project_id` (`403 cross_project_denied`).
  - `pup` → fenced to `caller.project_id`, read-mostly, may archive itself but cannot mutate siblings (`403 pup_mutation_denied`) or approve permissions (`403`).

### Alpha-to-Alpha `#bridge` (`bridge.py`)
- Addresses `(to_project_id, to_project.lead_thread_id)` via project ID or `#slug` (or reserved virtual target `#den`).
- `inbox` appends to `<projects_dir>/<id>/inbox.json` (capped at 500) with zero target wake.
- `dispatch` wakes or boots the target Lead Alpha Seat, guarded by `max_dispatch_hops = 2` (`429 bridge_hop_limit_exceeded`) and `dispatch_cooldown_sec = 30` (`429 bridge_cooldown_active`).
- Every message and offline `den_direct_wake` appends to the CEO-auditable `~/.wolfepack/bridge-log.jsonl`.

---

## 4. Multi-Provider Execution: `howl` Go CLI, CCR & Local GPU Serving

### `howl` Cross-Platform Go Binary (`packages/howl/`)
- Commands: `setup`, `run`, `den` (`start`/`open`/`stop`/`status`/`logs`), `logs`, `doctor`, `update`, `recall`, `memory`, `schedule`, `undo`, `glossary`, `install`, `version`, `completion`.
- **Worktree-Aware Telemetry (`internal/config/config.go` + `internal/runner/runner.go`):** `resolveMainRepoRoot()` parses `.git` `gitdir:` pointers so Pups launched inside isolated worktrees still write `.meta.json` and `.events.jsonl` to the canonical main repo's `packages/packrun/runs/` (also discovered dynamically by `server.py`'s `_discover_worktree_runs_dirs()`).
- **Headless Guardrails & Fast Escalation:** Pre-approved `safeShellPatterns` allow standard read/test/lint commands (including `python .wolfepack-tmp/*` and `gofmt`/`mypy`), bump `DefaultMaxTurnsEffortMax = 50` on `--effort max`, detect `STATUS: BLOCKED` markers (writing `status: "blocked"` + `blocker_summary` while exiting `0`), and accumulate `num_turns` + token usage accurately across `--resume` runs.
- **`howl logs -f` (`internal/den/logs.go`):** 200ms Windows-safe polling tailer with log-rotation/truncation recovery across `server`, `err`, `out`, `ngrok`, and `bridge` logs.

### Provider Routing (`providers.py` + `ccr_manager.py`)
- **Built-in Profiles (`DEFAULT_PROFILES`):** `claude`, `neon`, `codex`, `hybrid` across 5 slots (`alpha`, `beta`, `pup`, `reviewer`, `scout`).
- **3-Stage Routing + Failover:** Native CLI (`claude`, `agy`, `codex`) → OpenRouter via CCR `:3456` (`DeepSeek V4.1 Flash`, `GLM-5.3 Flash`, `GLM-5.4 Pro`, `closest_model_order`) → Local GPU (**Basalt `:8085`** serving `Qwen4-35B-A3B-NVFP4` with 256k int8 KV / up to 1M nvfp4 + `dflash2` drafter + native Anthropic `/v1/messages`; **vLLM `:8100`** 64k scout). Ollama (`local-qwen`/`ollama/*`) is hard-blocked (`status: "blocked"`).
- `ccr_manager.py` maintains CCR Desktop's full provider schema (`type`, `capabilities`, `modelMetadata`, `supportedReasoningLevels`) idempotently.

---

## 5. Subsystems: Terminal, Self-Restart, Recall, Beads & Skill Sync

| Subsystem | Module / Script | Key Technical Details |
| --- | --- | --- |
| **Background Tasks & Shared Terminal** | `packages/wolfeden/bg_tasks.py` (1,525 LOC) | `oneshot` (timeout up to 86,400s) & `daemon` tasks (`bg_<8hex>`), 256 KB / 2,000-line ring buffer + disk logs, debounced regex `notify_on_match` (`10s`), SSE `/api/tasks/<id>/stream`, process-tree kill (`taskkill /T /F` / `killpg`), project `cwd` + Tier 1/3 enforcement. |
| **Graceful Self-Restart** | `server.py` (`POST /api/server/restart`) | Human/Den-Lead only; `409 active_runs_in_progress` safety gate; broadcasts `server_restarting` SSE; drains `_WARM_POOL`, `_BG_TASKS`, schedulers, ngrok; respawns detached preserving `sys.argv`; `_bind_wolfeden_server()` retries `WSAEADDRINUSE` (`10 × 250ms`) with `allow_reuse_address = False`. |
| **Recall Search** | `packages/wolfeden/recall.py` | Local SQLite FTS5 index over all provider transcripts and rotated shifts; query punctuation auto-escaped; project-fenced for agents. |
| **Token-Frugal Tooling** | `scripts/source-index.py`, `scripts/codeexec/` | Zero-dep Python stdlib AST symbol/line indexer (**90–96% token savings**) + in-process truncated batch explorer (`read`/`grep`/`glob`/`index`/`run`) skipping `packages/packrun/runs/` and >2 MB/binary files. |
| **Harness Flywheel (`/retro`)** | `scripts/retro-audit.py`, `skills/retro/` | Mines `.events.jsonl` directly for true `effective_tok_s`, `max_context_pct`, `edit_retries`, `avoided_api_usd`, cohort comparisons (`pre-` vs `post-source-index`), and 5-bucket failure tagging. |
| **Pre-Release Benchmarks** | `scripts/benchmark.py`, `scripts/release.py` | Tier 1 `coder-eval` (6 deterministic YAML tasks) + Tier 2 `frontier-harness` (8 pinned Harbor tasks), regression gates (`min_pass_rate: 0.80`, `max_pass_rate_drop: 0.05`, `max_token_inflation_ratio: 1.25`), and **Standing Rule #7** pre/post live-state purity assertion. |
| **Beads (`bd`) & Cockpit** | `packages/wolfeden/beads_store.py` (1,928 LOC) | `BeadsClient` (`shell=False` argv wrapper + strict ID/cwd/injection validators + graceful missing-`bd` detection), atomic `TaskLinkStore` sidecar (`beads-links.json`), `build_cockpit_snapshot()` health aggregator, `/api/beads/*` + `/api/cockpit/health` HTTP routes, Visual Tasks & Health Cockpit UI, `beads-tasks` skill, and Standing Rule #9. |
| **Cross-Provider Skill Sync** | `scripts/sync-skills.py` | Canonical source in `skills/<name>/SKILL.md` + `templates/antigravity-plugin-AGENTS.md` fanned out atomically to Claude (`~/.claude/`), Antigravity (`~/.gemini/config/plugins/wolfepack/`), and Codex (`~/.codex/`), resolving canonical repo root via `git rev-parse --git-common-dir` so worktree paths never leak. |
| **Hermetic Test Isolation** | `tests/_isolation.py` | Eagerly installed via `tests/conftest.py` & `tests/__init__.py`; sandboxes **25** module-level paths across 12 modules and resets all server caches so **`1,014/1,014`** pytest tests (+ `10/10` Go packages) run with zero live-state mutation. |

---

Ready for the real war stories, numbers, and lessons learned? Head to the **[Engineering Blog](Blog)**!
