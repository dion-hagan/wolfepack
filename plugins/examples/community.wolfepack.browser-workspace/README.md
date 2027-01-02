# Browser Workspace Dock Reference

Reference example plugin demonstrating the `browser.session` contract
(`^1.0.0`) together with the exclusive `workspace.dock` UI slot introduced in
`ui.slots` `1.1.0`.

## Contents

- `plugin.json` — declares `ui.slots: ^1.1.0`, `browser.session: ^1.0.0`, and
  a single `sandboxed-iframe` claim on `workspace.dock`.
- `ui/dock.html` — minimal sandboxed dock panel with no external resources or
  scripts.
- `backend/worker.py` — stdlib-only JSON-RPC 2.0 stdio worker stub returning
  canned `init`, `ping`, and `status` payloads.

## Notes

- `workspace.dock` is an **exclusive** slot (`maxOwners: 1`). If another plugin
  already owns it, preflight quarantines the competing claimant until an
  explicit slot binding resolves the conflict.
- Copy this folder into your user plugins directory to try it locally, and
  delete it when finished.
