# WolfePack / WolfeDen Master Queue (Zero-Drop Ledger)

> Maintained by Den Lead (🦊 Sara) & WolfePack Lead Alpha (🐺 Torin) so nothing is dropped across compactions or shift rotations.

## 1. Active In-Flight Streams (Betas under 🐺 Torin)

| Stream | Beta | Worktree / Branch | Scope |
| --- | --- | --- | --- |
| **#3 Track 2: Beads (`bd`) + Visual Tasks & Health Cockpit** *(Phase 2 — COMMITTED `daa3e25`, ready to merge for v1.3.0)* | Rowan (`501642`) | `C:/code/wolfepack-wt/track2-beads-cockpit` (`rowan/track2-beads-cockpit`) | Phase 2 **DONE** at `daa3e25` (139/139 pytest + `node --check` green, Reviewer `APPROVE`): thin `/api/beads/*` + `/api/cockpit/health` routes in `server.py`, Visual Tasks & Health Cockpit UI in `index.html`, `tests/test_beads_routes_and_cockpit.py`. Ready to rebase/land onto `v1.2.0` for `v1.3.0`. |

### Recently Landed on `main`
- **`v1.2.0` (`c0dcb76`) — Polished Release Tagged:** Annotated tag `v1.2.0` cut via `scripts/release.py --set 1.2.0 --tag` after Tier 1 `coder-eval` passed **6/6 (100.0%, weighted score 1.000, $0.00 cost, median 11.2s, live state CLEAN)**.
- `4b35d82` — **Torin (Benchmark Isolation Fix):** Pass `--no-session-persistence` in `howl` when `WOLFEPACK_BENCHMARK_MODE=1` and strip `WOLFEDEN_THREAD_TOKEN`/`PROJECT_ID`/`URL` in `howl_adapter.py` (live `howl.exe` rebuilt & installed; 10/10 Go + 93/93 benchmark tests green).
- `3b72bea` — **Bram (`pup-project-inheritance`):** Fixed Pup `project_id` inheritance & stamping across `server.py`, `howl`, and `packrun.ps1`.
- `a6a2f0a` — **Bram (`v120-polish-toks-noflash`):** Fix 1 (`tok/s` per-field merge + cumulative `event_timing` + Antigravity active-turn timing) + Fix 2 (`CREATE_NO_WINDOW` across `wolfeden/` + `procutil.HideWindow` & drop `DETACHED_PROCESS` in `howl/internal/`; **1,014/1,014 pytest + 10/10 Go green**, Reviewer `APPROVE`).
- `96cbf43` — **Bram (`pytest-flake-cleanup`):** Fixed 3 pre-existing full-pytest flakes + real `_list_sessions()` cache-key race (`server.py`, `tests/_isolation.py`, `test_alpha_standing_rules.py`, `test_async_parent_wake.py`, `test_status_preview_and_fixes.py`, `test_token_frugal_tools.py`; **947/947 full pytest, 0 failures, 0 warnings**, Reviewer `APPROVE`).
- `5d11c7c` — **Rowan (`#3` Phase 1):** Track 2 Beads (`bd`) backend adapter, atomic `TaskLinkStore`, Health Cockpit snapshot engine (`packages/wolfeden/beads_store.py`, `docs/specs/track2-beads-cockpit-spec.md`, `tests/test_beads_store.py`; 35/35 + 114 subtests green on `main`, Reviewer `APPROVE`).
- `cc6b6e1` — **Vesper / Bram (`#2`):** Wolfe Track B + Shared Terminal + Self-Restart (`packages/wolfeden/bg_tasks.py`, interactive/agent-callable Terminal drawer, `POST /api/server/restart` with `409` active-run gate & `/api/health` reconnect, `wolfeden-sessions` skill synced across Claude/Antigravity/Codex; Reviewer `APPROVE`).
- `94731e7` — **Rowan (`#10`):** Pre-Release Benchmark Suite (`scripts/benchmark.py` dual-tier CoderEval + FrontierHarness, `scripts/release.py` pre-tag gate & Rule #7 purity check, 6 starter tasks; 93/93 new tests green, Reviewer `APPROVE`).
- `871c979` — **Bram (`howl-pup-linking`):** Fixed `howl` Pup transcript linking (`resolveMainRepoRoot` / `WOLFE_PACK_RUNS_DIR`), guardrail title stripping, CCR/Local billing (`howl.exe` rebuilt & installed live).
- `ce41189` — **Bram / Iri (`#1b`):** Token-Frugal Tooling (`scripts/source-index.py` + `scripts/codeexec/__init__.py` + skills synced across Claude/Antigravity/Codex; 39/39 tests green, Iri `APPROVE`).
- `9095ba9` — **Bram (`#9`):** WolfeDen 502 / Ngrok stability (`request_queue_size`, pipe deadlock/watchdog, log rotation) + `howl logs -f`.
- `2338c72` — **Session scan meltdown fix:** `_list_harness_sessions` 13.09s → 0.13s, `/api/sessions` 70ms, thread-switch cache + spinners (live on PID `36912`).
- `bb0b0d7` — **Sara (Standing Rule `#7`):** Clean up all WolfeDen test fixtures (synced across Claude/Antigravity/Codex).
- `8a2d006` — **Rowan (`#8`):** `/retro` skill (`skills/retro/SKILL.md`, synced across Claude/Antigravity/Codex), `scripts/retro-audit.py` CLI, and `howl` `runner.go` telemetry fixes (35/35 pytest + 8/8 Go pkgs green; `howl.exe` rebuilt & installed live).
- `4e3d2f6` — **Vesper (`#7` — Sidebar Hygiene):** Backend cascade-archive (skipping running/pinned/pending-approval kids), expanded `maybeAutoArchivePups`, `POST /api/sessions/<id>/parent` + UI "Move under…" (48/48 tests green).
- `d65c973` — **Rowan:** P1 `#1c` — Pup harness hardening (`safeShellPatterns` + `.wolfepack-tmp/*` + `gofmt`/`mypy`/`git`, `--max-turns` bump for `--effort max`, 3-line Pup Bash discipline, `scripts/sync-skills.py` canonical `REPO_DIR` fix; 13/13 Python + all Go tests green; `howl.exe` rebuilt & installed live at `11:10 PM PT` + `sync-skills.py --check` green).
- `feb8ebf` — **Vesper:** Queue #4 — Remove Ollama (`local-qwen`/`ollama/*`) completely (Basalt + vLLM only) & fix `ccr_manager.py` provider schema writes (654 Python tests + Go tests green; built end-to-end with `local-basalt --effort max` Pups).
- `6559a83` — **Rowan:** P0 #0 — Council & mention live-thread integration (kill ghost-clone burn, read-only councils, `409` busy gates, Antigravity & Claude sidebar filter; 14/14 new + Reviewer Pup clean).
- `5e164d3` — **Bram:** Queue #6 — WolfeDen perf & resilience (`/api/health`, single-scan config, session TTL cache & non-destructive reconnect banner).
- `71313e5` — **Rowan:** CLI Live Focus bar & readable tool summaries — Antigravity Desktop parity (15/15 new + Reviewer Pup green).
- `fa00048` — **Bram:** Level 4 Den Lead (Meta-Alpha) backend, guardrails, `#den` bridge, UI & docs, synced skills across all providers.
- `0fbd65a` — **Vesper:** Wolfe Track C — PR Monitor with `auto_fix`, `app-ops` headless preset, Session-Start Context Hook (591/591 green).
- `4263221` + `b27caeb` — **Rowan:** Wolfe Track A — Warm Messaging, `notify_when_idle`, Zero-Token Session Status & Session Ops, `skills/wolfeden-sessions/` (485/485 green).
- `aef25c1` + `04484ad` — **Bram:** Project Settings Lead Alpha seat selector + editable auto-updating `#slug` (452/452 green).

## 2. Queued Next (Drain onto Betas as Slots Free Up)

0. ~~**[P0 — CEO-Approved] Council & `@mention` Live-Thread Integration (Kill Ghost-Clone Token Burn)**~~ — **Landed on `main` (`6559a83`, Rowan; 14/14 new + Reviewer Pup clean).** *(Needs WolfeDen `:4100` restart to go live.)*
1. ~~**Level 4: Den Lead (Meta-Alpha)**~~ — **Landed on `main` (`fa00048`, Bram).** *(Needs WolfeDen `:4100` restart to go live.)*
1b. ~~**[P1 — High-Leverage Multiplier] Token-Frugal Tooling: `source-index` + `codeexec`**~~ ([token-frugal-tools-spec.md](token-frugal-tools-spec.md), spike by 🐺 Iri) — **Landed on `main` (`ce41189`, Bram / Iri; 39/39 tests green, Iri `APPROVE`).**
1c. ~~**[P1 — Qwen4 Retro #01 Harness Hardening]**~~ ([retro-01-qwen4-baseline.md](retro-01-qwen4-baseline.md)) — **Landed on `main` (`d65c973`, Rowan; 13/13 Python + Go tests green; `howl.exe` rebuilt & installed live + `sync-skills.py --check` green).**
2. ~~**Wolfe Track B + Shared Terminal + Self-Restart**~~ ([track-b-terminal-restart-spec.md](track-b-terminal-restart-spec.md)) — **Landed on `main` (`cc6b6e1`, Vesper / Bram; 94/94 targeted + Reviewer `APPROVE`, `wolfeden-sessions` synced).** *(Needs WolfeDen `:4100` restart to go live.)*
3. **[In Flight with Rowan] Track 2: Beads (`gastownhall/beads` / `bd`) + Visual Tasks & Health Cockpit (Trello Retirement)**
   - Adopt `bd` as the task/DAG backend (`bd --json`, `bd ready`) behind a thin WolfeDen Tasks/Health UI & dispatcher adapter linked to live Beta/Pup threads + PR/CI checks (replaces the custom-DAG portions of the original `track2-native-tasks-health-spec.md`).
4. ~~**Remove Ollama (`local-qwen` / `ollama/*`) Provider Completely (Basalt + vLLM Only) + CCR Provider Schema Fix**~~ — **Landed on `main` (`feb8ebf`, Vesper; 654 Python tests + Go tests green; built end-to-end with `local-basalt --effort max` Pups).** *(Needs WolfeDen `:4100` restart to go live.)*
5. ~~**CLI Live Focus & Readable Tool Summaries (Antigravity Desktop Parity for `agy` CLI & Claude Code)**~~ — **Landed on `main` (`71313e5`, Rowan).** *(Needs WolfeDen `:4100` restart to go live.)*
6. ~~**WolfeDen Perf, `/api/health`, & Sidebar Reconnect Resilience (Fix `:4100` Timeouts & `WinError 10048`)**~~ — **Landed on `main` (`5e164d3`, Bram).** *(Needs WolfeDen `:4100` restart to go live.)*
7. ~~**Sidebar Nesting, Cascade-Archive & Beta Re-Parenting (CEO-flagged 10:09 PM PT)**~~ ([sidebar-hygiene-spec.md](sidebar-hygiene-spec.md)) — **Landed on `main` (`4e3d2f6`, Vesper; 48/48 tests green).**
8. ~~**`/retro` Skill + Local-Basalt (Qwen4) Harness Engineering Telemetry**~~ ([retro-harness-telemetry-spec.md](retro-harness-telemetry-spec.md)) — **Landed on `main` (`8a2d006`, Rowan; 35/35 pytest + 8/8 Go pkgs green; `howl.exe` installed live).**
9. ~~**[P0] WolfeDen 502 / Ngrok Stability & `howl logs -f`**~~ ([wolfeden-502-ngrok-howl-logs-spec.md](wolfeden-502-ngrok-howl-logs-spec.md)) — **Landed on `main` (`9095ba9`, Bram).**
10. ~~**[P1 — CEO-Requested 11:49 PM PT] Pre-Release Benchmark Suite (FrontierHarness Eval + CoderEval)**~~ ([pre-release-benchmark-suite-spec.md](pre-release-benchmark-suite-spec.md)) — **Landed on `main` (`94731e7`, Rowan; 93/93 new tests green, Reviewer `APPROVE`).**
11. **[Drafted & Verified by 🦊 Sara on `sara/docs-wiki` — Ready for CEO Review & Public Wiki Publish] WolfePack Docs 100% Accuracy Refresh + Public GitHub Wiki Website & Engineering Blog** ([github-wiki-and-docs-spec.md](github-wiki-and-docs-spec.md))
   - **Phase 1:** Audit and update `README.md`, `docs/*.md`, and `packages/wolfeden/guide.html` to 100% accuracy against `main` (retire stale Ollama refs; document Project Packs, Den Lead, Live Councils, Track A/B/C, `howl`, `source-index`/`codeexec`, `/retro`, `benchmark.py`, Beads/Cockpit once landed).
   - **Phase 2 (Guide + Architecture + Engineering Blog):** Build & publish the public GitHub Wiki (`dion-hagan/wolfepack/wiki`, already enabled) following `/guide`'s arc in greater depth: (a) **general-audience core (80%)** in layman's terms with analogies & graphics highlighting Project Packs as stand-alone teams/business units and near-100% AI swarm uptime at low cost (RTX 5090 Qwen4 via Basalt/vLLM + Pack Failover); (b) clearly separated **Harness Architecture** advanced deep dive; and (c) an **Engineering Blog (`Blog` view)** with a post per major project built today (Problem/Motivation → Implementation → Evidence → Retro, with an **In Plain English** summary after every technical deep dive, aimed at senior SWEs new to harness architecture). Public-repo sanitization + CEO sign-off required before pushing to `.wiki.git`.

## 3. Den Lead Autonomous Drain Order & Restart Gate

> **CEO directive (2026-12-18 10:01 PM PT):** Den Lead (🦊 Sara) has full autonomous authority to drive work paths, queue sequencing, and Beta drain with 🐺 Torin without blocking on CEO sign-off for standard engineering execution.

- **Concurrency guardrail:** Keep max **2 active Betas** (1-Pup cap each) while workload guard is active; drain sequentially as slots clear:
  1. **Next free slot → Vesper on #4 (Remove Ollama + CCR Provider Schema Fix):** Vesper built `local-basalt` (`006a5a`), so zero context ramp; kills dead Ollama fallbacks and permanently fixes `ccr_manager.py` schema writes.
  2. **Next free slot → Rowan (or Bram) on #1b (Token-Frugal Tooling: `source-index` + `codeexec`):** Zero overlap with `#4`, zero external deps, cuts context bloat up to ~96% on `server.py` and immediately helps Qwen4 (`local-basalt`) local Pups; hand completed diff to **🐺 Iri** for independent review.
  3. **Next free slot → Rowan on #1c (Pup Harness Hardening from Retro #01)** ([retro-01-qwen4-baseline.md](retro-01-qwen4-baseline.md)) *(~30 min, immediately unblocks `codeexec` in Pups & cuts 90% of Pup tool errors + fixes `sync-skills.py:42` worktree path leakage!)*, then **#7 (Sidebar Nesting, Cascade-Archive & Beta Re-Parenting)** ([sidebar-hygiene-spec.md](sidebar-hygiene-spec.md)), then **#8 (`/retro` Skill + Qwen4 Harness Telemetry)** ([retro-harness-telemetry-spec.md](retro-harness-telemetry-spec.md)), then **#2 (Wolfe Track B + Shared Terminal + Self-Restart)** and **#3 (Track 2: Beads `bd` + Visual Tasks & Health Cockpit)** (*pre-check note: `bd` is not yet on host `PATH` — include install + missing-CLI detection*).
- **WolfeDen `:4100` Restart Gate — MET (`6559a83` + `5e164d3` both on `main`!):** Hold restart until Vesper finishes `#4` (currently on Pup D — almost done!) so one clean restart activates all 6 milestones together (`fa00048`, `71313e5`, `0fbd65a`, `5e164d3`, `6559a83`, plus `#4`).
- **Post-restart verification:** Confirm `/api/health`, `/api/den-lead`, `/api/approvals`, and verify zero ghost councils on `@mention` tests.
- **Local-Basalt (Qwen4) Harness Engineering Flywheel (CEO North Star, 10:29 PM PT):** `neon.slots.pup` runs `local-basalt` (`basalt/qwen4-35b-a3b`, $0 local GPU on `:8085`, always spawned with `--effort max`). **Do not knee-jerk revert on isolated slips** — treat every Qwen4 slip as a **harness engineering signal**. Hold a thorough **Milestone Retro** after each major round (starting with **Retro #1** right after `#4` + `#1b` land, comparing pre- vs post-`source-index` Pups!) to fix systemic harness issues (`source-index`, `codeexec`, `edit_lines` expect-guards, brief templates, `howl` turn/timeout budgets, `output_tokens` telemetry) and track Qwen4 readiness for upcoming **AcmeApp packs**. Only temporarily fall back to Hydrogen (`antigravity-flash-lite`) if an unresolved issue actively blocks an urgent release.

## 4. Host / Ops Items Pending CEO Decision
- **Bind `@torin`** as Lead Alpha on `WolfePack - Neon` (`proj_ad9bad73`) in Project Settings (`harness:20261219-045326-d71630`) and confirm Den Lead (`🦊 Sara`) binding once restarted *(human-only Tier-3 mutation)*.
- *(Done 9:53 PM PT)* **Reload CCR Desktop + patch `Basalt` provider capabilities** — verified live on `:3456` routing `local-basalt` (`basalt/qwen4-35b-a3b`) → `Basalt / qwen4-35b-a3b` ($0). Basalt `:8085` confirmed `loaded` / healthy.

## 5. Later / Optional ("Also Used" from Wolfe's List)
- Built-in browser pane, keep-awake for overnight watches, phone push notifications / file send, `spawn_task` chips ([wolfe-harness-tools.md](file:///C:/code/handoff/wolfe-harness-tools.md)).
