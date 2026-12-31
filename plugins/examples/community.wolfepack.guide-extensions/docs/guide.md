# Plugin Authoring Guide (reference example)

This short guide ships inside the `community.wolfepack.guide-extensions`
example and is surfaced as a `guide` section by the host.

## Scaffold

1. Create a folder under your plugins directory named after the plugin id,
   for example `community.wolfepack.my-plugin`.
2. Add a `plugin.json` with the `wolfeden-plugin.v1` schema, a full
   semver version, a trust tier and at least one contract surface.
3. Pick a runtime kind:
   - `subprocess_rpc`: add `backend/worker.py` and set `runtime.entry`.
   - `declarative`: ship data only (saved views, personas, guide sections,
     prompt templates, open-path tray items, themes). No worker, no routes,
     no hooks, no RPC actions.

## Declare contributions

Every `contributes` key maps to a registered contract surface in
`core-contracts.json`. The validator rejects unknown surfaces, reserved ids
and out-of-range values, so a clean `validate_manifest` run means your
contribution shapes are legal.

## Test locally

Copy the folder into your user plugins directory, reload WolfeDen, and watch
the discovery payload for your surface. The examples README in
`plugins/examples/README.md` walks through this step by step.

## Keep it clean

No secrets, no machine-specific paths, no personal data in manifests or
worker stubs. The export scrubber blocks all three at publish time.