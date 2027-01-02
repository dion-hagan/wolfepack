# Plugin Examples

Reference plugins demonstrating every registered contract surface and v1 UI
slot from `packages/wolfeden/core-contracts.json`.

They live **here**, one level below `plugins/`, so live auto-discovery never
picks them up: every discovery scan looks only at the **direct children** of
the plugins directory, and this folder has no `plugin.json` of its own.
`tests/test_plugin_examples.py` proves each example validates, preflights
`READY`, exports clean through the 3-gate scrubber, and is discovered without
errors when this folder is used as the bundled dir.

## Examples

| Folder | Plugin id | Contracts | Runtime | Demonstrates |
| --- | --- | --- | --- | --- |
| `community.wolfepack.chat-cards` | `community.wolfepack.chat-cards` | `ui.chat_cards`, `ui.bridge` | subprocess_rpc | Sandboxed-iframe chat card in the `thread.card` slot for a custom fence |
| `community.wolfepack.declarative-schedules` | `community.wolfepack.declarative-schedules` | `schedules.declarative` | subprocess_rpc | Declarative cron schedule invoking a worker RPC method |
| `community.wolfepack.async-jobs` | `community.wolfepack.async-jobs` | `jobs.async` | subprocess_rpc | Manifest-declared background jobs the Core job runner enqueues and executes as scoped worker RPC calls |
| `community.wolfepack.alert-notifiers` | `community.wolfepack.alert-notifiers` | `notifier.v1` | subprocess_rpc | Alert sink with quiet hours, an incident bypass signal and a cooldown |
| `community.wolfepack.saved-views` | `community.wolfepack.saved-views` | `ui.saved_views` | declarative | Saved view preset — data only, no worker process |
| `community.wolfepack.cockpit-widgets` | `community.wolfepack.cockpit-widgets` | `ui.cockpit_widgets`, `ui.bridge` | subprocess_rpc | Cockpit widget polling a worker RPC on a refresh interval |
| `community.wolfepack.composer-actions` | `community.wolfepack.composer-actions` | `ui.composer_actions`, `ui.slots` | subprocess_rpc | Prompt-template and RPC composer actions; uiSlots for `composer.action` and `command.palette` |
| `community.wolfepack.persona-pack` | `community.wolfepack.persona-pack` | `ui.personas` | declarative | Persona with traits, accent color and a real PNG avatar asset |
| `community.wolfepack.compute-provider` | `community.wolfepack.compute-provider` | `compute.provider` | subprocess_rpc | Compute provider pinned to `localhost_only` with a health-check RPC |
| `community.wolfepack.guide-extensions` | `community.wolfepack.guide-extensions` | `ui.guide_extensions` | declarative | Guide section (file-backed and inline) plus an onboarding step |
| `community.wolfepack.companion-cards` | `community.wolfepack.companion-cards` | `ui.companion_cards`, `ui.bridge` | subprocess_rpc | Desktop tray items (`open_path` and `rpc` kinds) and a mobile companion card |
| `community.wolfepack.ui-slots-and-routes` | `community.wolfepack.ui-slots-and-routes` | `ui.slots`, `ui.bridge`, `http.plugin_router`, `events.schema`, `skills.manifest`, `hooks.runtime`, `backend.sdk` | subprocess_rpc | Raw uiSlot claims, fenced plugin routes, a namespaced skill, a hook stub and the worker protocol |
| `community.wolfepack.browser-workspace` | `community.wolfepack.browser-workspace` | `ui.slots`, `browser.session` | subprocess_rpc | Exclusive `workspace.dock` panel paired with the Core-brokered `browser.session` contract |

Runtime kinds: **subprocess_rpc** examples ship a stdlib-only
`backend/worker.py` that speaks newline-delimited JSON-RPC 2.0 over stdio and
returns canned stub data (no network, no secrets, no host paths).
**declarative** examples ship data only — the host executes no code for them.

## Try one locally

1. Copy an example folder into your user plugins directory
   (`~/.wolfepack/plugins/`):

   ```bash
   cp -r plugins/examples/community.wolfepack.saved-views ~/.wolfepack/plugins/
   ```

   PowerShell equivalent:

   ```powershell
   Copy-Item -Recurse plugins/examples/community.wolfepack.saved-views "$HOME/.wolfepack/plugins/"
   ```

2. Reload WolfeDen (restart the server, then refresh the page).
3. Discovery scans the direct children of the user plugins directory, so the
   copied folder now appears in its surface payload (saved views in this case).
4. Worker stubs answer with canned data — enough to see the surface render.
5. To stop, delete the copied folder and reload. The copies inside this repo
   are never auto-loaded.

## UI slot coverage

Every `v1UiSlots` entry in `core-contracts.json` is demonstrated:

- **Raw uiSlot claims** (`ui-slots-and-routes`): `nav.primary`,
  `header.status`, `bead.detail.tab`, `settings.section`, and
  `inbox.card.plain-text`. The `inbox.card.<mime>` slot is **exclusive**
  (max 1 owner): if another plugin already owns it, preflight quarantines the
  claimant until an explicit binding resolves the clash. That is the designed
  behavior, not a bug — rebind or remove one claim.
- **Surface contributions**: `thread.card` (chat-cards), `cockpit.widget`
  (cockpit-widgets), `composer.action` + `command.palette` (composer-actions,
  via uiSlots and action placement), `mobile.card` (companion-cards),
  `compute.provider` (compute-provider), `guide.section` + `onboarding.steps`
  (guide-extensions), `desktop.trayItem` (companion-cards tray items),
  `workspace.dock` (browser-workspace, **exclusive**, max 1 owner).

## Ground rules for examples

- IDs use the `community.wolfepack.<slug>` form so `validate_manifest`
  accepts them; names avoid every reserved id, fence, command and persona.
- No secrets, machine-specific paths or personal data anywhere — the export
  scrubber (Gate 1/2/3) blocks all three at publish time.
- Text files are UTF-8 with LF endings and no BOM.