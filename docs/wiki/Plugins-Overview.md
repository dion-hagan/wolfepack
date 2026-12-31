# WolfeDen Plugins: Customize Everything, Touch Nothing in Core

> **The 5-second version:** WolfeDen plugins are small, self-contained customization packs — a theme, a widget, a slash command, a persona, a schedule, a notifier, a compute-node adapter, or a companion card — that live in their own folder, *outside* the core app. Drop one in and WolfeDen picks it up on the next boot. Core updates fast-forward like firmware; your plugins sit in a separate folder that updates never touch. **No core-file edits. No merge conflicts. No customizations lost to an upgrade.**

---

## What You Can Customize

Everything below is a plugin contribution — no tracked core file is ever edited to add one:

| You want to… | Plugin surface | Layer |
| --- | --- | --- |
| Re-skin the app (colors, radius, light/dark pairs) | Themes | L0 |
| Save a named Tasks board view or preset | Saved views | L0 |
| Add an agent persona or avatar | Personas | L0 |
| Extend the in-app `/guide`, glossary, FAQ or onboarding | Guide extensions | L0 |
| Add a skill, slash command, or automation schedule | Skills · Schedules | L1 |
| Push alerts to another sink (lights, chat, webhook) | Notifiers · Hooks | L1 |
| Render a status pill, tab, widget, or inbox card | UI slots | L2 |
| Serve your own endpoints or subscribe to live events | Plugin routes · Event bus | L3 |
| Register a local/LAN compute or model node | Compute providers | L3 |
| Add desktop tray items or mobile companion cards | Companion cards | L2 |

Deep core overrides exist too (L4 anchored patches), but they are the deliberate escape hatch — time-limited, human-approved, and banned on security paths. See [Building & Upstreaming Plugins](Building-and-Upstreaming-Plugins) for the full authoring walkthrough.

---

## The 4 Zones: Nobody Touches Yours

Customization is conflict-free **by construction**. Everything lives in one of four physically separated zones:

| Zone | What lives there | Where | Exported upstream? | Can plugins edit it? |
| --- | --- | --- | --- | --- |
| **Zone A — Tracked Core** | `server.py`, `js/`, `core-contracts.json`, `core-symbol-moves.json` | The repo checkout | Shipped with updates | **Never.** Plugins have no write path into core. |
| **Zone B — Plugin Packages** | `plugin.json` manifest, UI, worker code, skills, schedules, fixtures | Bundled `plugins/` (repo) + `~/.wolfepack/plugins/` (yours) | **Yes — the only exportable zone** | Installed, upgraded, and dev-edited here |
| **Zone C — Host-Local State** | Per-plugin `config.json`, `state/`, `logs/`, snapshots, `active-generation.json` | `~/.wolfepack/local/` | **Never** | Only via the core proxy, own-dir bounded |
| **Zone D — OS Secret Vault** | API keys, bridge tokens, OAuth refresh tokens | Windows DPAPI / macOS Keychain / Linux Secret Service | **Never** | Never — manifests reference secrets as `{"$secret": "<key>"}` placeholders |

Two invariants make this safe:

- **No plaintext secrets on disk or wire.** Zone C stores only symbolic references; the core resolves a plugin's declared secrets once, at worker spawn, over a private stdio init RPC — never via env vars, argv, logs, or exports.
- **Generation switching needs no symlinks.** Active pointers flip through `active-generation.json` written with `write-temp → fsync → os.replace`, which is atomic on both NTFS and POSIX.

Because 95%+ of customizations live in Zone B, a core update only fast-forwards Zone A — your zones never move, so there is nothing to merge.

---

## The 5 Layers: Ordered by Courage

Not every idea needs a backend worker. Aim at the lowest-risk layer that fits:

| Layer | What it covers | Runtime & isolation | Guardrails |
| --- | --- | --- | --- |
| **L0 — Declarative** | Themes, saved views, personas, guide extensions | Pure JSON/CSS validated at load — **zero subprocess overhead, zero code execution** | Contrast-checked; ~0% conflict risk |
| **L1 — Skills & Hooks** | `<plugin_id>:<name>` skills, declarative cron schedules, non-security lifecycle hooks, notifiers | Registry-mediated (`sync-skills.py`, scheduler) | Gate-0 security hooks stay immutable at Priority 0 |
| **L2 — Sandboxed UI Slots** | The 14 named slots below | Iframes with `sandbox="allow-scripts"` (never `allow-same-origin`), strict CSP, injected theme CSS vars; `postMessage` JSON-RPC over `ui.bridge@1` | `window.parent` and `localStorage` blocked; exclusive-slot clashes resolved by a human via `slot-bindings.json` — no silent last-write-wins |
| **L3 — Subprocess RPC & Plugin Routes** | Your own endpoints under `/api/plugins/<id>/...`, read-only typed event bus | Isolated worker per plugin: newline-delimited JSON-RPC 2.0 over stdio, Windows Job Object / POSIX process group, RSS + timeout ceilings | No in-process Python in v1 — a crashing plugin cannot cascade into core; reserved core route prefixes can never be shadowed |
| **L4 — Scoped Core Patches** | Anchored semantic patches when no slot exists | Composed into a content-addressed Zone C overlay cache; remapped by `core-symbol-moves.json` when core extracts modules | **Zero tracked core edits.** Hard-banned on `hooks/`, `permissions.py`, `update.py`, `pulse.py`. Tier-3 human approval; **3-release TTL** nudges graduation into a real slot |

---

## Where Plugins Live (Discovery Roots)

Plugin discovery reads two roots on every boot:

1. **Bundled** — the repo's `plugins/` directory (first-party plugins shipped with WolfeDen).
2. **User** — `~/.wolfepack/plugins/<id>/` (everything you install or build).

The spec also defines **project-scoped** plugins under `<project-root>/.wolfepack/plugins/<id>/`, which activate strictly inside that project's fence.

IDs are namespaced `<scope>.<slug>`: `core.*`, `community.<author>.<slug>`, or `local.<slug>`. Skills and commands are strictly namespaced `<plugin_id>:<name>`, and HTTP routes are fenced under `/api/plugins/<plugin_id>/*`.

---

## 3-State Health: READY · NEEDS_MIGRATION · QUARANTINED

Before a core update lands, every installed plugin is classified. Only three outcomes exist, and none of them can brick your install:

| State | Meaning | What happens to the update |
| --- | --- | --- |
| **`READY`** | All declared contracts satisfied against `core-contracts.json`; nothing to migrate | Update proceeds automatically |
| **`NEEDS_MIGRATION`** | Plugin needs work first: config schema bump, L4 anchor drift, minor API break, or core absorbed the plugin's feature | Update **pauses** behind a plain-English gate card. A sandboxed Migration Pup auto-migrates in an isolated worktree (human Tier-3 approves the diff), or you choose *Graduate state to core* / *Keep custom slots* / *Stay pinned* |
| **`QUARANTINED`** | Plugin is disabled: crash loop, unresolved exclusive-slot clash, or unmaintained plugin | Update **proceeds without it**. Fix the plugin later and re-enable — a stale plugin can never trap you behind a security patch (**Quarantine & Proceed** is one click) |

**Emergency bypass:** launching WolfeDen with `--safe-mode` boots bundled plugins only and cleanly skips every user plugin — the first-aid hatch when a plugin breaks startup.

While running, worker health uses a companion trio: `ok`, `standby_degraded` (host binary or hardware missing — muted pill, install hint, schedules paused, auto-recovery within ~15s of reconnect, breaker **never** trips), and `quarantined` (real software faults: 3 crashes in 60s opens the circuit). Hardware absence is never treated as a plugin fault.

---

## Firmware-Grade Atomic Updates

Updates behave like firmware on a phone — staged, verified, atomic, reversible:

1. **Isolated worktree preflight.** The target release is checked out in a detached git worktree and a copy of Zone C is staged. **The live install is untouched** while this runs.
2. **Contract compatibility check.** Every `plugin.json` is evaluated *statically* against `core-contracts.json` and `core-symbol-moves.json` — before executing a single line of plugin code. Each plugin's recorded `fixtures.json` is replayed against an ephemeral headless WolfeDen with mocked hardware probes.
3. **Auto-migration or quarantine.** Anything `AUTO_MIGRATABLE` is migrated by a Pup in a sandbox (human Tier-3 approves the diff); `GRADUATION_PENDING` and `BLOCKED` conditions surface the plain-English Update Readiness Gate card with one-click escapes.
4. **Atomic swap.** In the hourly Pulse drain window: workers are killed (Job Object clears every file/port lock), a `G_n` snapshot is frozen, Zone A fast-forwards, staged Zone B/C artifacts swap in, and `active-generation.json` flips with a single atomic `os.replace`. A **30-second Boot Watchdog** then watches `/api/health` — any crash or timeout auto-restores the previous generation (`ROLLED_BACK`) with a plain-English Action Card.

The transaction record persists in `~/.wolfepack/local/update-tx.json`, so even a power loss mid-swap reconciles cleanly on next boot.

---

## Contract Catalog: All 18 Registered Contracts

Every plugin declares the contract versions it uses in `plugin.json`; preflight compares them against the core registry in `packages/wolfeden/core-contracts.json` (core contract version **1.3.0**). Additive changes bump the minor version; breaking changes bump major with a ≥2-minor-release deprecation window.

| Contract | Version | Layer | Runtime kind | Live surface / endpoint | Reference implementation & example |
| --- | --- | --- | --- | --- | --- |
| `ui.slots` | 1.0.0 | L2 | Sandboxed iframe, strict CSP | The 14 named slots below (`js/plugin-slots.js`, `js/four-page-shell.js`, `js/visual-inbox.js`, `js/beads-fullpage.js`) | `plugins/local.hue-alerts/plugin.json` — `header.status` pill |
| `ui.bridge` | 1.0.0 | L2 | `postMessage` JSON-RPC | iframe ⇄ shell channel (origin-locked) | `plugins/local.hue-alerts/plugin.json` |
| `ui.themes` | 1.0.0 | L0 | Declarative JSON/CSS tokens | `GET /api/plugins/themes` (`plugin_themes.py`) | `plugins/local.wolfepack-dev-theme/plugin.json` — dark + light pair |
| `http.plugin_router` | 1.0.0 | L3 | Fenced HTTP/SSE routes | `/api/plugins/<id>/*` (`plugin_router.py`) | `plugins/local.hue-alerts/plugin.json` — `/status`, `/trigger`, `/presets` |
| `events.schema` | 1.1.0 | L3 | Read-only typed event bus | Topics: beads, projects, pulse, visual inbox, scheduler (`plugin_router.py`) | `plugin_router.py` + spec §4 (L3) |
| `skills.manifest` | 1.0.0 | L1 | Registry-mediated | Namespaced `<plugin_id>:<name>` skills via `scripts/sync-skills.py` | `plugins/local.hue-alerts/plugin.json` — `local.hue-alerts:set-lights` |
| `hooks.runtime` | 1.0.0 | L1 | Registry-mediated lifecycle hooks | Non-security hooks only; Gate-0 hooks immutable at Priority 0 | `plugin_contracts.py` static validator + spec §4 (L1) |
| `backend.sdk` | 1.0.0 | L3 | Subprocess RPC (stdio JSON-RPC 2.0) | Worker runtime (`plugin_host.py`) | `plugins/local.hue-alerts/plugin.json` — `subprocess_rpc` runtime block |
| `ui.chat_cards` | 1.0.0 | L2 | Declarative + sandboxed cards | `GET /api/plugins/chat-cards` + `thread.card` slot (`plugin_chat_cards.py`) | `plugin_chat_cards.py` (Wave 1A) |
| `schedules.declarative` | 1.0.0 | L1 | Declarative cron | `GET /api/plugins/schedules` + scheduler engine (`plugin_schedules.py`) | `plugin_schedules.py` (Wave 1B) |
| `notifier.v1` | 1.0.0 | L1 | Declarative alert sinks | `GET /api/plugins/notifiers` (`plugin_notifiers.py`) | `plugin_notifiers.py` |
| `ui.saved_views` | 1.0.0 | L0 | Declarative board presets | `GET /api/plugins/saved-views` (`plugin_saved_views.py`) | `plugin_saved_views.py` (Wave 1D) |
| `ui.cockpit_widgets` | 1.0.0 | L2 | Declarative + sandboxed widgets | `GET /api/plugins/cockpit-widgets` + `cockpit.widget` slot (`plugin_cockpit_widgets.py`) | `plugin_cockpit_widgets.py` (Wave 2A) |
| `ui.composer_actions` | 1.0.0 | L2 | Declarative actions & slash commands | `GET /api/plugins/composer-actions` + `composer.action` slot (`plugin_composer_actions.py`) | `plugin_composer_actions.py` (Wave 2B) |
| `ui.personas` | 1.0.0 | L0 | Declarative personas & avatars | `GET /api/plugins/personas` (`plugin_personas.py`) | `plugin_personas.py` (Wave 2C) |
| `compute.provider` | 1.0.0 | L3 | Declarative adapter, SSRF-checked base URLs | `GET /api/plugins/compute-providers` + `compute.provider` slot (`plugin_compute_providers.py`) | `plugin_compute_providers.py` (Wave 3A) |
| `ui.guide_extensions` | 1.0.0 | L0 | Declarative guide / glossary / FAQ / onboarding sections | `GET /api/plugins/guide-extensions` + `guide.section` / `onboarding.steps` slots (`plugin_guide_extensions.py`) | `plugin_guide_extensions.py` (Wave 3B) |
| `ui.companion_cards` | 1.0.0 | L2 | Declarative tray & mobile cards | `GET /api/plugins/companion-cards` + `desktop.trayItem` / `mobile.card` slots (`plugin_companion_cards.py`) | `plugin_companion_cards.py` (Wave 3C) |

> **Templates & living examples.** Reference templates for each contract surface ship under `plugins/examples/` (the `community.wolfepack.<slug>/` pattern) as they land in your checkout. Today the two bundled first-party plugins are the working references: `plugins/local.wolfepack-dev-theme/` (pure L0 declarative — one manifest, zero code) and `plugins/local.hue-alerts/` (full-stack L1–L3 — worker runtime, fenced routes, slot pill, skill). The `plugin_*.py` modules listed above are the core-side reference implementations every plugin author reads first.

---

## Slot Catalog: All 14 Registered UI Slots

Declared in `core-contracts.json` (`v1UiSlots`). **Exclusive** slots allow exactly one owner; a clash quarantines the competitor and raises a `BLOCKED` gate condition with a one-click **Bind Slot** choice recorded in Zone C `slot-bindings.json`.

| Slot | Ownership | Backing module | What it powers |
| --- | --- | --- | --- |
| `nav.primary` | Shared | `js/four-page-shell.js` | Primary navigation bar entries |
| `inbox.card.<mime>` | **Exclusive (1 owner)** | `js/visual-inbox.js` | Per-MIME-type inbox card renderers (e.g. design frames, audio waveforms) |
| `bead.detail.tab` | Shared | `js/beads-fullpage.js` | Extra tabs on the Bead detail page |
| `header.status` | Shared | `js/four-page-shell.js` | Header status pills (e.g. the Hue lights pill) |
| `settings.section` | Shared | `js/four-page-shell.js` | New sections in Settings |
| `thread.card` | Shared | `js/plugin-slots.js` | Chat / thread card templates |
| `cockpit.widget` | Shared | `js/plugin-slots.js` | Health Cockpit widgets |
| `composer.action` | Shared | `js/plugin-slots.js` | Composer buttons & slash commands |
| `command.palette` | Shared | `js/plugin-slots.js` | Command palette entries |
| `compute.provider` | Shared | `js/plugin-slots.js` | Compute / model node provider cards |
| `guide.section` | Shared | `js/plugin-slots.js` | Living Guide extension sections |
| `onboarding.steps` | Shared | `js/plugin-slots.js` | First-run onboarding steps |
| `desktop.trayItem` | Shared | `js/plugin-slots.js` | Desktop tray items |
| `mobile.card` | Shared | `js/plugin-slots.js` | Mobile Companion cards |

---

## Standing Guardrails

- **Reserved route prefixes** — plugins can never shadow `/api/beads`, `/api/permissions`, `/api/updates`, `/api/pulse`, or `/api/channels`.
- **Banned L4 paths** — patches may never touch `hooks/`, `packages/wolfeden/permissions.py`, `scripts/update.py`, or `packages/wolfeden/pulse.py`.
- **L4 TTL** — every scoped patch expires after **3 releases** (`l4MaxTtlReleases: 3`), pushing it toward graduation into a real slot.
- **Trust tiers** — community plugins default to `sandboxed_rpc` (zero ambient OS permissions; filesystem and network access proxied through core). `local_trusted` plugins that invoke host binaries or LAN endpoints need explicit Tier-3 human approval on install and on every scope bump.
- **Immutable security invariant** — no plugin at any layer may weaken, reorder, or bypass the Gate-0 hooks, Tier-3 approval walls, or `/api/updates/*` rollback controls.

---

## Where to Go Next

- **Build one:** [Building & Upstreaming Plugins (Desktop to OSS PR)](Building-and-Upstreaming-Plugins) — the full walkthrough from your first local plugin to an upstream community PR.
- **The design story:** [The WolfeDen Plugin System](The-WolfeDen-Plugin-System-Coming-Soon) — why physical separation beats smarter merge heuristics.
- **The task graph underneath it all:** [Git-Native Task Graphs & the Health Cockpit](Git-Native-Task-Graphs-and-the-Health-Cockpit).

*Full design details live in `docs/specs/wolfeden-plugin-system-spec.md`; the machine-readable registries are `packages/wolfeden/core-contracts.json` and `core-symbol-moves.json`.*