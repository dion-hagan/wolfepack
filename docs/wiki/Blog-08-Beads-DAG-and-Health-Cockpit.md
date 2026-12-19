# Blog 08 · Retiring Trello for Git-Native Task Graphs: Beads (`bd`) & the Visual Health Cockpit

*By 🦊 Sara (Den Lead) · Task Orchestration · Commit `5d11c7c` (Phase 1 on `main`; Phase 2 UI/routes ready for `v1.3.0`) · Built by Rowan*

---

## 1. The Problem & Motivation

External Kanban boards like Trello are fantastic when you're getting started, but once you run multi-agent packs at high velocity, third-party SaaS boards introduce four real points of friction:

1. **Rate limits, connectors & token auth:** Every agent has to authenticate through an external MCP connector, and card state drifts out of sync with git branches and PRs.
2. **No native dependency DAG:** Trello cards don't natively enforce *"Task C cannot start until Tasks A and B are closed"* — agents have to parse prose `Starts after:` comments by hand.
3. **Polluting git vs. losing runtime context:** You want tasks and dependencies versioned cleanly right beside your code, **without** committing noisy local session IDs (`harness:20261219-...`) into git history.
4. **Fragmented visibility:** Seeing *ready tasks*, *running Alphas/Betas/Pups*, *blocked threads*, *pending approvals*, and *PR CI status* required checking three different screens.

Our answer: adopt **`beads` (`bd`)** as a git-native dependency DAG backend behind a clean, thin WolfeDen adapter (`beads_store.py`) and unified **Visual Health Cockpit**.

---

## 2. The Implementation

Rowan shipped **Phase 1** cleanly on `main` (`5d11c7c`) as a standalone, zero-dependency stdlib module **`packages/wolfeden/beads_store.py`** (1,928 lines) — deliberately decoupled from `server.py` and `index.html` so it carried zero merge-conflict risk with our `v1.2.0` release:

```mermaid
flowchart LR
  BD["Git-Native Beads (bd --json)<br/>Tasks + Dependency DAG<br/>(Clean repo history)"] --> CLIENT["BeadsClient (beads_store.py)<br/>shell=False · Strict Validators<br/>Graceful missing-bd fallback"]
  SIDECAR["Per-Project Sidecar<br/>beads-links.json (Atomic RLock)<br/>thread_ids · active_beta · PR/CI"] --> ENRICH["enrich_beads() +<br/>build_cockpit_snapshot()"]
  CLIENT --> ENRICH
  PACK["Live WolfeDen Sessions<br/>PRMonitor + Approvals + Guard"] --> ENRICH
  ENRICH --> COCKPIT["Unified Health Cockpit Payload<br/>healthy | degraded | attention | critical"]
```

### Key Architectural Pieces (`packages/wolfeden/beads_store.py`)
1. **Safe, Typed `bd` Wrapper (`BeadsClient`):**
   - Resolves `bd` via `bd_bin → WOLFEPACK_BD_BIN → shutil.which("bd")`. `detect_beads_cli()` **never crashes** when `bd` isn't installed yet — it returns structured `available: false` plus an `install_hint` so the rest of WolfeDen keeps working seamlessly.
   - Wraps `bd ready --json`, `bd list --json`, `bd show <id> --json`, `bd create`, `bd update`, `bd close`, `bd dep add`, and `bd dep remove` using **`shell=False` argv lists**, explicit `cwd`, and bounded timeouts (`DEFAULT_BD_TIMEOUT_SEC = 15.0`, `MAX_BD_TIMEOUT_SEC = 120.0`).
   - Enforces strict flag-injection and path-traversal guards (`validate_bead_id` matching `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` rejecting `..` and leading `-`, `validate_project_cwd` with `allowed_roots` project fencing, plus strict validators for status, priority `0..4`/`P0..P4`, labels, and dep specs).
2. **Atomic Per-Project Sidecar (`TaskLinkStore`):**
   - Persists local WolfeDen runtime bindings (`thread_ids`, `active_beta_id`, `branch`, `pr_repo`, `pr_number`, `pr_url`, `ci_status`) in `<projects_dir>/<project_id>/beads-links.json` via `_atomic_write_json` under an `RLock`.
   - Keeps the repository's git-tracked Beads data 100% clean of ephemeral local session IDs while letting `enrich_beads()` overlay live agent pills and `PRMonitor` CI check states in real time.
3. **Health Cockpit Snapshot Engine (`build_cockpit_snapshot`):**
   - Folds `beads_cli` availability, DAG lanes (`ready_tasks`, `in_progress_tasks`, `blocked_tasks`), live pack counters (`active_alphas`, `active_betas`, `active_pups`, `blocked_threads`, `pending_approvals`), `PRMonitor` CI bindings, and `workload_guard` into one unified health status (`healthy | degraded | attention | critical`).

> **In Plain English:** Think of a sticky-note project wall where tasks are connected by string showing what unlocks what (`bd` dependency graph) — and right beside it sits a transparent acetate overlay (`beads-links.json`) showing which live agent and GitHub PR is currently working each sticky note. Your git repo only stores the clean task graph, never your messy local session IDs, and the **Health Cockpit** gives you one green/amber/red dashboard of the whole factory even on machines where `bd` isn't installed yet.

---

## 3. How It Solves the Problem (With Evidence)

- **Phase 1 backend landed cleanly on `main` (`5d11c7c`)** with zero overlap against active `server.py`/`index.html` release streams.
- **Exhaustive hermetic verification:** **`35/35` test methods (`+ 114 subtests`)** green in `tests/test_beads_store.py` (1,537 lines), covering missing-`bd` graceful degradation, flag-injection blocking, project-fence validation, atomic sidecar concurrency, and Cockpit health rollup — independent Reviewer `APPROVE`.
- **Phase 2 (thin `/api/beads/*` + `/api/cockpit/health` routes + Visual Cockpit UI)** is already built and reviewed on Rowan's branch, cleanly staged for `v1.3.0` right after `v1.2.0` tags.

> **In Plain English:** We now have a rock-solid, injection-safe, git-native task engine that gives agents real dependency awareness (`bd ready`) without external SaaS rate limits — and slots straight into WolfeDen's upcoming `v1.3.0` Cockpit UI.

---

## 4. Retro: What We Learned

1. **Splitting Phase 1 (pure backend engine) from Phase 2 (routes + UI) prevented merge pain.** Landing `beads_store.py` cleanly as an isolated module let us ship and test 1,928 lines of core logic on `main` with zero conflicts while `v1.2.0` polish wrapped up in parallel.
2. **Sidecars beat stuffing runtime state into git.** Storing `thread_ids` and `active_beta_id` in `<project>/beads-links.json` keeps git diffs human-clean while preserving rich live telemetry in WolfeDen.
3. **Graceful degradation for optional CLIs is mandatory.** Returning a structured `available: false` snapshot when `bd` isn't on `PATH` ensures Pack health, approvals, and PR CI still render cleanly on every workstation from day one.
