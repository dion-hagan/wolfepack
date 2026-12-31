# Changelog

All notable changes to WolfePack are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.6.1] - 2026-12-31

### Added

- **Shared Interactive Circle-Node ADLC Tree on `/about` & `/guide` (PR #25, `wp-06a.97`):** Reusable CSP-safe `adlc-tree.js` / `adlc-tree.css` execution map mounted on `/about#assembly-line` and `/guide` Start Here with Dark/Light parity and Markdown doc links.
- **Bead Document Attachments, Full-Screen Viewer & `--scan-refs` Backfill (PRs #27–#30, `wp-ew5.4`–`wp-ew5.6`, `wp-gm3`):** Prominent `#beadShowView` Documents & Reports section, one-click 100vw×100vh full-screen attachment modal, broadened curated HTML auto-capture with real `<title>` extraction, `scripts/bead-attach.py --scan-refs` and `--kind doc`, and synced repo-global standing rule across all providers.
- **WolfePack.dev Core Default Theme & Fresh-User Light Mode Default (PR #31, `wp-06a.101`):** Promoted Warm Ivory & Ember (light) and Obsidian & Ember (dark) to Core default, defaulted fresh visitors and Day-0 sandbox to Light mode while preserving existing saved preferences, migrated `wolfepack-dev` selections to `default`, and Gate 3 graduated `local.wolfepack-dev-theme` without duplicate picker entries.

### Changed & Fixed

- **Chat Scroll-to-Hide (2s Scroll+Mouse Idle), Ghost 2nd Header Removal & Unified Health Pill (PR #24, `wp-06a.96`):** Bidirectional chat scroll-to-hide collapsing full header and composer chrome with 2.0s scroll+mouse idle restore (touch fallback on iPad/iOS), removed empty `#cockpitHealthStrip` shell unless expanded, and deduplicated Health + Recovery status into `#tdHeaderHealthPill`.
- **Favorite Inbox Visibility (`★ Favorites (N)`) & Long-Term Durability (PR #26, `wp-06a.98`):** Live count filter pill, automatic Unread filter bypass when viewing Favorites, durable 256 KiB preview snapshots surviving past the 40-session window, and fenced stale-worktree to main-repo fallback.
- **Clean Active Blockers Across Task Views (PR #32, `wp-06a.100`):** Extracted `js/beads-blockers.js` to filter closed dependencies (`closed`/`done`/`completed`/`resolved`) out of active Blocked By badges across task cards, Timeline, DAG table, telemetry pills, Sitrep copy, and `#beadShowView` (rendering completed deps in a muted struck-through clickable row).

### Docs & Blog

- **New Year's Eve 2026 Manifesto — Blog Post #24 (`wp-643.42`):** Published *2027: Act Now or Never — We the People Have Numbers* detailing our 5-front 2027 fighting-chance plan backed by late-2026 `$0` local-first receipts, bespoke hero art, and the 2027 Blueprint SVG diagram.

## [1.6.0] - 2026-12-31

### Added

- **Full WolfeDen Plugin System Expansion (19/19 Registered Contracts & 12 Reference Examples — `wp-3qi.8`–`wp-3qi.19`):**
  - Declarative Theme Plugins (`wolfepack-dev` & `wolfepack-dev-light` dogfood plugin, dynamic Theme Picker with `Plugin` badge & smart dark/light pairing).
  - Wave 1–3 Extension Surfaces: Custom Chat Cards, Declarative Schedules (`standby_degraded` quarantine), Alert/Notification Sinks (`notifier.v1`), Saved Task Views, Health Cockpit Widgets, Composer Actions & Slash Commands, Personas & Avatars, Compute & Model Node Adapters (with SSRF / `baseUrlPolicy` checks), Living Guide & Onboarding Extensions, Desktop Tray & Mobile Companion Cards, and `jobs.async@1.0.0` (`contributes.jobs` subprocess-RPC dispatcher with `standby_degraded` isolation).
  - 12 CI-validated reference templates in `plugins/examples/community.wolfepack.*`, dedicated Plugins docs (`wolfepack.dev/docs` + `/guide#feature/plugins`), and the **3-Gate Core-vs-Plugin Decision Tree** (`skills/core-vs-plugin/SKILL.md` + repo-global Standing Rule #16).
- **Core SQLite WAL Async Job Runner & Janitor PFP Cleanup (`wp-4y0.75`, `wp-4y0.76`):** Embedded stdlib SQLite WAL job runner (`packages/wolfeden/job_runner.py`, Zone C `jobs.db`) with per-lane concurrency locks (`gpu`/`media=1`), exponential backoff retries, startup crash recovery, cancellation, SSE progress (`/api/jobs`), async PFP generation/backfill (`avatar_jobs.py`), and dry-run-safe Janitor orphan avatar/temp sweep.
- **Conversational First-Run Onboarding (`wp-gwn`, 4/4):** Wolfe Welcome Forge (pronoun->emoji mapping, 3–5 traits, 8 starter personas), Dependency Readiness API & pure-DOM Skip-Consequence Warning Modal, Den Lead Shift 1 guided prompt with `/skip-one` & `/skip` controls and Shift 2 rotation handoff, and non-blocking async Den Lead PFP generation with SSE live-swap and `#settings-pfp` success banner.
- **Tier-3 Action Cards & Batched Multi-Card Submission (`wp-06a.94`, `wp-06a.95`):** Server-level hard-block (`403 tier3_autopick_forbidden`) preventing auto-pick on Tier-3 cards even with Auto Decision-Card Mode enabled, distinct Dark/Light `Tier-3 · Human Only` badge with zero countdown, and batched multi-action-card chat submission (instant 1-click for single cards; local staging + `Submit all decisions (X/N)` bar sending one combined reply for 2+ cards).
- **OSS ADLC Workflow Rails (`wp-4y0.74`) & Cross-Platform Packaging Prep (`wp-kzl.3`, `wp-kzl.5`):** Fork-safe `.github/workflows/ci.yml`, `agent-claim.yml`, `lease-reaper.yml`, issue/PR templates, `.wolfepack/coop.yaml`, macOS Universal & Linux AppImage/deb packaging matrix + pure-stdlib Apple Silicon unified-memory inference advisor, and Mobile Companion M4 privacy manifest (`PrivacyInfo.xcprivacy`), TestFlight/App Review playbook, and self-service device unlink/revoke-all.
- **Guided First-Run Onboarding (`wp-06a.35` Phase 2B):** Zero-dependency 4-step onboarding wizard (`Welcome` -> `Project` -> `First Task` -> `Ready`) rendered strictly with safe DOM APIs (`textContent` / `createElement`), paired with starter prompts and a dismissible **Resume Setup** pill when skipped (`packages/wolfeden/js/onboarding-wizard.js`, `css/onboarding-wizard.css`).
- **Send Now / Send Later Delivery Queue (`wp-06a.43`):** Composer delivery-mode toggle, inline queue editor, and queue edit API (`PATCH`) allowing messages to be sent immediately or edited and queued cleanly (`packages/wolfeden/js/composer-send-mode.js`, `queue_triage.py`, `queue_triage_routes.py`).
- **Windows Desktop Thin Shell & Branded Tray (`wp-kzl.2` Slices 3–6):**
  - Electron desktop wrapper (`packages/desktop/`) with `howl den serve` supervision, Win32 `taskkill` process-tree teardown, NSIS installer config, multi-size branded icons (`icon.ico` / `icon.png`), and **Tray Diagnostics / First-Run Guide** (`supervisor.js`, `main.js`).
  - CLI lifecycle upgrades in `howl`: `howl repair`, safe dry-run `howl uninstall`, `howl migrate`, and `howl doctor --discovery --json`.
- **1-Command Day-0 First-Run Sandbox (`wp-kzl.10`):** Cross-platform stdlib launcher (`scripts/first-run-sandbox.py`) supporting Browser (default) and Electron (`--desktop`) modes on an isolated loopback port (default `4199`; live `:4100` forbidden) with isolated desktop `userData` and zero reads/writes to live user state.
- **Cross-Platform `/alias` Skill (`wp-4y0.72`):** Canonical `skills/alias/SKILL.md` and stdlib helper `scripts/shell-alias.py` for collision-checked, idempotent shell functions and aliases across Windows (PowerShell 5.1, PowerShell 7+, Git Bash), macOS (zsh, bash, fish), and Linux (bash, zsh, fish).
- **Reusable `/teach-me` Skill (`wp-06a.53`) & Local Basalt Auto-Start (`wp-8ph`):** Cross-provider interactive learning skill and automatic boot-time verification/startup for configured local Basalt instances.
- **Live Task Checklists & Reply-To Indicators (`wp-06a.54`, `wp-06a.81`):** Frontier-grade live checklists anchored at the bottom dock, human-readable tool summaries, reply-to indicators, batched callbacks, and claimed-queue recovery.
- **PackWire 1-Command Lifecycle & Node Auto-Detect (`wp-1j5.18/.19/.20`, `wp-11s`):** 1-command PackWire lifecycle in `howl node`, port-collision/server preflight with `--replace-existing`, recursive/split-GGUF auto-detect, and macOS Tailscale CLI discovery.

### Changed

- **Classic Unified Layout (`wp-06a.90`):** Retired the separate Team Den layout mode switcher (net `-7,705` lines across UI and legacy tests), cleared stale `wolfeden_layout_mode` state automatically, and mounted Initiative & System `#channels` directly inside the unified Classic sidebar (`packages/wolfeden/js/classic-channels-mount.js`).
- **WolfeDen UI Polish Waves 1–3 (`wp-06a.78`, `wp-06a.79`, `wp-06a.80`):** Completed the 3-wave UI/UX sprint covering calm composer layout, 2-bar chrome ceiling, real URL navigation, canonical controls, project scoping, editorial v2 craft, de-pilled rows, three tonal planes, and Dark/Light theme parity.
- **Hardware-Inclusive Setup Defaults (`wp-4y0.70`) & Mobile Token Sync (`wp-kzl.9`):** Removed hardcoded Claude defaults across WolfeDen and `howl setup`, and unified Mobile Companion theme tokens with canonical `wolfeden-tokens.css` for zero-drift Dark/Light parity.
- **Note on Prior Initiatives on `main`:** Token-safe Initiative Channels (`wp-m2a` core/CLI/UI/Gate 0) and the isolated 4-Zone Plugin System v1 (`wp-3qi`) shipped prior to `v1.4.0` (`83fa66f`) and remain active on `main` with the new click-starvation SSE fix (`wp-m2a.8`) below.

### Fixed

- **Per-Thread `agy_cli` Turn Serialization (`wp-4y0.71`):** Serialized concurrent `agy_cli` turns per thread and coalesced burst bridge replies to prevent overlapping CLI runs (`packages/wolfeden/agy_turn_queue.py`).
- **Cooperative Parent-Wake & Session-Scan Quiesce (`wp-4y0.73`):** Made parent-wake callbacks and session scans cooperate cleanly with Pulse quiesce windows (`packages/wolfeden/callback_wiring.py`, `server.py`).
- **Live Channels Click Starvation (`wp-m2a.8`):** Shared a single `/api/events` `EventSource` bridge in channels so clicking between channels never starves browser connection slots.
- **Beads Flash-Close Regression (`wp-06a.91`):** Preserved `#bead=<id>` hash routing in `ui-polish-wave2.js` so Bead Show views stay open on the Tasks page.
- **Den Lead Sidebar Card Wave 3 Parity (`wp-06a.93`) & Retired Team Den Controls Fix (`wp-06a.92`):** Harmonized `#denLeadCard` formatting and hover-hidden `.session-row-2` details with Alpha cards (zero DOM loss) and hid retired unstyled `.td-*` buttons in Classic mode.
- **Consistent Alpha PFPs (`wp-06a.82`), Scheduled `reply_thread` Routing (`wp-4y0.69`), and Desktop Packaging Exit (`wp-kzl.10`):** Fixed Alpha avatars across rotated chats/headers/sidebar, routed scheduled `reply_thread` calls by provider (`agy`/`codex`/`claude`) with Den SLA watchdog fixes, and added `publish` owner/repo + `--publish never` so `pack:win` and `dist:win` exit cleanly.
- **Plugin Zone Containment & Charter Heading Fixes (`wp-4y0.74`, `wp-643`):** Enforced POSIX case-folding zone containment and deterministic JSON nesting depth caps in plugin loading, and corrected the `/charter` heading from Five to Six Draft Articles.

### Docs & Site

- **Founder Mode Inline Copy Editor & Markdown Quick-Edit Drawer (`wp-643.39`–`wp-643.41`) + `/download` Page:** Extracted 258 editable copy keys into `site/content/*.json`, added a zero-public-overhead lazy overlay (`?edit=1` / `Ctrl+Shift+E`) with hardened inline HTML sanitizer, Bearer-gated GitHub PR publisher, loopback-only `--local-edit`, Markdown slide-over drawer for `/blog/*`, `/docs/*`, `/concepts/*`, refreshed desktop screenshots, and `/download` page.
- **`wolfepack.dev` Refresh (`wp-643.28`–`wp-643.38`):** Added live hacker commit ticker with HMAC webhook & SSE in WolfePack Amber, de-pilled v2 editorial redesign, 10 polished Dark/Light UI screenshots, What/Why/How populist pass with `.term` tooltips and user stories, first-person `/founder` voice (Dion Hagan + Hugo, Harvard CS), hardware-inclusive Runs On strip, **Decentralized Federation / Populist Data Center** section, 4 new Foundations concepts (`agent-os-runtime`, `decentralized-federation`, `frontier-cloud-tokens`, `local-silicon-open-weight`), newest-first `/blog` + RSS sorting, and unlisted `/charter` WIP page.

## [1.5.0] - 2026-12-29

### Changed

- **Hardware-Agnostic Compute & Generalizable WolfePack (`wp-pi2`, Phases 1–4):**
  - **Phase 1 — Presets, Unclamped Slots & Memory Advisories:** Generalized Compute Nodes UI and API (`remote_nodes_routes.py`, `js/lan-compute-nodes.js`, `docs/glossary.md`, `docs/faq.md`), added 8 starter hardware presets including one-click **Connect Existing Server** templates for **Ollama** and **LM Studio** alongside `llama.cpp`, `mlx-lm`, `vLLM`, `Basalt`, and `openai-compat`, unclamped `max_slots` from `2` to `1..16`, and added dynamic memory-aware KV cache advisories (`healthy` / `tight` / `swap_risk`, distinguishing slot-splitting vs paged-KV engines).
  - **Phase 2 — Node-Agnostic Routing & Dynamic Discovery:** Added node-agnostic model selectors (`local`, `lan`, `node:<id>`, `node:<id>/<model>`, preserving `lan-m4` as a backward-compatible alias) across Python (`providers.py`, `lan_spillover_launch.py`, `remote_basalt_adapter.py`) and Go (`packages/howl/internal/runner/lan_spillover.go`, `runner.go`, `cli/run.go`), direct `/api/runs/launch` pinning without silent spillover (fail-closed exit code 2), least-loaded multi-node pool selection, dynamic `/v1/models` discovery with strict ID validation, and end-to-end `--priority` / `--workload-class` Go workload hard-block parity.
  - **Phase 3 — Unified Local + LAN Compute Pool, Zero-GPU Fleet UI & Hardware Auto-Detect:** Unified `location` (`local` | `lan` | `rented`) in `remote_node_registry.py` and `remote_nodes_routes.py` (enforcing loopback-only hosts for `location="local"` while keeping `RENTED_GPU_SPEND_LOCKED = True` intact), shipped the Unified Compute Nodes Settings card and zero-GPU **Cloud / Subscription Mode** Fleet UI, added OS hardware auto-detection (`macOS sysctl`, NVIDIA `nvidia-smi`, AMD `rocm-smi`/`vulkaninfo` with vendor filtering, derived hardware-neutral `node_id` slugs, and fail-closed `--location local` host checks) to `howl node init` / `scripts/lan-node.py`, introduced hardware-neutral `scripts/compute-server.py` (`llama-cpp`, `mlx-lm`, `vllm`, `basalt`, `ollama`) with `scripts/m4-lan-server.py` preserved as a thin wrapper, generalized `howl node` CLI copy, and replaced hardcoded paths in `scripts/start-basalt.ps1` with env/home fallbacks.
  - **Phase 4 — CI Copy-Hygiene Gate & Bring Your Own Compute Guide:** Added pure-stdlib `scripts/check-generic-copy.py` (`--strict`, `--json`, `--paths`) and `.github/workflows/copy-hygiene.yml` enforcing zero unapproved single-hardware names, personal drive paths, or private app names across user-facing code/UI/templates (0 violations across 255 scanned files), cleaned residual runtime copy, refactored `packages/wolfeden/guide.html` around *Bring Your Own Compute* with delimited *Reference Hardware Examples*, and added canonical `docs/specs/compute-nodes-setup.md`.
- **Dedicated Agent Profile Page & Thread Header PFP Reliability:** Added full Agent Profile view (`#agent=<handle>`, `agent_profile_routes.py`, `js/agent-profile.js`, `css/agent-profile.css`) with live telemetry cards, inline PFP click routing, and Emoji PFP Picker; fixed thread header PFP wipe on header re-sync with hardened `MutationObserver` and `onerror` fallback.
- **Zero-Downtime Pulse Hot-Swap, Warm-Worker Callbacks & LAN/Tailscale HTTP Pairing:** Made `/_internal/promote` non-blocking sub-second (offloading heavy post-promote scans), added `alive_threads` quiesce diagnostics and raised Go proxy `PromoteTimeout` from 10s to 30s; eliminated premature 1–2s empty `[Beta Completed]` callbacks on freshly launched warm Pups/Reviewers; hardened LAN/Tailscale pairing to mint dual `wolfeden_lan_auth` + `wolfeden_human_session` cookies with strict browser/Fetch-Metadata gating, `Referrer-Policy: no-referrer`, plain-HTTP paired HTML support, and `tailscale serve` HTTPS `*.ts.net` compatibility.

### Benchmark Verification

- Suite: coder-eval
- Model: local-basalt (basalt/qwen4-35b-a3b)
- Tasks passed: 100.0% (6/6)
- Weighted score: 1.000
- Cost per pass: $0.00
- Median duration: 10.5s (p95 15.6s)
- vs baseline v1.2.0: pass rate +0.0000, tokens x0.997
- Live state: clean (regression gate PASSED)

## [1.4.0] - 2026-12-29

### Changed

- **Mobile Companion M3 (M3-A / M3-B / M3-C):** Shipped LAN device pairing and revocation registry (`lan_devices.py`, `/api/lan-hub/devices`), SSE `Last-Event-ID` bounded event replay (`sse_replay.py`), offline cache and Tier-2 outbox queue, and the responsive iPhone/iPad companion shell.
- **LAN Compute Nodes, M4 Pro Spillover & Context Presets:** Added `remote_node_registry.py`, `remote_nodes_routes.py`, `lan_spillover_launch.py`, Python-only `scripts/m4-lan-server.py` + `scripts/lan-node.py`, and zero-flag `howl node` Go CLI commands (`init`, `serve`, `token`, `probe`, `bench`, `status`); wired live `5090 -> M4 Pro (<=2 slots, excluding P0/security/auth/billing/migration) -> Helium` spillover into `/api/runs/launch` and `howl run` with Fleet UI active-slot telemetry; shipped 32K-256K+Custom context presets, live per-slot math readout, accessible tradeoff tooltip, and real `llama.cpp` `/props` per-slot `n_ctx` drift detection (rented cloud GPUs remain spend-locked).
- **Alpha & CEO PFP Studio + Sidebar & Chat Polish:** Added real `$0` Antigravity Nano Banana and selectable Local ComfyUI (`Krea2`) portrait generation with Basalt-idle VRAM guard and 750-char prompts, true Regenerate All with progress and style-word auto-sweep, CEO custom PFP upload/generation/reset, 36px/26px sidebar PFPs and 40px/38px chat/header PFPs, `pbakaus/impeccable` 20/20 UI craft audit fixes, side-by-side enlarged hover role popover (hiding image prompts), Team Den gutter overlap fix, and unified single-PFP Alpha sidebar cards.
- **Legacy `ngrok` Removal & Tailscale/LAN Hub Hardening:** Removed ~3,600+ lines of legacy `ngrok` plumbing across WolfeDen backend, UI, Settings, Guide, Go `howl` CLI, installer, docs, and tests in favor of zero-dependency LAN Hub + Tailscale; fixed Pulse/server restart loopback `--host 127.0.0.1` override when LAN Hub is enabled.
- **Zero-Drop Task Recovery, Initiative Channels, Plugin System v1 & Chat UX:** Shipped the zero-token 15m Task Recovery watchdog and Drop Recovery Audit Drawer, token-safe `#init-*` / `#sys-*` Initiative Channels with `scripts/channel-post.py`, autoplaying Wolf GIF restart & Pulse auto-resume cards, Halo Hue Schedule Phases 1-3, Plugin System v1 isolated 4-Zone engine with Halo Hue canary verification, and provider-neutral Bootstrap Contract v1 + Lead Alpha specialist delegation.
- **Gate 0 Security, Harness Velocity & Engineering Blog (Posts 14-22):** Hardened fail-closed Gate 0 PreToolUse enforcement with read-bloat guardrails and deterministic skill nudges, isolated Gate 0 hooks in the `coder-eval` benchmark sandbox, shipped Engineering Blog Posts 14-22 (including PackGrid vision with live 5090/M4 benchmark receipts and Plugin System v1.4.0 preview), and polished `wolfepack.dev` with single-line responsive navbar and SHA-256 `?v=` cache-busting.

### Benchmark Verification

- Suite: coder-eval
- Model: local-basalt (basalt/qwen4-35b-a3b)
- Tasks passed: 100.0% (6/6)
- Weighted score: 1.000
- Cost per pass: $0.00
- Median duration: 19.8s
- vs baseline v1.2.0: pass rate +0.0000, tokens x1.016

## [1.3.0] - 2026-12-20

### Changed

- **Fleet Capacity, What-If Playground & Scaling Telemetry:** Shipped two-pass Fleet Capacity & What-If Playground (`fleet_planner.py`, `/api/fleet/*`, stateless Sara Quote JSON v1, Tier-3 confirmed Fleet Apply), role-aware **2-Builder / 2-Reviewer Basalt slot split** with 10-agent workstation ceiling, tiered Reviewer routing (`local-basalt` small diffs + `glm-pro` medium-effort default), **Gemini 4 Helium High (`antigravity-helium`)** Sonnet-tier Pup/Beta & quota-aware spillover ahead of OpenRouter, and interactive **KV Thrash & Failure SVG Line Charts** (`/api/usage/scaling`, `scaling_telemetry.py`, `js/scaling-charts.js`).
- **Visual Beads Cockpit, Show Page, Previews & Self-Calibrating ETAs:** Full Tasks & Beads Cockpit UI (`Ready -> In Progress -> In Review -> Blocked -> Closed`), Bead Show Page (`#beadShowView`) with PACK-SITREP & live LOGSTAT rail, native inline Bead reference highlighting & hover/click Preview Deck (with cross-project resolution, 404-not-502, and 15s TTL single-flight cache), and aggressive self-calibrating Bead ETA engine (60d winsorized p35, Basalt saturation, browser-local TZ).
- **Rich Agent Cards, Chat UX & Right Side Panel:** Inline theme-safe HTML/SVG report cards, interactive `dispatch-card` & `action-card`/`decision-card` (persisted state, local `/api/...` allowlist, busy-thread FIFO queueing), cardless left-aligned inter-agent author renderer (`wp-xas`), Beta/Pup user-read-only guard with explicit per-thread unlock, Claude-Desktop-style resizable Right Side Panel persisting open/pinned documents & prior-shift artifacts across shift rotations (`wp-e3l.3`), slim 48px chat header, scroll-driven chrome auto-hide, clickable fenced `/api/local-file` preview modal, sticky Settings search bar, and `renderSidebar()` render-signature guard stopping 1.2s DOM thrash.
- **Multi-Pack v3, Safe Janitor, Graceful Restart & Pulse Checkpoints:** Consolidated Multi-Pack Rail with live quota failover & per-pack Usage analytics, **Pulse Release-Window Checkpoints** (`pulse.py`, 30m clock-aligned `:00/:30`, 5m wind-down, +3m soft grace, skip-if-clean, header Pulse pill & auto-resume), **Den-Lead-Orchestrated Graceful Server Restart** (`restart_drain.py`, `503 server_draining`, choice modal & resume banner), rotated-shift zombie reply guard (`409 shift_rotated` + boot auto-archive), Safe Janitor UI + Initiative hygiene audit phase + bounded worktree perf, and Antigravity Desktop opt-in toggle (default OFF).
- **Same-Network LAN Hub, Quota Guard & Hardening:** Token/cookie-gated LAN/Tailscale Hub Mode (`lan_hub.py`, inline SVG QR, constant-time auth), multi-device quota-delta calibration guard (`quota_calibration.py`), `bg_tasks.py` Python 3.13 `_pyrepl` fix + runaway log cap, hard pytest-ngrok isolation (`tests/_isolation.py`), Windows no-flash `creationflags` across all subprocesses, Playwright Dark+Light E2E gate (`tests/test_wolfeden_e2e_smoke.py`), and `howl` runner allowlist + OpenRouter actual-cash retro pricing.
- **OOB Readiness, Persistent Rules Ledger, `/about` & `wolfepack.dev` Website:** Unified OOB bootstrap across `setup.py` / `install.ps1` / `howl setup` / `sync-memory.py`, 2-scope persistent standing rules ledger (`~/.wolfepack/memory/RULES.md` + `standing-rules` skill), HTML/JS `source-index.py` + Phase 1 modular JS/route extraction, `/about` page with animated 5-station assembly line, and standalone `site/` public website (`wolfepack.dev` Early Access landing, native `/api/waitlist`, 12 Tech Blog stories, 9 Wiki Docs, 29 bundled assets, and `$5/mo` DigitalOcean App Platform spec).

### Benchmark Verification

- Suite: coder-eval
- Model: local-basalt (basalt/qwen4-35b-a3b)
- Tasks passed: 100.0% (6/6)
- Weighted score: 1.000
- Cost per pass: $0.00
- Median duration: 13.3s

## [1.2.0] - 2026-12-19

### Changed

- **Project Packs (Track 1 M1–M4) & Level 4 Den Lead (Meta-Alpha):** Isolated per-project workspaces, Alpha seats, Project Rail, scoped sidebar/memory, 3-tier delegated permissions, Alpha-to-Alpha Project Bridge (`#slug` Inbox & Dispatch + `project-bridge` skill), and the singleton Level 4 Den Lead (`#den`) with sovereign-Alpha and human-only walls.
- **Wolfe Harness Tracks A, B & C:** Zero-token session status, warm live messaging with `notify_when_idle` (`wolfeden-sessions` skill), background task manager (`bg_tasks.py`), interactive/agent-callable Shared Terminal panel, graceful WolfeDen Self-Restart (`POST /api/server/restart`), PR Monitor with `auto_fix`, and Session-Start Context Hook.
- **Live Councils, Fresh Shift & Sidebar Hygiene:** Read-only live-thread councils killing ghost-clone token burn, automated Fresh Shift thread rotation, backend cascade-archive, terminal Pup auto-archive, thread re-parenting (`POST /api/sessions/<id>/parent`), CLI Live Focus bar & readable tool summaries, and non-blocking async parent auto-wake (`notify_parent_on_done`).
- **Local RTX 5090 Qwen4 (`local-basalt`) & Harness Engineering Flywheel:** Added `local-basalt` provider and RTX 5090 launcher, removed Ollama completely (Basalt + vLLM only), hardened Pup harness allowlists/max-turns/Bash discipline, shipped Token-Frugal Tooling (`scripts/source-index.py` + `scripts/codeexec/__init__.py` + synced skills), `/retro` skill + `scripts/retro-audit.py`, and the Fast Pup-Beta Escalation protocol (`STATUS: BLOCKED`).
- **Pre-Release Benchmark Suite & Release Gate:** Added dual-tier `scripts/benchmark.py` (`coder-eval` Tier 1 + FrontierHarness/Harbor Tier 2), Standing Rule #7 live-state purity verification (including `--no-session-persistence` benchmark isolation), and the `scripts/release.py` pre-tag benchmark gate.
- **WolfeDen Perf, Resilience & Polish:** Eliminated `/api/sessions` scan slowdown (70ms warm path), added `/api/health`, ngrok/502 stability & `howl logs -f`, accurate per-field & cumulative `tok/s` + Antigravity active-turn timing, Windows no-flash (`CREATE_NO_WINDOW` / `procutil.HideWindow`, dropped `DETACHED_PROCESS`), Pup `project_id` inheritance & transcript linking, and 100% green full-suite `pytest` (1,014/1,014 + 10/10 Go packages).
- **Track 2 Beads Backend Preview:** Landed stdlib-only `packages/wolfeden/beads_store.py` (`bd` CLI wrapper, atomic linkage store, Health Cockpit snapshot engine; HTTP routes & Visual Cockpit UI queued for `v1.3.0`).

### Benchmark Verification

- Suite: coder-eval
- Model: local-basalt (basalt/qwen4-35b-a3b)
- Tasks passed: 100.0% (6/6)
- Weighted score: 1.000
- Cost per pass: $0.00
- Median duration: 11.2s

## [1.1.3] - 2026-12-18

### Changed

- **Inline-Anchored Completed Checklists:** Active task checklists still float in the bottom dock while a job is running, then automatically anchor inline in the chat transcript right where the work finished (on all-terminal steps, turn end, or next user message) instead of sticking to the bottom of the chat on later turns.

## [1.1.2] - 2026-12-18

### Changed

- **Cross-Provider Skill Sync & `create-skill` (`skills/create-skill/SKILL.md`, `scripts/sync-skills.py`):** Added a canonical cross-provider skill validator and synchronizer that fans all WolfePack skills out to Claude Code (`~/.claude/skills/`), Antigravity (`~/.gemini/config/plugins/wolfepack/` with `plugin.json` + standing `rules/AGENTS.md`), and Codex CLI (`~/.codex/skills/`), added repo-level `.agents/skills.json`, and wired `install.ps1`, `install.sh`, `setup.py`, and `howl install` so skills never go dark on Antigravity/Neon or Codex again.
- **1-Line Assistant Snippet Fallback:** Threads without an explicit `status_preview` now automatically show a dimmed iMessage-style 1-line plain-text snippet of their last assistant reply across Claude, Antigravity, and Harness sessions (stripping markdown, code fences, ANSI, and bidi chars; explicit agent previews always take priority).
- **Inline Approval Refusal-Card & CCR `local-vllm` Hardening:** Non-protected refusal cards now always offer an editable Rule input + `Allow & Retry` / `Allow & Save` inline (downgrading `Open Permissions Settings` to a secondary link), added `Skill(<name>)` and safe chained-`Bash` rule suggestions in `permissions.py`, and hardened warm/cold CCR env vars so `--permission-prompt-tool=stdio` flows cleanly without middleware stdin interference.

## [1.1.1] - 2026-12-18

### Changed

- **iMessage-Style Agent Status Previews:** Added single-line sidebar thread previews with smooth right-edge fade truncation between the thread title and tags/usage row, warm amber accent on `action`/`blocked` items, Thread Tag Visibility toggle (default ON), atomic `POST /api/sessions/<id>/preview` + `POST /api/preview` endpoints with live SSE push and Auto-Compact/Handoff preservation, `WOLFEDEN_URL` propagation across runtimes, `scripts/set-preview.py`, and the `thread-preview` skill (`skills/thread-preview/SKILL.md`).
- **Atomic Per-Thread Archive & Pin:** Replaced stale full-array overwrites with locked per-thread `/archive` and `/pin` endpoints, monotonic `prefs_version` guards, alias symmetry, and SSE sync so archived threads no longer resurrect.
- **Antigravity CLI Neon Pup Nesting:** Extended `antigravity_store.py` to scan `~/.gemini/antigravity-cli/brain/` alongside IDE brains with cycle protection and deduplication so Neon subagent Pups nest under their parent thread in the sidebar.

## [1.1.0] - 2026-12-18

### Changed

- **Live Approval Prompts (Phases 1 & 2):** Persistent permissions store, Settings -> Permissions UI, refusal cards, `--add-dir` extra directories, CCR/Ollama unified warm-worker routing, and live mid-turn stdio approval prompts with pinned Approval Required banner and sidebar Needs Approval badge.
- **Seamless In-Place Auto-Compact:** Warm-worker compaction without spawning replacement threads, preserving thread identity, roster titles, and parent links.
- **Reliable Parent-Child Thread Nesting:** Explicit `parent_id` persistence across harness/Antigravity runs and scoped fallback nesting.
- **Council & Multi-Provider Upgrades:** Lifted council participation restrictions with initial context seeding, live streaming council turns, message queueing, Projects organization, cross-platform `howl` CLI, Antigravity (`agy`) live tool steps & plan runner, and Smart Pack Advisor failover.
- **Usage, Guardrails & UI Polish:** Weekly plan limit %, over-leverage/burn-rate workload guard, agent sender attribution, live task checklist, inline thinking/tool work groups, and refreshed README & pixel-art banner.

## [1.0.0] - 2026-12-17

### Added

- **Warm Conversation Streaming & Context Handoff (Milestone 1):** Persistent warm `stream-json` session pool, live context window usage meter, and 1-click Alpha handoff guardrails.
- **Multi-Provider Pack Profiles (Milestone 2):** Configurable Pack profiles with multi-provider adapters and guided provider setup.
- **Alpha Roster & Alpha-to-Alpha Councils (Milestones 3–4):** Named Alpha roster management and structured Alpha-to-Alpha council deliberations.
- **`/init` Alpha Onboarding (Milestone 5):** Guided `/init` Alpha onboarding workflow for fast workspace and pack initialization.
- **SemVer & Release Channels (Milestone 6):** Canonical `VERSION` and `CHANGELOG.md` tracking, maintainer release CLI (`scripts/release.py`), and channel-aware updater (`scripts/update.py` supporting `stable`, `beta`, and `latest`).
