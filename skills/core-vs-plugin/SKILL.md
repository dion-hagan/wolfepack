---
name: core-vs-plugin
description: >-
  Classify every new feature, customization, or background job through WolfeDen's
  3-Gate Core-vs-Plugin Decision Tree before editing tracked Core files. Use
  whenever deciding between a Zone A/C Core change and a Zone B plugin, choosing
  among the 11 manifest-contributed plugin surfaces (including jobs.async@1.0.0),
  or proposing a GRADUATION_PENDING upstream PR.
---

# Core-vs-Plugin 3-Gate Decision Tree (`core-vs-plugin`)

Keep Zone A Core small, deterministic, and conflict-free like firmware. Whenever a user or agent proposes a new capability, customization, UI tweak, schedule, notifier, compute provider, or background job, run this decision tree **before** writing code.

## The 3 Gates

### Gate 1 — Agent Pre-Build Pushback & Steer
Before editing any file in Zone A (`packages/wolfeden/server.py`, `packages/wolfeden/index.html`, `js/`, core registries):

1. Classify the request:
   - **Core (Zone A/C shared infrastructure):** job queue engine, auth/permissions, Gate-0 security hooks, 4-Zone fence, update lifecycle, contract registry, or cross-plugin runtime primitives.
   - **Plugin (Zone B package under `plugins/` or `~/.wolfepack/plugins/`):** any extension expressible via an existing contract surface — themes, saved views, personas, guide extensions, skills, schedules, notifiers, chat cards, cockpit widgets, composer actions, compute providers, companion cards, UI slots, fenced routes, or `jobs.async@1.0.0` background workers.
2. **Push back & steer:** if an existing plugin contract covers the request, stop before editing Core and build it as a Zone B plugin at the **lowest-risk layer** (`L0` declarative JSON/CSS -> `L1` skills/hooks/schedules/notifiers -> `L2` sandboxed UI slots -> `L3` subprocess RPC / `jobs.async@1.0.0`).
3. **Never add Redis or Postgres sidecars** for local background jobs. Core owns the embedded **SQLite WAL Async Job Runner** (`packages/wolfeden/job_runner.py`, Zone C `~/.wolfepack/local/jobs.db`): zero external daemon, zero ops overhead, single-file crash safety for desktop/Electron packaging. Plugins declare `contributes.jobs` under `jobs.async@1.0.0`.

### Gate 2 — Local Preflight Hard-Block
Run automated checks before opening a PR or exporting a plugin:

```bash
python <wolfepack-path>/scripts/check-monolith-freeze.py --strict
python <wolfepack-path>/scripts/check-generic-copy.py --strict
python <wolfepack-path>/packages/wolfeden/plugin_export.py <plugin-id> --dry-run
```

Gate 2 hard-blocks any plugin or change that:
- Crosses the **4-Zone fence** (writes into Zone A, references Zone C `~/.wolfepack/local/` directly, or leaks Zone D secrets instead of `{"$secret": "<key>"}` placeholders).
- Injects unsafe CSS/scripts or violates iframe sandboxing (`sandbox="allow-scripts"`, never `allow-same-origin`).
- Shadows reserved Core route prefixes (`/api/beads`, `/api/permissions`, `/api/updates`, `/api/pulse`, `/api/channels`).
- Touches banned L4 paths (`hooks/`, `packages/wolfeden/permissions.py`, `scripts/update.py`, `packages/wolfeden/pulse.py`) or mutates Core secrets/auth.

### Gate 3 — Upstream PR Maintainer Call + `GRADUATION_PENDING`
When a real capability genuinely needs a new Core contract or is ready to graduate from a local plugin into upstream Core:

1. Submit it as a scoped OSS PR against the upstream repository — explain why no existing contract or lower layer fits.
2. When upstream Core absorbs a plugin's capability, record it in `core-contracts.json` (`absorbedCapabilities`) so `preflight_plugin()` emits the **`GRADUATION_PENDING`** verdict (ranked between `AUTO_MIGRATABLE` and `BLOCKED`).
3. `GRADUATION_PENDING` pauses upgrades behind a human-gated decision card so maintainers decide cleanly and user state migrates without silent breakage.

## Quick Reference: All 11 Manifest-Contributed Extension Surfaces

Along with the 8 foundational contracts (`ui.slots`, `ui.bridge`, `ui.themes`, `http.plugin_router`, `events.schema`, `skills.manifest`, `hooks.runtime`, `backend.sdk`), `packages/wolfeden/core-contracts.json` registers **11 manifest-contributed plugin surfaces** (19 contracts total, each with a runnable example under `<wolfepack-path>/plugins/examples/`):

| # | Contract | Version | Layer | Surface / Endpoint | Reference Example |
| --- | --- | --- | --- | --- | --- |
| 1 | `ui.chat_cards` | `1.0.0` | L2 | `GET /api/plugins/chat-cards` (`thread.card`) | `plugins/examples/community.wolfepack.chat-cards/` |
| 2 | `schedules.declarative` | `1.0.0` | L1 | `GET /api/plugins/schedules` | `plugins/examples/community.wolfepack.declarative-schedules/` |
| 3 | `notifier.v1` | `1.0.0` | L1 | `GET /api/plugins/notifiers` | `plugins/examples/community.wolfepack.alert-notifiers/` |
| 4 | `ui.saved_views` | `1.0.0` | L0 | `GET /api/plugins/saved-views` | `plugins/examples/community.wolfepack.saved-views/` |
| 5 | `ui.cockpit_widgets` | `1.0.0` | L2 | `GET /api/plugins/cockpit-widgets` (`cockpit.widget`) | `plugins/examples/community.wolfepack.cockpit-widgets/` |
| 6 | `ui.composer_actions` | `1.0.0` | L2 | `GET /api/plugins/composer-actions` (`composer.action`) | `plugins/examples/community.wolfepack.composer-actions/` |
| 7 | `ui.personas` | `1.0.0` | L0 | `GET /api/plugins/personas` | `plugins/examples/community.wolfepack.persona-pack/` |
| 8 | `compute.provider` | `1.0.0` | L3 | `GET /api/plugins/compute-providers` (`compute.provider`) | `plugins/examples/community.wolfepack.compute-provider/` |
| 9 | `ui.guide_extensions` | `1.0.0` | L0 | `GET /api/plugins/guide-extensions` (`guide.section`, `onboarding.steps`) | `plugins/examples/community.wolfepack.guide-extensions/` |
| 10 | `ui.companion_cards` | `1.0.0` | L2 | `GET /api/plugins/companion-cards` (`desktop.trayItem`, `mobile.card`) | `plugins/examples/community.wolfepack.companion-cards/` |
| 11 | `jobs.async` | `1.0.0` | L3 | `GET /api/plugins/jobs` (`contributes.jobs`, subprocess RPC) | `plugins/examples/community.wolfepack.async-jobs/` |

### Async Jobs Architecture (`jobs.async@1.0.0` + Core SQLite WAL Runner)
- **Core owns:** Zone C `~/.wolfepack/local/jobs.db` (`PRAGMA journal_mode=WAL`), per-lane concurrency locks (`gpu: 1`, `media: 1`, `io: 4`, `default: 4`), database-backed slot occupancy, exponential backoff retries (`dead_letter` when exhausted), startup `recover_crashed_jobs()`, cancellation, timeouts, and bounded secret-redacted SSE streams (`/api/jobs/stream`).
- **Plugins own:** one scoped RPC method (`action: "rpc:<method>"`) executed via `PluginJobBridge` (`plugin_jobs.py`) under `plugin:<plugin_id>:<job_id>`.
- **Isolation:** plugins in `standby_degraded` or `quarantined` fail fast with `PermanentJobError` — no retry storms, no circuit-breaker trips, no subprocess spawns.

## Pre-Build Checklist
- [ ] Checked all 11 extension surfaces (plus `ui.themes`, `ui.slots`, `http.plugin_router`) before editing Core.
- [ ] Picked the lowest-risk layer (`L0` -> `L3`); avoided L4 patches unless strictly required with Tier-3 approval and 3-release TTL.
- [ ] Used `jobs.async@1.0.0` (`contributes.jobs`) for plugin background work instead of adding Redis/Postgres or background threads in Core.
- [ ] Verified Gate 2 preflight passes (`check-monolith-freeze.py --strict`, `plugin_contracts.py`, 3-Gate Export Scrubber for exports).
- [ ] Routed any new Core contract or absorbed-capability graduation through Gate 3 (`GRADUATION_PENDING` PR).

## Related Docs
- `<wolfepack-path>/docs/wiki/Plugins-Overview.md` — 4 Zones, 5 Layers, all 19 contracts, SQLite WAL job runner, and 3-Gate model.
- `<wolfepack-path>/docs/wiki/Building-and-Upstreaming-Plugins.md` — Desktop-to-OSS PR walkthrough and 3-Gate Export Scrubber.
- `<wolfepack-path>/docs/glossary.md` & `<wolfepack-path>/docs/faq.md` — shared terms and friction FAQs.
