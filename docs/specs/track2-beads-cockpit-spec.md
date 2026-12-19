# Queue #3 Spec: Track 2 — Beads (`bd`) Backend Adapter + Visual Tasks & Health Cockpit

> **Status:** Phase 1 (Backend Module + Contract Spec + Hermetic Tests) · **Worktree/Branch:** `rowan/track2-beads-cockpit`
> **Architecture rule:** Keep `packages/wolfeden/server.py` thin — place all `bd` CLI orchestration, per-project thread/PR/CI linkage storage, and Health Cockpit snapshot aggregation in a dedicated stdlib-only module **`packages/wolfeden/beads_store.py`** (same `srv`-injection pattern as `session_ops.py` and `pr_monitor.py`, never importing `server` directly).
> **Namespace rule:** All Beads routes live under **`/api/beads/*`** and the cockpit under **`/api/cockpit/health`**. They are strictly separate from Track B's background-process routes (`/api/tasks/*` in `bg_tasks.py`).

---

## 1. Goals & Phasing

Replace ad-hoc Trello task tracking with **`gastownhall/beads` (`bd`)** as the git-backed DAG task engine while giving operators and Alphas a live **Visual Tasks & Health Cockpit** inside WolfeDen that links every Bead item to active Beta/Pup threads, GitHub PR/CI checks, pending approvals, and workload guardrails.

- **Phase 1 (this branch — zero edits to `server.py` / `index.html`):**
  1. `packages/wolfeden/beads_store.py` — `bd` CLI detection/preflight, typed `bd --json` DAG wrapper (`BeadsClient` + module helpers), atomic per-project `TaskLinkStore`, and `build_cockpit_snapshot(...)` Health Cockpit aggregator.
  2. `docs/specs/track2-beads-cockpit-spec.md` — this contract spec.
  3. `tests/test_beads_store.py` — hermetic test suite (`tests._isolation.install_test_sandbox()`) covering missing-CLI graceful degradation, fake cross-platform `bd` CLI stub, security/flag-injection validation, atomic link persistence, thread/PR enrichment, and cockpit aggregation.
- **Phase 2 (next PR, after Queue #2 lands on `main`):**
  1. Thin HTTP route handlers in `packages/wolfeden/server.py` delegating to `beads_store.py` (`/api/beads/*` + `/api/cockpit/health`).
  2. Visual Tasks & Health Cockpit panel in `packages/wolfeden/index.html` (Ready / In-Progress / Blocked / Closed lanes, linked Beta/Pup status pills, PR/CI badges, 1-click "Dispatch to Beta" / "Link PR" actions, and missing-`bd` install banner).

---

## 2. Backend Module Contract (`packages/wolfeden/beads_store.py`)

Python 3.11+ stdlib only (`datetime`, `json`, `os`, `pathlib`, `re`, `shutil`, `subprocess`, `tempfile`, `threading`, `copy`, `typing`). LF line endings, UTF-8 without BOM. Never reads `.env` or credential files.

### 2.1 `bd` CLI Detection & Preflight

```python
detect_beads_cli(bd_bin=None, *, timeout=5.0, runner=None) -> dict
```

- Resolves the binary in priority order: explicit `bd_bin` argument (`str | Path | Sequence[str]`) -> `WOLFEPACK_BD_BIN` environment variable -> `shutil.which("bd")` on `PATH`.
- Runs `[<bin>, "--version"]` (with fallback to `[<bin>, "version"]` if `--version` exits non-zero or produces empty output) using `shell=False` and bounded `timeout`.
- **Never raises** when `bd` is missing, unreadable, times out, or returns a non-zero exit code. Always returns a structured status dict:
  ```json
  {
    "available": false,
    "path": null,
    "version": null,
    "error": "bd executable not found on PATH",
    "install_hint": "Install Beads (`bd`) from https://github.com/gastownhall/beads (e.g. `go install github.com/gastownhall/beads/cmd/bd@latest` or `brew install beads`)."
  }
  ```

### 2.2 Security & Input Validation

All subprocess calls strictly use an `argv` list with `shell=False`, explicit `cwd`, and bounded `timeout` (default `DEFAULT_BD_TIMEOUT_SEC = 15.0`, max `MAX_BD_TIMEOUT_SEC = 120.0`).

- **`validate_bead_id(bead_id)`:** Enforces `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` and rejects `".."`. Blocks flag injection (`--evil`, `-x`), whitespace, path separators, NUL/control characters. Raises `ValueError`.
- **`validate_project_cwd(project_cwd, *, allowed_roots=None)`:** Must be a non-empty existing directory path with no NUL bytes. When `allowed_roots` is provided, verifies the resolved path is equal to or inside at least one allowed root (project fencing). Raises `ValueError`.
- **`validate_project_id(project_id)`:** Enforces `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` (matching `projects.py` / `permissions.py`). Raises `ValueError`.
- **`validate_thread_id(thread_id)`:** Non-empty string, <= 240 chars, no whitespace or control characters (matching `pr_monitor.py`). Raises `ValueError`.
- **Optional field validators:** `status` (`open`, `in_progress`, `blocked`, `closed`, `deferred`, `pinned`, `hooked`), `priority` (int `0..4` or `"P0".."P4"` normalized to `"0".."4"`), `labels` (list of clean non-flag tokens), `deps` (list of validated bead IDs or `<dep_type>:<bead_id>` specs), `dep_type` (alphanumeric/hyphen/underscore token not starting with `-`). Invalid inputs raise `ValueError` before spawning any subprocess.

### 2.3 Typed `bd --json` DAG Wrapper (`BeadsClient` & Module Functions)

Every method returns a structured JSON-serializable dict (`{"ok": True, ...}` on success, or `{"ok": False, "code": ..., "error": ..., ...}` on runtime failure — never swallowing errors or crashing on invalid JSON):

| Method / Function | Underlying `bd` Command | Success Payload |
| --- | --- | --- |
| `list_beads(project_cwd, *, status=None, ready_only=False, assignee=None, label=None, limit=None)` | `bd ready --json ...` or `bd list --json ...` | `{"ok": True, "beads": [...], "count": N, "ready_only": bool}` |
| `get_bead(project_cwd, bead_id)` | `bd show <id> --json` | `{"ok": True, "bead": {...}}` |
| `create_bead(project_cwd, title, *, description=None, priority=None, labels=None, deps=None, issue_type=None, assignee=None)` | `bd create --title <t> [--description ...] [--priority ...] [--labels ...] [--deps ...] [--type ...] [--assignee ...] --json` | `{"ok": True, "bead": {...}}` |
| `update_bead(project_cwd, bead_id, *, status=None, assignee=None, notes=None, priority=None, title=None, description=None, add_labels=None, remove_labels=None)` | `bd update <id> [--status ...] [--assignee ...] [--notes ...] [--priority ...] [--title ...] [--description ...] [--add-label ...] [--remove-label ...] --json` | `{"ok": True, "bead": {...}}` |
| `close_bead(project_cwd, bead_id, *, reason=None)` | `bd close <id> [--reason ...] --json` | `{"ok": True, "bead": {...}}` |
| `add_dep(project_cwd, bead_id, depends_on_id, *, dep_type=None)` | `bd dep add <id> <depends_on_id> [--type ...] --json` | `{"ok": True, "bead_id": ..., "depends_on_id": ..., "dep_type": ..., "result": ...}` |
| `remove_dep(project_cwd, bead_id, depends_on_id)` | `bd dep remove <id> <depends_on_id> --json` | `{"ok": True, "bead_id": ..., "depends_on_id": ..., "result": ...}` |

Runtime error codes:
- `bd_not_found`: `bd` CLI missing from `PATH` / `bd_bin` (includes `install_hint`).
- `bd_timeout`: subprocess exceeded `timeout` seconds.
- `bd_error`: non-zero exit code (includes `returncode`, `stderr`, `stdout` snippet).
- `invalid_json`: `bd` returned exit code 0 with unparseable or unexpected JSON output.
- `not_found`: `bd show` returned empty result for the requested `bead_id`.

Module-level convenience functions (`list_beads`, `get_bead`, `create_bead`, `update_bead`, `close_bead`, `add_dep`, `remove_dep`) delegate to `BeadsClient` and accept optional `bd_bin`, `timeout`, `runner`, and `allowed_roots`.

### 2.4 Thread / PR / CI Linkage Store (`TaskLinkStore`)

Persists WolfeDen-specific linkage metadata outside the `bd` database so thread IDs and PR check bindings stay cleanly separated from git-committed beads while surviving WolfeDen restarts.

- **Storage path:** `<state_dir>/<project_id>/beads-links.json` where `state_dir` defaults to explicit `state_dir` arg -> `WOLFEPACK_PROJECTS_DIR` env -> `projects._resolve_projects_dir()` -> `~/.wolfepack/projects`. (Automatically lands inside the throwaway sandbox when `tests._isolation.install_test_sandbox()` is active.)
- **Concurrency & atomicity:** Guarded by `threading.RLock`; writes go through `_atomic_write_json` (temp file in the same directory + `os.replace`, UTF-8 LF, no BOM).
- **Per-bead record schema:**
  ```json
  {
    "bead_id": "wp-a1b2",
    "thread_ids": ["harness:20261219-071412-a71aa2"],
    "active_beta_id": "harness:20261219-071412-a71aa2",
    "branch": "rowan/track2-beads-cockpit",
    "pr_repo": "wolfe/wolfepack",
    "pr_number": 42,
    "pr_url": "https://github.com/wolfe/wolfepack/pull/42",
    "ci_status": "pass",
    "updated_at": "2026-12-19T09:10:00Z"
  }
  ```
- **Operations:**
  - `link_thread(bead_id, thread_id, *, role=None, set_active_beta=None)`
  - `unlink_thread(bead_id, thread_id)`
  - `link_pr(bead_id, *, pr_number=None, pr_url=None, branch=None, pr_repo=None, ci_status=None)`
  - `get_link(bead_id)`, `get_links()`, `delete_link(bead_id)`
  - `enrich_beads(beads, sessions=None, pr_states=None)` — returns copies of each bead enriched with live `wolfeden` metadata:
    - `link`: stored link record (or empty default)
    - `threads`: resolved live session pills (`id`, `role`, `status`, `raw_status`, `display_title`, `status_preview`, `status_preview_kind`, `model`, `is_blocked`, `updated_at`) with normalized status (`running` / `blocked` / `done` / `error` / `idle`)
    - `active_beta`: resolved Beta summary dict or `None`
    - `pr`: merged PR/CI pill (`repo`, `pr_number`, `url`, `branch`, `ci_status`, `failing_checks`, `head_sha`, `pr_state`) combining persisted `link_pr` data with live `PRMonitor` bindings matched by linked `thread_ids`, `pr_number` (+ `repo`), or `branch`.

### 2.5 Health Cockpit Aggregator (`build_cockpit_snapshot`)

```python
build_cockpit_snapshot(
    project,
    srv=None,
    *,
    client=None,
    link_store=None,
    sessions=None,
    pr_bindings=None,
    approvals=None,
    workload_guard=None,
    bd_bin=None,
    state_dir=None,
    timeout=DEFAULT_BD_TIMEOUT_SEC,
) -> dict
```

Produces one normalized JSON payload for `GET /api/cockpit/health`:

- `ok`: `True`
- `generated_at`: UTC ISO-8601 timestamp
- `project`: `{"id": ..., "name": ..., "slug": ..., "cwd": ...}`
- `beads_cli`: output of `detect_beads_cli(...)`
- `dag`:
  - `available`: bool (`False` when `bd` is missing or errored)
  - `error`: optional error string
  - `total_count`, `ready_count`, `open_count`, `in_progress_count`, `blocked_count`, `closed_count`
  - `ready_tasks`: enriched list of ready beads (from `bd ready --json` or fallback open-unblocked)
  - `in_progress_tasks`: enriched list of `in_progress` beads
  - `blocked_tasks`: enriched list of `blocked` beads
- `pack`:
  - `total_threads`, `running_count`, `active_alphas`, `active_betas`, `active_pups`
  - `blocked_count`, `blocked_threads` (normalized summaries of blocked/escalated threads)
  - `pending_approvals_count`, `pending_approvals` (project-scoped pending approvals from `srv._APPROVALS`)
- `pr_ci`:
  - `total_bound`, `active_count`, `passing_count`, `failing_count`, `pending_count`, `unknown_count`
  - `failing_prs`: list of PR bindings currently in `fail` state
  - `bindings`: normalized project-scoped PR bindings
- `workload_guard`: normalized summary from `srv._compute_workload_guard(...)` (or lightweight fallback computed from `sessions` when `srv` is `None`)
- `health`: `{"status": "healthy"|"degraded"|"attention"|"critical", "alerts": [...]}`

**Graceful degradation guarantee:** When `bd` is not installed (`beads_cli.available == False`), `build_cockpit_snapshot` still returns `ok: True`, `dag.available: False`, `dag.ready_tasks: []`, and populates the live `pack`, `pr_ci`, `pending_approvals`, and `workload_guard` sections without error.

---

## 3. Phase 2 HTTP Routes & Project-Fencing Rules (To Wire in `server.py`)

All routes below are explicitly separated from Track B's `/api/tasks/*` endpoints.

| Method & Path | Purpose | Auth / Fencing |
| --- | --- | --- |
| `GET /api/beads/status` | `bd` CLI availability, path, version, install hint | Human or authenticated agent |
| `GET /api/beads` | List beads for `?project_id=...` (`&ready=1`, `&status=...`, `&assignee=...`, `&label=...`, `&enriched=1`) | Project-fenced (`check_session_access` / caller's `project_id`); Den Lead read-all |
| `GET /api/beads/<bead_id>` | Show single bead + enriched WolfeDen thread/PR links (`?project_id=...`) | Project-fenced |
| `POST /api/beads` | Create bead (`{project_id, title, description?, priority?, labels?, deps?, issue_type?, assignee?}`) | Human, Project Alpha, or Project Beta (`403` in `DEMO_MODE`; `403` cross-project; Pups read-only unless explicitly allowed) |
| `PATCH /api/beads/<bead_id>` | Update bead status/assignee/notes/priority/labels | Human, Project Alpha, or owning Beta (`403` cross-project / `DEMO_MODE`) |
| `POST /api/beads/<bead_id>/close` | Close bead with optional `reason` | Human, Project Alpha, or owning Beta |
| `POST /api/beads/<bead_id>/deps` | Add dependency (`{project_id, depends_on_id, dep_type?}`) | Human, Project Alpha, or Project Beta |
| `DELETE /api/beads/<bead_id>/deps/<depends_on_id>` | Remove dependency (`?project_id=...`) | Human, Project Alpha, or Project Beta |
| `POST /api/beads/<bead_id>/links` | Link thread (`thread_id`, `role?`) and/or PR (`pr_number`, `pr_url`, `branch`, `pr_repo`, `ci_status`) | Human, Project Alpha, or Project Beta |
| `DELETE /api/beads/<bead_id>/links/threads/<thread_id>` | Unlink thread from bead | Human, Project Alpha, or Project Beta |
| `GET /api/cockpit/health` | Full Health Cockpit snapshot for `?project_id=...` (or active/all project summary) | Project-fenced; Den Lead may inspect any project |

**Project-fencing invariants:**
1. Every `project_cwd` passed to `BeadsClient` is resolved strictly from the authoritative project manifest (`projects.get_project(project_id)["root_cwd"]` / `cwd`) — never trusted verbatim from an untrusted request body.
2. `allowed_roots` is populated from the project's `root_cwd` + `extra_dirs` so worktree paths outside the project fence are rejected with `ValueError` -> `403`.
3. Cross-project agent requests return `403 {"code": "cross_project_denied"}`.
4. All mutating routes return `403` in `DEMO_MODE`.

---

## 4. Phase 2 Visual Tasks & Health Cockpit UI Layout (`index.html`)

- **Top Health Strip (Cockpit Bar):**
  - Overall health badge (`Healthy` / `Attention` / `Degraded` / `Critical`), live pack counters (`Alphas · Betas · Pups running`), `Blocked` pill (amber, jumps to blocked thread), `Approvals` badge (opens approval drawer), `PR/CI` summary pill (`N pass · M fail`), and `Workload Guard` indicator.
  - When `beads_cli.available == false`: shows a non-blocking dismissible banner with the `bd` install command while keeping live pack/PR/approval telemetry fully functional.
- **Beads Board / DAG Panel:**
  - Filter tabs: `Ready` (default, powered by `bd ready --json`), `In Progress`, `Blocked`, `All`, `Closed`.
  - Each Bead card displays: ID, priority badge (`P0`–`P4`), title, dependency chips (`blocked by ...`), linked Beta/Pup status pill (`running` / `blocked` / `done` — clicking focuses that thread in WolfeDen), and PR/CI check pill (`#42 CI pass/fail`).
  - Quick actions: `+ New Bead`, `Dispatch to Beta` (launches/wakes a Beta and auto-calls `link_thread`), `Link PR`, `Close`.

---

## 5. Installing Beads (`bd`) on the Host

`bd` is not pre-installed on the Windows dev host. To activate live Beads DAG operations alongside WolfeDen:

```powershell
# Option 1: Go toolchain (already installed for howl)
go install github.com/gastownhall/beads/cmd/bd@latest

# Option 2: Verify on PATH
bd --version

# Initialize Beads inside a target project repository (one-time per repo)
cd C:\code\wolfepack
bd init
```

On macOS/Linux, `brew install beads` or `go install github.com/gastownhall/beads/cmd/bd@latest` may be used. If `bd` lives outside `PATH`, set `WOLFEPACK_BD_BIN=<full-path-to-bd>` before launching WolfeDen.
