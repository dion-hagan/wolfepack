# Spec: Activate Beads + Visual Tasks Cockpit & Retire Trello

- **Requested by:** Dion (CEO), coordinated via Den Lead Sara (`#den`) -> Torin (`proj_ad9bad73`)
- **Worktree:** `C:\code\wolfepack-wt\beads-activate-retire-trello` (branch `sara/beads-activate-retire-trello`, cut from `main`)

---

## Goals

1. Turn **Beads (`bd`) + WolfeDen Visual Tasks & Health Cockpit** ON as the live, default task tracker for WolfePack.
2. **Retire Trello** cleanly across WolfePack skills, rules, agent briefs, templates, setup, docs, and GitHub Wiki.
3. Wire **Standing Rule #9** + a cross-provider **`beads-tasks`** skill so every Alpha & Beta tracks multi-step work on the Tasks/Beads board in practice (`open -> in_progress -> blocked -> closed`, linked to threads, worktrees, and PRs).

---

## Deliverables

### 1. Land Track 2 Phase 2 (`rowan/track2-beads-cockpit` `daa3e25`)
- Rebase/merge `rowan/track2-beads-cockpit` (`daa3e25` — Beads HTTP routes + Visual Tasks & Health Cockpit UI) onto `main`.
- Ensure all Beads + cockpit + server tests pass cleanly with zero regressions.

### 2. Install `bd` CLI & Initialize `.beads/` in `C:\code\wolfepack`
- Install Beads CLI (`bd`) on PATH (e.g. `go install github.com/gastownhall/beads/cmd/bd@latest` or official release binary) and verify `bd --version` works.
- Initialize Beads in `C:\code\wolfepack` (`bd init` per `docs/specs/track2-beads-cockpit-spec.md`).
- Seed current active WolfePack workstreams onto the live Beads board (linked to their threads/worktrees) so Dion immediately sees real active tasks on the Tasks page:
  - Option A Whole-Harness Eval Suite (Layers 1, 2, 3)
  - Qwen4 via OpenRouter fallback + Wiki update
  - Chat Header 3-segment Cloud Usage Meter + est. 100% burn date
  - Reusable Named Betas (`/clear` `cwd` rebind)
  - Post-release Engineering Blog pass on the 3-layer Verification Layer

### 3. Author `skills/beads-tasks/SKILL.md` & Standing Rule #9
- Create `skills/beads-tasks/SKILL.md` replacing the old Trello workflow:
  - Creating/claiming Beads (`bd create`, `bd ready`, `GET/POST /api/beads`, `POST /api/beads/<id>/link`), updating status (`open -> in_progress -> blocked -> closed`), adding DAG dependencies, and checking Health Cockpit (`GET /api/cockpit/health`).
- Add **Standing Rule #9 — Track Work in Beads / WolfeDen Tasks** to the canonical Standing Rules (`AGENTS.md` template) so Alphas and Betas automatically create/link a Bead on every multi-step task and update status as work progresses.

### 4. Retire Trello Across WolfePack
- Remove/retire `skills/trello-card/` and `skills/trello-dispatch/` (and clean stale synced copies across Claude, Antigravity, and Codex when running `scripts/sync-skills.py`).
- Update `CLAUDE.md`, `README.md`, `config.example.yaml`, `setup.py`, `agents/wolfe.md`, `agents/worker-brief.md`, `agents/reviewer-briefs.md`, `templates/pull_request_template.md`, `docs/workflow.md`, `docs/levels.md`, `docs/merging.md`, `docs/desktop-app-settings.md`, and `skills/delegate-worker/SKILL.md` to use **Beads + WolfeDen Tasks** instead of Trello (replace `docs/trello-board.md` with `docs/beads-tasks.md`).
- Update Wiki pages (`docs/wiki/Getting-Started.md`, `docs/wiki/Alphas-and-The-Council.md`, `docs/wiki/Blog-08-Beads-DAG-and-Health-Cockpit.md`) and republish GitHub Wiki.
- Keep zero private-app references (verify `tests/test_no_private_app_leaks.py` stays green!).

### 5. Verify & Notify `#den`
- Run `CI_COMMAND`, `python scripts/sync-skills.py --check`, full affected pytest suites (including `test_beads_*` and `test_no_private_app_leaks.py`), push to `main`, and republish the GitHub Wiki.
- Reply to `#den` with commit SHAs, `bd --version`, live seeded Bead IDs, and confirmation when ready for a graceful WolfeDen `:4100` self-restart (`POST /api/server/restart`) so all new UI features (Tasks/Beads Cockpit + Chat Header Cloud Meter + `/clear` `cwd` rebind) go live together.
