# WolfeDen Plugin System, Safe Bidirectional Sync & Pre-Condition Update Gate

**Status:** Proposed — Converged 3-Alpha Council Spec (Pending CEO Review)  
**Initiative:** `wp-3qi` · **Design Spec Bead:** `wp-3qi.1`  
**Council Record:** Part 1 `cn_f9d03c1843` + Part 2 `cn_e377e6a49d`  
**Participants:** Wren (`@wren` · Plugin System & Extensibility), Lux (`@lux` · Systems & Hardware), Rook (`@torin` · Platform & Ops)  
**Date:** 2026-12-22

---

## 1. Executive Summary & Core Thesis

Users and their WolfePack agent teams must have the **same customization freedom** core maintainers have — UI views/tabs/cards/themes, backend endpoints, schedules, skills, hooks, hardware/CLI integrations, and deep core overrides — **without ever colliding with upstream updates or seeing raw `git merge` conflict markers**.

Conflict-free customization is achieved **by construction**, not by smarter git-merge heuristics:

1. **Zero-Touch Core + 4-Zone Physical/Crypto Separation:** 95%+ of customizations live outside tracked core files (`Zone A`). Portable plugin code (`Zone B`), host-local state/config/binaries (`Zone C`), and OS-vault secrets (`Zone D`) are physically and cryptographically isolated.
2. **Surface-Scoped SemVer & Static Inspectability:** Every plugin declares its full footprint in `plugin.json`. Preflight evaluates compatibility against independently versioned `core-contracts.json` surfaces **before executing a single line of plugin code**.
3. **Subprocess-RPC Containment & 3-State Health:** All v1 backend plugins run as isolated subprocess-RPC workers inside Windows Job Objects / POSIX process groups. Missing hardware or external CLIs (e.g. Halo `hue-cli`, offline Hue Bridge) enter `standby_degraded` — never tripping crash circuit breakers and never blocking core updates.
4. **Firmware-Grade A/B Updates & Explicit Pre-Condition Gate (`update-gate.v1`):** Updates preflight in an isolated worktree against a staged copy of Zone C, auto-migrate what is safe via Migration Pups, and either apply atomically during a Pulse drain window (hourly `:00` by default; with a 30s Boot Watchdog + `G_n` snapshot rollback) or **keep the live system untouched** behind a plain-English Action Card: *"Update to vX.Y.Z is paused until conditions X, Y, Z are met"*, always offering a 1-click **Quarantine & Proceed** escape hatch.
5. **Safe Bidirectional Sync:** Exporting a local plugin upstream archives **only Zone B** through a mandatory 3-gate PII/secret scrubber; when upstream ships a feature that absorbs a user's local plugin, `GRADUATION_PENDING` migrates state cleanly and retires overlapping slots atomically.

---

## 2. The 4-Zone Architecture (Zero-Touch Core & Zero-Leak Export)

```mermaid
flowchart LR
    subgraph ZA["Zone A: Core Repo (C:/code/wolfepack)"]
        Core["server.py + js/ + core-contracts.json + core-symbol-moves.json"]
    end
    subgraph ZB["Zone B: Portable Plugin Packages (~/.wolfepack/plugins/<id>/)"]
        Pkg["plugin.json, ui/, backend/, skills/, hooks/, schedules/, patches/, fixtures.json"]
    end
    subgraph ZC["Zone C: Host-Local State (~/.wolfepack/local/)"]
        Local["plugins/<id>/{config,state,bin,logs}\nactive-generation.json · slot-bindings.json\nupdate-tx.json · snapshots/G_n\noverlay-cache/<core>-<tgt>-<patch>/"]
    end
    subgraph ZD["Zone D: OS Secret Vault"]
        Vault["Windows DPAPI / macOS Keychain / Linux Secret Service"]
    end

    ZB -->|"plugin export (3-gate scrubber)"| Upstream["Upstream PR / Community Share"]
    ZD -->|"stdin init RPC only (Tier-3 approved)"| Worker["Subprocess-RPC Plugin Worker"]
    ZB -->|"read-only mount"| Worker
    ZC -->|"proxied RPC or scoped own-dir"| Worker
    ZA -->|"versioned facades + L4 overlay cache"| Worker
```

| Zone | Path / Backing Store | Exported Upstream? | Mutable at Runtime? | Pup Access (Gate 0) | Contents |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Zone A: Core** | `C:/code/wolfepack/` | Upstream repo | **Never** by plugins | Isolated worktree only | Tracked core code, `core-contracts.json`, `core-symbol-moves.json`, `plugin_host/` |
| **Zone B: Portable Package** | `~/.wolfepack/plugins/<id>/` (or `<project>/.wolfepack/plugins/<id>/`) | **YES** (only exportable unit) | Install / upgrade / dev edit | Read/Patch (migration worktree) | `plugin.json`, `config.schema.json`, `defaults.json`, UI, worker code, skills, hooks, schedules, L4 patches, `fixtures.json` |
| **Zone C: Host-Local State** | `~/.wolfepack/local/` | **NEVER** | Yes (atomic `os.replace`) | **DENY** | Per-plugin `config.json`, `state/`, `bin/`, `logs/`; `active-generation.json`, `slot-bindings.json`, `update-tx.json`, `snapshots/G_n/`, `overlay-cache/` |
| **Zone D: Secret Store** | OS Vault (DPAPI / Keychain / Secret Service) | **NEVER** | Human Tier-3 only | **DENY** | API keys, Hue bridge tokens, OAuth refresh tokens — referenced via `{"$secret": "<key>"}` |

### Key Structural Invariants
- **Zero OS Symlinks Required:** Generation switching and active pointers use `active-generation.json` written via `write-temp -> fsync -> os.replace`, which is atomic on both NTFS and POSIX without Windows Developer Mode.
- **No Plaintext Secrets on Disk or Wire:** Zone C `config.json` stores only symbolic references (`{"$secret": "wolfepack.plugin.local.hue.bridge_key"}`). Core resolves only the plugin's manifest-declared, Tier-3-approved secrets at worker spawn and delivers them once over private stdio `init` RPC — never via env vars, CLI argv, logs, SSE streams, or exports.
- **Project-Scoped Plugins:** `<project-root>/.wolfepack/plugins/<id>/` activates strictly inside that project's fence and inherits the project's permission delegation boundary.

---

## 3. Unified `plugin.json` Manifest Contract (v1)

WolfeDen's preflight checker MUST classify slot collisions, route conflicts, capability escalations, and API compatibility **purely from `plugin.json` + `core-contracts.json` without executing plugin code**.

```json
{
  "schema": "wolfeden-plugin.v1",
  "id": "local.hue-alerts",
  "name": "Hue Incident Lights",
  "version": "1.2.0",
  "origin": "local",
  "trustTier": "local_trusted",
  "license": "MIT",
  "contracts": {
    "ui.slots": "^1.0",
    "ui.bridge": "^1.0",
    "http.plugin_router": "^1.0",
    "events.schema": "^1.0",
    "skills.manifest": "^1.0",
    "hooks.runtime": "^1.0"
  },
  "runtime": {
    "kind": "subprocess_rpc",
    "entry": "backend/worker.py",
    "startupTimeoutMs": 3000,
    "timeoutMs": 5000,
    "maxRssMb": 128,
    "maxInFlight": 8
  },
  "hostRequirements": {
    "os": ["windows", "macos", "linux"],
    "binaries": [
      {
        "name": "hue",
        "versionArgs": ["--version"],
        "versionRegex": "hue\\s+(\\d+\\.\\d+\\.\\d+)",
        "minVersion": "0.4.0",
        "installHint": "cargo install hue-cli"
      }
    ],
    "hardwareProbes": [
      { "id": "hue-bridge", "kind": "rpc", "method": "probe_bridge", "timeoutMs": 1500 }
    ],
    "offlinePolicy": "standby_degraded"
  },
  "permissions": {
    "fsZoneC": ["config", "state", "logs"],
    "network": ["192.168.1.0/24"],
    "secrets": ["hue_bridge_key"],
    "coreReadScopes": ["beads:read", "incidents:read"],
    "coreWriteScopes": []
  },
  "contributes": {
    "themes": [],
    "skills": ["local.hue-alerts:set-lights"],
    "hooks": [],
    "schedules": [
      { "id": "bridge-heartbeat", "cron": "*/15 * * * *", "action": "rpc:check_bridge" }
    ],
    "uiSlots": [
      {
        "slot": "header.status",
        "id": "hue-pill",
        "mode": "sandboxed-iframe",
        "entry": "ui/pill.html",
        "priority": 50
      }
    ],
    "routes": ["/api/plugins/local.hue-alerts/*"],
    "events": ["incident.raised.v1", "incident.resolved.v1"],
    "l4Patches": []
  },
  "configSchema": "config.schema.json",
  "migrations": [
    { "from": "<1.2.0", "to": "1.2.0", "script": "migrations/001_room_map.py" }
  ],
  "graduation": {
    "capabilityTags": ["hardware.lights.hue"],
    "exportStateHook": "rpc:exportState",
    "partialAbsorb": true
  },
  "fixtures": "fixtures.json"
}
```

### Namespacing & Collision Rules
- **Plugin IDs:** `<scope>.<slug>` (`core.*`, `community.<author>.<slug>`, `local.<slug>`).
- **Skills & Commands:** Strictly namespaced `<plugin_id>:<name>` in `sync-skills.py` and command registries.
- **HTTP Routes:** Strictly fenced under `/api/plugins/<plugin_id>/*`. Plugins can never shadow `/api/beads`, `/api/permissions`, `/api/updates`, or `/api/pulse`.
- **Exclusive UI Slots (`slot-bindings.json`):** For single-owner slots (e.g., `inbox.card.<mime>` or exclusive panel overrides), Zone C `~/.wolfepack/local/slot-bindings.json` records the explicit human-chosen winner. **No silent last-write-wins:** an unresolved slot clash quarantines the competing plugin and raises a `BLOCKED` gate condition with a 1-click **Bind Slot** choice.

---

## 4. The 5-Layer Extension Point Catalog

Users and agents always target the lowest-risk layer that satisfies the use case:

| Layer | v1 Extension Surfaces | Runtime / Isolation | Guardrails & Conflict Risk |
| :--- | :--- | :--- | :--- |
| **L0: Declarative** | CSS variable themes (`--bg`, `--surface`, `--surface-2`, `--text`, `--muted`, `--accent`, `--ok`, `--warn`, `--danger`), saved Beads views, card templates, keymaps | Pure JSON/CSS validated at load | Zero code, ~0% conflict; contrast-checked |
| **L1: Agent Ecosystem** | `<id>:<name>` skills (`sync-skills.py`), declarative schedules (`scheduler.py`), non-security lifecycle hooks | Registry-mediated | Gate 0 hooks (`pretooluse-gate0.py`, `project-fence-hook.py`) sit at immutable Priority 0 |
| **L2: Named UI Slots** | Extracted `js/` shell slots only in v1: `nav.primary`, `inbox.card.<mime>`, `bead.detail.tab`, `header.status`, `settings.section` (backed by `four-page-shell.js`, `visual-inbox.js`, `beads-fullpage.js`) | Sandboxed iframe (`sandbox="allow-scripts"`, no `allow-same-origin`, strict CSP, injected theme CSS vars) + `postMessage` JSON-RPC (`ui.bridge@1`) | Blocks `window.parent` / `localStorage`; exclusive clashes resolved via `slot-bindings.json`. Native ESM (`PluginUIContext`) & raw `index.html` slots (`thread.card`, `cockpit.widget`, `command.palette`) land in **v2** after monolith split |
| **L3: Backend & Events** | Namespaced routes `/api/plugins/<id>/*` via `plugin_router.py`; read-only typed Event Bus `events.schema@1` (`beads_store`, `projects`, `pulse`, `visual_inbox`, `scheduler`) | **Subprocess-RPC only in v1** (newline-delimited JSON-RPC 2.0 over stdio; `stdout` RPC-only, `stderr` rotating logs; Windows Job Object / POSIX `setsid` + `rlimit`) | No in-process Python in v1 (eliminates GIL stalls, crash cascades, Windows `.pyd` locks). RW event mutations defer to **v2** |
| **L4: Escape-Hatch Overlays** | Anchored semantic patches (`patches/<name>.patch.json` + `.diff`) targeting core files when no L0–L3 slot exists | Composed into content-addressed Zone C cache: `local/overlay-cache/<core_sha>-<target_sha>-<patchset_sha>/` | **Zero tracked core edits.** Anchor uses `(targetFile, anchorType, anchorSymbol, expectedAnchorSha256, intent)` + `core-symbol-moves.json` remap table. **Hard-banned** on `hooks/`, `permissions.py`, `update.py`, `pulse.py`. Requires Tier-3 Human approval; **3-release TTL** encouraging graduation to a real slot |

### Surface-Scoped SemVer (`core-contracts.json` & `core-symbol-moves.json`)
Core ships two small machine-readable registries in `packages/wolfeden/`:
- **`core-contracts.json`:** Independent SemVer versions for `ui.slots`, `ui.bridge`, `http.plugin_router`, `events.schema`, `skills.manifest`, `hooks.runtime`, `backend.sdk`, plus `absorbedCapabilities[]` (used for upstream graduation). Additive changes bump minor (`1.0 -> 1.1`); breaking changes bump major with a >=2-minor-release deprecation window and `N-1` shim where feasible.
- **`core-symbol-moves.json`:** Records `old_file#symbol -> new_file#symbol` whenever `server.py` or `index.html` modules are extracted, letting preflight and Migration Pups deterministically remap L4 anchors across monolith splits.

---

## 5. Runtime Lifecycle, 3-State Health & OS Containment

### 3-State Runtime Health Model
Hardware/CLI integrations (such as Halo `hue-cli` or local LAN peripherals) separate **host/hardware unavailability** from **plugin software faults**:

| State | Meaning | Trips 3/60s Circuit Breaker? | Blocks Upstream Updates? | UX Behaviour |
| :--- | :--- | :--- | :--- | :--- |
| **`ok`** | Worker alive, RPC responsive, `hostRequirements` probes pass | No | No | Normal active operation |
| **`standby_degraded`** | Worker healthy, *but* host binary missing, wrong OS, or hardware probe unreachable | **NEVER** | **NEVER** (treated as compatible for `STAGED`) | Muted status pill + copyable `installHint` or pairing button; hardware schedules auto-pause; auto-recovers within <=15s on reconnect |
| **`faulted` -> `quarantined`** | Worker crash, RPC deadlock > `timeoutMs`, RSS > `maxRssMb`, malformed RPC, or unresolved slot clash | **YES** (3 faults in 60s opens circuit -> `quarantined`) | **YES** if triggered during preflight | Core stays live; toast + Action Card (*Inspect Logs / Disable / Ask Agent to Fix*) |

### Process & OS Containment
- **Windows:** Every worker process runs inside a dedicated **Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)** with memory/CPU caps. Crashing, restarting, or draining WolfeDen instantaneously terminates the worker *and* any spawned CLI children (`hue.exe`, etc.) — zero orphaned processes, port locks, or file handles.
- **POSIX:** Dedicated process group (`setsid` / `killpg`) + `rlimit` with `SIGTERM -> 2s grace -> SIGKILL`.
- **Fail-Isolated Boot & `--safe-mode`:** Core boots its own routes and UI first, then hydrates plugins in layer order (`L0 -> L1 -> L2 -> L3 -> L4`). Launching with `--safe-mode` skips all non-bundled plugins cleanly.

---

## 6. Gate 0 Security & Trust Tier Matrix

Because Windows Job Objects enforce CPU/RAM/tree-kill but **not** filesystem or network jails, v1 splits plugins into two explicit `trustTier` classes:

- **`sandboxed_rpc` (default for community/untrusted plugins):** Zero ambient OS permissions; all Zone C filesystem reads/writes and allowlisted network requests are **proxied through Core RPC** (true OS AppContainer / firewall containment lands in **v2**).
- **`local_trusted` (explicit Tier-3 Human approval):** Permitted to invoke local host binaries (`hue-cli`) and LAN endpoints declared in `hostRequirements` / `permissions.network`, still bounded by Job Objects, RSS/timeout ceilings, and Zone C own-dir convention.

| Actor | Zone A (Core) | Zone B (Plugin Pkg) | Zone C (Local State) | Zone D (Secrets) | Net / FS Boundary | Approval Gate |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Migration Pup** | Isolated `targetRef` worktree | Read / Patch | **HARD DENY** (`pretooluse-gate0.py` + `project-fence-hook.py`) | **HARD DENY** (vault + RPC pipes blocked) | Worktree fence only; mocked `hostRequirements` | Tier-1/2 run; Tier-3 Human approves resulting diff |
| **`sandboxed_rpc` Worker** | None | Read-only | Core-proxied Zone C own-dir | Stdin `init` RPC only | Core-proxied allowlist only | Tier-3 Human on install & scope bumps |
| **`local_trusted` Worker** | None | Read-only | Own Zone C dir | Stdin `init` RPC only | Host CLI / LAN inside Job Object | Explicit Tier-3 Human approval |
| **L4 Patch Overlay** | Content-addressed cache only | Patch definition | None | None | Hard-banned on `hooks/`, `permissions.py`, `update.py`, `pulse.py`; 3-release TTL | Explicit Tier-3 Human approval |

**Immutable Core Security Invariant:** No plugin at any layer (L0–L4) may weaken, reorder, or bypass `pretooluse-gate0.py`, `project-fence-hook.py`, Tier-3 Human approval walls, or `/api/updates/*` rollback controls.

---

## 7. Downstream Update State Machine & Pulse Interlock

Updates execute as an **A/B generation transaction** coordinated between `scripts/update.py`, `pulse.py`, and `restart_drain.py`, persisted atomically (`os.replace`) in `~/.wolfepack/local/update-tx.json`:

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> PREFLIGHT: update check (stable/beta/latest)
    PREFLIGHT --> STAGED: all active plugins READY or standby_degraded
    PREFLIGHT --> GATE_BLOCKED: any AUTO_MIGRATABLE, GRADUATION_PENDING, or BLOCKED
    GATE_BLOCKED --> PREFLIGHT: migration approved / slot bound / quarantined
    GATE_BLOCKED --> IDLE: stay pinned / cancel
    STAGED --> DRAINING: Pulse hourly :00 window (5m wind-down + 3m grace)
    DRAINING --> SWAPPING: kill workers (JobObj) + snapshot G_n + FF Zone A + os.replace active-generation
    SWAPPING --> VERIFYING: restart WolfeDen under 30s Boot Watchdog
    VERIFYING --> COMMITTED: /api/health green + 0 critical boot faults
    VERIFYING --> ROLLED_BACK: watchdog fail / timeout / crash
    SWAPPING --> ROLLED_BACK: startup reconciler detects interrupted/expired tx
    COMMITTED --> IDLE
    ROLLED_BACK --> GATE_BLOCKED: emit rollback Action Card (live restored to G_n)
```

### Transaction Record (`~/.wolfepack/local/update-tx.json`)
```json
{
  "txId": "tx_20261222_01",
  "channel": "stable",
  "targetRef": "v2.4.0",
  "prevCoreSha": "a1b2c3d",
  "targetCoreSha": "9f3a1ce",
  "stage": "GATE_BLOCKED",
  "snapshotGen": "G_0014",
  "expiresAt": "2026-12-23T10:30:00Z",
  "gate": { "...update-gate.v1 payload..." }
}
```

### Step-by-Step Guarantees
1. **Isolated Preflight (`update.py`):** Checks out `targetRef` in a detached git worktree, clones Zone C into `staging/G_{n+1}/state-copy/`, runs static `plugin.json` vs `core-contracts.json` + `core-symbol-moves.json` checks, runs any `migrations[]` against the staging copy, and boots an ephemeral headless WolfeDen on a random loopback port with mocked hardware probes to replay each plugin's `fixtures.json`. **Live WolfeDen is untouched.**
2. **Pulse Interlock (`pulse.py` + `restart_drain.py`):**
   - If `update-tx.json` is `GATE_BLOCKED` or `PREFLIGHT`, the hourly `:00` Pulse window **skips swapping** and surfaces the Pre-Condition Gate Action Card.
   - If `STAGED`, Pulse executes its standard 5m wind-down + 3m soft grace, terminates all plugin workers via Job Objects (clearing every Windows file/port lock), freezes snapshot `G_n` (core SHA + `plugin-registry.json` + SHA-256 archive of Zone C), fast-forwards Zone A, swaps staged Zone B/C artifacts, and atomically updates `active-generation.json` via `os.replace`.
3. **30s Boot Watchdog & Startup Reconciler:**
   - After restart, the supervisor watches `/api/health` for 30s (and checks for >=2 crashes in 60s).
   - On any watchdog failure — OR if a power loss / crash / Windows lock interrupts `SWAPPING`/`VERIFYING` or `expiresAt` passes — the startup reconciler automatically restores `prevCoreSha` + Zone C snapshot `G_n` (no fragile hand-written down-migration scripts), atomically flips `active-generation.json -> G_n`, marks `ROLLED_BACK`, and emits a plain-English Action Card.

---

## 8. Explicit Pre-Condition Gate Contract (`update-gate.v1`) & Agent Auto-Migration

Whenever an update cannot be applied cleanly automatically, live WolfeDen stays 100% untouched and surfaces a structured **Update Readiness Gate** (`update-gate.v1`) rendered as a WolfeDen `action-card`:

```json
{
  "schema": "update-gate.v1",
  "txId": "tx_20261222_01",
  "status": "GATE_BLOCKED",
  "target": { "version": "v2.4.0", "coreSha": "9f3a1ce" },
  "headline": "Update to v2.4.0 is paused until 2 conditions are met",
  "conditions": [
    {
      "id": "cond_1",
      "pluginId": "local.hue-scenes",
      "state": "open",
      "class": "AUTO_MIGRATABLE",
      "mode": "pup_worktree_tier3",
      "reason": "L4 overlay 'compact-thread-header' anchor moved from index.html to js/team-den-layout.js (mapped in core-symbol-moves.json).",
      "canAgentResolve": true,
      "actions": [
        { "label": "Let Agent Migrate in Sandbox", "api": "/api/updates/tx/tx_20261222_01/migrate/cond_1", "tier": 2 },
        { "label": "Quarantine & Proceed", "api": "/api/updates/tx/tx_20261222_01/quarantine/local.hue-scenes", "tier": 3 }
      ]
    },
    {
      "id": "cond_2",
      "pluginId": "local.hue-alerts",
      "state": "open",
      "class": "GRADUATION_PENDING",
      "mode": "human_only",
      "reason": "v2.4.0 includes built-in 'hardware.lights.hue'. Migrate settings into Core and retire overlapping slots?",
      "canAgentResolve": false,
      "actions": [
        { "label": "Graduate State to Core", "api": "/api/updates/tx/tx_20261222_01/graduate/local.hue-alerts", "tier": 3 },
        { "label": "Keep Custom Slots Only (Partial)", "api": "/api/updates/tx/tx_20261222_01/graduate/local.hue-alerts?partial=1", "tier": 3 },
        { "label": "Stay Pinned on Current Version", "api": "/api/updates/tx/tx_20261222_01/cancel", "tier": 2 }
      ]
    }
  ]
}
```

### Condition Classification Matrix (Auto vs Human-Gated)

| Condition | Class | Resolution Mode | Blocks Update? |
| :--- | :--- | :--- | :--- |
| Missing hardware / external CLI (`hue-cli`) | `standby_degraded` | Auto-recovers when hardware returns | **No** |
| All contracts & anchors satisfied | `READY` | Automatic | **No** |
| Zone C config/state schema bump | `AUTO_MIGRATABLE` | `auto_dryrun`: auto-clears if staging migration + fixtures pass; escalates to Human if fail | **Yes** (until dry-run green) |
| L4 anchor drift or minor API break | `AUTO_MIGRATABLE` | `pup_worktree_tier3`: Migration Pup patches Zone B in isolated `targetRef` worktree using `source-index` + `core-symbol-moves.json` + L4 `intent` + hermetic tests -> Human Tier-3 approves diff | **Yes** |
| Core absorbed plugin capability | `GRADUATION_PENDING` | `exportStateHook` dry-run in staging -> Human Tier-3 confirms Full vs Partial retirement | **Yes** |
| New permission scope, major API break, or slot clash | `BLOCKED` | `human_only`: approve scope, bind slot winner, stay pinned, or quarantine | **Yes** |

**Zero-Deadlock Escape Hatch:** Every blocking condition exposes **Quarantine & Proceed** (`POST /api/updates/tx/{txId}/quarantine/{pluginId}`), so a broken or unmaintained plugin can never trap a user behind an unapplied core security update. All `/api/updates/tx/*` actions are added to WolfeDen's strict local Action Card API allowlist.

---

## 9. Upstream Contribution, PII Scrubbing & Graduation Workflow

### 1. Exporting a Local Plugin Upstream (`wolfeden plugin export <id>`)
1. **Zone B Only:** Reads exclusively from `~/.wolfepack/plugins/<id>/` — Zone C (`config.json`, LAN IPs, room maps, SQLite) and Zone D (OS Vault secrets) are physically unreachable by the exporter.
2. **Mandatory 3-Gate Scrubber:**
   - **Gate 1 (Host/PII Redaction):** Flags/strips absolute user paths (`C:/Users/*`, `/Users/*`, `/home/*`), private LAN IPs, hostnames, and email addresses.
   - **Gate 2 (Secret & Entropy Blocker):** Blocks any raw API key, bearer token, or high-entropy literal; permits only symbolic `{"$secret": "..."}` placeholders.
   - **Gate 3 (Zone Boundary Audit):** Rejects any hardcoded path or reference pointing into `~/.wolfepack/local/` or OS vault internals.
3. **Human Review Output:** Produces a clean bundle + scrub diff report ready for a community share or upstream PR (signed off by Human CEO).

### 2. Smooth Graduation When Upstream Absorbs a Local Feature
When upstream `vX.Y.Z` lists a capability tag in `core-contracts.json`'s `absorbedCapabilities[]` matching an installed plugin's `graduation.capabilityTags`:
- **Full Absorption:** During staging preflight, Core invokes `graduation.exportStateHook` (`rpc:exportState`) against the staging copy of Zone C, validates the imported Core settings, and — upon Human Tier-3 confirmation — commits the migrated Core state while cleanly disabling the local plugin (preserving the `G_n` snapshot for atomic rollback).
- **Partial Absorption (`partialAbsorb: true`):** If the user's plugin also provides extra custom UI slots or schedules beyond the absorbed capability, Core retires *only* the overlapping slots/routes and keeps the user's bespoke extensions running cleanly.

---

## 10. Phased Rollout Plan (v1 -> v2 -> v3) & v1 Implementation Beads

| Phase | Scope | Exit Criteria |
| :--- | :--- | :--- |
| **v1 (Foundation & Safe Sync)** | 4-Zone layout, `plugin.json` v1, `core-contracts.json` + `core-symbol-moves.json`, subprocess-RPC host + Windows Job Objects/POSIX groups, 3-state health + 3/60s breaker, `plugin_router.py` + RO `events.schema@1`, `js/` iframe slots (`ui.bridge@1`) + `slot-bindings.json`, Gate 0 Pup Zone C/D fence, 3-gate `plugin export` scrubber, `update-tx.json` + Pulse interlock + `G_n` snapshot rollback + `--safe-mode`, `update-gate.v1` Action Card, Migration Pup worktree runner (`wp-3qi.2..7`) | All Rook hermetic CI tests + Lux's 5 v1 verification checks green; **Halo Hue canary plugin** passes end-to-end |
| **v2 (Rich Native UI & OS Sandboxing)** | Trusted ESM `PluginUIContext`, remaining slots unlocked by `index.html` decomposition (`thread.card`, `cockpit.widget`, `command.palette`), OS-level AppContainer / firewall network jails for `sandboxed_rpc`, read-write event hooks | Top-5 internal customizations run with **0 L4 patches**; OS-enforced sandbox verified |
| **v3 (Ecosystem & Multi-Host Sync)** | Signed community plugin registry, automated upstream graduation PR bot, multi-host Zone B sync (with automatic `standby_degraded` on machines lacking local hardware) | >=99% auto-upgrade success across plugin-heavy installs; zero manual git merges |

### v1 Implementation Beads (Dependency DAG under `wp-3qi`)

```mermaid
flowchart LR
    B2["wp-3qi.2: Core Contracts, Manifest Validator & Slot Bindings"]
    B3["wp-3qi.3: Subprocess-RPC Plugin Host, Job Objects & 3-State Health"]
    B4["wp-3qi.4: Backend Facades (plugin_router, events@1) & js/ Iframe Slots"]
    B5["wp-3qi.5: Gate 0 Pup Zone C/D Fence & 3-Gate Export Scrubber"]
    B6["wp-3qi.6: update-tx.json FSM, Pulse Interlock, G_n Rollback & Gate Card"]
    B7["wp-3qi.7: Worktree Migration Pup Runner & Halo Hue Canary Verification"]

    B2 --> B5
    B2 --> B6
    B3 --> B5
    B3 --> B6
    B4 --> B6
    B5 --> B7
    B6 --> B7
```

### Mandatory v1 Verification Criteria (Lux's 5 Checks + Rook CI)
1. **Hardware-Offline Resilience:** Unplug Hue bridge / remove `hue-cli` -> plugin enters `standby_degraded` with 0 breaker trips; `update.py` still reaches `STAGED`; reconnect returns to `ok` within <=15s.
2. **Job Object Containment:** Trigger OOM, infinite loop, or child fork inside worker -> full process tree killed in <=2s (0 orphans); 3 faults in 60s -> `quarantined`; WolfeDen SSE jitter stays <50ms.
3. **Zero-Leak Security:** Audit worker env, argv, logs, SSE stream, and `wolfeden plugin export` output -> 0 plaintext secrets, 0 host user paths, 0 Zone C/D references; Gate 0 blocks Pup reads of `~/.wolfepack/local/plugins/**` and RPC pipes.
4. **Mid-Swap Crash & Windows Lock Rollback:** Kill server mid-`SWAPPING` with a simulated Windows file lock -> startup reconciler restores `prevCoreSha` + `G_n` snapshot within <=30s (`ROLLED_BACK`); `--safe-mode` boots cleanly with plugins bypassed.
5. **UX & Iframe Isolation:** Dual-plugin exclusive slot clash quarantines loser cleanly; *Quarantine & Proceed* unblocks an update in 1 Tier-3 click; iframe sandbox blocks `window.parent` and `localStorage` access.
