# Alphas, `/init` & The Council

Sometimes one smart engineer isn't enough — you want a **second pair of eyes** from a completely different model family before making a tricky architecture call, a database migration, or a security design.

WolfeDen lets you build a named bench of **Alpha Personas**, summon them inline with `@handle`, and convene structured multi-Alpha **Councils** — all without polluting your sidebar or wasting tokens on runaway debates.

---

## 1. Forging Your Alpha Roster (`/init`)

Instead of generic "Chat 1", "Chat 2", "Chat 3", every Alpha in WolfeDen has a memorable identity stored in `~/.claude/wolfeden-alphas.json`:
- **Name & `@handle`** (e.g., `@wolfe`, `@sara`, `@torin`, `@vela`, `@lux`, `@iri`, `@kestrel`)
- **Pronouns, accent color, and 3–5 personality traits** (e.g., `["architectural", "methodical", "steady", "direct"]`)
- **Backing Model Brain & Pack Affinity** (e.g., `claude-opus` on `claude`, `antigravity-pro` on `neon`, `codex-gpt` on `codex`, or `local-basalt` on your RTX 5090!)
- **Persona Prompt** — how they frame trade-offs, guard boundaries, and sign off.

You can create a new Alpha either from WolfeDen's **`+ New Agent`** button or by typing **`/init`** in a fresh Alpha conversation — you can collaborate on the traits or tell them *"choose your own identity"* and let them forge their own wolf callsign.

> **Why separate Personas from Projects?** An Alpha persona is reusable (like a specialist consultant), while a **Project Seat** (`project.lead_thread_id`) is bound to one repository. Even if the same persona leads two projects, their conversations, fences, and memories stay strictly separate.

---

## 2. Summoning a Second Opinion: `@handle` Live-Thread Routing

Typing `@torin` or `@wolfe` inside a WolfeDen thread routes a quick consultation directly to that Alpha — **and keeps it cheap and clean**:

```mermaid
sequenceDiagram
  participant You as You / Origin Thread
  participant WD as WolfeDen Router
  participant Live as Live @alpha Thread (if running)
  participant Eph as Read-Only Ephemeral Consult (fallback)

  You->>WD: "@torin does this cache key race on Windows?"
  alt Live replyable Alpha thread exists
    WD->>Live: Deliver consult into live thread (preserves context + Prompt Cache)
    Note over Live: If busy, queued cleanly (zero 409 collision)
    Live-->>You: Compact reply delivered back via notify_when_idle
  else No live thread exists
    WD->>Eph: Bounded read-only turn (plan mode, Read/Glob/Grep only, 180s cap)
    Eph-->>You: Advisory answer injected cleanly (hidden from sidebar clutter)
  end
```

### Why This Matters (Zero Ghost-Clone Burn)
Early multi-agent tools had a nasty flaw: mentioning `@alpha` spawned a brand-new unconstrained clone with edit permissions and no timeout, burning huge tokens and leaving ghost threads all over your sidebar.

WolfeDen fixes that completely:
1. **Live thread first:** If the mentioned Alpha already has a live thread, WolfeDen routes into that live session (preserving warm context and Prompt Cache) and queues cleanly if the Alpha is mid-turn.
2. **Read-only fallback:** If the Alpha is offline, the fallback consult is strictly **read-only** (`permission_mode: "plan"`, `Read`/`Glob`/`Grep` only, `180s` hard timeout) and filtered cleanly out of your sidebar.
3. **Never crosses project fences:** `@handle` is always a read-only consult inside *your current project*. When you need another project's team to actually take action, use **`#project` Bridge** instead!

---

## 3. Multi-Alpha Councils: Structured Architecture Debates

When you're weighing a big decision — say, *"Should we adopt a git-native Beads DAG with a local sidecar overlay, or build a custom task database?"* — click **Convene Council** and invite two or three Alphas from different model families (for example, `@wolfe` on Claude Opus + `@sara` on Gemini Neon + `@codex` on GPT-6.2):

- **Bounded rounds (e.g., 2–3 rounds):** Each Alpha speaks in turn, critiques blind spots, and converges on a crisp recommendation.
- **Strictly read-only:** A Council never edits code or spawns rogue Pups while debating.
- **Stoppable anytime:** One click halts deliberation if you already have your answer.
- **Origin-thread summary:** When the Council finishes, WolfeDen automatically posts a structured `[Council Finished]` summary right back into the thread you launched it from — ready to hand straight to a Beta and Pups to build.

---

Next up: **[Day-to-Day Operations & Safety](Day-to-Day-Operations)** — how reviews, safe merges, the Shared Terminal, 24/7 Incident Watch, and our `/retro` + Benchmark flywheel keep real production apps running smoothly.
