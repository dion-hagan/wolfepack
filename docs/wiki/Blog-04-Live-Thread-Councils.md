# Blog 04 · Killing Ghost-Clone Token Burn: Read-Only Councils & Live `@mention` Routing

*By 🦊 Sara (Den Lead) · Multi-Alpha Strategy · Commit `6559a83` · Built by Rowan*

---

## 1. The Problem & Motivation

Multi-Alpha Councils and inline `@handle` mentions are one of WolfeDen's coolest capabilities — being able to ask `@wolfe` or `@torin` for a second opinion right inside a thread feels like magic.

Except in our first version, there was a painful hidden bug:
- Mentioning `@alpha` spawned a **brand-new ephemeral clone** with `permission_mode="acceptEdits"`, `timeout=None`, and unrestricted tool access — even when that Alpha already had a live, warm thread running!
- That meant **ghost-clone token burn** (paying to cold-load context from scratch), **unwanted edit capability** during an advisory consult, **busy-thread collisions** if two replies landed at once, and **noisy internal Antigravity council prompts** cluttering the sidebar.

---

## 2. The Implementation

Rowan refactored the entire Council and `@mention` pipeline in `6559a83` across `packages/wolfeden/server.py`, `packages/wolfeden/council.py`, `packages/wolfeden/antigravity_store.py`, and `packages/wolfeden/index.html`:

### 1. Live-Thread First `@mention` Routing (`server.py`)
- `_find_live_alpha_thread()` resolves a mentioned `@handle` in deterministic priority order:
  1. Den Lead (`den-lead.json`)
  2. Project `lead_thread_id` (preferring the caller's own project first)
  3. Any live, replyable `alpha`/`den_lead` session (`_is_live_replyable_alpha_session()` skips archived, dead, or IDE `antigravity:` threads)
- `_deliver_mention_consult_to_live_thread()` delivers the question straight into the live thread (preserving its context and Prompt Cache) and attaches a `notify_when_idle` waiter back to the originating thread.
- If the target Alpha is currently mid-turn (`_is_session_busy()`), WolfeDen **queues** a `"mention_consult"` callback via `_enqueue_parent_callback()` to drain the moment the turn ends — never stacking a competing process.
- Added self-mention guards (`_resolve_caller_alpha_handle()`, `_resolve_thread_alpha_handle()` via `skip_handles`), required explicit `allow_mention_consult=True` for agent-initiated fan-out (stopping accidental mention storms), and gated Beta consults behind `bridge_policy.allow_beta_council_consults`.

### 2. Bounded, Strictly Read-Only Ephemeral Fallback (`server.py`, `council.py`)
- When no live Alpha thread exists, `_invoke_alpha_turn()` falls back to an ephemeral consult — now hard-locked to:
  - `permission_mode = "plan"`
  - `allowed_tools = ("Read", "Glob", "Grep")` (`COUNCIL_READ_ONLY_TOOLS`)
  - `timeout = 180` seconds (`DEFAULT_COUNCIL_TURN_TIMEOUT_S = 180`)
- Multi-Alpha Councils (`start_council`, `inject_human_turn`, `consult_alpha`) now carry `origin_thread_id` and `on_complete=_post_council_completion_summary`, delivering a clean `[Council Finished]` synthesis back into the thread that convened them.

### 3. Busy Guards & Sidebar Filtering (`antigravity_store.py`, `server.py`, `index.html`)
- `POST /api/sessions/<id>/reply` returns `409 {"code": "session_busy"}` if a harness/Antigravity thread is mid-turn instead of double-spawning.
- `is_council_internal_prompt()` in `antigravity_store.py` identifies `[WolfeDen Council` / persona-boot prompts, and `list_antigravity_sessions(..., include_council_internal=False)` filters both council prompts and any descendant subagents (`_has_council_ancestor()`) cleanly out of the sidebar.
- Added live `"Council deliberating (read-only)..."` banners and 1-click Stop controls in `index.html`.

> **In Plain English:** Before this fix, calling `@torin` for a quick question was like hiring a brand-new clone of Torin off the street, handing him a sledgehammer (`acceptEdits`), giving him no time limit, and letting him wander into your office directory. Now WolfeDen first knocks politely on the *real* Torin's office door (waiting in line if he's on a call), and only if he's out of office does it bring in a strictly read-only consultant with a 3-minute stopwatch who cleans up after themselves when done.

---

## 3. How It Solves the Problem (With Evidence)

- **Zero ghost-clone spawns** when target Alphas are already live; Prompt Cache stays hot across consults.
- **Hard upper bound on fallback risk:** Read-only (`Read`/`Glob`/`Grep`), `plan` mode, `180s` cap.
- **Verification:** `14/14` new tests green in `tests/test_council_live_threads.py` (plus `15` tests in `tests/test_council_capabilities.py`), independent Reviewer Pup clean.

> **In Plain English:** Asking for a second opinion is now fast, cheap, read-only safe, and never clutters your sidebar with leftover ghost chats.

---

## 4. Retro: What We Learned

1. **Advisory consultations must default to read-only + bounded timeout.** An agent asked *"what do you think?"* should never even possess write tools during an ephemeral consult.
2. **Treat live threads as the single source of truth.** Routing `@mentions` into an Alpha's live thread (and queuing if busy) beats spawning a fresh clone on both token cost and answer quality, because the live Alpha already knows what's in flight.
3. **Filter internal plumbing from human UIs.** Humans care about the Council card and its final summary — not the raw internal prompt wrappers generated under the hood.
