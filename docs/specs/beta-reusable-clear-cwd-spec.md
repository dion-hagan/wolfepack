# Spec: Reusable Named Betas — Rebind `cwd` on `/clear` + Clean Shift Archival

- **Requested by:** Dion (CEO), coordinated via Den Lead Sara (`#den`) -> Torin (`proj_ad9bad73`)
- **Worktree:** `C:\code\wolfepack-wt\beta-clear-cwd-rebind` (branch `sara/beta-clear-cwd-rebind`, cut from `ab0ad2b`)

---

## Problem

Currently, `POST /api/sessions/<id>/clear` rotates a Beta to a fresh `0%`-context shift using the old `cwd`, and `POST /api/sessions/<id>/reply` cannot switch `cwd` to a new git worktree. As a result, Alphas spawn fresh ad-hoc Betas per worktree instead of reusing named Betas (`Bram`, `Rowan`, `Vesper`), while finished Betas pile up unarchived in the sidebar.

---

## Requirements

1. **Support `cwd` (and optional `label`/`display_title`) on `POST /api/sessions/<id>/clear`:**
   - In `packages/wolfeden/thread_rotation.py` and `packages/wolfeden/server.py`:
     - Accept optional `"cwd"` string in the `/api/sessions/<id>/clear` JSON payload.
     - Validate `"cwd"` exists (or is an absolute path inside the project's write fence via `_permissions.evaluate_project_path_fence(proj, new_cwd, is_write=True)`); reject out-of-fence paths with `403 outside_project_fence` and missing/invalid paths with `400`.
     - Preserve the `409 session_busy` guard when a turn is in flight.
     - Create the fresh `0%`-context shift bound to the new `cwd`, inheriting the Beta's persona/display title (unless overridden by `display_title`), `role`, `project_id`, `parent_id`, and `model`.
     - **Auto-archive the previous shift** (cascading cleanly to its finished Pups) so the sidebar stays tidy with one live thread per named Beta!
2. **Support `cwd` on `PATCH /api/sessions/<id>` when idle:**
   - Allow updating `cwd` on an idle (`status != "running"` and `not is_warm`) Beta/Alpha session, subject to the exact same project write-fence validation (`403 outside_project_fence`) and `409 session_busy` when running/warm.
3. **Update Docs, Skills & Standing Rules (Synced Across All Providers):**
   - Update `skills/wolfeden-sessions/SKILL.md` (§3 Clean shift rotation `/clear`) to document `{"cwd": "C:/code/...-wt/<branch>"}` for reusing named Betas across isolated git worktrees.
   - Update Standing Rule #1 (in the canonical source templates + run `python scripts/sync-skills.py` and `--check`) so Alphas reuse idle named Betas across worktrees via `/clear` with `cwd` instead of spawning throwaway Betas, and archive any temporary worktree Betas immediately on merge.
4. **Tests & Landing:**
   - Add `tests/test_beta_clear_cwd_rebind.py` covering:
     - `/clear` with valid in-fence worktree `cwd` -> fresh shift has new `cwd`, inherits persona/role/project, old shift archived.
     - `/clear` with out-of-fence `cwd` -> `403 outside_project_fence`.
     - `/clear` while running -> `409 session_busy`.
     - `PATCH` `cwd` on idle vs busy session + fence check.
   - Run `CI_COMMAND`, `pytest tests/test_beta_clear_cwd_rebind.py tests/test_session_ops.py`, and `python scripts/sync-skills.py --check`.
   - Merge to `main`, push, and reply to `#den`.
