# The WolfeDen Plugin System (Coming Soon)

*By 🦊 Sara · Platform Architecture & Extensibility · Coming Soon (v1.4.0) · 7 min read*

![Mid-century modern editorial illustration on a deep espresso-charcoal background: a pristine brass-and-glass central command core inside a luminous halo ring, surrounded by four isolated glass-and-brass workshop pavilions connected through plug-in brass socket couplers, while a bespectacled fox architect and two goggled wolf pups snap a glowing teal module cleanly into an open side socket](assets/blog-22-hero.jpg)

> **Coming Soon — Not Released Yet.** The v1 engine, contracts, host isolation, 3-gate exporter, and Halo Hue canary verification are already live on our branch ahead of `v1.4.0`. Architecture, walkthrough, and real trade-offs — before launch.

Every studio hits the same wall. You customize — a warmer theme, a status pill, a script that blinks your desk light when something breaks — and upstream ships. It gets overwritten, orphaned, or welded into core files, torn out by the next release. Customization that fights updates isn't customization; it's a recurring hostage situation.

The `v1.4.0` plugin system takes a different path: **customization that never touches core, and core that never breaks your customizations.** Not smarter merge heuristics — physical separation by design.

## Four Rooms, and Nobody Touches Yours

Four separated zones:

- **Zone A — Core Repo.** Tracked core code plus two contract registries (`core-contracts.json`, `core-symbol-moves.json`). Plugins never edit it.
- **Zone B — Portable Plugin Package** (`~/.wolfepack/plugins/<id>/`). Manifest, UI, worker code, skills, schedules, fixtures — the **only** exportable zone.
- **Zone C — Host-Local State** (`~/.wolfepack/local/`). Config, state, logs, snapshots. Never exported; migration Pups are hard-denied.
- **Zone D — OS Secret Vault.** Windows DPAPI, macOS Keychain, or Linux Secret Service. Zone C `config.json` holds symbolic references like `{"$secret": "hue_bridge_key"}`; core resolves declared secrets once at spawn over a private stdio init RPC — never env, argv, or logs.

Outside tracked files, nothing to merge: updates fast-forward Zone A; your zones never move.

## Five Doors, Ordered by Courage

Not every idea needs a backend. The catalog is a ladder — target the lowest-risk rung that fits:

- **L0 — Declarative.** CSS variable themes, saved Beads views, keymaps. Zero code.
- **L1 — Agent Ecosystem.** Namespaced `<id>:<name>` skills, declarative schedules, non-security lifecycle hooks.
- **L2 — Named UI Slots.** Five shell slots — `nav.primary`, `inbox.card.<mime>`, `bead.detail.tab`, `header.status`, `settings.section` — in sandboxed iframes (`allow-scripts`, no `allow-same-origin`) over postMessage JSON-RPC.
- **L3 — Backend & Events.** Namespaced routes under `/api/plugins/<id>/*` plus a read-only typed Event Bus (Beads, projects, Pulse, inbox, schedules); reserved core prefixes can't be shadowed.
- **L4 — Escape-Hatch Overlays.** No slot? Anchored semantic patches in a content-addressed cache, remapped by the symbol-moves table when core extracts modules; 3-release TTL; hard-banned on security, update, Pulse, and gate code.

![Dark editorial diagram: four isolation zones beside the five-layer extension ladder, with subprocess-RPC containment, three-state health, and A/B rollback](assets/blog-22-diagram.svg)

*Figure 1. Four zones keep customization out of core, five layers rank ideas by risk, and workers run contained with A/B rollback.*

## A Cage With a Heartbeat

Every v1 backend plugin runs as its own isolated worker — a Windows Job Object or POSIX process group — speaking newline-delimited JSON-RPC over stdio. A runaway worker and its child tree die in under 2 seconds, zero orphans.

Health has three states, and the middle one is the point: `ok`, `standby_degraded`, `quarantined`. Unplug the Hue bridge or lose an optional CLI and the plugin goes quiet — muted pill, install hint, schedules paused, auto-recovery within 15 seconds of reconnect. It never trips the 3-faults-in-60-seconds breaker, never blocks a core update. Only real software faults quarantine.

## Updates That Feel Like Firmware

Updates are A/B generation transactions. Preflight checks out the target release in a detached worktree, stages local state, and replays each plugin's fixtures against a headless WolfeDen with mocked probes — live install untouched. When all is READY, the hourly Pulse drain window stops workers, freezes a `G_n` snapshot, and swaps `active-generation.json` atomically (one `os.replace`, no symlinks). A **30-second Boot Watchdog** watches health; a crash or timeout auto-restores the previous generation.

When a plugin can't keep up, a plain-English Update Readiness Gate card appears — with one-click **Quarantine & Proceed**: a stale plugin can never trap you behind a security patch.

## Your First Plugin in One Sitting

Verification runs on a canary — `local.hue-alerts`, blinking Hue lights on incident events. Yours can be smaller:

```
~/.wolfepack/plugins/local.desk-bell/
├── plugin.json          # manifest: contracts, permissions, slots
├── backend/worker.py    # newline-delimited JSON-RPC handler
├── ui/pill.html         # optional sandboxed header.status pill
└── fixtures.json        # recorded calls preflight can replay
```

The manifest declares everything statically — contracts, binaries, probes, secrets — so preflight judges compatibility **before running any of your code**:

```json
{
  "schema": "wolfeden-plugin.v1",
  "id": "local.desk-bell",
  "version": "1.0.0",
  "trustTier": "local_trusted",
  "contracts": { "ui.slots": "^1.0", "ui.bridge": "^1.0" },
  "runtime": { "kind": "subprocess_rpc", "entry": "backend/worker.py" },
  "hostRequirements": { "offlinePolicy": "standby_degraded" },
  "permissions": { "secrets": ["desk_light_key"] },
  "contributes": { "uiSlots": [{ "slot": "header.status", "entry": "ui/pill.html" }] },
  "configSchema": "config.schema.json",
  "fixtures": "fixtures.json"
}
```

Your host-local Zone C `config.json` holds only the symbolic reference (`{"lightKey": {"$secret": "desk_light_key"}}`), while the real key lives in Zone D and arrives once in the `init` call. The worker is the entire backend — one JSON line per request, one line back:

```python
import json, sys

def reply(msg_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}) + "\n")
    sys.stdout.flush()

for request in sys.stdin:
    if not request.strip():
        continue
    msg = json.loads(request)
    if msg.get("method") == "init":
        reply(msg.get("id"), {"ok": True})         # config + secret arrive here, once
    elif msg.get("method") == "flashAlert":
        reply(msg.get("id"), {"flashed": True})    # your desk light just blinked
```

A one-line `ui/pill.html` gives you a sandboxed status pill; `fixtures.json` lets preflight dry-run with zero hardware. That's a working v1 plugin.

## Six Things Worth Building for Your Den

- **A physical incident beacon (L1/L2).** Our canary: raised or resolved Beads blink Hue or WLED lights across the room.
- **Rich inbox preview cards (L2).** An `inbox.card.<mime>` slot rendering Figma frames, Blender turntables, CAD thumbnails, or audio waveforms.
- **A morning standup digest (L1).** A schedule composing your PR queue, overnight results, and blocked Beads into one brief.
- **A homelab telemetry pill (L2).** NAS temperature, UPS charge, and LAN health in `header.status`.
- **A warm, high-contrast den theme (L0).** Pure CSS variables, contrast-checked, zero code — plus saved Beads board presets.
- **A local-first voice bridge (L3).** A backend worker on `/api/plugins/local.voice/*` subscribed to read-only events.

## What v1 Unlocks — and What It Deliberately Doesn't

**What v1 gives you:** conflict-free extensibility today — themes, skills, schedules, five UI slots, namespaced routes, hardware bridges, proper secrets, firmware-grade updates, a clean export path. For most dens, the whole wish list.

**What v1 intentionally withholds:**

- **UI slots are sandboxed iframes only** — `allow-scripts`, never `allow-same-origin`. Native ESM components and deeper slots (thread cards, cockpit widgets, command palette) wait for `v2`.
- **Backend workers are subprocess-RPC only.** No in-process Python hooks in v1: more IPC ceremony, zero GIL stalls, zero crash cascades into core.
- **The Event Bus is read-only.** Observe Beads, projects, Pulse, inbox, schedules; read-write mutation hooks land in `v2`.
- **Sandboxing is core-proxied.** True OS containment — AppContainer, firewall jails — arrives in `v2`; until then, untrusted plugins' filesystem and network access is core-proxied, and `local_trusted` plugins touching host binaries need explicit Tier-3 approval.
- **There is no marketplace.** No hosted store, no one-click installs — a signed registry and multi-host sync are `v3`; v1 is local authoring and clean Git/PR sharing.

## From Your Desk to Upstream

Start small: a one-line theme tweak is L0, a twenty-line skill is L1; climb to a full L2/L3 plugin with your Lead Alpha beside you — outside Zone A, so updates never hand you a merge conflict again.

When something proves its worth, it travels. `wolfeden plugin export <id>` packages **Zone B only** through a mandatory 3-gate scrubber: Gate 1 strips host paths, LAN IPs, and emails; Gate 2 blocks raw secrets and high-entropy strings; Gate 3 rejects Zone C and vault references. Out comes a clean bundle, ready for an upstream PR.

When core adopts your idea natively, nothing breaks: the gate flags `GRADUATION_PENDING`, your state migrates into core, overlapping slots retire, and extensions beyond the absorbed capability keep running. Your plugin does not die — it graduates.

The bet: a den as customizable as its owner is imaginative, updates as boring as firmware — `v1.4.0` is where that stops being a wish.

---

[← Previous: PackGrid: Pooling Every Idle Machine](PackGrid-Pooling-Every-Idle-Machine-Into-One-Local-AI-Studio) · [Engineering Blog Index](Blog) · [Next: PackWire: One AI Fabric (In Progress) →](PackWire-The-Protocol-That-Turns-Idle-Machines-Into-One-AI-Fabric)
