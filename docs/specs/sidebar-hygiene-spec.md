# Queue #7 Spec: Sidebar Nesting, Cascade-Archive & Beta Re-Parenting

> **Author:** Den Lead (🦊 Sara) · **Target Beta:** Rowan (`eac064`, right after Vesper lands `#4`)  
> **Trigger:** CEO feedback (2026-12-18 10:09 PM PT) — orphaned un-nested children in All Threads, stopped/partial/blocked Pups lingering unarchived, and Betas (e.g. Rowan `eac064`, Vesper `323d00`) remaining nested under the spawning Alpha instead of their Project Lead Alpha (Torin `d71630`).

---

## 1. Root Causes Verified in Current Code

1. **Orphaned children on parent archive (`packages/wolfeden/index.html:9711-9734`, `10302-10309`; `server.py:1365-1436`):**
   - `toggleArchive(id)` and `_set_thread_archived(thread_id, archived)` only add `id` (and its aliases) to `archived_ids`.
   - When `renderSidebar()` builds the tree (`index.html:10302-10309`), archived parents are already filtered out of `visibleSessions`, so `byId.has(s.parent_id)` is `false` and every unarchived child Pup/Reviewer/Beta drops straight into `roots` as a top-level orphan in All Threads.
2. **Lingering non-`done` terminal Pups (`packages/wolfeden/index.html:9736-9761`):**
   - `maybeAutoArchivePups(sessions)` checks `if (s.status !== "done" && s.status !== "idle") continue;`, so `stopped`, `partial`, and stale `blocked` Pups/Reviewers (whose parent Beta has finished or been archived) remain unarchived forever.
3. **No re-parenting endpoint or UI (`packages/wolfeden/server.py:2492`, `5329-5355`, `13910-13965`):**
   - `_update_harness_meta_atomic(meta_path, updater_or_dict, run_id=None)` (`server.py:2492`) already serializes `.meta.json` writes under `_meta_lock_for(run_id)` and invalidates the sessions cache.
   - Both tree nesting (`server.py:5330-5341`) and `notify_parent_on_done` (`server.py:1692`) read `parent_id` before `parent_session_id`, so updating `parent_id` cleanly fixes both sidebar nesting and completion callbacks — but there is no `POST /api/sessions/<id>/parent` route or sidebar UI action to move a Beta under its Project Lead Alpha (or detach it).

---

## 2. Requirements & Design

### Part A — Backend Cascade-Archive on Parent Archive (`packages/wolfeden/server.py`)

1. **Extend `_set_thread_archived(thread_id, archived, alias_ids=None, cascade=True)` (`server.py:1365`):**
   - Only cascade when `archived is True` and `cascade is True`. (**Unarchiving** a parent must NOT force-unarchive previously archived/auto-archived children.)
   - Collect all descendant sessions of `tid` (BFS/DFS over `parent_id` from the current session list, handling alias matches and guarding against cycles).
   - **Safety skips (never auto-cascade):**
     - Any descendant with `status == "running"` (or `is_warm` actively busy — check `status in ("running", "queued")`).
     - Any descendant with pending approvals (`(s.get("pending_approval_count") or 0) > 0` or non-empty `pending_approvals`).
     - Pinned descendants? No — if a descendant is explicitly pinned, skip cascading it OR unpin only the explicitly archived parent. **Decision:** skip pinned descendants so a user's explicit pin is never silently archived; include skipped IDs in the response (`skipped_running_ids` / `skipped_pinned_ids`).
   - Add eligible non-running descendants + `tid` in a single atomic `_WOLFEDEN_CONFIG_LOCK` write + single `_SIDEBAR_SSE_HUB.publish("prefs", ...)`.
   - Return `cascaded_ids: [...]` alongside existing keys (`id`, `archived`, `pinned`, `archived_ids`, `pinned_ids`, `prefs_version`) so callers and the UI stay in sync immediately.
2. **Route support (`POST /api/sessions/<id>/archive`, `server.py:14003`):**
   - Accept optional boolean `cascade` in payload (default `True` when `archived is True`).
   - **Project fencing for agent callers:** For agent callers, only cascade descendants that pass `_session_ops.check_session_access(caller, child, action="mutate", srv=...)`; skip (do not 403 the whole request) any out-of-fence child, or reject only if the target `tid` itself fails fencing.
3. **Frontend sync (`packages/wolfeden/index.html:9711-9734`):**
   - When `toggleArchive(id)` archives a parent (`wantedArchived === true`), optimistically add eligible non-running/non-pinned/non-approval descendants to `state.archivedIds` (mirroring the backend rule) and pass `{ archived: true, alias_ids, cascade: true }` to `/api/sessions/<id>/archive`; reconcile with `data.archived_ids` on response.
   - If a parent is archived while a child is still `running`, render a subtle parent-badge or keep the running child visible cleanly (never crash if `parent_id` is absent from `visibleSessions`).

### Part B — Expanded Terminal Pup Auto-Archive (`packages/wolfeden/index.html:9736-9761`)

Update `maybeAutoArchivePups(sessions)` so it archives any `pup` or `reviewer` (respecting `activeId`, `pinned`, `manualUnarchivedIds`, and pending approvals) when:
1. `status` is in `["done", "idle", "stopped", "partial"]`, **OR**
2. `status === "blocked"` **AND** its parent session is either archived (`isThreadArchived(parent)` or `state.archivedIds.has(s.parent_id)`) or in a terminal state (`parent && ["done", "idle", "stopped", "error", "failed"].includes(parent.status)`).
   - Actively blocked Pups under a `running` parent Beta remain visible (warm amber `Blocked` badge) so the Beta or Alpha can answer and resume them in place.

### Part C — Safe Beta/Thread Re-Parenting (`POST /api/sessions/<id>/parent`)

1. **New endpoint in `packages/wolfeden/server.py` (routed next to `/archive`, `/pin`, `/preview` around `server.py:13925`):**
   - `POST /api/sessions/<id>/parent` with JSON body `{"parent_id": "<target_id_or_null>"}`.
   - **Validation:**
     - Reject `DEMO_MODE` (`403`).
     - Validate `tid = _validate_thread_id(...)` (`400` if invalid).
     - Target session must be a harness run (`tid.startswith("harness:")`) with an existing `.meta.json` (`400` with clear message if non-harness, `404` if not found).
     - If `parent_id` is non-null/non-empty:
       - Validate `new_pid = _validate_thread_id(parent_id)` (`400` if invalid).
       - Reject self-parenting (`new_pid == tid`, `400`).
       - Verify `new_pid` exists in current sessions (`404` if not found).
       - **Cycle check:** walk `parent_id` ancestors of `new_pid`; reject with `400 {"error": "cycle detected"}` if `tid` is encountered.
   - **Authorization / Fencing:**
     - Human caller (`caller["kind"] == "human"`): always allowed.
     - Den Lead (`WOLFEDEN_SCOPE=den` / Level 4 Den Lead): allowed on non-`human_only` projects (matching `den_lead` guardrails).
     - Agent caller (Project Lead Alpha / Alpha): allowed when caller passes `check_session_access(caller, target_meta, action="mutate")` AND (if `new_pid` is set) `check_session_access(caller, new_parent_meta, action="read")` — enabling a Project Lead Alpha like 🐺 Torin to adopt existing Betas in its project!
   - **Atomic write:**
     - Call `_update_harness_meta_atomic(meta_path, updater, run_id=run_id)` (`server.py:2492`):
       - Set `parent_id` to `new_pid` (or `None` when detaching).
       - Also update/clear `parent_session_id`: if `new_pid` is set, clear stale `parent_session_id` only if it pointed elsewhere (or set `parent_id` explicitly; when detaching to `None`, set `parent_session_id = None` AND `"parent_detached": True` so `_pick_fallback_alpha` at `server.py:5342` does not silently re-attach an explicitly detached thread!).
     - Publish a sidebar refresh SSE event (`_SIDEBAR_SSE_HUB.publish("sessions", ...)` or existing invalidation path) so connected browsers re-nest immediately without reload.
     - Return `200 {"ok": True, "id": tid, "parent_id": new_pid}`.
2. **Project Lead Adoption Helper & Sidebar UI (`packages/wolfeden/index.html`):**
   - In the thread `⋯` context menu (`index.html` around `19399`), add a **"Move under…"** action for Beta/Pup/Reviewer threads listing available Alphas (and Project Lead Alpha first, plus `Detach (top-level)`).
   - Calls `POST /api/sessions/<id>/parent` and refreshes sidebar state.
3. **One-time clean re-parenting verification (post-restart):**
   - Once deployed and `:4100` is restarted, verify re-parenting `Rowan (eac064)` and `Vesper (323d00)` under 🐺 Torin (`harness:20261219-045326-d71630`) updates both sidebar nesting and `notify_parent_on_done` routing cleanly.

---

## 3. Verification & Hermetic Tests

Add `tests/test_sidebar_hygiene.py` covering:
1. **Cascade-archive backend:**
   - Archiving a parent Beta cascades to `done`, `stopped`, `partial`, and `blocked` child Pups/Reviewers atomically.
   - Running child Pup and child Pup with `pending_approval_count > 0` or pinned are skipped and reported in response.
   - Unarchiving the parent does NOT unarchive its previously archived children.
   - Agent fencing skips out-of-project children without leaking or bypassing project boundaries.
2. **Auto-archive JS logic check (static/unit test on `index.html`):**
   - Verify `maybeAutoArchivePups` includes `"stopped"` and `"partial"`, and handles `"blocked"` only when parent is archived/terminal while preserving `"blocked"` under a `"running"` parent.
3. **Re-parenting (`POST /api/sessions/<id>/parent`):**
   - Moves a Beta from Alpha A to Project Lead Alpha B atomically; verifies `parent_id` persisted in `.meta.json`, reflected in `/api/sessions`, and picked up by `notify_parent_on_done`.
   - Rejects self-parenting (`400`), 2-node and 3-node cycles (`400`), missing target/parent (`404`), and `DEMO_MODE` (`403`).
   - Detach (`parent_id: null`) sets `parent_detached: True` and prevents `_pick_fallback_alpha` from silently re-attaching it.
   - Project fencing blocks cross-project agent re-parenting (`403`), permits Project Lead Alpha within its project (`200`), and permits human / Den Lead (`200`).
4. Run full existing test suite + Reviewer Pup pass before merge.
