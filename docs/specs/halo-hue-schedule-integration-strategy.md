# Halo `hue-cli` Integration Strategy in WolfeDen's Schedule Page

- **Status:** Design Strategy & Mockup — Pending CEO Action-Card Sign-Off (Zero Production Edits)
- **Bead:** `wp-06a.26` (P2) · **Initiative:** `wp-06a`
- **Owner:** Hawthorn (Builder Pup, `$0` helium)
- **Synthesized Council Lenses:** **Lux** (Lighting & Hardware Craft) · **Rook** (Architecture, Security & 4-Zone Plugin Alignment) · **Sable** (Schedule Page UX & Responsive Polish)
- **Date:** 2026-12-28
- **Related Artifacts:**
  - Interactive Mockup: [`docs/mockups/halo-hue-schedule.html`](../mockups/halo-hue-schedule.html)
  - 4-Zone Plugin Spec: [`docs/specs/wolfeden-plugin-system-spec.md`](wolfeden-plugin-system-spec.md)
  - 4-Page Shell Spec: [`docs/specs/four-page-nav-and-visual-inbox-spec.md`](four-page-nav-and-visual-inbox-spec.md)
  - Contract Test: [`tests/test_wp_06a_26_halo_schedule_spec.py`](../../tests/test_wp_06a_26_halo_schedule_spec.py)
  - Grounded Source Surfaces: `packages/wolfeden/scheduler.py`, `packages/wolfeden/builtin_schedules.py`, `packages/wolfeden/js/four-page-shell.js`, `packages/wolfeden/js/plugin-slots.js`, `packages/wolfeden/plugin_contracts.py`, `packages/wolfeden/plugin_migration.py`, `skills/set-lights/SKILL.md`

> [!IMPORTANT]
> **Design-only deliverable.** No production UI (`packages/wolfeden/index.html`, `js/`), backend (`scheduler.py`, `server.py`), or live state files are modified under `wp-06a.26`. Implementation begins only after Human CEO sign-off on Decisions **D-1**, **D-2**, and **D-3** below.

---

## 1. Executive Summary

WolfeDen's Schedule page (`#command/cron`, backed by `packages/wolfeden/scheduler.py` and `packages/wolfeden/js/four-page-shell.js`) already runs zero-token pre-flight watchers for **Incident Watch**, **Anti-Standstill**, **Den Lead SLA**, and **Sprint Retro**. Meanwhile, the human owner already uses the local Philips Hue `hue` CLI (`set-lights` skill) for ambient, physical-world signals.

This strategy integrates Halo `hue-cli` into WolfeDen's Schedule page as a calm, bounded, zero-shell-injection **Lights & Signals** sub-view — keeping hardware and credentials physically isolated inside WolfeDen's **4-Zone Plugin Architecture** (`local.hue-alerts`, capability tag `hardware.lights.hue`), never bloating top navigation, and degrading gracefully to **`standby_degraded`** whenever the Hue Bridge is unreachable or `hue` is absent.

```mermaid
flowchart LR
    Event["Schedule / Fleet Event\n(Incident Watch · Pulse · Big Ship · Tier-3)"] --> Cooldown["Cooldown & Quiet-Hours Gate\n(per incident_id · --if-on)"]
    Cooldown --> Allowlist["Allowlisted Action Adapter\n(hue_alert — zero shell=True)"]
    Allowlist --> Worker["Zone B/C Plugin Worker\nlocal.hue-alerts (subprocess_rpc)"]
    Worker -->|"online"| Bridge["Local Hue Bridge\n(bounded --cycles / --duration + auto-restore)"]
    Worker -->|"offline / missing CLI"| Degraded["standby_degraded\n(0 breaker trips · never blocks updates)"]
```

---

## 2. Lux Lens — Lighting & Hardware Craft

Lux owns the physical-world ergonomics, signal semantics, and hardware resilience of every light pulse. A home office light is an ambient peripheral display — it should inform in under two seconds, never startle a sleeping room, and always return the room to the human's chosen scene.

### 2.1 Canonical Signal Vocabulary (Aligned with `set-lights`)

| Signal Key | Event Meaning | CLI Invocation Pattern | Visual Effect | Default `--if-on` | Default Cap | Auto-Restore |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`incident`** | New P0 / critical Incident-Watch trigger | `hue alert incident --cycles 4` | Deep crimson-red breathing across house lights (or targeted desk lights) | **Omit** (P0 emergency override) | `--cycles 2..6` or `--duration <=60` | **Required** |
| **`incident_desk`** | Subtle / desk-only incident cue | `hue alert incident --target "Desk 1,Desk 2" --cycles 3` | Deep-red breathing on targeted desk lights only | Optional (policy **D-2**) | `--cycles 2..6` or `--duration <=60` | **Required** |
| **`attention`** | Pre-Pulse lock warning (2m) or Tier-3 approval needed | `hue alert attention --cycles 3 --if-on` (or `--duration 10` on desk lights) | Warm amber breathing pulse | **Required (`--if-on`)** | `--cycles 2..6` or `--duration <=60` | **Required** |
| **`celebrate`** | Big ship / release milestone | `hue alert celebrate --cycles 2 --if-on` | Emerald / cyan / gold / magenta wave | **Required (`--if-on`)** | `--cycles 2..4` or `--duration <=30` | **Required** |
| **`calm`** | Gentle focus reset / all-clear after incident | `hue alert calm --cycles 2 --if-on` | Soft warm-white breathing glow | **Required (`--if-on`)** | `--cycles 2..4` or `--duration <=30` | **Required** |
| **`scene`** | Saved Bridge room scene or mood preset | `hue apply <scene> [room]` / `hue color <color> [room]` | Static room scene transition | Configurable per schedule | One-shot transition | N/A (explicit room scene) |

### 2.2 Non-Negotiable House Etiquette & Hardware Guardrails

1. **`--if-on` Dark-Room Etiquette:** Non-emergency signals (`attention`, `celebrate`, `calm`) **must** pass `--if-on` by default so agents never blast lights on in a dark or sleeping room. Omitting `--if-on` is permitted **only** for genuine P0 `incident` alerts or an explicit user click (manual preview/scene action).
2. **Bounded `--cycles` / `--duration` Caps:** Autonomous agents and scheduled triggers may **never** invoke `--cycles 0` (infinite loop). The adapter strictly enforces:
   - `--cycles` integer within `1..6` (default `2..4` depending on signal), OR
   - `--duration` integer within `1..60` seconds (default `10..30s`).
3. **Auto-Restore Guarantee:** Every `hue alert` invocation restores the room's exact pre-alert light color, brightness, and power state automatically. Passing `--no-restore` is rejected by the scheduler adapter and allowed only via explicit human manual control.
4. **Quiet Hours Behavior:** During configured Quiet Hours (default `22:00–07:00` viewer-local time), `celebrate`, `calm`, and non-urgent `attention` alerts are suppressed (logged as `suppressed_quiet_hours`), while P0 `incident` alerts downshift to targeted desk-only breathing or mute completely per CEO decision **D-2**.
5. **Graceful `standby_degraded` Resilience:** When `hue` CLI is missing from `PATH`, wrong OS, or the local Hue Bridge is unreachable/unpaired:
   - The `local.hue-alerts` plugin transitions to **`standby_degraded`** (never `faulted`, **0** trips of the 3-in-60s circuit breaker).
   - Scheduled hardware actions record `status: "skipped_standby_degraded"` instead of failing the schedule run or waking an LLM Pup.
   - Upstream WolfeDen updates still reach `STAGED` without blocking (matching `plugin_migration.py` `MOCK_HOST_REQUIREMENTS["offlinePolicy"] == "standby_degraded"`).
   - Copyable remediation hint (`cargo install hue-cli` or `hue pair`) appears in the Lights & Signals status strip; auto-recovery resumes within `<=15s` when the Bridge returns.

---

## 3. Rook Lens — Architecture, Security & 4-Zone Plugin Alignment

Rook owns system boundaries, secret hygiene, command-injection prevention, and Gate 0 permission enforcement.

### 3.1 4-Zone Architecture Mapping (Aligned with `wolfeden-plugin-system-spec.md`)

| Zone | Path / Backing Store | Contents for Halo Hue Integration | Exported Upstream? | Pup Access (Gate 0) |
| :--- | :--- | :--- | :--- | :--- |
| **Zone A: Core** | `packages/wolfeden/` | Thin `hue_alert` action hook / `plugin_router.py` dispatch, `core-contracts.json` (`hardware.lights.hue` graduation tag when absorbed), Lights & Signals host slot | Yes (repo) | Isolated worktree only |
| **Zone B: Portable Plugin** | `~/.wolfepack/plugins/local.hue-alerts/` | `plugin.json` (`wolfeden-plugin.v1`), `backend/worker.py`, `ui/lights-panel.html` (sandboxed iframe), `skills/set-lights`, declarative schedules, `fixtures.json` | **Yes** (after 3-gate scrubber) | Read/patch in migration worktree only |
| **Zone C: Host-Local State** | `~/.wolfepack/local/plugins/local.hue-alerts/` | `config.json` (room map, Quiet Hours, desk target names, cooldown ledger — **no secrets**), `state/cooldowns.json`, `logs/` | **NEVER** | **HARD DENY** |
| **Zone D: OS Secret Vault** | Windows DPAPI / macOS Keychain / Linux Secret Service (and legacy local file `~/.halo/hue-bridge.json`) | Hue Bridge API key / pairing credential referenced solely via `{"$secret": "hue_bridge_key"}` | **NEVER** | **HARD DENY** |

> [!CAUTION]
> **Strict Secret Hygiene (`~/.halo/hue-bridge.json`):** The local Bridge credential file `~/.halo/hue-bridge.json` must **NEVER** be read, printed, logged, serialized, sent over SSE, exported in `wolfeden plugin export`, returned by any `/api/schedules` or `/api/plugins/*` endpoint, or opened by any Pup or Beta. All Bridge authentication stays inside the OS-local `hue` CLI or Zone D `init` RPC stdin delivery.

### 3.2 Native `/api/schedules` Action Integration (`hue_alert` — Zero Shell Injection)

In `packages/wolfeden/scheduler.py`, `ALLOWED_ACTION_TYPES` currently permits `("run_pup", "command", "reply_thread", "janitor", "task_recovery")`. Rather than storing brittle raw shell strings in `action_type: "command"`, the strategy introduces a first-class, strongly validated **`hue_alert`** action type (or plugin-routed `rpc:hue_alert` equivalent under **D-1**):

```json
{
  "action_type": "hue_alert",
  "hue_params": {
    "signal": "attention",
    "target": ["Desk 1", "Desk 2"],
    "cycles": 3,
    "duration_sec": null,
    "if_on": true,
    "dry_run": false,
    "dedupe_key": "pulse:2m-warning:{minute_key}"
  }
}
```

**Security Invariants Enforced Before Subprocess Execution:**
1. **Strict Argument Vector (`shell=False`):** The runner builds an explicit argv list (`["hue", "alert", signal, ...]`) using `subprocess.run(..., shell=False)` — **zero arbitrary shell interpolation**, zero `cmd.exe /c`, zero PowerShell string expansion.
2. **Allowlisted Subcommands Only:**
   - Read-only probes: `["hue", "home", "--static"]`, `["hue", "list"]`
   - Bounded alert triggers: `["hue", "alert", <incident|attention|celebrate|calm>, ...]`
   - Manual scene/color apply (Tier-2/3 explicit): `["hue", "apply", <scene>, <room?>]`, `["hue", "color", <color>, <room?>]`
   - **Explicitly blocked** from scheduler/agent execution: `hue pair`, `--cycles 0`, `--no-restore`, or any unknown subcommand/flag.
3. **Input Validation:**
   - `signal` must be in `{"incident", "attention", "celebrate", "calm"}`.
   - `target` entries are validated against an allowlisted character regex (`^[A-Za-z0-9 _-]{1,48}$`), never starting with `-`.
   - `cycles` clamped to `1..6`; `duration_sec` clamped to `1..60`; mutually exclusive.
   - `dry_run: true` passes `--dry-run` so UI previews never touch physical lights unintentionally.
4. **Cooldown & Anti-Spam Per Incident ID:**
   - Zone C `state/cooldowns.json` (written atomically via `os.replace`) tracks `dedupe_key` (e.g., `incident:<incident_id>`).
   - At most **1 light alert per incident ID** — subsequent 10-minute `incident-watch` ticks for an already-alerted or acknowledged incident record `skipped_cooldown` instead of re-pulsing.
   - Optional minimum global gap (`min_gap_sec`, default `30s`) prevents strobe storms if multiple schedules fire in the same minute.
5. **Process Containment:** The `local.hue-alerts` worker runs as a `subprocess_rpc` child inside a **Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)** / POSIX process group (`setsid`), with `timeoutMs: 5000` (probe) / `timeout_sec <= 65` (bounded alert), ensuring WolfeDen restarts never orphan a `hue.exe` process.
6. **Clean Export Scrubbing:** Because Zone C stores LAN IPs, room names, and cooldown state while Zone D stores the bridge token, `wolfeden plugin export local.hue-alerts` exports Zone B only through the 3-gate scrubber.

### 3.3 Gate 0 Permission Tier Matrix

| Tier | Capability / Command | Examples | Allowed Actors | Approval Rule |
| :--- | :--- | :--- | :--- | :--- |
| **Tier-1 (Read-Only)** | Inspect rooms, live light state, scenes, and offline health | `hue home --static`, `hue list`, `hue alert ... --dry-run` | Core UI, Alpha, Beta, Pup (via RPC) | Auto-allowed (no state mutation) |
| **Tier-2 (Bounded Trigger)** | Trigger bounded, auto-restoring signals respecting `--if-on` and cooldowns | `hue alert incident --cycles 4`, `hue alert attention --cycles 3 --if-on`, `hue alert celebrate --cycles 2 --if-on`, `hue alert calm --cycles 2 --if-on` | Scheduler (`hue_alert`), Alpha, delegated `local.hue-alerts` plugin | Bounded allowlist + cooldown ledger + Quiet Hours policy |
| **Tier-3 (Pairing & Credentials)** | Pair physical Hue Bridge, write/rotate credentials, install `local_trusted` plugin scope, override `--no-restore` | `hue pair`, `~/.halo/hue-bridge.json` creation, Zone D vault binding | **Human CEO only** | Hard Tier-3 wall — Pups/Betas/Alphas strictly denied |

---

## 4. Sable Lens — Schedule Page UX & Responsive Polish

Sable owns visual hierarchy, calm scannability, responsive breakpoints, theme parity, and zero DOM loss.

### 4.1 Information Architecture: Inside `#command/cron`, Zero Top-Nav Bloat

WolfeDen's 4-page shell (`packages/wolfeden/js/four-page-shell.js`) keeps top navigation strictly at 4 slots (`Threads`, `Inbox`, `Command`, `Settings`). The Halo Hue surface **never** adds a top-level nav tab. Instead, it lives as a dedicated sub-view toggle inside **Command → Cron (Schedule)**:

- **Sub-view Bar inside `#command/cron`:**
  - `Schedules` (existing cron watchers list, presets, run history — **zero DOM loss**)
  - `Lights & Signals` (new Halo Hue sub-view, showing a subtle status dot: green `ok`, amber `standby_degraded`, muted `off`)
- **Deep Link:** `#command/cron/lights` opens the sub-view directly while keeping the existing `#command/cron` hash behavior 100% intact.

### 4.2 Lights & Signals Sub-View Anatomy

1. **Header & Health Strip (1-line summary first):**
   - Status pill: `Bridge Online (ok)` or `Bridge Offline (standby_degraded)` with copyable remediation hint (`hue pair` or `cargo install hue-cli`).
   - Quick toggles: **Quiet Hours** (`22:00–07:00`, viewer-local `Intl.DateTimeFormat`) and **Dark-Room `--if-on` Guard**.
   - **Test Dry-Run** button (`--dry-run` preview — never flashes physical lights without explicit opt-in) + **Live Test** secondary action.
2. **Room & Scene Cards Grid:**
   - Displays rooms discovered from read-only `hue home --static` / `hue list` (e.g., *Office / Desk*, *Living Room*, *Studio*), showing current power pill, target tags (`Desk 1`, `Desk 2`), and curated scene chips (`Focus`, `Evening Warm`, `Calm`, `Off`).
   - In `standby_degraded`, cards remain visible in muted state using last-known cached room names (or empty onboarding state) with zero broken layout or error spam.
3. **Event-to-Signal Mapping Table:**
   - Clean, scannable binding rows for the 4 core WolfeDen events:
     1. **Incident Watch (P0)** → `incident` · `4 cycles` · `--if-on: off (override)` · `1/incident ID`
     2. **Pulse Restart Warning (2m)** → `attention` · `10s duration` · `Desk 1, Desk 2` · `--if-on: on`
     3. **Big Ship / Release** → `celebrate` · `2 cycles` · `--if-on: on` · `Quiet-hours muted`
     4. **Tier-3 Approval Needed** → `attention` · `3 cycles` · `--if-on: on` · `30s min gap`
   - Each row provides a **Dry-Run** button, target selector, bounded cycle/duration badge, and enabled toggle.

### 4.3 Responsive Breakpoints (Desktop · iPad · iPhone)

| Breakpoint | Width | Layout Strategy |
| :--- | :--- | :--- |
| **Desktop** | `1360px` | 2-column header controls + 3-column Room Scene card grid + full Event-to-Signal table |
| **iPad** | `1024px` | Wrapped compact header strip + 2-column Room Scene card grid + compact Event-to-Signal table (secondary hints tucked under title) |
| **iPhone** | `390px` | Single-column stacked layout, `overflow-x: clip`, 44px touch targets, Room cards full-width, Event-to-Signal rows converted to stacked cards (no horizontal table scrolling) |

### 4.4 Theme & Contrast Contract

- All colors use WolfeDen's existing `var(--...)` tokens (`--bg`, `--sidebar`, `--surface`, `--surface-2`, `--border`, `--border-strong`, `--text`, `--muted`, `--dim`, `--accent`, `--ok`, `--warn`, `--danger`) with `<html data-theme="dark|light">`.
- Minimum WCAG AA contrast (`>= 4.5:1` body text, `>= 7:1` headings) in both Dark and Light themes.
- **Zero DOM Loss:** Switching between `Schedules` and `Lights & Signals` preserves all existing `#command/cron` DOM elements, filters, and run-history drawers. If rendered via `local.hue-alerts` plugin iframe (`plugin-slots.js`), it inherits `sandbox="allow-scripts"` (no `allow-same-origin`), strict CSP, and injected theme tokens.

---

## 5. Phased Implementation Plan (Follow-On Beads After CEO Sign-Off)

Following CEO Action-Card approval of D-1/D-2/D-3, implementation splits cleanly into 3 bounded Beads under `wp-06a`:

| Phase | Proposed Bead | Scope | Verification Gate |
| :--- | :--- | :--- | :--- |
| **Phase 1: Backend Adapter & Safety Guardrails** | `wp-06a.<next-a>` | Add allowlisted `hue_alert` action runner (or `local.hue-alerts` `subprocess_rpc` worker per **D-1**), strict `shell=False` argv builder, `--cycles`/`--duration` clamping, `--if-on` + Quiet Hours gate, atomic Zone C cooldown ledger (`os.replace`), and `standby_degraded` probe fallback. | Hermetic unit tests mocking `hue` binary & offline bridge (0 live bridge calls, 0 reads of `~/.halo/hue-bridge.json`, injection attempts rejected, 0 breaker trips in `standby_degraded`). |
| **Phase 2: Schedule UI — Lights & Signals Sub-View** | `wp-06a.<next-b>` | Add `Schedules \| Lights & Signals` sub-view toggle inside `#command/cron` (zero top-nav bloat, zero DOM loss), Room Scene cards, Event-to-Signal table, Quiet Hours toggle, Dry-Run preview button, and `standby_degraded` banner — implemented as a new extracted JS module or sandboxed plugin iframe matching `docs/mockups/halo-hue-schedule.html`. | DOM + Playwright checks across `1360px` / `1024px` / `390px` in both Dark and Light themes; `check-monolith-freeze.py --strict` green. |
| **Phase 3: Canary Verification & Built-In Presets** | `wp-06a.<next-c>` | Wire `Incident Watch`, `Pulse Warning`, `Big Ship`, and `Tier-3 Approval` presets as opt-in templates; run Lux's hardware-offline reconnect test (`<=15s` recovery) and Rook's 3-gate export scrubber audit (`wolfeden plugin export local.hue-alerts`). | Full regression green + live dry-run verified + CEO acceptance card in `#den`. |

---

## 6. CEO Decision Ledger

| ID | Decision Topic | Options | Recommended | Rationale |
| :--- | :--- | :--- | :--- | :--- |
| **D-1** | **Delivery Model** — 4-Zone Plugin vs Core Schedule Tab | **A)** 4-Zone `local.hue-alerts` plugin (`subprocess_rpc` + `ui.bridge.v1` slot inside `#command/cron`, graduating later via `hardware.lights.hue`)<br>**B)** Core built-in `scheduler.py` action type (`hue_alert`) + native Schedule sub-view module | **A (4-Zone Plugin first, clean graduation path)** | Matches `wolfeden-plugin-system-spec.md` (`local.hue-alerts` is already the canonical canary plugin), isolates `local_trusted` hardware access & Windows Job Object containment, keeps Core repo lighter, and avoids monolith growth. |
| **D-2** | **Quiet Hours & `--if-on` Default Policy** | **A)** Quiet Hours `22:00–07:00` local; `--if-on` enforced for `attention`/`celebrate`/`calm`; P0 `incident` downshifts to **desk-only** (`Desk 1,Desk 2`) during Quiet Hours<br>**B)** Strict mute for ALL signals during Quiet Hours (including P0)<br>**C)** P0 `incident` overrides Quiet Hours house-wide | **A (Desk-only P0 during Quiet Hours, `--if-on` everywhere else)** | Preserves urgent P0 visibility for the operator while respecting dark/sleeping rooms and never blasting house-wide lights for routine events. |
| **D-3** | **Agent Trigger Scope** — Signal Allowlist | **A)** Bounded allowlist: `incident`, `attention`, `celebrate`, `calm` (Tier-2, `cycles <= 6`, `duration <= 60s`, auto-restore, cooldown per incident ID); room scenes Tier-1 preview / manual click only<br>**B)** P0 `incident` only (no `celebrate`/`attention`/`calm` from agents)<br>**C)** Full CLI passthrough including scenes & `--no-restore` | **A (Bounded 4-signal allowlist)** | Gives full ambient feedback for Incident Watch, Pulse Warnings, Tier-3 Approvals, and Big Ships without exposing destructive, infinite, or credential-touching CLI surface. |

> [!TIP]
> **Action Card Summary:** Approve **D-1 = A**, **D-2 = A**, **D-3 = A** to unlock Phase 1–3 follow-on Beads under `wp-06a` (no production edits made until signed off).
