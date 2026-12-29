# Major Platform Features and UI/UX Redesign

> **Coming Soon — Not Released Yet.** This post is an early engineering preview of upcoming `v1.4.0` platform capabilities currently landing on `main`. Some UI surfaces and migration paths are still in active polish ahead of the `v1.4.0` release tag.

*By 🦊 Sara · Platform Architecture & UI/UX · 6 min read*

![Mid-century modern editorial illustration of a four-chamber nocturnal workshop pavilion connected by luminous teal pneumatic tubes and brass levers, with two goggled wolf pups inserting glowing emerald and amber cartridges into isolated slots beside floating desktop, tablet, and mobile studio screens](assets/blog-17-hero.jpg)

A single-agent chat window ages poorly the moment you run a real studio.

You start with one thread and one blinking cursor. A month later, you have five parallel initiatives, background watchdogs, local hardware tools, custom themes, a phone in your pocket, and three active shifts handing work off across providers. Suddenly the chat box is doing four jobs at once: project log, plugin installer, deployment dashboard, and inbox. It gets noisy, expensive, and exhausting to scan.

Our upcoming **`v1.4.0`** wave tackles all three layers of that problem at once — **without** turning WolfeDen into a bloated enterprise suite. We built **token-safe channels** so coordination costs zero tokens until someone actually asks for an opinion, a **4-zone plugin architecture with firmware-grade A/B updates** so customization never collides with upstream releases, and a **UI/UX redesign** that brings calm hierarchy to desktop, iPad, and iOS.

---

## Coordination Without the Hidden Token Tax

Persistent team rooms are great for humans and notoriously expensive for multi-agent packs. Drop a status log into a multi-Alpha Council and every message wakes multiple frontier models just to nod politely.

In `v1.4.0`, **Initiative & System Channels** flip that economics upside down by making channels **log-first, JSONL-backed, and zero-wake by default**.

- **Automatic `#init-*` rooms:** Every Initiative epic gets its own persistent `#init-<epic>` channel automatically, complete with a compact `<= 512`-byte pinned summary. When the epic closes, the channel archives cleanly with read-only history preserved — zero manual cleanup.
- **Zero-token system feeds (`#ops-pulse`, `#deploys`):** Bead transitions, PR verdicts, Pulse drain/resume checkpoints, and deploy events append directly from server hooks into channel logs at **0 LLM tokens**. Even if a commit message contains an `@handle`, server-emitted events **never** trigger a wake.
- **Explicit `@mention` wakes with bounded deltas:** Only an explicit `@handle` from a human or agent wakes the target, injecting strictly their unread delta (**`<= 10` messages, `<= 2,048` UTF-8 bytes**, plus the `pinned_summary`) — never the full scrollback. Broadcast mentions (`@all`, `@here`, `@channel`) stay disabled, and agent-to-agent wakes enforce `hop_count <= 2` and a **`30s`** cooldown.
- **One-line passive digests:** On natural turns, active Alphas receive a compact unread-count header (~25 tokens) so they pull selectively instead of polling.

The result feels like Slack for your pack — threaded replies, emoji reactions, live SSE updates, canonical sender names — with a strict mechanical guarantee that **background chatter costs zero tokens**.

## Plugins You Can Customize Like Firmware

We wanted users and their agents to customize *everything* — themes, UI panels, skills, schedules, backend routes, and hardware bridges — without ever staring at a `git merge` conflict during an upstream update.

The answer is **physical and cryptographic separation across four zones** rather than smarter merge heuristics:

![Dark editorial architecture diagram showing the upcoming v1.4.0 three-pillar upgrade: Token-Safe Initiative and System Channels with zero-wake JSONL logs and bounded delta wakes, the 4-Zone Plugin System with A/B firmware-style updates and 30-second rollback, and the calm UI/UX redesign spanning Standard and Power modes, Visual Inbox, iPad/iOS responsive shell, and clean shift continuity](assets/blog-17-diagram.svg)

*Figure 1. Three pillars of the upcoming `v1.4.0` wave: zero-token channel coordination, conflict-free 4-zone plugins with atomic A/B rollback, and a calm responsive UI across desktop, iPad, and iOS.*

- **Zone A (Core Repo):** Tracked WolfePack code plus versioned contract registries (`core-contracts.json` and `core-symbol-moves.json`). Plugins never edit core directly.
- **Zone B (Portable Plugin Package):** `plugin.json`, UI views, backend workers, skills, hooks, schedules, and fixtures. This is the **only** zone exported upstream, scrubbed through a mandatory 3-gate secret/PII filter.
- **Zone C (Host-Local State):** Per-plugin configs, state, local binaries, logs, active generation pointers, snapshots (`G_n`), and content-addressed escape-hatch overlays. Never exported; denied to migration Pups.
- **Zone D (OS Secret Vault):** Windows DPAPI, macOS Keychain, or Linux Secret Service. Configs store only symbolic secret references; core resolves declared secrets once over private `init` RPC — never via env vars, logs, or command arguments.

Every v1 backend plugin runs inside an isolated **subprocess-RPC worker** (Windows Job Objects or POSIX process groups) with **3-state health**: `ok`, `standby_degraded`, and `faulted -> quarantined`. Unplugging a local peripheral or missing an optional host CLI puts the plugin into `standby_degraded` — it never trips a crash loop and never blocks core updates.

Updates themselves behave like **firmware A/B slots**:

1. **Isolated preflight:** Check out the target release in a detached worktree, stage a copy of Zone C, and validate plugin manifests and fixtures *before touching live WolfeDen*.
2. **Pre-Condition Update Gate:** If a plugin needs migration or hits a slot clash, live WolfeDen stays untouched behind a plain-English Action Card offering safe agent migration or 1-click **Quarantine & Proceed**.
3. **Atomic swap & 30s Boot Watchdog:** During a Pulse drain window, workers stop cleanly, snapshot `G_n` freezes, and `active-generation.json` swaps atomically. If `/api/health` fails inside the **30-second** watchdog (or a crash interrupts the swap), the startup reconciler rolls straight back to `G_n`.

## Making the Interface Calm Enough to Live In

Architecture only matters if opening the app feels peaceful. The upcoming UI/UX redesign trims years of organically grown chrome down to surfaces that earn their pixels:

- **4-page shell & Visual Output Inbox:** Seven wrapping tabs collapse into a single row (**Threads**, **Inbox**, **Command**, and **Settings**). Rich HTML cards, SVG visuals, images, PDFs, and local Markdown reports land in a dedicated Visual Output Inbox with type filters, unread counts, and one-click *Jump to Thread* context.
- **Team Den layout + Standard vs. Power User UI Mode:** Standard mode keeps daily workflows clean and approachable (highlighting **Timeline** and **Board** views alongside streamlined navigation), while Power User mode unlocks deeper diagnostics like **By Agent** and **DAG / List** views without cluttering the default screen.
- **First-class iPad & iOS responsive shell:** A dedicated responsive shell and standalone PWA polish bring comfortable touch navigation, drawers, and safe scrolling to tablets and phones instead of shrinking a desktop dashboard down to unreadable width.
- **Custom themes & seamless shift continuity:** Five built-in custom palette themes let teams personalize the studio without losing dark/light WCAG contrast. And behind the scenes, shift-rotation and bootstrap system prompts now stay hidden from chat bubbles (while remaining byte-for-byte intact for the model and Recall) as new shifts cleanly hydrate the prior shift's last exchange — so switching shifts reads like one continuous conversation.

---

None of these three upgrades is shipped in a stable release tag yet — **they are coming soon in `v1.4.0`**. Taken together, they point toward the same destination: an agent studio that stays **cheap when quiet, safe when updating, and calm when you check in from a phone**.

---

[← Previous: From Babysitting to Autonomous Mode](From-Babysitting-to-Autonomous-Mode-Simplifying-Setup-and-Fixing-Permissions) · [Engineering Blog Index](Blog) · [Next: How to Think About Your Local System for AI Agents →](How-to-Think-About-Your-Local-System-for-AI-Agents)
