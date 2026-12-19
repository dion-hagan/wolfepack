# Conversations & Shift Handoffs: Staying Sharp Without Blowing Memory

If you've ever had a really long AI chat session, you've felt **context drift**: by message 45, the AI starts forgetting constraints you set at message 2, repeats mistakes you already fixed, slows down, and burns way more tokens on every reply.

Think of an AI's **Context Window** like a **conference room whiteboard**:
- At 10% full, every note is crisp and easy to spot.
- At 50% full, the board has everything needed for the current sprint.
- At 90% full, old erased smudges and outdated sketches crowd out the real plan — and the model spends half its brainpower just re-reading clutter.

WolfeDen solves this with four simple habits built right into the dashboard: **Warm Sessions**, the **45–55% Sweet Spot**, **Clean Shift Rotation (`/clear`)**, and **Instant `$0` Recall**.

---

## 1. Warm Streaming: Keeping the Desk Open

Normally, every time you reply to a command-line coding agent, it starts a brand-new OS process, reloads its system prompt, and pays full price to re-read your conversation.

WolfeDen keeps active threads alive inside a **Warm Process Pool** (`_WARM_POOL`, configurable idle TTL, default 20 minutes):
- **The analogy:** Instead of packing up your entire desk into a cardboard box after every sentence and unpacking it again two minutes later, you leave your blueprints open while you're actively talking.
- **The payoff:** Follow-up replies land instantly, hit the provider's **Prompt Cache** (reusing prior context at a steep discount), and never collide with an in-flight turn (`409 session_busy` prevents stacking two simultaneous processes on the same thread).

---

## 2. The 45–55% Context Sweet Spot & Clean Shift Rotation (`/clear`)

Even with today's huge 1-million-token context windows, reasoning quality peaks well before the glass is full. Waiting until 95% full is like driving until your engine starts smoking.

WolfeDen shows a live **`% ctx`** meter on every thread and encourages rotating around **45–55% fill**:

```mermaid
flowchart LR
  T1["Shift #1 (Warm Thread)<br/>0% -> 50% ctx<br/>Fast Prompt Cache hits"] --> R{"Hit ~50% ctx or<br/>end of milestone?"}
  R -- "Rotate (/clear)" --> H["WolfeDen writes crisp<br/>Compacted Handoff Summary"]
  H --> T2["Shift #2 (Fresh 0% ctx)<br/>Inherits title, role, project & pins"]
  T1 -. "Archived cleanly" .-> DB["SQLite FTS5 Recall Index<br/>Instant $0 search anytime"]
  T2 -. "Queries past decisions" .-> DB
```

### How Shift Rotation Works (Like a Hospital Nurse Handoff)
- When an **Alpha** or **Beta** rotates (automatically once it crosses the compaction/child-thread limit, or manually via **`/clear`**):
  1. WolfeDen distills the active state — open asks, standing rules, active PRs, running worktrees — into a crisp handoff brief.
  2. It starts a **fresh 0%-context shift** that automatically inherits your thread's title, role, project fence, and pins.
  3. It **archives the old shift cleanly** (never interrupts an active turn — refuses with `409 session_busy` if mid-reply).
- **Pups and Reviewers are never rotated** — their jobs are bounded to one card, so they finish and retire cleanly.

---

## 3. Instant `$0` Recall: Nothing Is Ever Lost

Rotating to a fresh shift only feels safe if you know you can look up *anything* from last week in two seconds.

WolfeDen maintains a local **SQLite FTS5 full-text search index** (`recall.py`) across every past conversation across **every provider** (Claude, Antigravity/Neon, Codex, and `howl` Pups):
- **Search from CLI:** `howl recall "why did we drop Redis TTL"`
- **Search from an agent:** `GET /api/sessions/search?q=flaky+auth+test`
- **Cost:** **`$0.00` tokens** and **milliseconds** of latency.
- **Privacy:** Automatically fenced to your current Project Pack — an agent in Project A can never search Project B's history.

---

## 4. Sidebar Hygiene: Keep Your Command Center Calm

When an AI swarm runs 50 Pups a day, an unmanaged sidebar turns into an overwhelming wall of dead threads. WolfeDen keeps the sidebar crisp automatically:
- **Live iMessage-style Status Previews:** Every thread displays a one-line front-loaded status badge (`Working:`, `Action needed:`, `Blocked:`, `Done:`, `Idle:`) so you can scan 10 active streams in two seconds.
- **Terminal Pup Auto-Archive:** Finished, stopped, partial, or orphaned Pups tuck themselves away automatically while keeping active `Blocked` Pups under running parents highlighted in warm amber.
- **Smart Cascade-Archive:** Archiving a finished Beta or Alpha automatically archives its finished children in one atomic click — while **protecting** any child that is still running, pinned, or waiting on a human approval.
- **Re-parenting (`Move under…`):** Re-attach any detached thread cleanly under the right Beta or Alpha with cycle protection.

---

Next up: **[Alphas, `/init` & The Council](Alphas-and-The-Council)** — giving your Alphas distinct voices and convening multi-model strategy Councils without burning ghost-clone tokens.
