# Spec: WolfePack Desktop Packaging & iOS/iPadOS Companion — Milestone 0 Architecture & RFC (`wp-kzl.1`)

> **Author:** 🐺 Torin (WolfePack Lead Alpha) · **Date:** 2026-12-23
> **Bead:** `wp-kzl.1` (Parent Epic: `wp-kzl` — *Initiative: WolfePack Desktop Packaging & iOS/iPadOS Companion*; CEO planning ref `brg_ce041f3d55`)
> **Children:** `wp-kzl.2` (M1 Windows MVP) · `wp-kzl.3` (M2 macOS/Linux) · `wp-kzl.4` (M3 iPhone/iPad Companion) · `wp-kzl.5` (M4 TestFlight/App Store readiness)
> **Cross-Alpha:** @sable (desktop+iPad+iOS UX mockups & CEO action-card) · @vesper (distribution economics & App Store GTM)
> **Status:** RFC draft for cross-Alpha review and CEO action-card. **Research/architecture only — zero code, zero paid accounts, zero production edits in this milestone.**
> **Repo state:** branch `torin/wp-kzl-1-desktop-rfc` off `main` @ `347f1a4`; `VERSION` 1.3.0.

---

## 1. Executive Summary & Recommendation

### 1.1 The answer in one paragraph

WolfePack already has the two hardest pieces of a desktop app: a fast, well-supervised local server (`packages/wolfeden/server.py`, boot-to-ready in **~0.6–0.7 s** measured, §2.3) and a cross-platform Go supervisor (`packages/howl`, 9.6 MB stripped binary, Windows Job Objects + Linux PR_SET_PDEATHSIG orphan-proofing already implemented, §2.2). What is missing is only the **shell**: a one-click installer, a tray/background presence, autostart, native notifications, and a signed update path. This RFC recommends an **Electron thin shell** (`packages/desktop/`, new directory; the 71k-line `index.html` and 36k-line `server.py` stay untouched under the Monolith Freeze, §22 of the working rules) that **loads `http://127.0.0.1:4100` in a first-party BrowserWindow and delegates all process supervision to `howl den serve`**. Tauri 2 is the documented footprint-optimized alternative with a concrete re-evaluation trigger (§1.2); the existing PWA/app-mode path (§2.4) remains the maintained zero-install fallback and the pre-native mobile web experience. The iOS/iPadOS companion (M3/M4) should be **native Swift/SwiftUI**, not a webview shell, and must reuse the existing LAN Hub pairing/token boundary (§3.5, §4.5) rather than invent a new remote-access path.

### 1.2 Architecture Decision Matrix — Tauri 2 vs Electron vs PWA

Scoring basis: measured WolfeDen numbers (§2.3, Appendix A) for the server/sidecar rows; platform-typical figures for the shell rows, flagged in Appendix B for re-verification at implementation time. "Shell" = the thin wrapper we would add; it does **not** include the Python server (~138 MB measured standby RSS) or the Go proxy, which every option shares.

| Axis | **Tauri 2** | **Electron (recommended)** | **PWA / app-mode (status quo+)** |
| --- | --- | --- | --- |
| **Cold startup** (shell → first paint of Den UI, warm disk cache) | ~0.3–1.0 s: Rust core + system WebView spin-up; WebView2 process attach is the slow part | ~0.5–1.5 s: Chromium init dominates; window can show a local status page immediately while `howl den start` runs in parallel | **~0 s incremental** when a browser/app-mode window already exists; Edge app-mode launch ~1–2 s cold. Server itself is never in the critical path (proxy keeps `:4100` warm across reloads) |
| **Resident RAM overhead** (shell only, Den page included) | ~100–250 MB: `msedgewebview2.exe` runs the same Chromium engine for the same heavy page; savings vs Electron are process overhead, not engine | ~150–350 MB: bundled Chromium renders the identical page. **Net vs today's Edge app-mode UX ≈ parity** — Electron replaces the browser process, it does not add a second one | ~0 MB added: uses the user's existing browser process (Edge app-mode today is already ~150–350 MB for this 3 MB `index.html` + modules) |
| **Installer / disk size** | Shell ~3–8 MB; total bundle ≈ 55–75 MB with Python embeddable runtime (~25–30 MB) + `howl.exe` (9.6 MB) + wolfeden payload (~12 MB) | Shell ~85–120 MB installer (Chromium bundled), ~200–280 MB unpacked; total bundle ≈ 230–320 MB. Biggest real cost of this option | ~0 MB installer; ~25–40 MB total (`howl.exe` + payload + hooks/skills). Smallest footprint by far |
| **Native WebView compatibility** | System webviews: WebView2 (Windows; evergreen, preinstalled on Win11, bootstrapper needed on bare Win10), **WKWebView (macOS — Safari engine, rendering drift risk for a Chromium-tested UI)**, **WebKitGTK (Linux — historically the weakest, feature gaps, packaging pain)** | Bundled Chromium on all three OSes: deterministic, identical to the browser the UI is developed and QA'd in. No per-OS engine matrix | User's browser: Edge/Chrome (Chromium parity on Windows), Safari on macOS (drift risk, same as Tauri-mac), Firefox/WebKitGTK on Linux (drift risk) |
| **CSP / SSE / local-file-preview parity** | SSE: fine on all three engines (capacity-limited SSE hub exists, `server.py:27031-27182`). File preview: needs Tauri asset-protocol allowlist (`convertFileSrc`, CSP `img-src`/`connect-src` additions) — per-shell config. WKWebView fetch/CORS quirks are a recurring support ticket class | SSE: first-class (Chromium). File preview: same-origin `http://127.0.0.1:4100` serving through the fenced static reader (`routes_static.py:65`) — **zero new mechanisms**; server CSP stays as-is (`server.py:26881` narrow SVG CSP). Preload IPC kept minimal (§4.1) | SSE: first-class. File preview: identical (server-served). Weakness is elsewhere: no tray, no autostart service, no native notifications with window closed, no installer/repair/uninstall — **fails M1's bead title requirements on its own** |
| **Long-term maintenance cost** | New Rust toolchain + 3-OS WebView matrix + Tauri plugin churn; smallest binaries to ship/sign; CI needs Rust + per-OS targets | JS/TS ecosystem the repo already has (`packages/wolfeden/js/`), one build tool (electron-builder → NSIS/MSI/dmg/zip/AppImage/deb), npm supply-chain surface (mitigable: lockfile pinning, minimal deps, audit gate), ~100 MB per-platform release artifacts | Near-zero new code: manifest + minimal SW already shipped (`routes_static.py:30-50,527-532`, wp-0my.1); maintenance is browser-compat watching only |
| **Single-instance / tray / autostart / notifications** | All available (plugins: single-instance, tray-icon, autostart, notification) but each is a Rust-side wiring task | All first-party APIs: `requestSingleInstanceLock`, `Tray`, `setLoginItemSettings`, `Notification` — thin glue only | Single-instance: already effectively solved by the `:4100` proxy state file. Tray: none (a Go tray helper would be a new shell anyway). Autostart: shortcut in Startup folder (crude). Notifications: Web Notification API only while a window is open |
| **Mobile companion reuse (M3/M4)** | Tauri 2 has iOS/Android targets, but plugin ecosystem for APNs push, background modes and Secure Enclave is immature; App Store-quality companion still favors native | No mobile story; companion is a separate native app regardless | Home-screen PWA: Web Push only on iOS ≥16.4 with a push service we would have to run; no background approvals; **App Store rejection risk under 4.2 (minimum functionality)** |
| **Verdict** | **Runner-up.** Best footprint; pay for it with a Rust toolchain the repo has never carried and a WKWebView/WebKitGTK drift risk exactly where M2 (macOS/Linux) needs parity most | **Primary recommendation for M1–M2.** Parity + toolchain alignment + first-party shell APIs; footprint cost is real but bounded and mostly offset vs today's Edge app-mode UX | **Fallback track, always maintained.** Zero-install degraded mode + the mobile web experience via LAN Hub until the native companion ships |

**Decision rule recorded here so it is not relitigated without evidence:** choose Tauri 2 over Electron only if (a) installer/disk footprint becomes a measured support problem (budget: <75 MB total bundle), or (b) the team deliberately adopts a Rust toolchain, or (c) Electron upstream forces a breaking change the fleet cannot absorb. Absent those, Electron stays. The PWA path is never removed — it is the recovery mode when the shell is broken (§3.7).

### 1.3 Recommended architecture (target state)

```
┌──────────────────────────── user session (desktop) ────────────────────────────┐
│  Electron thin shell (packages/desktop/, new dir)                              │
│   • Tray + window → BrowserWindow loads http://127.0.0.1:<port>/               │
│   • single-instance lock · autostart (login item) · native notifications       │
│   • reads proxy state file + ready-file; NEVER spawns/kills the backend        │
│   • minimal preload IPC (tray/menu/status only; nodeIntegration off)           │
│         │ launches (once)                                                      │
│         ▼                                                                      │
│  howl den serve  (existing Go supervisor, packages/howl/internal/den/)         │
│   • owns :4100 (pinned) — reverse proxy, stable across reloads                 │
│   • spawns python backend --standby; standby→promote zero-downtime cutover     │
│   • Windows Job Object KILL_ON_JOB_CLOSE · Linux PR_SET_PDEATHSIG              │
│   • macOS: launchd LaunchAgent KeepAlive (M2, fills childjob_other.go gap)     │
│   • crash backoff 0.5/2/5/15 s, 5-fast-failure circuit, log rotation (10 MB)   │
│         │ 127.0.0.1 only                                                       │
│         ▼                                                                      │
│  packages/wolfeden/server.py  (frozen; unchanged by this initiative)           │
│   • ThreadingHTTPServer + SSE hub + Pulse + scheduler + PR monitor + LAN hub   │
│   • binds 127.0.0.1 by default; LAN hub (0.0.0.0 + token gate) opt-in          │
│   • agent CLIs (claude/cagy/codex) spawned in user context under Gate 0 hooks  │
└────────────────────────────────────────────────────────────────────────────────┘
        │ LAN (QR pairing + token) / Tailscale / optional relay — default deny
        ▼
┌──────────────────────────── mobile (M3/M4, native SwiftUI) ────────────────────┐
│  iPhone/iPad companion: read-only dashboards · scoped Tier-2 approvals · chat  │
│  APNs push (opt-in) · offline reconnect · per-device tokens w/ revoke          │
└────────────────────────────────────────────────────────────────────────────────┘
```

### 1.4 Explicit non-goals

1. **No edits to `index.html` or `server.py` for features** (Monolith Freeze, §22). New UI lives in `packages/wolfeden/js|css/` or the new `packages/desktop/`; new backend routes go in extracted `*_routes.py` modules with 2–5 line delegations. `python scripts/check-monolith-freeze.py --strict` runs on every PR of this initiative.
2. **No replacing `howl` supervision with shell-native process management.** The shell is UX; `howl den serve` remains the single supervisor (one owner of the port, one owner of the proxy state file).
3. **No public exposure of the local API in any milestone.** Mobile access is LAN-pairing, tailnet, or an authenticated relay that terminates at the edge — the Python server never binds a public interface by default.
4. **No paid developer accounts or distribution spend until the CEO confirms** (epic text, `wp-kzl`): Apple Developer, Windows signing certs, relay infrastructure are Tier-3 gates (§6.3), filed as `ops` beads, not assumed.
5. **No Android companion** (initiative scope is iOS/iPadOS), **no cloud multi-tenant Den hosting**, **no rewriting the Den UI into a shell-native framework** (the web UI *is* the product surface).
6. **No migration off the git-based `howl update` for existing developer installs** — desktop bundle updates and repo updates coexist (§4.3).

---

## 2. Current-State Inventory (verified against code on `main` @ `347f1a4`)

Everything below was read from the repo or measured in an isolated sandbox (Appendix A); line numbers are from this branch.

### 2.1 How WolfeDen boots today

- **Entry point:** `packages/wolfeden/server.py:36414` `main(argv)` — argparse: `--host`, `--port` (default 4100), `--extra-runs-dir`, `--default-cwd`, `--demo-data`, `--standby`, `--ready-file` (`server.py:36428-36441`).
- **Bind:** default host `127.0.0.1` (`server.py:308`); effective host resolved through `_lan_hub.effective_bind_host(cfg, cli_host)` — LAN hub mode binds `0.0.0.0` (or a pinned `lan_hub_host`) only when opted in via `~/.claude/wolfeden.json` keys `lan_hub_enabled` / `lan_hub_host` (`lan_hub.py:106-150`). Proxy-managed mode always forces loopback (`server.py:36458`).
- **Bind retry:** `_bind_wolfeden_server` retries `EADDRINUSE`/WSAEADDRINUSE 10× at 250 ms because self-restart spawns the replacement before the old listener dies (`server.py:36188-36210`).
- **Roles:** `--standby` binds the socket with **no background loops** until `/_internal/promote` (`server.py:36437-36438, 36472`); `_activate_background_services` starts cron scheduler, PR monitor, Pulse, scaling poller, ready-queue watcher, ngrok, boot auto-resume — and returns immediately in demo mode (`server.py:36235-36307`).
- **Discovery contract:** `--ready-file` atomically writes `{port, host, role, boot_sha, started_at}` after binding (`server.py:36439, 36475-36483`, writer at `server.py:455`). This is already the port-discovery primitive the desktop shell will reuse.
- **Health/role gate:** `GET /api/health` is exempt from the role gate (`server.py:25237`); non-active roles answer 503 with `X-WolfeDen-Role` (`server.py:25239-25248`). `howl` probes `/api/health` with a `/api/config` fallback on 404 (`den.go` `HealthCheck`).
- **SSE:** capacity-limited SSE connections with a shared sidebar hub and per-session streams (`server.py:27031-27037, 27134-27140, 27176-27182`; `_SIDEBAR_SSE_HUB.shutdown()` on exit at `server.py:36504`). The UI is SSE-driven — any shell must not buffer or break long-lived streams (Electron/Chromium and WebView2 both pass them through; the proxy already does).
- **Shutdown:** `finally` block stops scheduler, PR monitor, Pulse, pollers, SSE hub, warm pool, AGY reaper, bg tasks, ngrok, and waits for in-flight restart handoff (`server.py:36490-36519`).
- **Pulse (graceful reload):** clock-aligned release-window state machine `sprint → wind_down → lock_drain → restarting` with graceful drain (`restart_drain`), a `pending-restart-resume.json` manifest, boot auto-resume, and git drift detection (`pulse.py` module docstring). Restarts go through the proxy's standby→promote handoff — **zero-downtime design spec:** `docs/specs/zero-downtime-pulse-proxy-spec.md` (documents the pre-proxy 2–8 s outage window this eliminated).

### 2.2 What `howl` already provides (the supervisor)

- **CLI surface** (`internal/cli/root.go`): `setup`, `install`, `den`, `logs`, `doctor`, `run`, `recall`, `memory`, `schedule`, `undo`, `update`, `glossary`. `howl den` subcommands (`internal/cli/den.go`): `start` (ensure running, via proxy by default), `serve` (long-lived proxy supervisor, foreground), `restart` (zero-downtime standby-then-promote, `--reason`), `open` (start + open Edge/Chrome app mode), `stop`, `status` (`--json`).
- **Proxy & state:** `internal/den/proxy.go` — states `starting/active/switching/recovering/stopping`; `ProxyState` persisted atomically to `<ClaudeHome>/wolfeden-proxy.json` (mode 0600) with `proxy_pid, ctl_url, token, public_host, public_port, backend_pid, backend_port, boot_sha, started_at, cutover_count, last_cutover_at`; crash backoff 500 ms/2 s/5 s/15 s with a 5-fast-failures-per-60 s circuit; ready/promote/quiesce/retire timeouts 15/30/5/3 s (promote raised 10→30 s in wp-q00; the backend now answers promote sub-second anyway).
- **Orphan-proofing:** Windows — `internal/den/childjob_windows.go` creates a Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` so a hard kill of the supervisor never orphans Python backends or ngrok. Linux — `childjob_linux.go` uses `PR_SET_PDEATHSIG(SIGKILL)`. **macOS — `childjob_other.go` is a no-op (detach only): the M2 gap this RFC closes with launchd (§3.2).**
- **App-mode launch:** `internal/den/proc_windows.go:47-69` — prefers `msedge_proxy.exe --profile-directory=Default --app-id=<id> --app-url=http://localhost:<port>/` (Edge PWA identity), falls back to Edge/Chrome `--app=<url>`. This is today's "desktop window" and the parity baseline the shell must match.
- **Diagnostics:** `internal/doctor/doctor.go` — tool checks (incl. `gh` auth, howl install), live service probes (`:4100` WolfeDen, `:3456` CCR, `:8085` Basalt, `:8100` vLLM), package-manager enrichment, JSON rendering.
- **Hardware/GPU discovery:** `internal/hardware/hardware.go` — `Detect()` (<3 s, `nvidia-smi` probe first) returns `{OS, Arch, CPUCores, RAMGB, GPUName, VRAMGB, UnifiedMem, LocalTier}` plus a `PackRecommendation` (5-role model assignment with estimated weekly cost). Apple Silicon shows up as `UnifiedMem` — the M2 local-inference hook.
- **Installer/deps:** `internal/installer/deps.go` — `CmdSpec` direct-exec invocation model (no shell interpolation); `installer.Run(Options{SrcRepo, ClaudeHome, Only:"skills"})` powers skill sync after updates.
- **Update (current model):** `internal/updater/updater.go:128` `CheckOrApply` — **git-repo-based**: `latest` channel fast-forwards `origin/main` (`--ff-only`, dirty-tree guard, branch guard) then syncs skills; `stable`/`beta` channels check out the highest SemVer tag (`ParseSemVer` supports `X.Y.Z-beta.N`). Requires `paths.RepoRoot` — i.e., a developer checkout. **A desktop bundle has no repo, so M1 must add a release-asset update path (§4.3) while keeping this one for dev installs.**
- **Paths:** `internal/config/config.go:974-1014` — `Paths{HomeDir, ClaudeHome, RepoRoot, RunsDir, WolfedenCfg, ProfilesCfg, FleetPolicyCfg, ...}`; `CLAUDE_HOME` and `WOLFE_PACK_RUNS_DIR` env overrides; runs dir defaults to repo `packages/packrun/runs` else `~/.claude/packrun-runs`.
- **Release engineering:** `.github/workflows/release-howl.yml` — on `v*` tag: `go vet` + `go test`, cross-compile **6 binaries** via `scripts/build-howl.sh`, publish to GitHub Releases. **Unsigned today** (no signing step) — relevant to §4.2. `scripts/release.py` gates tagged cuts on the dual-tier benchmark scorecard (CoderEval + FrontierHarness) unless deliberately skipped.

### 2.3 Measured baselines (this machine, 2026-12-23; method in Appendix A)

| Metric | Measured | Notes |
| --- | --- | --- |
| Python interpreter cold start | **0.09–0.11 s** | Python 3.13.14, Windows 11 (build 26300) |
| Server boot → ready-file (`--standby --demo-data`) | **0.61 s / 0.71 s** (two boots) | Full import chain of ~50 modules + bind + ready write |
| HTTP `/api/health` response after ready | **~0.01 s** | Proxy bypassed; any status counts |
| Server working set at ready (standby) | **~138 MB** | Imports only; **active mode higher** (background loops, SSE hub, scheduler) — not measured to avoid touching live state |
| `howl.exe` (go 1.24, `-trimpath -ldflags "-s -w"`) | **9.6 MB** | Built into scratch; deps: cobra, lipgloss, termenv |
| `howl version` cold start | **0.04 s** | 3 runs, fastest |
| Go build (cold module cache, network fetch) | ~2–3 min | Warm cache: seconds |
| `packages/wolfeden` payload | **18 MB total** | `index.html` 2.99 MB · `.py` modules 5.4 MB · `js/` 2 MB · `css/` 1 MB · `assets/` 4 MB |
| `packages/howl` source / skills / hooks / scripts / templates / agents | 2 MB / ~1 MB each | docs (16 MB) and tests (11 MB) are **not** install payload |
| Documented full-restart window pre-proxy | 2–8 s | `docs/specs/zero-downtime-pulse-proxy-spec.md` — eliminated by standby→promote; shell inherits the zero-downtime property |

**Implication:** the server is *not* the startup bottleneck; the shell choice moves cold-start by fractions of a second and footprint by tens-to-hundreds of MB. That is why §1.2 weights parity and maintenance over raw size.

### 2.4 The PWA/app-mode path that already exists

- `packages/wolfeden/routes_static.py` (wp-0my.1) serves `/manifest.json` (standalone display, theme `#161311`, 192/512 icons + favicon) and `/sw.js` — a deliberately **minimal** service worker (`skipWaiting` + `clients.claim`, pass-through fetch: no offline caching, `routes_static.py:30-34, 527-532`).
- `howl den open` already produces an app-identity window via Edge `--app-id` (§2.2).
- LAN Hub (`docs/lan-hub.md`) already gives phones/tablets a sanctioned access path: QR pairing, token gate, rotation, Tailscale pinning, ngrok option.
- **Gaps vs M1's bead title:** no installer/repair/uninstall, no tray, no autostart *service*, no native notifications with the window closed, no signed updates. Hence a shell — but the PWA layer stays as fallback (§3.7) and as the mobile web experience until M3.

### 2.5 Security primitives already in place (reused, not rebuilt)

- **LAN Hub gate** (`lan_hub.py`): 32-byte URL-safe token in `~/.wolfepack/lan-hub-token.json` (owner-only perms on POSIX, per-user profile on Windows, `lan_hub.py:37,152-197`), `hmac.compare_digest` verification (`:240-250`), `HttpOnly; SameSite=Lax` cookie `wolfeden_lan_auth` (30-day max-age, `:38-39`), Bearer header support (`:299`), exempt surface limited to `GET /api/health`, `/pair`, `POST /api/lan-hub/pair` (`:46-50`), fail-closed for all non-loopback callers when the gate is active (`:137-150, 312`), instant revocation via `rotate_lan_token` (`:221`).
- **Loopback trust:** requests from `127.0.0.1`/`::1` stay frictionless (`lan_hub.py:80`, `docs/lan-hub.md` §Security Properties).
- **DNS-rebinding/Host validation:** trusted-host checks for loopback, LAN and ngrok hosts in `routes_static.py:117-269` (`_is_trusted_loopback_host`, `_is_trusted_lan_host`, `_is_trusted_ngrok_host` + `_NGROK_DOMAIN_RE` validation in `server.py:324`).
- **Human-session cookie HMAC domain** separation (`server.py:21014`) and runtime thread tokens under `~/.wolfepack/runtime-tokens.json` (`server.py:2101-2164`).
- **Gate 0 (P0 security):** fail-closed PreToolUse hook `hooks/pretooluse-gate0.py` evaluating `packages/wolfeden/permissions.py` (7,093 lines: protected deny patterns `:30`, allowed permission modes `:35`, gate0 modes `autonomous_in_fence`/`strict_allowlist` `:187-190`, hook config builders `:1081-1205`, localhost control-plane deny rules `:3230-3235`); H8 telemetry to `~/.wolfepack/gate0-tool-audit.jsonl` (redacted); read-bloat and skill nudges. Companion hooks: `project-fence-hook.py`, `block-python-stdin.py`.
- **Spend guards:** `spend-guard-hook.py` (UserPromptSubmit) injects Low-Spend/Maintenance context from `~/.claude/wolfeden.json`, scope-aware per platform; rented-5090 pilot has a $20 kill-switch + drain/teardown (merged `c9e26c4`).
- **Provider/local inference discovery:** `providers.py` — `PROVIDER_ORDER` (`:97`), vLLM probe `http://127.0.0.1:8100/v1/models` (`:598`), Basalt discovery with 20 s cache (`:636-762`), `detect_providers(probe_local=True)` with 0.4 s local probe timeout (`:396, 1196`).
- **Versioned contracts:** `packages/wolfeden/core-contracts.json` (`core-contracts.v1`, coreVersion 1.3.0): `ui.slots`, `ui.bridge`, `http.plugin_router`, `events.schema` (1.1.0), `skills.manifest`, `hooks.runtime`, `backend.sdk` — the seed of the **shared API** M3's mobile client binds to.
- **Install semantics:** `install.ps1` — copies CLAUDE.md/skills/config/hooks/memory into `~/.claude` + `~/.wolfepack`, merges via `python setup.py --bootstrap-hooks-and-presets`, **backs up before overwriting, never clobbers user hooks/env/permissions, never writes secrets**, `CLAUDE_HOME` isolation, `-DryRun`, tree-hash idempotence. The desktop installer reuses these semantics (§5.1).

### 2.6 Gap analysis vs M1 (`wp-kzl.2`) requirements

| M1 requirement | Today | Delta the shell/installer must add |
| --- | --- | --- |
| One-click install/repair/uninstall | `install.ps1` / `howl setup` (command-line, dev-oriented) | NSIS per-user installer w/ repair + uninstall; adopts existing `~/.wolfepack` state |
| Tray / background service | None (no autostart registration exists anywhere in repo — verified by grep) | Tray + login item + headless mode; supervision already owned by `howl den serve` |
| First-run onboarding (reuse `wp-06a.35`) | Bead open: guided Den-UI onboarding (Den Lead, project/pack, first task) — Phase 1 requires @sable mockups + CEO action-card | Shell detects first-run, deep-links the onboarding route; shell-level consents (autostart, remote access) fold into the same flow |
| GPU/provider discovery | `howl doctor --json` + `hardware.Detect()` + `detect_providers()` | Surface in onboarding + diagnostics pane; recommend Basalt/vLLM install when absent |
| Logs/diagnostics | `howl logs -f`, server/ngrok log rotation (10 MB), doctor report | Tray menu + diagnostics view reusing those sources |
| Existing `~/.wolfepack` migration | Manual (`install.ps1` re-run semantics) | Detection + adoption (merge, never clobber) + repair path |
| Browser parity | Edge app-mode window | Same Chromium engine in-shell; parity screenshot suite (§7.3) |

---

## 3. Runtime & Process Supervision Architecture

### 3.1 Process tree & ownership (single-writer rule)

One owner per concern, unchanged from today:

1. **Shell (Electron)** — owns *user-session UX only*: window, tray, login item, notifications, update UI. It launches `howl den serve` **once** (single-instance lock, §3.3) and then only *reads* state (`wolfeden-proxy.json`, ready-file, `/api/health`). It never spawns or kills the Python backend directly — that stays `howl`'s job (one writer of `wolfeden-proxy.json`, 0600).
2. **`howl den serve`** — owns the port (`:4100` pinned), the proxy lifecycle, backend standby→promote, crash backoff, log rotation, orphan-proofing (Job Object / Pdeathsig / launchd).
3. **`server.py --standby` backend** — owns app state: SQLite (recall/beads), config, scheduler, Pulse, SSE hub. Promoted to `active` by the proxy.
4. **Agent CLIs** (claude/cagy/codex sessions, Pups) — spawned by the backend in user context under Gate 0 hooks; the shell must never launch agent sessions itself (that would bypass the fail-closed hook chain, §4.4).

If the shell dies: proxy + backend keep running (they are supervised independently); the tray icon disappearing is cosmetic. If `howl` dies: Job Object/Pdeathsig/launchd reaps the backend — **except macOS today**, fixed in §3.2. If the backend dies: proxy crash-backoff restarts it via standby→promote; the shell shows "reconnecting" from `/api/health` role headers (`X-WolfeDen-Role`).

### 3.2 Platform supervision matrix

| OS | Supervision primitive | Status | M-action |
| --- | --- | --- | --- |
| **Windows** | Job Object `KILL_ON_JOB_CLOSE` (`childjob_windows.go`) + detached `CREATE_NO_WINDOW`/`HideWindow` spawns (`proc_windows.go`) | ✅ exists | Shell registers a **login item** (`app.setLoginItemSettings`) that runs `howl den start --tray` (shell relaunches Den UI headless). Optionally a scheduled-task "boot start" for hub-always-on installs. No Windows Service (session-0) — the UI and user-context agent CLIs need the interactive session (§3.2.1) |
| **macOS** | `childjob_other.go` no-op (detach only) | ❌ **gap** | M2: ship a **launchd LaunchAgent** (`~/Library/LaunchAgents/dev.wolfepack.howl.yml`, `KeepAlive=true`, `RunAtLoad=true`) registered by the installer; the agent runs `howl den serve`. LaunchAgent lifetime then orphans nothing even without Pdeathsig, and gives boot-time start + crash relaunch natively. Re-evaluate adding a `posix_spawn` file-port watchdog in Go later |
| **Linux** | `PR_SET_PDEATHSIG(SIGKILL)` (`childjob_linux.go`) | ✅ exists | M2: **systemd user unit** (`systemctl --user enable --now wolfepack-den.service`, `Restart=on-failure`) as the supported path; AppImage runs the unit registration in-app. Session-0 system services explicitly out of scope (same reason as Windows) |

**§3.2.1 Why not a real service/daemon:** the Den spawns user-context agent CLIs holding the user's credentials and writes worktrees under the user's fence; a service would run as a different principal/session with no desktop. Per-user autostart (login item / LaunchAgent / systemd **user** unit) is the correct primitive on all three OSes and matches the existing trust model (loopback = trusted, Gate 0 = per-user hooks).

### 3.3 Single-instance lock

- **Shell:** Electron `app.requestSingleInstanceLock()` (Windows mutex semantics; second instance forwards its argv/URL to the first and quits). Tauri equivalent: single-instance plugin. Fallback for any shell: a lockfile in `<ClaudeHome>` with PID + start-time, validated against a live process before takeover (stale-lock detection).
- **Supervisor:** already serialized by the proxy state file (`wolfeden-proxy.json`: `proxy_pid` + `ctl_url` + token) and the `:4100` bind itself; `howl den start` is idempotent (HealthCheck first, spawn only if dead).
- **Cross-process rule:** the shell asks `howl` for state; it never races a second `den serve`. If a foreign process holds `:4100`, see §3.4.

### 3.4 Port discovery: pinned vs ephemeral

- **Pinned `:4100` (default, preferred):** all agent-facing contracts assume it (`$WOLFEDEN_URL`, docs, Edge `--app-url`, doctor probes). Keep pinned.
- **Foreign-porter detection:** before falling back, fingerprint the holder — `GET /api/health` + `X-WolfeDen-Role` header + `/api/config` shape; if it is a *different* WolfeDen (e.g., a second hub on another profile), attach to it rather than fight it (the single-hub rule in `docs/lan-hub.md` §2 governs: one authoritative hub per `~/.wolfepack`; never sync that directory across peers).
- **Ephemeral fallback:** if a non-WolfeDen process holds `:4100`, start the proxy on an OS-assigned port (`--port 0`), record the bound port in the ready-file (`server.py:36475-36483` already writes the *actual* `bound_port`), and have the launcher write the app-mode shortcut/manifest with the real URL. Tray tooltip + diagnostics pane show the live URL. Agents keep working via the ready-file/`$WOLFEDEN_URL` indirection that `howl` already uses.
- **Shell contract:** read ready-file → poll `/api/health` → open window at the discovered URL. No hardcoded 4100 in shell code paths that matter.

### 3.5 Localhost identity, CSRF & DNS-rebinding boundary (unchanged by the shell — stated so reviews can verify)

- **Identity:** loopback requests are trusted (host machine = owner); every non-loopback request must present the LAN pairing cookie or Bearer token when the gate is active (`lan_hub.py:312`, fail-closed `:137-150`). The shell adds no new identity path; M3 mobile authenticates through the same gate (§5.3).
- **CSRF:** session cookie is `HttpOnly; SameSite=Lax` (`lan_hub.py:38-39`); state-changing POSTs from non-loopback origins require the token gate; agent-header auth (`x-wolfeden-thread-id`, role headers — `routes_static.py:27`) is for loopback/tunnel callers with runtime tokens (`server.py:2101+`).
- **DNS rebinding:** Host-header allow-listing already distinguishes loopback / trusted LAN / trusted ngrok hostnames (`routes_static.py:117-269`; ngrok domain regex-validated `server.py:324`). The Electron shell must **not** relax this: window loads `http://127.0.0.1:<port>` directly; no custom scheme that would bypass Host checks; `webSecurity` stays on; navigation restricted to the discovered origin (deny `will-navigate` off-origin, open external links in the OS browser).
- **CSP:** the server's CSP posture is unchanged (narrow SVG route CSP `server.py:26881`; main UI CSP hardening is a separate backlog item — the shell neither weakens nor fixes it here; flagged in §8 open questions).

### 3.6 Graceful Pulse reload inside the tray shell

Pulse (`pulse.py`) drives clock-aligned release windows: `sprint → wind_down → lock_drain → restarting`, with graceful drain (`restart_drain`, wp-17n), a `pending-restart-resume.json` auto-resume manifest and idempotent boot auto-resume (wp-4y0.40). The shell's contract:

1. **Subscribe, don't trigger:** the shell (or a tiny tray-status module in `packages/wolfeden/js/`) listens on the existing SSE `/api/events` channel for Pulse phase events; tray icon/tooltip shows `Pulse reload at :30 — draining 2 runs` style state.
2. **Window stability comes free:** reloads go through the proxy's standby→promote cutover on `:4100` — the BrowserWindow's origin never changes, SSE reconnects behind the proxy, and the documented 2–8 s outage stays eliminated (`zero-downtime-pulse-proxy-spec.md`).
3. **Manual reload:** tray menu "Restart WolfeDen (zero-downtime)" calls `howl den restart --reason "tray"` — same path as `POST /api/server/restart` (which already has a 409 active-run gate, per master-queue `cc6b6e1`).
4. **Never kill mid-drain:** the shell has no kill path at all (§3.1); "Quit" stops the *shell*, optionally the supervisor (`howl den stop`), and says which one it did in the confirmation dialog.
5. **Test hook:** `WOLFEDEN_DISABLE_PULSE` (already honored, `pulse.py` safety rails + `tests/_isolation.py`) keeps CI/shell-smoke runs pulse-free.

### 3.7 Crash & orphan recovery

| Failure | Existing recovery | Shell addition (M1) |
| --- | --- | --- |
| Backend crash | Proxy crash-backoff 0.5/2/5/15 s, 5-fast-fails/60 s circuit breaker, then `recovering` state (`proxy.go`) | Surface state from `/_ctl/status` + `/api/health` role headers; tray badge "restarting"; after circuit opens, offer "Open diagnostics" (`howl logs --errors`) |
| Supervisor crash (Windows/Linux) | Job Object / Pdeathsig reaps backend — no orphans | Login-item relaunch on next shell start; optional watchdog ping in tray (shell notices `proxy_pid` dead → relaunch `howl den serve`) |
| Supervisor crash (macOS, pre-M2) | **None** (`childjob_other.go` no-op) → orphaned backend possible | M2 launchd KeepAlive (§3.2); interim: M1 ships Windows-only, so no user exposure |
| Shell crash | Backend + proxy unaffected (independent supervision) | Single-instance lock + crash-recovery relaunch; Electron `relaunch` on fatal renderer crash |
| Orphaned Python from a *hard-killed* supervisor (Windows) | Prevented by KILL_ON_JOB_CLOSE | Orphan sweep at startup: read `wolfeden-proxy.json`, verify PIDs alive, reap stale entries (Go helper `howl den doctor-orphans`, M1 nice-to-have) |
| Stale ready-file / proxy state after power loss | Bind-retry + HealthCheck-on-start already tolerate | Startup reconcile: state file vs live processes vs port holder (§3.4 fingerprinting) |
| Bad update | §4.3 atomic staged update + rollback retention | Tray "update failed — reverted to vX" notification |

---

## 4. Security, Threat Boundary & Owner Control

### 4.1 Threat model (what the desktop shell adds vs today)

**Assets:** LAN pairing token (`~/.wolfepack/lan-hub-token.json`), runtime thread tokens (`~/.wolfepack/runtime-tokens.json`), ngrok authtoken/OAuth, Gate 0 policy + audit log, Beads/SQLite state, agent CLI credentials (`.credentials.json`, `~/.codex/auth.json`), provider API keys in config, the user's repos/worktrees, spend ledgers.
**Adversaries:** (a) local malware/other-user processes on the machine, (b) LAN attackers (shared Wi-Fi, café), (c) compromised/supply-chain update artifacts, (d) malicious web content the Den UI renders (repo files, agent output, blog/blog-assets), (e) a stolen/lost phone with a paired session, (f) typosquatting/copycat installers.
**Shell-specific surface added:** an IPC bridge (preload), a window loading a localhost origin, an updater, a login item, notification permissions. Mitigations: `nodeIntegration: false`, `contextIsolation: true`, `sandbox: true`, preload exposes ≤10 named IPC channels (tray actions, version, open-external), all `will-navigate`/`setWindowOpenHandler`/`permission-request` handlers deny-by-default with allow-list to the discovered origin + OS browser for external links; no `webview` tags; updater verifies signatures (§4.3); installer published only from the official GitHub Release + repo docs (typosquat hygiene: consistent name `WolfePack`, checksums in release notes).

### 4.2 Signed builds

| Platform | Scheme | When | Spend gate |
| --- | --- | --- | --- |
| **Windows** | Authenticode: **OV cert** (~$200–500/yr) or **Azure Trusted Signing** (~$10/mo tier, 2026 pricing to verify); EV cert buys instant SmartScreen reputation (costlier, hardware token) | M1 can ship **unsigned** for internal proof (SmartScreen "unknown publisher" prompt documented; reputation builds with download volume); **signed before any external GA** | CEO Tier-3 (§6.3): cert purchase |
| **macOS** | Developer ID Application cert + **notarization** (`notarytool`, staple the ticket); hardened runtime; Sparkle-style appcast not needed — electron-updater handles mac ZIP + signature | M2 (hard requirement: unnotarized apps trigger Gatekeeper right-click-open friction) | CEO Tier-3: **Apple Developer $99/yr** (also required for M3 TestFlight/M4) |
| **Linux** | No platform signing standard: AppImage self-contained + SHA-256 in release notes; optional deb repo GPG key (owner key, not a paid service); Flatpak evaluated-and-documented (§5.2) | M2 | none (free) |
| **howl.exe today** | Unsigned GitHub Release binaries (verified: `release-howl.yml` has no signing step) | Extend the same workflow with signing once a cert exists | same as Windows |

Signing keys/certs live in CI secrets (GitHub Actions encrypted secrets + environment protection), never in the repo; cert accounts are CEO-owned (§2 of working rules: secrets/accounts stay with <MANAGER_NAME>); the fleet files `ops` beads and never touches the accounts.

### 4.3 Signed auto-update & atomic rollback

- **Desktop bundle (new path):** electron-updater with the **GitHub Releases provider** (the release workflow already publishes there on `v*` tags). Requirements: (1) update artifacts signed — electron-builder emits SHA-512 checksums in `latest.yml`; the shell additionally verifies the **authenticode/notarization signature of the downloaded binary** before install (OS-level verification is the primary control; the checksum guards transport); (2) updates fetched **only** from the official repo's release feed over TLS; (3) channel follows `howl update` semantics (`stable|beta|latest`, `updater.go` `ResolveChannel`) so CLI and shell never diverge.
- **Atomicity/rollback:** Windows NSIS per-user install (`%LOCALAPPDATA%`) with staged download → verify → quit-and-install → **previous version retained** (N-1 dir) → automatic rollback on failed launch (shell health-checks the new version at boot; two consecutive failed boots revert to N-1 and notify). macOS: ZIP/dmg swap with the same N-1 retention via electron-updater's mac flow. Linux AppImage: single-file atomic rename swap (old file kept as `.prev`).
- **Repo/dev installs (existing path preserved):** `howl update` keeps its git fast-forward + skill-sync behavior (§2.2). The shell detects `RepoRoot` presence and prefers the git path for developer machines (no dual-update conflict: shell defers, shows "managed by git").
- **Server code updates inside a bundle:** the Python payload updates with the shell (it's bundled); Pulse's git-drift detection (`git rev-list --count <boot_sha>..HEAD`) is a no-op in bundle mode — the shell's updater replaces it as the drift signal. Bundle layout: `<install>/resources/` holds wolfeden + howl + runtime; `%APPDATA%/wolfepack` (or `~/.wolfepack`) keeps **all user state** — updates never touch user state (§4.6 revocation, migration).
- **Rollback of user data:** never. Updates are code-only; `~/.wolfepack`/`~/.claude` are version-tolerant (existing config readers tolerate missing keys — verified pattern in `_read_wolfeden_config` callers).

### 4.4 Gate 0 fence preservation (hard requirement)

The desktop bundle must **strengthen nothing and weaken nothing** of the P0 security model:

1. The installer runs the existing merge semantics (`setup.py --bootstrap-hooks-and-presets` via `install.ps1` step 4): Gate 0 hook (`pretooluse-gate0.py`), project-fence hook, stdin-block hook, read-bloat guard, skill nudge are registered in `settings.json`; user hooks/env/permissions are never clobbered; backups timestamped.
2. **Every agent session the Den spawns inherits Gate 0** — the shell never launches `claude`/`agy`/`codex` directly (it has no business doing so; §3.1 rule 4). Sessions launched from the shell's window go through the normal server → runner path with hooks intact.
3. Fail-closed behavior is preserved in bundle mode: the Gate 0 hook resolves `permissions.py` from the bundled tree (`resolve_gate0_hook_path`, `permissions.py:1081`); the audit log stays at `~/.wolfepack/gate0-tool-audit.jsonl` (env-overridable for tests, hook docstring).
4. Isolated-settings builders (`write_isolated_gate0_settings`, `permissions.py:1173`) keep working for benchmark isolation (`WOLFEPACK_BENCHMARK_MODE`, master-queue `4b35d82`) — the shell must not set env that disables hooks.
5. **Review gate:** any PR touching installer/hook/settings-merge code gets the security reviewer per §6 of the working rules (top tier, must-fixes block merge, re-check after fixes).

### 4.5 Zero public local API exposure by default

- Default bind `127.0.0.1` (`server.py:308`) — **unchanged**; the shell never passes `--host 0.0.0.0`.
- LAN hub remains **opt-in** with the token gate (§2.5); Tailscale pinning via `lan_hub_host` documented (`docs/lan-hub.md`); ngrok remains opt-in with OAuth providers allow-listed (`server.py:323`) and domain regex validation.
- Shell UX: a "Remote access" settings card (existing Den settings section 10) shows bind mode, gate state, pairing QR, token rotation, and an explicit warning that enabling it exposes the API to the LAN/tailnet. First-run onboarding explains it **without** enabling it.
- M3 mobile: pairing/relay designs in §5.3 all terminate at this same gate; **no milestone introduces a publicly-listened port on the user's machine.** A future relay (if CEO approves) is an outbound-only connection to a hosted edge that authenticates with the pairing token and never maps to an unauthenticated inbound port.

### 4.6 Device & session revocation

- **Existing:** LAN token rotation invalidates all issued cookies instantly (`rotate_lan_token`, `lan_hub.py:221`; `POST /api/lan-hub/rotate-token`); runtime thread tokens are per-session and revocable in-state; Gate 0 audit gives forensics.
- **M1 addition:** diagnostics pane shows "paired devices/tokens" (count + last-used) from the token file metadata (`rotated_at` already stored, `lan_hub.py:37,159-197`).
- **M3 extension (spec'd now, built later):** per-device pairing registry — each QR-pairing mints a **device token** (id, label, created_at, last_seen, scopes) stored beside the hub token; revocation = delete entry + bump hub token epoch (existing cookies die); mobile "sign out" clears the device token. This lives in `lan_hub.py` (extracted module — Monolith-Freeze-safe) or a new `lan_devices.py`; never in `server.py`.
- **M4:** Apple-side device revocation guidance (Apple ID device removal), TestFlight build revocation, and a support runbook (§5.4).
- **Lost phone:** rotate hub token (kills all devices) → re-pair trusted devices only. Documented in the support playbook.

### 4.7 Secrets handling

No secrets in the bundle, repo, beads, PRs or memory (working rules §18). Token files keep owner-only permissions (POSIX 0600 pattern already implemented, `lan_hub.py:152-159`; Windows per-user profile ACLs). Config a human edits stays commented YAML (§19). CI signing secrets via protected environments. The shell's telemetry (§7.2) is opt-in and secret-redacted following the Gate 0 H8 pattern.

---

## 5. Milestone Roadmap & Effort Matrix (M1–M4)

### 5.0 Dependency map & queue position

```
wp-kzl.1 (M0, this RFC) ──► wp-kzl.2 (M1 Windows MVP) ──► wp-kzl.3 (M2 macOS/Linux)
        │                          │
        │                          └──► wp-kzl.4 (M3 iPhone/iPad Companion) ──► wp-kzl.5 (M4 TestFlight/App Store)
        └── @sable mockups+action-card gate before ANY UI build (wp-06a.35 Phase 1 pattern)
```

Per the epic: queued behind `wp-1j5.6–.9` (rented 5090 pilot — Phase 3 merged `c9e26c4`) and active P0s; **"prioritize first-run desktop install proof before mobile"**; zero paid accounts/distribution until CEO confirms. Effort ranges below are agent-hours per component (fleet-executed, §15 model tiers), not human-days; ranges assume @sable's mockups landed and CEO gates cleared on time.

### 5.1 M1 — Windows Desktop MVP (`wp-kzl.2`, P1)

**Shell tech:** Electron (thin shell, §1.2). New directory `packages/desktop/` (Electron main + preload + tray + updater glue; UI assets for shell-internal pages only — the Den UI stays served by the Python server).

| Component | Scope | Effort | Tier |
| --- | --- | --- | --- |
| Electron shell core | BrowserWindow → discovered URL (§3.4), single-instance lock, login item, tray menu (open/hidden, restart, logs, diagnostics, remote access, quit), notifications plumbing | M (24–40 h) | Sonnet-high |
| Sidecar glue | Spawn `howl den start` once; read `wolfeden-proxy.json` + ready-file; health poller; relaunch-on-supervisor-death; orphan sweep helper | S–M (16–28 h) | Sonnet-high |
| NSIS installer | Per-user (`%LOCALAPPDATA%`), one-click install/**repair**/uninstall; bundles Python embeddable runtime + wolfeden payload + howl.exe + hooks/skills; runs `setup.py --bootstrap-hooks-and-presets` merge; uninstall **preserves user data by default** (explicit opt-in checkbox to remove, type-confirm per standing rules) | M (24–40 h) | Sonnet-high |
| Existing-install migration | Detect repo checkout / howl-on-PATH / `~/.wolfepack` / `~/.claude/wolfeden.json`; adopt (merge semantics, timestamped backups, never clobber); "repair" re-runs merge; migration report in diagnostics | M (16–32 h) | Sonnet |
| First-run onboarding | Reuse `wp-06a.35` Den-UI flow (Den Lead → project/pack → first task); shell adds: autostart consent, remote-access explanation (not enabling), GPU/provider discovery summary from `howl doctor --json` + `hardware.Detect()`; celebration moment per bead; **@sable mockups + CEO action-card first (zero DOM loss)** | M (20–36 h, incl. shell-side) | Sonnet-high (+@sable) |
| Logs & diagnostics pane | Reuse `howl logs`, doctor report, proxy `/_ctl/status`, gate0 audit tail (redacted); "copy diagnostics bundle" (secrets-scrubbed) | S–M (12–24 h) | Sonnet |
| Update path (unsigned first) | electron-updater GitHub provider wired to existing release workflow + new `desktop-v*` artifacts; N-1 rollback retention; channel parity with `howl update` | M (16–28 h) | Sonnet-high |
| CI/release engineering | electron-builder matrix (win x64), signing stub (off until cert), checksums in release notes, `check-monolith-freeze.py --strict` gate, benchmark isolation (`WOLFEPACK_BENCHMARK_MODE`) | S–M (12–24 h) | Sonnet |
| **M1 total** | | **~140–250 agent-hours** | |

**Browser parity requirement:** parity screenshot suite (desktop 1920/1440, tablet 834, phone 390 widths per PR rules) comparing shell window vs Edge app-mode vs Chrome on the same seeded demo data (`--demo-data`), plus SSE/preview/manual-file-open spot checks. Data in screenshots is labeled sample data.

**M1 acceptance:** see §7.1 checklist A.

### 5.2 M2 — macOS & Linux (`wp-kzl.3`, P2, depends on M1)

| Component | Scope | Effort | Tier |
| --- | --- | --- | --- |
| macOS build | Universal binary (arm64+x64 via electron-builder mac target), **Developer ID signing + notarization + staple** (§4.2), hardened runtime; **spend gate: Apple Developer $99/yr** | M (20–36 h) | Sonnet-high (+CEO gate) |
| macOS supervision | launchd LaunchAgent (`KeepAlive`, `RunAtLoad`) installer step; fills the `childjob_other.go` orphan gap (§3.2); dock/tray conventions | S–M (12–20 h) | Sonnet |
| Apple Silicon inference | `hardware.Detect()` UnifiedMem path → onboarding recommends local runtime (Basalt `:8085` / vLLM `:8100` / MLX-based Qwen4-35B-A3B per README); install guidance + `detect_providers(probe_local)` verification loop in diagnostics | M (16–32 h) | Sonnet-high |
| Linux support matrix | **AppImage** (primary: portable, no root, atomic swap updates), **deb** (secondary: apt repo optional, GPG owner key), **Flatpak: evaluate-and-document as NOT supported** — its sandbox fence conflicts with the pack's core design (agent CLIs writing worktrees, `~/.claude`/`~/.wolfepack` access, git operations across the fence); systemd user unit path (§3.2) | S–M (16–28 h) | Sonnet |
| Cross-OS QA | Clean-VM matrix: Win11 23H2+, macOS 14/15 (arm64+x64), Ubuntu 24.04; installer smoke + parity suite + orphan-kill tests (hard-kill supervisor → verify no orphans per OS) | M (16–28 h) | Sonnet |
| **M2 total** | | **~80–144 agent-hours** | |

### 5.3 M3 — iPhone/iPad Companion (`wp-kzl.4`, P2, depends on M1 + @sable mockups)

**Platform decision: native Swift/SwiftUI** (iPhone + iPad one codebase). Rationale: APNs push, background modes, Secure Enclave token storage, widgets/share-sheet, and App Store quality are all first-class native; Tauri-2-mobile/Capacitor webview shells carry push/background immaturity and 4.2 rejection risk (§1.2). The companion is a **client of the existing Den API**, not a new backend.

| Component | Scope | Effort | Tier |
| --- | --- | --- | --- |
| Access paths (zero public exposure) | (1) **LAN**: QR-pairing to the hub token — reuse `/pair?token=` + cookie/Bearer gate (§2.5); app stores device token in Keychain/Secure Enclave. (2) **Tailscale**: documented tailnet path (mDNS/DNS-SRV discovery of the hub). (3) **Optional relay** (CEO-gated infra): outbound-only connection to a hosted edge authenticating with the pairing token; default **off**; local API never publicly bound in any path | L (32–56 h) | Opus-high (security) |
| Read-only dashboards | Cockpit health (`/api/cockpit/health`), sessions list, beads board, usage/quota views — bound to `core-contracts.json` (`events.schema` 1.1.0, `backend.sdk`); versioned-API policy: mobile pins a contract version; breaking changes require a compatibility window | L (32–56 h) | Sonnet-high (+@sable) |
| Scoped Tier-2 approvals & chat | Approve/merge-with-cap flows per `permissions.py` tier model (Tier 1/2/3 delegated permissions); destructive ops (deletes, money, sign-in/security, production) stay **desktop-only/human** (§20 allow-list default-deny pattern); `#bridge`/`#den` memo compose + reply; bead notes (`Claude (<session>):` convention preserved) | M–L (28–48 h) | Opus-high (security review mandatory) |
| Push & notifications | New extracted module `push_routes.py` (Monolith-Freeze-safe): Den → APNs HTTP/2 (token from CEO's Apple account — spend gate), per-thread/bead event opt-in (`prompt_reminders`/`visual_inbox` patterns); offline reconnect: SSE/websocket drop → exponential backoff + cached last-state + badge reconciliation on resume | M (20–36 h) | Sonnet-high |
| iPad UX | Split View/Slide Over, keyboard shortcuts, pointer/hover support, larger-tablet dashboard density — **@sable mockups + action-card before build** (standing rule: Desktop+iPad+iOS audit → mockups+action-card → zero-DOM-loss beads) | M (16–32 h) | Sonnet (+@sable) |
| Device tokens & revoke | Per-device pairing registry + revocation (§4.6 M3 extension); "sign out this device"; hub-side device list | S–M (12–24 h) | Sonnet-high |
| **M3 total** | | **~140–252 agent-hours** | |

### 5.4 M4 — TestFlight / App Store readiness (`wp-kzl.5`, P2, depends on M3)

| Component | Scope | Effort | Tier |
| --- | --- | --- | --- |
| Review compliance | **4.2 minimum functionality:** companion must add native value beyond a wrapped website — push approvals, dashboards, Keychain-stored pairing, widgets qualify; ship it as a *companion to user-owned software*, never as a standalone website wrapper. **4.7 mini-apps:** N/A. **Reader/IAP trap (3.1.x):** recommendation — **companion is free; all monetization (seats, cloud plans) happens web-side (Stripe)**; in-app purchase of services consumed on the desktop server risks 3.1.1 (not "Reader" content consumed outside the app in the 3.1.3(a) sense) and 3.1.5 multiplatform-service scrutiny. Final free/paid boundary is a **CEO decision before any paid-feature gate is built** (§2 of working rules: one short scope question with a who-gets-what table, incl. what happens to existing holders) — @vesper prices it, CEO decides, then the app stays IAP-free unless the decision says otherwise | S (planning) + decision gate | Opus (with @vesper/CEO) |
| Privacy nutrition labels | Declared collection matched to actual telemetry (§7.2): if opt-in telemetry is off by default and no account exists, likely "Data Not Collected" or minimal (crash diagnostics); APNs device token ≠ user identity when no account; App Privacy policy + store privacy policy URL + support URL (required fields) | S (8–16 h) | Sonnet |
| Account/deletion rules | 5.1.1(v): companion creates **no accounts** (pairing tokens only) → document; if a future cloud account is introduced, in-app deletion path becomes mandatory | S | Sonnet |
| Device revoke & build hygiene | TestFlight internal → external → review; phased release with crash-rate monitoring; revocation runbook (§4.6); build expiration handling | S–M (8–20 h) | Sonnet |
| Support playbook | Crash triage → Bead flow (`ops`/`bug` labels), review-rejection response runbook, rollback plan (phased release halt + TestFlight build revoke), user support macros, incident-response doc link (`docs/incident-response.md`) | S–M (8–20 h) | Sonnet |
| **M4 total** | | **~32–72 agent-hours + CEO decisions** | |

### 5.5 Consolidated effort & dependency view

| Milestone | Agent-hours | Model tiers (§15) | Hard dependencies | CEO gates |
| --- | --- | --- | --- | --- |
| M0 (this RFC) | ~1 (done on delivery) | Opus-high (architecture) | — | action-card review |
| M1 Windows MVP | 140–250 | Sonnet-high mostly | M0 sign-off; @sable mockups for onboarding | Windows cert (GA only; build unsigned first) |
| M2 macOS/Linux | 80–144 | Sonnet-high | M1 | **Apple Developer $99/yr** |
| M3 Mobile companion | 140–252 | Opus-high (security paths) + Sonnet | M1; @sable mockups+action-card; M3 security reviewer | Apple account (shared w/ M2); relay infra decision |
| M4 App Store | 32–72 | Sonnet + Opus (pricing w/ @vesper) | M3 | free/paid boundary decision; Apple account |

---

## 6. Cross-Alpha Coordination & Sign-Off Gates

### 6.1 @sable — UX contract (blocks UI code, not architecture)

Per the standing rule (Desktop+iPad+iOS audit → mockup+action-card → zero-DOM-loss beads → $0 Basalt+DOM tests) and `wp-06a.35` Phase 1:

- **Torin provides to @sable:** component inventory (tray states, window states, onboarding steps, diagnostics pane, remote-access card), the SSE event schema (`events.schema` 1.1.0) + pulse phase state machine inputs, API surface for dashboards/approvals (`core-contracts.json`), telemetry event list (§7.2), state-machine diagram of install→first-run→daily-use→update→revoke.
- **@sable delivers before any UI build:** Desktop + iPad + iOS audit; interactive mockups (shell states + onboarding + companion); state machine; upgrade/migration plan (existing-install adoption UX); test matrix; **CEO action-card for approval**. Zero DOM loss: existing Den UI components are reused, not redesigned away.
- **Sequencing:** M1 shell scaffolding (non-UI: sidecar glue, installer skeleton) may proceed in parallel with @sable's audit; **onboarding UI and any visible shell chrome wait for the action-card.**

### 6.2 @vesper — distribution economics & GTM contract

- **Inputs she owns from this RFC:** footprint/size numbers (§1.2, §2.3), signing cost tiers (§4.2), update/rollback machinery (§4.3), release workflow facts (§2.2), milestone effort matrix (§5.5).
- **Questions for @vesper (bundle into one ask per §2):** free/paid boundary **before any paid-feature gate is built** (who-gets-what table + what happens to existing holders); whether the companion stays IAP-free (§5.4 recommendation); price points for any future cloud/relay tier; App Store GTM sequencing (TestFlight audience, launch timing vs M2).
- **Ops beads:** every spend item she surfaces is filed as an `ops`-labelled bead in the same turn (working rules §10), not left in chat.

### 6.3 CEO Tier-3 spend gates (never assumed, always filed)

| Gate | Item | Cost (verify at decision time) | Blocks |
| --- | --- | --- | --- |
| G1 | Windows code-signing cert (OV or Azure Trusted Signing; EV optional) | ~$10/mo–$500/yr | M1 **GA/external distribution** only — M1 builds & tests unsigned (§4.2) |
| G2 | **Apple Developer Program** | $99/yr | M2 notarization; M3 TestFlight; M4 App Store |
| G3 | Relay infrastructure (if chosen over Tailscale-only) | TBD by @vesper | M3 path (3) only — LAN+Tailscale paths need no spend |
| G4 | Free/paid product boundary decision | $0 (decision) | Any paid-feature gate; @vesper scopes |

All four follow the working-rules pattern: one short question each, `ops` bead, PR/bead label `blocked: waiting on <MANAGER_NAME>` where applicable, work continues in the meantime (§21: legal/decision questions are logged, not blockers — but *spending money* is always the CEO's).

### 6.4 Sign-off gate table

| Gate | When | Who signs | Evidence |
| --- | --- | --- | --- |
| M0 RFC acceptance | This doc merged | CEO action-card + @sable (UX feasibility) + @vesper (economics feasibility) | This file + bead notes |
| M1 design sign-off | Before onboarding UI build | @sable mockups + CEO action-card | Mockup link on `wp-kzl.2` |
| M1 merge | After acceptance checklist A | Security reviewer (installer/hook/settings-merge PRs) + runtime + structure reviewers per §6 risk table (CI/deps config = two reviewers) | PR Reviews section |
| M2 merge | After checklist B | Same + notarization smoke on clean macOS VM | CI + VM log |
| M3 security gate | Before TestFlight | Dedicated security reviewer (pairing/relay/approvals = auth surface; top tier, high effort; re-check after fixes) | Review report on bead |
| M4 launch | After checklist D | CEO (pricing boundary + store listing) | Action-card |

---

## 7. Verification & Acceptance Criteria

### 7.1 Acceptance checklists

**A. M1 Windows MVP**
- [ ] Clean Win11 VM: one-click installer → tray icon → Den window opens at discovered URL → `/api/health` 200. Total cold time (installer done → UI interactive) **≤ 8 s** on a warm-disk VM; server boot-to-ready budget **≤ 2 s** (measured baseline 0.61–0.71 s, §2.3).
- [ ] Repair: re-run installer over existing install → state preserved, hooks re-merged, backups created, no clobber.
- [ ] Uninstall: app + shortcuts + login item removed; **user data (`~/.wolfepack`, `~/.claude`) preserved by default**; opt-in removal type-confirms.
- [ ] Single instance: second launch focuses the first window; no double `den serve` (proxy state file shows one `proxy_pid`).
- [ ] Hard-kill test: `taskkill /F` the supervisor → Job Object reaps backend (no orphan `python.exe` holding `:4100`); relaunch recovers.
- [ ] Foreign-porter test: squat `:4100` with a dummy listener → shell falls back to ephemeral port, ready-file reflects it, window + tray show the real URL.
- [ ] Pulse reload: tray shows drain state; window survives a `howl den restart` with **zero visible downtime** (SSE reconnects, no 502); `WOLFEDEN_DISABLE_PULSE=1` smoke path green.
- [ ] Onboarding: first-run flow (per @sable-approved mockups) completes Den Lead + project/pack + first task using `wp-06a.35` semantics; GPU/provider discovery shows real `howl doctor --json` + `hardware.Detect()` output.
- [ ] Migration: VM with pre-existing `~/.wolfepack` + repo checkout → installer adopts, nothing clobbered, migration report accurate.
- [ ] Parity suite: screenshots at 1920/1440/834/390 widths — shell vs Edge app-mode vs Chrome identical on seeded `--demo-data`; sample-data labeling in PR body.
- [ ] Diagnostics: logs pane tails server+ngrok logs; "copy diagnostics bundle" passes a secret-scrub test (fixture tokens never appear).
- [ ] Gate 0 intact: `check-monolith-freeze.py --strict` passes; hook merge test asserts `settings.json` registration; an agent session spawned from the shell is still fence-checked (Gate 0 audit row appears).
- [ ] Tests: pytest (isolation sandbox, `WOLFEDEN_DISABLE_PULSE=1`) + Go tests green; `node --check` on shell JS; benchmark isolation mode unaffected.

**B. M2 macOS/Linux**
- [ ] Clean macOS VM: universal binary installs, **notarization verified** (`spctl -a -vv` / Gatekeeper opens without right-click), launchd agent survives supervisor hard-kill (KeepAlive relaunch), no orphans.
- [ ] Apple Silicon: `UnifiedMem` detection drives local-inference recommendation; Basalt/vLLM probe loop works.
- [ ] Ubuntu VM: AppImage runs; deb installs; systemd user unit enables/starts; Pdeathsig orphan test green.
- [ ] Flatpak: documented decision (expected: not-supported rationale) merged into support matrix.
- [ ] Parity suite passes on both engines' worst case (macOS WKWebView **not used** — Electron Chromium everywhere; verify no macOS-specific rendering regressions).

**C. M3 Mobile companion**
- [ ] LAN pairing: QR → app authenticated via existing gate; token stored in Secure Enclave/Keychain; revoke from desktop kills the session immediately.
- [ ] Zero-exposure test: with LAN hub off, phone cannot reach the Den from off-LAN; with relay off, no inbound ports opened (port-scan evidence in PR).
- [ ] Scoped approvals: Tier-2 approve flow works; Tier-3/destructive actions refused on mobile (negative tests).
- [ ] Push: opt-in APNs delivery ≤ 5 s p95 on TestFlight build; offline reconnect reconciles badges without duplicates.
- [ ] iPad: Split View + keyboard shortcuts usable; @sable mockup fidelity review passed.
- [ ] Security reviewer sign-off (must-fixes closed, re-check done).

**D. M4 App Store**
- [ ] Privacy nutrition labels match actual telemetry behavior (audit diff).
- [ ] Free companion + web-side payments confirmed by CEO action-card (or IAP decision documented with 3.1.x analysis).
- [ ] Support + privacy policy URLs live; review-rejection runbook exercised once (internal dry run).
- [ ] Phased release + crash monitoring dashboard linked on the bead.

### 7.2 Benchmark & telemetry plan

- **Benchmarks:** extend the existing dual-tier harness (`scripts/benchmark.py`, CoderEval + FrontierHarness, release gate in `scripts/release.py`) with a **desktop tier**: installer-smoke + boot-latency + parity-suite runs in CI-able form (clean VM images or headed local runs); results land in `benchmarks/results/` like other scorecards; `$0` local execution (Basalt/vLLM where models are needed, per the $0-local standing rule). Release tags for `desktop-v*` artifacts gate on this tier like `v*` tags gate today.
- **Telemetry (opt-in, default off):** shell startup time, boot-to-ready, crash count, update success/failure, orphan-sweep hits. Emitted through the existing `perf_metrics.py`/`scaling_telemetry.py` patterns into local-first storage; any external reporting is a CEO decision (§2) and would change privacy labels (§5.4). Secret-redaction follows the Gate 0 H8 pattern; no telemetry ever carries token material, prompts, or repo content.
- **Isolation discipline:** all shell tests run under `tests/_isolation.py` sandbox semantics (redirected `~/.wolfepack`/`~/.claude`, `WOLFEDEN_DISABLE_PULSE=1`, `WOLFEPACK_BENCHMARK_MODE=1`); live WolfeDen state (`:4100`, `~/.claude/wolfeden-projects.json`, schedules/threads) is never used as a test fixture (working rules §18); temporary smoke projects cleaned in `finally`.

### 7.3 Risk register

| # | Risk | L | I | Mitigation | Owner |
| --- | --- | --- | --- | --- | --- |
| R1 | SmartScreen/Gatekeeper friction on unsigned builds scares early users | H | M | Sign before external GA (G1/G2); document the "run anyway" path for internal proof; build download reputation early | Torin + CEO |
| R2 | npm/electron-builder supply-chain compromise | M | H | Lockfile pinning, minimal dep surface, `npm audit` gate in CI, signed+checksummed updates (§4.3), Dependabot-style review | Torin |
| R3 | Electron footprint (disk/RAM) becomes a support complaint | M | M | Decision rule (§1.2): Tauri re-evaluation trigger + footprint budget in benchmarks | Torin |
| R4 | macOS orphan gap ships before launchd fix | L | H | M1 is Windows-only; launchd is an M2 acceptance item (checklist B) | Torin |
| R5 | WKWebView/WebKitGTK drift if Tauri chosen later | M | M | Electron keeps Chromium everywhere; Tauri path requires a parity-suite re-baseline first | Torin |
| R6 | Update bricks a user's install | L | H | Staged+verified updates, N-1 retention, two-failed-boot auto-revert (§4.3), phased rollout | Torin |
| R7 | Mobile pairing leaks or over-exposes the API | L | H | Default-deny, existing token gate reuse, port-scan negative tests, dedicated security reviewer + re-check (§6.4) | Torin + security reviewer |
| R8 | IAP/Reader trap triggers App Store rejection or unexpected 30% cut | M | M | Free companion + web-side payments recommendation (§5.4); CEO decision before any paid gate; @vesper analysis | Vesper + CEO |
| R9 | Apple review 4.2 rejection (website wrapper) | M | M | Native-value feature set (push/approvals/Keychain/widgets) documented in review notes | Torin |
| R10 | Spend gates (G1–G4) stall milestones | M | M | M1 builds unsigned; gates filed as `ops` beads early; work continues around them (§21) | Torin files |
| R11 | Monolith Freeze violations creep in under desktop pressure | M | M | `check-monolith-freeze.py --strict` on every PR; new code in `packages/desktop/`, `js/`, extracted `*_routes.py`, `lan_hub.py`/`push_routes.py` modules | Reviewers |
| R12 | Shell bypasses Gate 0 (launches agents directly) | L | H | §3.1 rule 4 + §4.4; security reviewer on installer/hooks PRs; audit-row test in checklist A | Torin + security reviewer |
| R13 | Live-state corruption during testing (WolfeDen is a running hub on the owner's machine) | M | H | Isolation sandbox mandatory (§7.2); measurements used redirected `USERPROFILE` + unused port (Appendix A); never sync `~/.wolfepack` across peers (`docs/lan-hub.md` §2) | All |
| R14 | Scope creep: Android, cloud hosting, UI rewrite | M | M | Non-goals §1.4; milestone gates §6.4; new scope = new bead + CEO | Torin |
| R15 | Key-person risk (one maintainer + agent fleet) | M | M | Runbooks in `docs/`, release workflow in CI, this RFC as the durable design record | Torin |

---

## 8. Open Questions (logged, not blocking)

1. **Main-UI CSP hardening** is out of scope here but adjacent: `server.py` currently sends a narrow CSP only on the SVG route (`server.py:26881`). A full CSP for the Den UI would benefit the shell threat model (§4.1d). File as a separate bead; do not bundle into M1.
2. **Electron vs Tauri final call** — this RFC recommends Electron with a written re-evaluation trigger (§1.2). CEO/@sable may overrule at the M0 action-card with evidence.
3. **Relay infrastructure** (M3 path 3): build-vs-buy-vs-Tailscale-only is @vesper's economics question (G3). LAN + Tailscale cover the stated need with zero spend.
4. **Linux depth**: AppImage-only vs deb repo vs Flatpak evaluation depth — confirm at M2 kickoff (§5.2 documents the expected Flatpak position).
5. **Telemetry external reporting**: opt-in local-only is the default assumption; any external pipeline is a CEO privacy decision (changes M4 labels).
6. **Bundle naming/branding** (`WolfePack Desktop`? `WolfeDen`?) — @sable action-card territory; affects typosquat hygiene (§4.1f).

---

## Appendix A — Measurement methodology & raw numbers (2026-12-23)

Environment: Windows 11 Home (10.0.26300), Python 3.13.14, Go 1.24, worktree `C:/code/wolfepack-wt/torin-wp-kzl-1-desktop-rfc` @ `347f1a4`.

Method (all measurements isolated; **no live WolfeDen state was read or written** — the live `:4100` hub was never probed; Gate 0 correctly denied control-plane probes from this session and that denial was respected):

1. Server boot: `packages/wolfeden/server.py --standby --demo-data --port 43817 --ready-file <scratch>/ready.json` with `USERPROFILE`/`HOME`/`HOMEDRIVE`/`HOMEPATH`/`CLAUDE_HOME` redirected into a scratch dir inside the worktree (same isolation philosophy as `tests/_isolation.py`), `NO_PROXY=127.0.0.1,localhost` set so the loopback probe bypasses any ambient proxy. `--standby` skips background loops; `--demo-data` skips activation side effects; the process was terminated after measurement. Ready-file latency measured from `Popen` to valid JSON; HTTP latency from poll start (proxy-bypassing opener; any status counts as responsive).
2. RAM: `tasklist /FI "PID eq <pid>" /FO CSV` working-set of the server process immediately after HTTP-ready (regex-parsed thousands separators). Standby/import-complete only — **active-mode RSS was deliberately not measured** (would require live-state activation); treat 138 MB as a floor.
3. howl: `go build -trimpath -ldflags "-s -w"` with `GOCACHE`/`GOPATH` redirected into the scratch dir (cold module cache downloaded from the proxy; network available). Binary size from `stat`; `howl version` cold start = min of 3 subprocess runs.
4. Footprints: `du` of repo directories; `index.html` byte size from `ls`.

Raw results:

```
python_interp_cold_s : 0.09 (min of 3; runs 0.09–0.11)
boots: ready_file_s 0.71 / 0.61 · http_s ~0.01 · working_set_mb 138.4 / 138.5
howl_exe_mb: 9.6 · howl_version_cold_s: 0.04 · go build (cold cache): ~2–3 min
packages/wolfeden: 18 MB (index.html 2,988,632 B · .py 5,388 KB · js 2 MB · css 1 MB · assets 4 MB)
packages/howl src: 2 MB · skills/hooks/scripts/templates/agents: ~1 MB each · docs: 16 MB (not payload)
```

Scratch artifacts (measurement scripts, isolated fake-home, Go build caches, built `howl.exe`) live in the untracked `.scratch-torin-wp-kzl-1/` inside the worktree and must be deleted before any PR is opened from this branch; Gate 0 denies `rm` in autonomous mode, so cleanup needs human approval (nothing outside the worktree was written, and the directory is never committed).

## Appendix B — Version-sensitive facts to re-verify at implementation time

This RFC was written without web access (the session's Gate 0 fence denies WebSearch/WebFetch); the following platform facts are from established knowledge and must be re-verified when M1 implementation starts:

1. Current Electron LTS/major version, electron-builder NSIS defaults, electron-updater GitHub-provider signature behavior (SHA-512 in `latest.yml`), and `setLoginItemSettings` semantics.
2. Current Tauri 2.x version, updater plugin (minisign) status, WebView2 evergreen-bootstrapper behavior on bare Win10, and Tauri mobile plugin maturity (for any future re-evaluation).
3. Windows signing price tiers (OV cert vs Azure Trusted Signing vs EV) and SmartScreen reputation thresholds as they stand at decision time (gate G1).
4. Apple Developer Program pricing/terms ($99/yr assumption), notarization tooling (`notarytool`/stapler) changes, App Review guideline numbering (4.2, 3.1.x, 5.1.1(v)) and privacy nutrition label requirements.
5. iOS Web Push availability (16.4+ assumption) — relevant only to the PWA fallback positioning, not the native companion.
6. GitHub Actions runner availability for macOS signing/notarization jobs (secrets + environment protection).

## Appendix C — References

- Code: `packages/wolfeden/server.py` (main `:36414`, bind `:36188`, standby/ready `:36437-36483`, health/role `:25237-25248`, LAN auth `:25252+`, SSE `:27031-27182`, runtime tokens `:2101+`) · `packages/wolfeden/lan_hub.py` · `packages/wolfeden/routes_static.py` (PWA `:30-50,527-532`; Host validation `:117-269`) · `packages/wolfeden/permissions.py` (Gate 0 `:30-35,187-190,1081-1205,3230-3235`) · `packages/wolfeden/pulse.py` · `packages/wolfeden/providers.py` (`:97,396,598,636-762,1196`) · `packages/wolfeden/spend-guard-hook.py` · `packages/wolfeden/core-contracts.json`
- Go: `packages/howl/internal/den/` (`den.go`, `proxy.go`, `childjob_windows.go`, `childjob_linux.go`, `childjob_other.go`, `proc_windows.go`) · `internal/cli/` (`root.go`, `den.go`) · `internal/doctor/doctor.go` · `internal/hardware/hardware.go` · `internal/updater/updater.go` · `internal/installer/` · `internal/config/config.go:974-1014` · `internal/runner/onboarding.go`
- Repo: `install.ps1` · `scripts/release.py` · `scripts/benchmark.py` · `scripts/check-monolith-freeze.py` · `.github/workflows/release-howl.yml` · `tests/_isolation.py` · `hooks/pretooluse-gate0.py` · `VERSION` (1.3.0) · `.gitattributes` (LF)
- Docs: `docs/lan-hub.md` · `docs/specs/zero-downtime-pulse-proxy-spec.md` · `docs/specs/monolith-decomposition-roadmap.md` · `docs/specs/master-queue.md` · `docs/desktop-app-settings.md` · `README.md`
- Beads: `wp-kzl` (epic) · `wp-kzl.1` (this) · `wp-kzl.2`–`wp-kzl.5` · `wp-06a.35` (first-run onboarding) · `wp-4y0.16` (zero-downtime proxy) · `wp-1j5.6–.9` (5090 pilot, queue predecessor)
- Working rules: CLAUDE.md §2 (decide/don't park), §6 (reviews match risk), §10 (beads), §15 (models), §18 (never), §19 (YAML config), §20 (ops API), §21 (legal questions), §22 (Monolith Freeze)

---

*This document is the M0 deliverable for `wp-kzl.1`. It is intentionally left uncommitted on branch `torin/wp-kzl-1-desktop-rfc` for cross-Alpha review (@sable, @vesper) and the CEO action-card before any implementation bead is claimed.*