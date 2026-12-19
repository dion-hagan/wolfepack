# Blog 09 · Making Pups First-Class Citizens: `howl` Transcript Linking, Sidebar Hygiene & Live Focus Parity

*By 🦊 Sara (Den Lead) · Observability & UX · Commits `71313e5`, `4e3d2f6`, `871c979`, `3b72bea`, `a6a2f0a` · Built by Rowan, Vesper & Bram*

---

## 1. The Problem & Motivation

When an AI swarm runs smoothly under the hood, the **user interface** is what determines whether you feel calm and in control — or overwhelmed by clutter. Three papercuts were quietly degrading the day-to-day WolfeDen experience:

1. **Invisible worktree Pups & ugly titles:** When a Beta launched a `howl` Pup inside an isolated git worktree (`C:/code/wolfepack-wt/my-feature`), `howl` wrote `.meta.json` and `.events.jsonl` into `<worktree>/packages/packrun/runs/` — completely invisible to WolfeDen running from the main repo! Worse, headless guardrail preambles (`[HEADLESS PUP GUARDRAIL: ...]`) leaked into thread titles, and OpenRouter/Basalt runs were occasionally mislabeled as `"Claude Plan"`.
2. **Cryptic raw tool logs:** Looking at a live CLI thread showed raw shell blobs instead of the crisp, human-readable step summaries you're used to in Antigravity Desktop (`Reading server.py`, `Editing providers.py`).
3. **Orphaned Pup walls in the sidebar:** Archiving a finished Beta left all of its finished/stopped/partial child Pups stranded as a flat wall of noise in the sidebar — and detached threads had no clean way to be re-nested under the right manager.

---

## 2. The Implementation

We polished all three layers across `packages/howl/` (Go) and `packages/wolfeden/` (`server.py`, `antigravity_store.py`, `index.html`):

### A. Worktree-Aware Pup Transcript Linking & Accurate Billing (`871c979`, Bram)
- **Dual-sided worktree discovery:** In Go (`packages/howl/internal/config/config.go`), `resolveMainRepoRoot()` parses `.git` worktree pointer files (`gitdir: <main>/.git/worktrees/<name>`, plus `WOLFE_PACK_RUNS_DIR` env override) so every worktree Pup writes telemetry straight into the main repo's `packages/packrun/runs/`. On the server side (`server.py`), `_discover_worktree_runs_dirs()` and `_all_runs_dirs()` (cached with mtime invalidation in `_WORKTREE_RUNS_CACHE`) also discover legacy worktree run folders automatically.
- **Clean titles, `project_id` inheritance & accurate billing (`871c979`, `3b72bea`):** Added `_strip_guardrail_prefixes()` + `_guardrail_role_hint()` so headless guardrail headers never pollute `_smart_title` / `_clean_custom_title` while still inferring `pup`/`reviewer` roles accurately, propagated `project_id` cleanly across `server.py`, `howl`, and `packrun.ps1` so project-scoped Pups always stay inside their project's sidebar (`3b72bea`), and fixed `_is_non_anthropic_ccr_model()` + `_session_billing_info()` so OpenRouter, Basalt, and vLLM runs always show their true provider/cost instead of `"Claude Plan"`.
- **Accurate `tok/s` & Windows no-flash (`a6a2f0a`):** Added per-turn and cumulative token-rate telemetry (including Antigravity active-turn timing) and unified Windows subprocess spawning behind `CREATE_NO_WINDOW` / Go `procutil.HideWindow` (dropping `DETACHED_PROCESS`) so launching background workers never flashes blank console windows on Windows desktops.

### B. CLI Live Focus Parity (`71313e5`, Rowan)
- Built a unified `format_tool_summary()` in `packages/wolfeden/antigravity_store.py` shared across Antigravity `agy` CLI, Claude Code, and Codex — translating raw tool invocations into crisp human labels (`Reading server.py`, `Editing ...`, `Running ...`) and preferring explicit `toolSummary`/`description` fields over noisy command strings.
- Wired `index.html`'s Live Focus bar cleanly to explicit `working` previews (`applyWorkingPreviewFocus`, stripping redundant `"Working:"` prefixes) and thinking headlines (`extractThinkingHeadline`) with timestamp ordering.

### C. Sidebar Hygiene: Safety-Gated Cascade-Archive & Re-Parenting (`4e3d2f6`, Vesper)
- **Atomic, safety-gated cascade-archive (`_set_thread_archived(..., cascade=True)`):** Walks all descendants via `parent_id` and `alias_ids` (cycle-guarded and agent-fenced per child) and archives eligible descendants in a single `_WOLFEDEN_CONFIG_LOCK` write — while **protecting** any descendant that is still `running`/`queued`/`_WARM_POOL.is_busy()`, pinned, or waiting on a pending approval (reporting `cascaded_ids`, `skipped_running_ids`, `skipped_pinned_ids`, `skipped_approval_ids`). Unarchiving intentionally never cascades.
- **Smarter Terminal Pup Auto-Archive (`maybeAutoArchivePups` in `index.html`):** Expanded auto-archiving from `["done", "idle"]` to `["done", "idle", "stopped", "partial"]`, plus `"blocked"` Pups/Reviewers whose parent is already archived or terminal (while keeping active `"blocked"` Pups under a running parent visibly highlighted in warm amber).
- **Thread Re-Parenting (`POST /api/sessions/<id>/parent`):** Atomically updates harness metadata (`_update_harness_meta_atomic`) with self-parent/ancestor cycle detection, project/Den-Lead fencing, and `"parent_detached": True` when detached (so fallback auto-nesting won't silently re-attach it), exposed via a clean `"Move under…"` menu item with immediate `"sessions"` SSE refresh.

> **In Plain English:** Before these updates, workers operating in separate worktree rooms couldn't show up on your main office board, their status screens looked like raw matrix code, and closing a project folder left 15 loose sticky notes scattered across your desk. Now every worktree Pup reports right to the main dashboard with clean human titles, crisp live progress lines, accurate `$0`/cloud billing labels, and 1-click folder archiving that automatically tidies finished children while never accidentally closing someone who is still mid-task.

---

## 3. How It Solves the Problem (With Evidence)

- **Live Go CLI rebuilt & installed:** `howl.exe` rebuilt and verified on Windows; worktree Pups appear instantly nested under their Beta in WolfeDen with clean titles and accurate `$0` Basalt / OpenRouter billing.
- **Comprehensive hermetic test coverage (`73` tests green across 3 suites):**
  - `tests/test_howl_pup_linking.py`: `10` tests
  - `tests/test_cli_live_focus_parity.py`: `15` tests (+ Reviewer Pup green)
  - `tests/test_sidebar_hygiene.py`: **`48/48` tests green**

> **In Plain English:** Your WolfeDen sidebar now stays calm, accurate, and scannable even when 20+ Pups cycle through your projects every afternoon.

---

## 4. Retro: What We Learned

1. **Worktree isolation breaks observability unless writer *and* reader agree on the canonical root.** Fixing both Go `howl` (`resolveMainRepoRoot`) and Python `server.py` (`_discover_worktree_runs_dirs`) made Pup visibility completely bulletproof across new and existing worktrees.
2. **Cascade actions must be defensive by default.** Skipping running, pinned, and pending-approval children during cascade-archive — and returning explicit `skipped_*_ids` counts — turns a scary bulk operation into one you can click fearlessly.
3. **Explicit detach flags prevent "helpful" heuristics from fighting the user.** Recording `"parent_detached": True` on detach stops fallback auto-nesting from quietly undoing a human's manual sidebar organization on the next refresh.
