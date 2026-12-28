"""Halo Hue canary v1 verification + Migration Pup runner / OverlayCache tests
(Bead wp-3qi.7, final child of Initiative wp-3qi).

One realistic, hermetic ``local.hue-alerts`` canary plugin exercises the ENTIRE
v1 plugin stack end to end — ``plugin_contracts`` + ``plugin_host`` +
``plugin_router`` + ``js/plugin-slots.js`` + ``zone_fence`` + ``plugin_export``
+ ``update_tx`` + ``plugin_migration`` — against Lux's five v1 verification
checks (spec §10):

1. **Hardware offline** — an unavailable Hue bridge / ``hue-cli`` lands the
   canary in ``standby_degraded`` with ZERO circuit-breaker trips, never blocks
   an update, and auto-recovers when the bridge comes back.
2. **Containment hang teardown <= 2s** — a hung runaway worker plus its child
   process tree is killed cleanly inside the 2s budget with 0 orphan PIDs.
3. **Zero-leak audit** — the canary secret (``{"$secret": "HUE_BRIDGE_KEY"}``)
   reaches the worker over the stdio ``init`` RPC ONLY: absent from the child
   env, argv, the Zone C stderr log, the SSE event bus, Gate 0 Pup Zone C/D
   reads, and the 3-gate ``plugin_export`` bundle.
4. **Mid-swap rollback <= 30s** — a crash during ``SWAPPING`` / ``VERIFYING``
   reconciles back to ``prevCoreSha`` + the ``G_n`` snapshot inside budget.
5. **Slot clash & iframe sandbox isolation** — a competing claimant of the same
   exclusive slot is quarantined (no last-write-wins), and ``plugin-slots.js``
   renders the canary inside ``sandbox="allow-scripts"`` (never
   ``allow-same-origin``, ``window.parent`` / ``localStorage`` isolated) with
   ``plugin_router`` caller auth and inbound header stripping enforced.

Plus the wp-3qi.7 deliverables themselves: ``MigrationPupRunner`` (Zone B only
staging, Zone C/D refusal, mocked ``hostRequirements``, Tier-3 Action Card) and
``OverlayCache`` (content-addressed keys, traversal rejection, 3-release TTL).

Safety rails:
- NEVER touches live ``~/.wolfepack`` or ``~/.claude``: ``install_test_sandbox()``
  runs first and every zone path is an explicit temp directory.
- NEVER uses a real credential: ``SECRET_VALUE`` / ``RAW_LEAK_LITERAL`` are
  synthetic fixtures that exist only to prove they do not leak.
- NEVER reaches the network: every ``http_fetcher`` is an injected fake.
- The only subprocesses spawned are this file's own canary worker fixtures in a
  temp dir, torn down in ``tearDown``.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import plugin_contracts as pc  # noqa: E402
import plugin_export as pe  # noqa: E402
import plugin_host as ph  # noqa: E402
import plugin_migration as pm  # noqa: E402
import plugin_router as pr  # noqa: E402
import update_tx as ut  # noqa: E402
import zone_fence as zf  # noqa: E402

PLUGIN_SLOTS_JS = WOLFEDEN_DIR / "js" / "plugin-slots.js"
NODE = shutil.which("node")

CANARY_ID = "local.hue-alerts"
COMPETITOR_ID = "local.thread-badge"
SECRET_NAME = "HUE_BRIDGE_KEY"
# Synthetic fixtures — NOT real credentials. They exist only to prove they never
# leak into env / argv / logs / SSE / the export bundle.
SECRET_VALUE = "hue-bridge-test-fixture-value"
# A synthetic high-entropy literal (30 distinct chars, Shannon ~4.9 bits/char)
# used ONLY to prove Gate 2 blocks a raw secret written into Zone B.
RAW_LEAK_LITERAL = "Zq7Xm2Rk9Vb4Nt8Yw1Ls6Hd3Gf0Jp5"

NOW = datetime.datetime(2026, 12, 28, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, minute, 0, tzinfo=datetime.timezone.utc)


# ---------------------------------------------------------------------------
# The hermetic Halo Hue canary
# ---------------------------------------------------------------------------
def canary_manifest(**overrides) -> dict:
    """``local.hue-alerts`` — a realistic v1 plugin that drives Hue lights."""
    manifest = {
        "schema": "wolfeden-plugin.v1",
        "id": CANARY_ID,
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
            "hooks.runtime": "^1.0",
        },
        "runtime": {
            "kind": "subprocess_rpc",
            "entry": "backend/worker.py",
            "startupTimeoutMs": 4000,
            "timeoutMs": 5000,
            "maxRssMb": 128,
            "maxInFlight": 8,
        },
        "hostRequirements": {
            "os": ["windows", "darwin", "linux"],
            "binaries": [
                {
                    "name": "hue-cli",
                    "installHint": "winget install hue-cli",
                }
            ],
            "hardwareProbes": [
                {"id": "bridge", "kind": "rpc", "method": "probeBridge", "timeoutMs": 1500}
            ],
            "offlinePolicy": "standby_degraded",
        },
        "permissions": {
            "fsZoneC": ["config", "state", "logs"],
            "network": [],
            "secrets": [SECRET_NAME],
            "coreReadScopes": ["beads:read"],
            "coreWriteScopes": [],
        },
        "contributes": {
            "skills": ["local.hue-alerts:set-lights"],
            "commands": ["local.hue-alerts:flash-alert"],
            "hooks": [],
            "uiSlots": [
                {
                    "slot": "header.status",
                    "id": "hue-pill",
                    "mode": "sandboxed-iframe",
                    "entry": "ui/pill.html",
                    "priority": 50,
                }
            ],
            "routes": ["/api/plugins/local.hue-alerts/status"],
            "events": ["incident.raised.v1"],
            "l4Patches": [],
        },
        "graduation": {
            "capabilityTags": ["hardware.lights.hue"],
            "exportStateHook": "rpc:exportState",
            "partialAbsorb": True,
        },
        "config": {"bridgeKey": {"$secret": SECRET_NAME}, "pollSeconds": 15},
    }
    manifest.update(overrides)
    return manifest


# Worker fixtures get NO hardware at all: the Lux 2 / Lux 3 tests must actually
# spawn the canary, so the binary check has to pass. The offline-Hardware Lux 1
# tests inject their own ``host_requirements`` dict instead.
NO_HARDWARE = {
    "os": ["windows", "darwin", "linux"],
    "binaries": [],
    "hardwareProbes": [],
    "offlinePolicy": "standby_degraded",
}

CANARY_L4_PATCH = {
    "id": "compact-thread-header",
    "targetFile": "packages/wolfeden/index.html",
    "anchorType": "selector",
    "anchorSymbol": "compact-thread-header",
    "expectedAnchorSha256": "a" * 64,
    "intent": "Add a compact incident indicator badge to the thread header",
    "ttlReleases": 3,
    "releasesSinceAdded": 1,
}

SYMBOL_MOVES = {
    "schema": "core-symbol-moves.v1",
    "coreVersion": "1.4.0",
    "moves": [
        {
            "from": {
                "file": "packages/wolfeden/index.html",
                "symbol": "compact-thread-header",
            },
            "to": {
                "file": "packages/wolfeden/js/team-den-layout.js",
                "symbol": "compact-thread-header",
            },
            "note": "the thread header moved into the team-den layout module",
        }
    ],
}

PILL_HTML = (
    '<!doctype html><html><body><span id="hue-pill" data-slot="header.status">'
    "hue</span></body></html>\n"
)

# A minimal, well-behaved stdio JSON-RPC worker. It deliberately attempts a
# stderr leak so check 3 can prove the host scrubber catches it.
CANARY_WORKER_SRC = '''\
import json
import os
import sys


def _reply(msg_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}) + "\\n")
    sys.stdout.flush()


for _line in sys.stdin:
    _line = _line.strip()
    if not _line:
        continue
    try:
        _msg = json.loads(_line)
    except ValueError:
        continue
    _method = _msg.get("method")
    _mid = _msg.get("id")
    if _method == "init":
        _params = _msg.get("params") or {}
        _cfg = _params.get("config") or {}
        # LEAK ATTEMPT: a badly behaved plugin echoing its secret to stderr.
        sys.stderr.write("debug bridgeKey=" + str(_cfg.get("bridgeKey")) + "\\n")
        sys.stderr.flush()
        _reply(_mid, {"ok": True, "secretsReceived": sorted(_params.get("secrets") or {})})
    elif _method == "audit":
        _reply(_mid, {
            "envKeys": sorted(os.environ.keys()),
            "argv": list(sys.argv),
            "hueEnvKeys": sorted(k for k in os.environ if "HUE" in k.upper()),
            "bridgeKeySeen": "bridgeKey" in (_msg.get("params") or {}),
        })
    elif _method == "probeBridge":
        _reply(_mid, {"reachable": True, "bridge": "test-fixture"})
    else:
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0", "id": _mid,
            "error": {"code": -32601, "message": "Method not found"},
        }) + "\\n")
        sys.stdout.flush()
'''

# A runaway worker: hangs forever and leaves a child process tree behind.
RUNAWAY_WORKER_SRC = '''\
import json
import pathlib
import subprocess
import sys
import time

for _line in sys.stdin:
    _line = _line.strip()
    if not _line:
        continue
    try:
        _msg = json.loads(_line)
    except ValueError:
        continue
    if _msg.get("method") == "init":
        _zone = ((_msg.get("params") or {}).get("zoneC") or {})
        _state = _zone.get("state")
        _here = pathlib.Path(__file__).resolve().parent
        _hb = pathlib.Path(_state) / "runaway.hb" if _state else _here / "runaway.hb"
        subprocess.Popen(
            [sys.executable, "-u", str(_here / "runaway_child.py"), str(_hb)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        sys.stdout.write(json.dumps(
            {"jsonrpc": "2.0", "id": _msg.get("id"), "result": {"ok": True}}) + "\\n")
        sys.stdout.flush()
        time.sleep(3600)  # runaway: the worker never answers again
    else:
        time.sleep(3600)
'''

RUNAWAY_CHILD_SRC = '''\
import pathlib
import sys
import time

_path = pathlib.Path(sys.argv[1])
_n = 0
while True:
    _n += 1
    _path.write_text("%d %.6f" % (_n, time.time()), encoding="utf-8")
    time.sleep(0.05)
'''


# ---------------------------------------------------------------------------
# Node harness for js/plugin-slots.js
# ---------------------------------------------------------------------------
_NODE_RUNNER = r"""
const fs = require("fs");
const modPath = process.argv[2];
const rest = process.argv.slice(3);
const PILL = rest[0] || "";
const SECRET = rest[1] || "";

const mod = { exports: {} };
new Function("module", "exports", fs.readFileSync(modPath, "utf8"))(mod, mod.exports);
const S = mod.exports;

const results = [];
function check(name, ok, detail) {
  results.push({ name: name, ok: Boolean(ok), detail: String(detail == null ? "" : detail) });
}

function makeEl(tag) {
  return {
    tagName: String(tag).toUpperCase(),
    attributes: {},
    style: {},
    children: [],
    parentNode: null,
    setAttribute: function (k, v) { this.attributes[String(k)] = String(v); },
    getAttribute: function (k) {
      return Object.prototype.hasOwnProperty.call(this.attributes, String(k))
        ? this.attributes[String(k)] : null;
    },
    appendChild: function (c) { this.children.push(c); c.parentNode = this; return c; },
    removeChild: function (c) {
      const i = this.children.indexOf(c);
      if (i >= 0) { this.children.splice(i, 1); c.parentNode = null; }
      return c;
    },
  };
}
const doc = { documentElement: makeEl("html"), createElement: makeEl };

// -- 1. static invariants, canary-specific ------------------------------
check("iframe_sandbox_is_allow_scripts_only",
  S.IFRAME_SANDBOX === "allow-scripts", S.IFRAME_SANDBOX);
check("sandbox_never_grants_same_origin",
  String(S.IFRAME_SANDBOX).indexOf("allow-same-origin") === -1, S.IFRAME_SANDBOX);
check("bridge_protocol_is_v1", S.BRIDGE_PROTOCOL === "ui.bridge.v1", S.BRIDGE_PROTOCOL);
check("csp_blocks_every_origin",
  String(S.IFRAME_CSP).indexOf("default-src 'none'") !== -1, S.IFRAME_CSP);

// -- 2. the canary registers on a supported v1 slot ---------------------
const reg = S.createSlotRegistry({});
const regOk = reg.register({
  pluginId: "local.hue-alerts", slot: "header.status", id: "hue-pill",
  capabilities: ["resize", "theme.read", "api.fetch", "toast"],
});
check("canary_registers_on_header_status", regOk && regOk.ok === true, JSON.stringify(regOk));
const regV2 = reg.register({ pluginId: "local.hue-alerts", slot: "thread.card", id: "x" });
check("v2_only_slot_refused", regV2 && regV2.ok === false, JSON.stringify(regV2));
const regBadId = reg.register({ pluginId: "no-dot-here", slot: "header.status" });
check("invalid_plugin_id_refused", regBadId && regBadId.ok === false, JSON.stringify(regBadId));

// -- 3. the canary mounts inside a sandboxed iframe ---------------------
const container = makeEl("div");
const mounted = S.mountSlotIframe(container, {
  pluginId: "local.hue-alerts", slot: "header.status", id: "hue-pill",
  html: PILL, capabilities: ["resize", "theme.read", "api.fetch", "toast"],
}, { document: doc, theme: "dark", html: PILL, initialHeight: 64 });
const ifr = mounted.iframe;

check("iframe_appended_to_container",
  container.children.length === 1 && container.children[0] === ifr, "");
check("sandbox_attribute_is_allow_scripts",
  ifr.getAttribute("sandbox") === "allow-scripts", ifr.getAttribute("sandbox"));
check("sandbox_attribute_has_no_same_origin",
  String(ifr.getAttribute("sandbox")).indexOf("allow-same-origin") === -1,
  ifr.getAttribute("sandbox"));
check("referrerpolicy_is_no_referrer",
  ifr.getAttribute("referrerpolicy") === "no-referrer", ifr.getAttribute("referrerpolicy"));
check("iframe_is_tagged_with_the_canary",
  ifr.getAttribute("data-plugin-id") === "local.hue-alerts"
    && ifr.getAttribute("data-slot") === "header.status"
    && ifr.getAttribute("data-slot-entry-id") === "hue-pill",
  [ifr.getAttribute("data-plugin-id"), ifr.getAttribute("data-slot")].join("|"));

const srcdoc = String(ifr.srcdoc || "");
check("srcdoc_renders_the_canary_pill", srcdoc.indexOf("hue-pill") !== -1, "");
check("srcdoc_carries_a_csp_meta", srcdoc.indexOf("Content-Security-Policy") !== -1, "");
// The attribute is HTML-escaped, so ' becomes &#39; inside srcdoc.
check("srcdoc_csp_defaults_to_none",
  srcdoc.indexOf("default-src") !== -1
    && (srcdoc.indexOf("&#39;none&#39;") !== -1 || srcdoc.indexOf("'none'") !== -1), "");
check("srcdoc_has_no_allow_same_origin", srcdoc.indexOf("allow-same-origin") === -1, "");
check("srcdoc_has_no_external_origin",
  srcdoc.indexOf("http://") === -1 && srcdoc.indexOf("https://") === -1, "");

// localStorage / cookies / frame-busting isolation
check("srcdoc_never_touches_local_storage", srcdoc.indexOf("localStorage") === -1, "");
check("srcdoc_never_touches_session_storage", srcdoc.indexOf("sessionStorage") === -1, "");
check("srcdoc_never_touches_document_cookie", srcdoc.indexOf("document.cookie") === -1, "");
check("srcdoc_never_reaches_window_top_or_parent_dom",
  srcdoc.indexOf("window.top") === -1 && srcdoc.indexOf("parent.document") === -1, "");

// window.parent is ONLY ever used for a postMessage to "*" (opaque origin).
const parentUses = srcdoc.match(/window\.parent[^;\n]*/g) || [];
check("srcdoc_uses_window_parent", parentUses.length > 0, String(parentUses.length));
let parentSafe = parentUses.length > 0;
for (let i = 0; i < parentUses.length; i += 1) {
  const use = parentUses[i];
  if (use.indexOf("postMessage") === -1 || use.indexOf("'*'") === -1) {
    parentSafe = false;
  }
}
check("srcdoc_parent_only_postmessage_to_star", parentSafe, parentUses.join(" | "));
check("srcdoc_announces_the_bridge_protocol", srcdoc.indexOf("ui.bridge.v1") !== -1, "");

// -- 4. the plugin API fence --------------------------------------------
const okPath = S.validateScopedPluginApiPath(
  "local.hue-alerts", "/api/plugins/local.hue-alerts/status");
check("scoped_canary_api_path_ok", okPath && okPath.ok === true, JSON.stringify(okPath));
const external = S.validateScopedPluginApiPath(
  "local.hue-alerts", "http://192.168.1.50/steal");
check("external_url_refused", external && external.ok === false, JSON.stringify(external));
const encoded = S.validateScopedPluginApiPath(
  "local.hue-alerts", "/api/plugins/local.hue-alerts/%2e%2e/beads");
check("encoded_traversal_refused", encoded && encoded.ok === false, JSON.stringify(encoded));
const otherPlugin = S.validateScopedPluginApiPath(
  "local.hue-alerts", "/api/plugins/local.thread-badge/status");
check("cross_plugin_path_refused", otherPlugin && otherPlugin.ok === false,
  JSON.stringify(otherPlugin));

// -- 5. the settings form masks the Tier-3 vault secret ------------------
const schema = {
  type: "object",
  title: "Hue Incident Lights",
  properties: {
    bridgeKey: { type: "string", format: "secret", "x-secret": true, title: "Hue bridge key" },
    pollSeconds: { type: "integer", title: "Poll seconds", default: 15 },
  },
  required: ["bridgeKey"],
};
const html = S.renderSettingsSectionHtml(
  "local.hue-alerts", schema, { bridgeKey: SECRET, pollSeconds: 15 });
check("secret_input_renders_as_password", html.indexOf('type="password"') !== -1, "");
check("secret_input_is_flagged_for_the_vault",
  html.indexOf('data-secret-field="true"') !== -1, "");
check("tier3_vault_badge_is_shown", html.indexOf("Tier-3 Vault") !== -1, "");
check("settings_form_never_echoes_the_secret",
  SECRET.length > 0 && html.indexOf(SECRET) === -1, "");
check("non_secret_field_still_renders", html.indexOf('name="pollSeconds"') !== -1, "");

const failed = results.filter(function (r) { return !r.ok; });
process.stdout.write(JSON.stringify({ ok: failed.length === 0, results: results }) + "\n");
if (failed.length) {
  process.exitCode = 1;
}
"""


def _run_node_harness(*argv: str) -> dict:
    """Run the plugin-slots.js canary assertions in Node; return the report."""
    if NODE is None:
        raise unittest.SkipTest("node is not installed; skipping plugin-slots.js runtime checks")
    with tempfile.TemporaryDirectory(prefix="wp-3qi-7-node-") as td:
        runner = pathlib.Path(td) / "runner.js"
        runner.write_text(_NODE_RUNNER, encoding="utf-8")
        proc = subprocess.run(
            [NODE, str(runner), str(PLUGIN_SLOTS_JS), *argv],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"node harness failed (rc={proc.returncode}):\n"
            f"stdout: {proc.stdout[-3000:]}\nstderr: {proc.stderr[-3000:]}"
        )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    failed = [r["name"] for r in payload.get("results", []) if not r.get("ok")]
    if failed:
        detail = {r["name"]: r.get("detail") for r in payload["results"] if not r.get("ok")}
        raise AssertionError(f"failing node checks: {failed} :: {detail}")
    return payload


# ---------------------------------------------------------------------------
# Shared fixture base
# ---------------------------------------------------------------------------
class _CanaryTestCase(unittest.TestCase):
    """A temp home/Zone B/Zone C tree per test — never the live ~/.wolfepack."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="wp-3qi-7-hue-")
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

        self.home = self.root / "home"
        self.plugins_root = self.home / "plugins"
        self.plugin_dir = self.plugins_root / CANARY_ID
        self.zone_c = self.home / "local"
        self.vault_dir = self.home / "vault"
        for d in (self.plugin_dir / "backend", self.plugin_dir / "ui",
                  self.zone_c, self.vault_dir):
            d.mkdir(parents=True, exist_ok=True)

        (self.plugin_dir / "plugin.json").write_text(
            json.dumps(canary_manifest(), indent=2), encoding="utf-8"
        )
        (self.plugin_dir / "backend" / "worker.py").write_text(
            CANARY_WORKER_SRC, encoding="utf-8"
        )
        (self.plugin_dir / "backend" / "runaway_worker.py").write_text(
            RUNAWAY_WORKER_SRC, encoding="utf-8"
        )
        (self.plugin_dir / "backend" / "runaway_child.py").write_text(
            RUNAWAY_CHILD_SRC, encoding="utf-8"
        )
        (self.plugin_dir / "ui" / "pill.html").write_text(PILL_HTML, encoding="utf-8")

        self.env = {"WOLFEPACK_HOME": str(self.home)}
        self.workers: list[ph.PluginWorker] = []

    def tearDown(self) -> None:
        for worker in self.workers:
            try:
                worker.stop(grace_s=1.0)
            except Exception:  # noqa: BLE001 — best-effort cleanup only
                pass
        super().tearDown()

    # -- helpers ----------------------------------------------------------
    def make_spec(self, *, entry: str = "backend/worker.py",
                  host_requirements: dict | None = None,
                  approved: bool = True,
                  **manifest_overrides) -> ph.PluginSpec:
        manifest = canary_manifest(**manifest_overrides)
        manifest["hostRequirements"] = dict(
            host_requirements if host_requirements is not None else NO_HARDWARE
        )
        if entry != "backend/worker.py":
            manifest["runtime"] = {**manifest["runtime"], "entry": entry}
        return ph.PluginSpec.from_manifest(
            manifest,
            plugin_dir=self.plugin_dir,
            zone_c_dir=self.zone_c / CANARY_ID,
            config=manifest["config"],
            local_trusted_approved=approved,
            bundled=True,
        )

    def make_worker(self, *, entry: str = "backend/worker.py",
                    host_requirements: dict | None = None,
                    approved: bool = True,
                    vault: ph.SecretVault | None = None,
                    **manifest_overrides) -> ph.PluginWorker:
        spec = self.make_spec(
            entry=entry, host_requirements=host_requirements,
            approved=approved, **manifest_overrides
        )
        worker = ph.PluginWorker(
            spec,
            vault=vault if vault is not None else ph.InMemorySecretVault(
                {SECRET_NAME: SECRET_VALUE}
            ),
            # The canary declares network: [] so this fake is never called;
            # it exists only to prove nothing reaches the real network.
            http_fetcher=lambda *args, **kwargs: {
                "ok": True, "status": 200, "body": b"{}",
            },
        )
        self.workers.append(worker)
        return worker

    def read_zone_c_blob(self) -> str:
        """Every byte the canary is allowed to leave behind in Zone C."""
        chunks: list[str] = []
        if not self.zone_c.exists():
            return ""
        for path in sorted(self.zone_c.rglob("*")):
            if path.is_file():
                try:
                    chunks.append(path.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
        return "\n".join(chunks)


# ---------------------------------------------------------------------------
# Lux check 1 — hardware offline => standby_degraded, 0 breaker trips
# ---------------------------------------------------------------------------
class TestLux1HardwareOfflineStandbyDegraded(_CanaryTestCase):
    MISSING_BIN = "hue-cli-does-not-exist-wp-3qi-7"

    def _offline_requirements(self) -> dict:
        return {
            "os": ["windows", "darwin", "linux"],
            "binaries": [{"name": self.MISSING_BIN, "installHint": "winget install hue-cli"}],
            "hardwareProbes": [],
            "offlinePolicy": "standby_degraded",
        }

    def test_offline_bridge_lands_in_standby_degraded_with_zero_faults(self):
        worker = self.make_worker(host_requirements=self._offline_requirements())
        health = worker.start()

        self.assertEqual(health.state, ph.HEALTH_STANDBY_DEGRADED)
        self.assertEqual(health.reason, "missing_binaries")
        self.assertIn(self.MISSING_BIN, health.missing_binaries)
        self.assertIn("winget install hue-cli", health.install_hint)
        # Lux check 1: ZERO circuit-breaker trips. Missing hardware is a
        # documented degradation, never a fault.
        self.assertEqual(health.fault_count_window, 0)
        self.assertEqual(health.last_fault, "")
        self.assertNotEqual(health.state, ph.HEALTH_FAULTED)
        self.assertNotEqual(health.state, ph.HEALTH_QUARANTINED)
        # Nothing was spawned: no process, no pid, no orphan.
        self.assertIsNone(health.pid)

    def test_unsupported_os_also_degrades_without_a_fault(self):
        worker = self.make_worker(host_requirements={
            "os": ["plan9"],
            "binaries": [],
            "hardwareProbes": [],
            "offlinePolicy": "standby_degraded",
        })
        health = worker.start()
        self.assertEqual(health.state, ph.HEALTH_STANDBY_DEGRADED)
        self.assertTrue(health.reason.startswith("unsupported_os"), health.reason)
        self.assertEqual(health.fault_count_window, 0)

    def test_offline_canary_never_blocks_the_update_gate(self):
        """Spec §5: missing hardware degrades; it does NOT gate an update."""
        reg = pc.load_core_contracts()
        moves = pc.load_symbol_moves()
        ready = pc.preflight_plugin(
            canary_manifest(), core_contracts=reg, symbol_moves=moves, tx_id="tx_hue_01"
        )
        self.assertEqual(ready["verdict"], "READY", ready.get("reasons"))
        self.assertFalse(ready["blocksUpdate"])
        self.assertEqual(ready["conditions"], [])

        gate = pc.build_update_gate(
            tx_id="tx_hue_01",
            target_version="1.4.0",
            target_core_sha="9f3a1ce",
            preflight_results=[ready],
        )
        self.assertEqual(gate["schema"], pc.UPDATE_GATE_SCHEMA)
        self.assertEqual(gate["status"], "STAGED")
        self.assertEqual(gate["conditions"], [])

        # The declared offline policy is the contract that makes this true.
        manifest = canary_manifest()
        self.assertEqual(
            manifest["hostRequirements"]["offlinePolicy"], "standby_degraded"
        )

    def test_auto_recovers_when_the_bridge_comes_back(self):
        fake_bin = str(self.root / "fake-bin" / "hue-cli.exe")
        pathlib.Path(fake_bin).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(fake_bin).write_text("", encoding="utf-8")

        worker = self.make_worker(host_requirements=self._offline_requirements())

        # The bridge is NOT installed: standby, zero faults.
        with mock.patch.object(ph.shutil, "which", return_value=None):
            before = worker.start()
        self.assertEqual(before.state, ph.HEALTH_STANDBY_DEGRADED)
        self.assertEqual(before.fault_count_window, 0)

        # The bridge comes back: the very same worker recovers on its own
        # (a standby restart is allowed — nothing was ever spawned).
        with mock.patch.object(ph.shutil, "which", return_value=fake_bin):
            after = worker.start()

        self.assertEqual(after.state, ph.HEALTH_OK, after.to_dict())
        self.assertEqual(after.reason, "ok")
        self.assertEqual(after.missing_binaries, [])
        # Recovery happened without a single breaker trip and without ever
        # needing unquarantine().
        self.assertEqual(after.fault_count_window, 0)
        self.assertEqual(after.last_fault, "")
        worker.stop(grace_s=1.0)

    def test_local_trusted_requires_tier3_approval_to_start(self):
        spec = self.make_spec(approved=False)
        worker = ph.PluginWorker(
            spec, vault=ph.InMemorySecretVault({SECRET_NAME: SECRET_VALUE})
        )
        self.workers.append(worker)
        with self.assertRaises(ph.PluginSecurityError):
            worker.start()


# ---------------------------------------------------------------------------
# Lux check 2 — containment hang teardown <= 2s, 0 orphan PIDs
# ---------------------------------------------------------------------------
class TestLux2ContainmentHangTeardown(_CanaryTestCase):
    def test_hung_worker_and_child_tree_killed_within_two_seconds(self):
        worker = self.make_worker(entry="backend/runaway_worker.py")
        health = worker.start()
        self.assertEqual(health.state, ph.HEALTH_OK, health.to_dict())
        worker_pid = health.pid
        self.assertIsNotNone(worker_pid)

        hb_path = self.zone_c / CANARY_ID / "state" / "runaway.hb"
        deadline = time.monotonic() + 15.0
        parts = []
        while time.monotonic() < deadline:
            if hb_path.exists():
                try:
                    parts = hb_path.read_text(encoding="utf-8").split()
                except OSError:
                    parts = []
                if parts:
                    break
            time.sleep(0.05)
        self.assertTrue(bool(parts), "the runaway child never started heartbeating")
        first_beat = int(parts[0])
        self.assertGreater(first_beat, 0)

        started = time.monotonic()
        worker.stop(grace_s=ph.DEFAULT_SHUTDOWN_GRACE_S)
        elapsed = time.monotonic() - started

        # Lux check 2: the whole tree is down inside the 2s budget.
        self.assertLessEqual(
            elapsed, 2.0,
            f"teardown took {elapsed:.3f}s, budget is {ph.DEFAULT_SHUTDOWN_GRACE_S}s",
        )
        self.assertEqual(ph.DEFAULT_SHUTDOWN_GRACE_S, 2.0)

        # 0 orphan PIDs: the worker's pid is released and its child's
        # heartbeat freezes for good.
        self.assertIsNone(worker.get_health().pid)
        frozen = hb_path.read_text(encoding="utf-8")
        time.sleep(0.75)
        self.assertEqual(
            hb_path.read_text(encoding="utf-8"), frozen,
            "the runaway child is still heartbeating — an orphan survived teardown",
        )

    def test_containment_is_os_native(self):
        """Windows uses a Job Object (KILL_ON_JOB_CLOSE); POSIX a process group."""
        containment = ph._create_containment(128)
        if sys.platform == "win32":
            self.assertIsInstance(containment, ph._WindowsJobContainment)
        else:
            self.assertIsInstance(containment, ph._PosixProcessGroupContainment)
        containment.close()

    def test_shutdown_grace_budget_is_two_seconds(self):
        self.assertEqual(ph.DEFAULT_SHUTDOWN_GRACE_S, 2.0)


# ---------------------------------------------------------------------------
# Lux check 3 — zero-leak audit for {"$secret": "HUE_BRIDGE_KEY"}
# ---------------------------------------------------------------------------
class TestLux3ZeroLeakAudit(_CanaryTestCase):
    def test_secret_reaches_the_worker_over_stdio_init_only(self):
        worker = self.make_worker()
        health = worker.start()
        self.assertEqual(health.state, ph.HEALTH_OK, health.to_dict())

        audit = worker.call("audit", {}, timeout_ms=5000)
        self.assertNotIn(SECRET_NAME, audit["envKeys"])
        self.assertEqual(audit["hueEnvKeys"], [])
        self.assertFalse(any(SECRET_NAME in arg for arg in audit["argv"]))
        self.assertFalse(any(SECRET_VALUE in arg for arg in audit["argv"]))

        # The host's own guards: argv and env can never carry the value.
        resolved, declared, collected = worker._prepare_secrets_and_config()
        self.assertEqual(declared[SECRET_NAME], SECRET_VALUE)
        self.assertIn(SECRET_VALUE, collected)
        cmd = worker._build_command()
        self.assertFalse(any(SECRET_VALUE in arg for arg in cmd))
        env = ph._build_child_env(worker.spec, collected)
        self.assertFalse(any(SECRET_VALUE in v for v in env.values()))
        self.assertNotIn(SECRET_NAME, env)

        # And the resolved config the worker sees over stdio DOES carry it.
        self.assertEqual(resolved["bridgeKey"], SECRET_VALUE)
        worker.stop(grace_s=1.0)

    def test_secret_env_var_in_the_parent_is_never_inherited(self):
        spec = self.make_spec()
        collected = [SECRET_VALUE]
        with mock.patch.dict(os.environ, {SECRET_NAME: SECRET_VALUE}, clear=False):
            env = ph._build_child_env(spec, collected)
        self.assertNotIn(SECRET_NAME, env)
        self.assertNotIn(SECRET_NAME.upper(), env)
        self.assertFalse(any(v == SECRET_VALUE for v in env.values()))

    def test_host_refuses_to_spawn_when_a_secret_reaches_argv(self):
        """The spawn-time guard fires if any plumbing puts the value on argv."""
        worker = self.make_worker()
        worker._build_command = lambda: [sys.executable, "-u", SECRET_VALUE]
        with self.assertRaises(ph.PluginSecurityError) as ctx:
            worker.start()
        self.assertIn("argv", str(ctx.exception))
        self.assertIsNone(worker.get_health().pid)

    def test_host_refuses_to_spawn_when_a_secret_reaches_the_child_env(self):
        """The spawn-time guard fires if any plumbing puts the value in env."""
        worker = self.make_worker()
        real_build_child_env = ph._build_child_env

        def leaky(spec, secret_values):
            env = real_build_child_env(spec, secret_values)
            env["HUE_DEBUG"] = SECRET_VALUE
            return env

        with mock.patch.object(ph, "_build_child_env", leaky):
            with self.assertRaises(ph.PluginSecurityError) as ctx:
                worker.start()
        self.assertIn("env var", str(ctx.exception))
        self.assertIsNone(worker.get_health().pid)

    def test_stderr_leak_attempt_is_scrubbed_from_the_zone_c_log(self):
        worker = self.make_worker()
        worker.start()
        # Give the stderr reader thread a moment to flush the leak attempt.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            log = worker.log_path
            if log.exists():
                text = log.read_text(encoding="utf-8", errors="replace")
                if "debug bridgeKey=" in text:
                    break
            time.sleep(0.05)

        log_text = worker.log_path.read_text(encoding="utf-8", errors="replace")
        self.assertIn("debug bridgeKey=", log_text, "the leak attempt never reached the log")
        self.assertNotIn(SECRET_VALUE, log_text)
        # The whole Zone C tree stays clean too.
        self.assertNotIn(SECRET_VALUE, self.read_zone_c_blob())
        worker.stop(grace_s=1.0)

    def test_plugins_cannot_publish_to_the_event_bus(self):
        """A worker has no event-publish RPC; the bus only takes core sources."""
        bus = pr.PluginEventBus()
        self.addCleanup(bus.close)

        # The canary's own id is not a core source: publishing is refused.
        with self.assertRaises(pr.PluginEventError):
            bus.publish(source="local.hue-alerts", event="incident.raised.v1", payload={})

        # A core-sourced event the canary subscribes to carries no secret.
        sub_id = bus.subscribe(CANARY_ID, ["incident.raised.v1"], sources=["pulse"])
        bus.publish(
            source="pulse",
            event="incident.raised.v1",
            payload={"beadId": "wp-3qi.7", "severity": "warn"},
            ts_utc="2026-12-28T12:00:00Z",
            event_id="evt_hue_1",
        )
        frame = pr.format_sse_event(bus.drain(sub_id)[0])
        self.assertNotIn(SECRET_VALUE, frame)
        self.assertNotIn(SECRET_NAME, frame)
        self.assertIn("incident.raised.v1", frame)

    def test_gate0_pup_zone_fence_denies_zone_c_and_d_reads(self):
        zone_c_file = self.zone_c / CANARY_ID / "logs" / "worker.log"
        zone_c_file.parent.mkdir(parents=True, exist_ok=True)
        zone_c_file.write_text("log line\n", encoding="utf-8")
        zone_d_file = self.vault_dir / SECRET_NAME
        zone_d_file.write_text(SECRET_VALUE, encoding="utf-8")

        for role in sorted(zf.PUP_ROLES):
            denial = zf.pup_zone_denial(
                "Read", {"file_path": str(zone_c_file)}, caller_role=role, env=self.env
            )
            self.assertIsNotNone(denial, f"role {role} was allowed to read Zone C")
            self.assertIn("HARD DENY", denial)

            denial_d = zf.pup_zone_denial(
                "Read", {"file_path": str(zone_d_file)}, caller_role=role, env=self.env
            )
            self.assertIsNotNone(denial_d, f"role {role} was allowed to read Zone D")
            self.assertIn("HARD DENY", denial_d)

            denial_shell = zf.pup_zone_denial(
                "Bash", {"command": f"type {zone_d_file}"}, caller_role=role, env=self.env
            )
            self.assertIsNotNone(denial_shell, f"role {role} could shell into Zone D")
            self.assertIn("HARD DENY", denial_shell)

        # Zone B (the portable plugin package) stays readable for a Pup.
        zone_b_file = self.plugin_dir / "plugin.json"
        self.assertIsNone(
            zf.pup_zone_denial("Read", {"file_path": str(zone_b_file)},
                               caller_role="pup", env=self.env)
        )
        # And a human caller is never fenced.
        self.assertIsNone(
            zf.pup_zone_denial("Read", {"file_path": str(zone_c_file)},
                               caller_role="human", env=self.env)
        )

    def test_export_bundle_passes_the_three_gates_and_never_leaks(self):
        report = pe.export_plugin(
            CANARY_ID,
            plugins_dir=self.plugins_root,
            output_dir=self.root / "export-out",
            dry_run=True,
            env=self.env,
        )
        self.assertEqual(report["plugin_id"], CANARY_ID)
        self.assertEqual(report["verdict"], "PASS", json.dumps(report["gates"], indent=2))
        gates = report["gates"]
        self.assertIn(gates["gate1_pii_redaction"]["status"], ("clean", "scrubbed"))
        self.assertEqual(gates["gate2_secret_blocker"]["status"], "pass")
        self.assertEqual(gates["gate3_zone_audit"]["status"], "pass")

        blob = json.dumps(report, sort_keys=True)
        self.assertNotIn(SECRET_VALUE, blob)
        self.assertNotIn(RAW_LEAK_LITERAL, blob)
        # The symbolic placeholder is what ships — never the value: the on-disk
        # Zone B manifest still carries {"$secret": ...} for the vault to fill.
        live = json.loads(
            (self.plugin_dir / "plugin.json").read_text(encoding="utf-8")
        )
        self.assertEqual(live["config"]["bridgeKey"], {"$secret": SECRET_NAME})

    def test_export_blocks_a_raw_secret_written_into_zone_b(self):
        leak_file = self.plugin_dir / "config" / "bridge.json"
        leak_file.parent.mkdir(parents=True, exist_ok=True)
        leak_file.write_text(
            json.dumps({"bridgeToken": RAW_LEAK_LITERAL}, indent=2), encoding="utf-8"
        )
        report = pe.export_plugin(
            CANARY_ID,
            plugins_dir=self.plugins_root,
            output_dir=self.root / "export-out-2",
            dry_run=True,
            env=self.env,
        )
        self.assertEqual(report["verdict"], "BLOCKED")
        gate2 = report["gates"]["gate2_secret_blocker"]
        self.assertEqual(gate2["status"], "blocked")
        # A violation report never carries the secret value itself.
        self.assertNotIn(RAW_LEAK_LITERAL, json.dumps(gate2, sort_keys=True))

    def test_zone_b_export_refuses_a_traversing_plugin_id(self):
        with self.assertRaises(pe.ExportError):
            pe.export_plugin(
                "../../etc", plugins_dir=self.plugins_root, dry_run=True, env=self.env
            )


# ---------------------------------------------------------------------------
# Lux check 4 — mid-swap rollback <= 30s back to prevCoreSha + G_n
# ---------------------------------------------------------------------------
class TestLux4MidSwapRollback(_CanaryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.local = self.zone_c  # update_tx's Zone C local dir
        self.local.mkdir(parents=True, exist_ok=True)

    def _make_tx(self) -> dict:
        return ut.create_tx(
            local_dir=self.local,
            channel="stable",
            target_ref="v1.4.0",
            prev_core_sha="1111111aaaa",
            target_core_sha="9f3a1cebbbb",
            target_version="1.4.0",
            now=NOW,
        )

    def _walk_to(self, tx: dict, target: str, *, fields: dict | None = None) -> dict:
        path = [ut.STAGE_PREFLIGHT, ut.STAGE_STAGED, ut.STAGE_DRAINING,
                ut.STAGE_SWAPPING, ut.STAGE_VERIFYING, ut.STAGE_COMMITTED, ut.STAGE_IDLE]
        for stage in path:
            tx = ut.transition_tx(
                tx, stage, local_dir=self.local, now=NOW,
                fields=fields if stage == target else None,
            )
            if stage == target:
                return tx
        raise AssertionError(f"unreachable stage {target!r}")

    def _timed_reconcile(self, *, now: datetime.datetime | None = None,
                         **kwargs) -> tuple[dict, float]:
        """Run the startup reconciler against a monotonic fake clock."""
        state = {"now": 0.0}
        slept = {"total": 0.0}

        def clock() -> float:
            return state["now"]

        def sleep_fn(seconds: float) -> None:
            slept["total"] += float(seconds)
            state["now"] += float(seconds)

        started = time.monotonic()
        report = ut.reconcile_on_startup(
            local_dir=self.local, now=now if now is not None else NOW,
            clock=clock, sleep_fn=sleep_fn, **kwargs
        )
        wall = time.monotonic() - started
        return report, wall

    def test_swapping_crash_rolls_back_inside_the_budget(self):
        prev_sha = "1111111aaaa"
        snap = ut.snapshot_generation(
            local_dir=self.local, core_sha=prev_sha, now=NOW,
            plugin_manifests={CANARY_ID: canary_manifest()},
        )
        # The mid-flight swap flips the live pointer to the NEW generation.
        ut.write_active_generation(
            {"generation": "G_0002", "coreSha": "9f3a1cebbbb"}, local_dir=self.local, now=NOW
        )
        self.assertEqual(ut.read_active_generation(local_dir=self.local)["generation"], "G_0002")

        tx = self._make_tx()
        tx = self._walk_to(tx, ut.STAGE_SWAPPING)
        tx = ut.write_tx({**tx, "snapshotGen": snap["generation"]}, local_dir=self.local)

        report, wall = self._timed_reconcile(budget_s=ut.DEFAULT_ROLLBACK_BUDGET_S)

        # Lux check 4: reconciled, restored and inside the 30s budget.
        self.assertTrue(report["reconciled"], report)
        self.assertEqual(report["action"], "rolled_back")
        self.assertEqual(report["fromStage"], ut.STAGE_SWAPPING)
        self.assertTrue(report["interrupted"])
        self.assertTrue(report["restore"]["restored"], report["restore"])
        self.assertLessEqual(wall, ut.DEFAULT_ROLLBACK_BUDGET_S)

        # Back to prevCoreSha + the G_n snapshot.
        active = ut.read_active_generation(local_dir=self.local)
        self.assertEqual(active["generation"], snap["generation"])
        self.assertEqual(active["coreSha"], prev_sha)
        final = ut.read_tx(local_dir=self.local)
        self.assertEqual(final["stage"], ut.STAGE_ROLLED_BACK)
        self.assertEqual(final["prevCoreSha"], prev_sha)
        self.assertIn("rolled back", report["rollbackCard"]["summary"].lower())

    def test_stale_verifying_crash_rolls_back_inside_the_budget(self):
        prev_sha = "1111111aaaa"
        snap = ut.snapshot_generation(local_dir=self.local, core_sha=prev_sha, now=NOW)
        ut.write_active_generation(
            {"generation": "G_0002", "coreSha": "9f3a1cebbbb"}, local_dir=self.local, now=NOW
        )
        tx = self._make_tx()
        tx = self._walk_to(tx, ut.STAGE_VERIFYING, fields={"verifyingAt": ut._iso(NOW)})
        tx = ut.write_tx({**tx, "snapshotGen": snap["generation"]}, local_dir=self.local)

        # Ten minutes later with no commit: a mid-verify crash fails closed.
        report, wall = self._timed_reconcile(
            now=_utc(2026, 12, 28, 12, 10), budget_s=ut.DEFAULT_ROLLBACK_BUDGET_S
        )
        self.assertTrue(report["reconciled"], report)
        self.assertEqual(report["fromStage"], ut.STAGE_VERIFYING)
        self.assertLessEqual(wall, ut.DEFAULT_ROLLBACK_BUDGET_S)
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_ROLLED_BACK)
        self.assertEqual(
            ut.read_active_generation(local_dir=self.local)["generation"], snap["generation"]
        )

    def test_fresh_verifying_arms_the_watchdog_instead_of_rolling_back(self):
        snap = ut.snapshot_generation(local_dir=self.local, core_sha="1111111aaaa", now=NOW)
        ut.write_active_generation(
            {"generation": "G_0002", "coreSha": "9f3a1cebbbb"}, local_dir=self.local, now=NOW
        )
        tx = self._make_tx()
        tx = self._walk_to(tx, ut.STAGE_VERIFYING, fields={"verifyingAt": ut._iso(NOW)})
        ut.write_tx({**tx, "snapshotGen": snap["generation"]}, local_dir=self.local)

        report, _ = self._timed_reconcile(now=_utc(2026, 12, 28, 12, 2))
        self.assertFalse(report["reconciled"])
        self.assertEqual(report["reason"], "verify_watchdog_armed")
        self.assertEqual(ut.read_tx(local_dir=self.local)["stage"], ut.STAGE_VERIFYING)

    def test_rollback_budget_is_thirty_seconds(self):
        self.assertEqual(ut.DEFAULT_ROLLBACK_BUDGET_S, 30.0)


# ---------------------------------------------------------------------------
# Lux check 5 — slot clash quarantine + iframe sandbox isolation + router fence
# ---------------------------------------------------------------------------
class TestLux5SlotClashAndRouterFence(_CanaryTestCase):
    EXCLUSIVE_SLOT = "inbox.card.text/html"

    def test_competing_claimants_are_quarantined_not_last_write_wins(self):
        reg = pc.load_core_contracts()
        slot_meta = reg["v1UiSlots"]["inbox.card.<mime>"]
        self.assertTrue(slot_meta["exclusive"])

        store = pc.SlotBindingsStore(self.zone_c / "slot-bindings.json")
        result = store.resolve_exclusive_slot(
            self.EXCLUSIVE_SLOT,
            [CANARY_ID, COMPETITOR_ID],
            tx_id="tx_hue_05",
            cond_id="cond_1",
        )
        self.assertEqual(result["verdict"], "BLOCKED", result)
        condition = result["condition"]
        self.assertIsNotNone(condition)
        self.assertEqual(condition["class"], "BLOCKED")
        self.assertFalse(condition["canAgentResolve"])

        data = store.load()
        quarantined = data["quarantined"].get(self.EXCLUSIVE_SLOT, [])
        ids = {entry.get("pluginId") for entry in quarantined}
        # ZERO last-write-wins: BOTH claimants are held, neither silently won.
        self.assertEqual(ids, {CANARY_ID, COMPETITOR_ID})
        self.assertNotIn(self.EXCLUSIVE_SLOT, data["bindings"])

    def test_single_claimant_resolves_without_a_binding_write(self):
        store = pc.SlotBindingsStore(self.zone_c / "slot-bindings.json")
        result = store.resolve_exclusive_slot(
            self.EXCLUSIVE_SLOT, [CANARY_ID], tx_id="tx_hue_05", cond_id="cond_1"
        )
        self.assertEqual(result["verdict"], "READY", result)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["owner"], CANARY_ID)
        self.assertEqual(result["quarantined"], [])
        self.assertIsNone(result["condition"])
        # No clash => nothing was quarantined or force-bound on disk.
        data = store.load()
        self.assertNotIn(self.EXCLUSIVE_SLOT, data["bindings"])
        self.assertEqual(data["quarantined"].get(self.EXCLUSIVE_SLOT, []), [])

    def test_router_is_default_deny_for_unauthenticated_callers(self):
        router = pr.PluginRouter()
        router.register_manifest(canary_manifest())
        seen: list[dict] = []

        def handler(request):
            seen.append(dict(request.headers))
            return {"ok": True}

        router.register_route(
            CANARY_ID, "GET", "/api/plugins/local.hue-alerts/status", handler
        )
        path = "/api/plugins/local.hue-alerts/status"

        for caller in (None, {}, {"authenticated": False, "kind": "unauthenticated"}):
            resp = router.dispatch("GET", path, {}, None, caller=caller)
            self.assertEqual(resp.status, 401, (caller, resp.body))
        self.assertEqual(seen, [], "an unauthenticated caller reached the handler")

        catalog = router.dispatch("GET", "/api/plugins", {}, None, caller=None)
        self.assertEqual(catalog.status, 401)

    def test_router_refuses_agent_worker_tiers_on_plugin_routes(self):
        router = pr.PluginRouter()
        router.register_manifest(canary_manifest())
        router.register_route(
            CANARY_ID, "GET", "/api/plugins/local.hue-alerts/status", lambda r: {"ok": True}
        )
        path = "/api/plugins/local.hue-alerts/status"
        for tier in ("pup", "reviewer", "worker"):
            resp = router.dispatch(
                "GET", path, {}, None,
                caller={"authenticated": True, "kind": "agent", "tier": tier},
            )
            self.assertEqual(resp.status, 403, tier)
            self.assertEqual(resp.body.get("code"), "forbidden")

        # A human caller gets through.
        ok = router.dispatch(
            "GET", path, {}, None,
            caller={"authenticated": True, "kind": "human", "tier": "human"},
        )
        self.assertEqual(ok.status, 200, ok.body)

    def test_router_strips_host_credentials_before_the_plugin_handler(self):
        router = pr.PluginRouter()
        router.register_manifest(canary_manifest())
        seen: list[dict] = []

        def handler(request):
            seen.append(dict(request.headers))
            return {"headers": dict(request.headers)}

        router.register_route(
            CANARY_ID, "GET", "/api/plugins/local.hue-alerts/status", handler
        )
        inbound = {
            "Authorization": "Bearer host-token",
            "Proxy-Authorization": "Basic host",
            "Cookie": "session=abc",
            "X-API-Key": "host-key",
            "X-Wolfeden-Human-Token": "host-human-token",
            "X-Forwarded-For": "203.0.113.9",
            "Content-Type": "application/json",
            "X-Custom-Keep": "keep-me",
        }
        resp = router.dispatch(
            "GET", "/api/plugins/local.hue-alerts/status", inbound, None,
            caller={"authenticated": True, "kind": "human", "tier": "human"},
        )
        self.assertEqual(resp.status, 200, resp.body)
        self.assertEqual(len(seen), 1)
        handed = seen[0]
        for stripped in ("authorization", "proxy-authorization", "cookie",
                         "x-api-key", "x-wolfeden-human-token", "x-forwarded-for"):
            self.assertNotIn(stripped, handed)
        # Non-credential headers survive.
        self.assertEqual(handed.get("content-type"), "application/json")
        self.assertEqual(handed.get("x-custom-keep"), "keep-me")
        # The response body the plugin saw carries no host credential either.
        body_blob = json.dumps(resp.body, sort_keys=True)
        self.assertNotIn("host-token", body_blob)
        self.assertNotIn("host-key", body_blob)

    def test_router_refuses_reserved_core_prefixes(self):
        router = pr.PluginRouter()
        router.register_manifest(canary_manifest())
        for prefix in sorted(pr.RESERVED_CORE_PREFIXES):
            resp = router.dispatch(
                "GET", f"{prefix}/x", {}, None,
                caller={"authenticated": True, "kind": "human", "tier": "human"},
            )
            self.assertIn(resp.status, (403, 404), (prefix, resp.status))


class TestLux5SandboxedIframeRendering(_CanaryTestCase):
    def test_canary_renders_inside_a_sandboxed_iframe(self):
        report = _run_node_harness(PILL_HTML, SECRET_VALUE)
        self.assertTrue(report["ok"])
        names = {r["name"] for r in report["results"]}
        # Spot-check the checks Lux cares about by name.
        for expected in (
            "sandbox_attribute_is_allow_scripts",
            "sandbox_attribute_has_no_same_origin",
            "srcdoc_never_touches_local_storage",
            "srcdoc_parent_only_postmessage_to_star",
            "settings_form_never_echoes_the_secret",
            "iframe_is_tagged_with_the_canary",
        ):
            self.assertIn(expected, names)
        self.assertGreaterEqual(len(report["results"]), 25)

    def test_slot_registry_refuses_a_second_owner_of_an_exclusive_slot(self):
        # The JS registry mirrors the Python quarantine: an exclusive slot
        # (inbox.card.* — exclusive by default) with two claimants reports a
        # quarantined list rather than silently picking one.
        js = (
            "const S = require(process.argv[2]);\n"
            "const reg = S.createSlotRegistry({});\n"
            "const a = reg.register({pluginId: 'local.hue-alerts', slot: 'inbox.card.text/html', id: 'a'});\n"
            "const b = reg.register({pluginId: 'local.thread-badge', slot: 'inbox.card.text/html', id: 'b'});\n"
            "const out = reg.resolveSlot('inbox.card.text/html');\n"
            "process.stdout.write(JSON.stringify({a: a.ok, b: b.ok, resolved: out}));\n"
        )
        if NODE is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory(prefix="wp-3qi-7-node2-") as td:
            runner = pathlib.Path(td) / "runner.js"
            runner.write_text(js, encoding="utf-8")
            proc = subprocess.run(
                [NODE, str(runner), str(PLUGIN_SLOTS_JS)],
                capture_output=True, text=True, timeout=60, check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(out["a"] and out["b"], out)
        resolved = out["resolved"]
        self.assertEqual(resolved.get("status"), "conflict", resolved)
        self.assertEqual(len(resolved.get("quarantined", [])), 2, resolved)
        self.assertIsNone(resolved.get("winner"))


# ---------------------------------------------------------------------------
# wp-3qi.7 deliverable 1 — MigrationPupRunner
# ---------------------------------------------------------------------------
def _fake_git(calls: list[list[str]], *, seed_anchor: bool = True):
    """A hermetic ``git`` stand-in: worktree add/remove plus anchor seeding."""
    anchor_text = (
        "function compactThreadHeader() {\n"
        "  // anchor: compact-thread-header\n"
        "}\n"
    )

    def runner(args, *, cwd=None, timeout_s=30.0):
        calls.append([str(a) for a in args])
        if args[:2] == ["worktree", "add"]:
            dest = pathlib.Path(str(args[3]))
            dest.mkdir(parents=True, exist_ok=True)
            if seed_anchor:
                target = dest / "packages" / "wolfeden" / "js"
                target.mkdir(parents=True, exist_ok=True)
                (target / "team-den-layout.js").write_text(anchor_text, encoding="utf-8")
            return (0, "", "")
        if args[:2] == ["worktree", "remove"]:
            shutil.rmtree(str(args[3]), ignore_errors=True)
            return (0, "", "")
        return (0, "", "")

    return runner


class TestMigrationPupRunner(_CanaryTestCase):
    TARGET_REF = "origin/main"
    TARGET_CORE_SHA = "9f3a1ce9f3a1ce9f3a1ce9f3a1ce9f3a1ce9f"
    PREV_CORE_SHA = "1111111111111111111111111111111111111111"

    def setUp(self) -> None:
        super().setUp()
        self.local = self.zone_c
        self.git_calls: list[list[str]] = []
        self.runner = pm.MigrationPupRunner(
            plugins_dir=self.plugins_root,
            local_dir=self.local,
            worktree_root=self.root / "wt",
            git_runner=_fake_git(self.git_calls),
            # A deterministic stand-in for scripts/source-index.py so the brief
            # does not depend on the host repo's index tooling.
            source_index_runner=lambda p: "index[" + pathlib.Path(str(p)).name + "]",
            core_contracts=pc.load_core_contracts(),
            symbol_moves=SYMBOL_MOVES,
            env=self.env,
        )
        # Seed the live plugin with the L4 overlay the Pup must migrate.
        manifest = canary_manifest()
        manifest["contributes"]["l4Patches"] = [dict(CANARY_L4_PATCH)]
        (self.plugin_dir / "plugin.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )

    def _condition(self, **overrides) -> dict:
        condition = {
            "id": "cond_1",
            "pluginId": CANARY_ID,
            "state": "open",
            "class": pm.CLASS_AUTO_MIGRATABLE,
            "mode": pm.MODE_PUP_WORKTREE_TIER3,
            "canAgentResolve": True,
            "reason": "the L4 anchor moved to js/team-den-layout.js",
        }
        condition.update(overrides)
        return condition

    def _context(self, *, condition: dict | None = None, release: int = 4) -> pm.MigrationContext:
        return pm.MigrationPupRunner.context_from_condition(
            tx_id="tx_hue_mig",
            condition=condition if condition is not None else self._condition(),
            patch=dict(CANARY_L4_PATCH),
            target_ref=self.TARGET_REF,
            target_version="1.4.0",
            target_core_sha=self.TARGET_CORE_SHA,
            prev_core_sha=self.PREV_CORE_SHA,
            release=release,
        )

    def test_runner_refuses_a_condition_that_is_not_auto_migratable(self):
        bad_conditions = (
            {**self._condition(), "class": "BLOCKED"},
            {**self._condition(), "mode": "human_only"},
            {**self._condition(), "canAgentResolve": False},
        )
        for bad in bad_conditions:
            ctx = self._context(condition=bad)
            with self.assertRaises(pm.MigrationPupError):
                self.runner.run_migration(ctx)

    def test_stages_zone_b_only_and_refuses_zone_c_and_d(self):
        ctx = self._context()
        worktree = self.runner.prepare_worktree(ctx)
        staged = self.runner.stage_zone_b(ctx, worktree)
        self.assertEqual(staged["pluginId"], CANARY_ID)
        self.assertEqual(
            staged["files"], ["plugin.json", "backend/runaway_child.py",
                              "backend/runaway_worker.py", "backend/worker.py", "ui/pill.html"]
        )
        # Zone C / Zone D are BOTH hard-denied for a Pup, Zone B reachable.
        self.assertEqual(
            staged["zoneBoundaryAssertions"],
            {"zoneBReachable": True, "zoneCDenied": True, "zoneDDenied": True},
        )
        self.assertEqual(staged["exportVerdict"], "PASS")
        # No Zone C / Zone D content was copied into the staging tree.
        staged_root = pathlib.Path(staged["stagedDir"])
        leaked = [p for p in staged_root.rglob("*")
                  if p.is_file() and ("vault" in p.parts or "local" in p.parts)]
        self.assertEqual(leaked, [])

    def test_zone_fence_is_really_the_thing_refusing_zone_c_and_d(self):
        """Staging a source rooted in Zone C or Zone D is refused by Gate 0."""
        ctx = self._context()
        unused_worktree = pathlib.Path(self.root) / "wt-unused"
        for fenced_root in (self.zone_c / "plugins", self.vault_dir):
            runner = pm.MigrationPupRunner(
                plugins_dir=fenced_root,
                local_dir=self.local,
                worktree_root=self.root / "wt-fenced",
                git_runner=_fake_git(self.git_calls),
                core_contracts=pc.load_core_contracts(),
                symbol_moves=SYMBOL_MOVES,
                env=self.env,
            )
            with self.assertRaises(pm.MigrationPupError) as raised:
                runner.stage_zone_b(ctx, unused_worktree)
            message = str(raised.exception)
            self.assertTrue(
                "Zone B" in message or "fenced" in message,
                f"{fenced_root}: unexpected refusal {message!r}",
            )

    def test_host_requirements_are_mocked_for_the_pup(self):
        ctx = self._context()
        worktree = self.runner.prepare_worktree(ctx)
        staged = self.runner.stage_zone_b(ctx, worktree)
        original = staged["hostRequirementsOriginal"]
        # The real manifest asked for hardware the Pup must never need.
        self.assertTrue(original["binaries"])
        self.assertEqual(original["offlinePolicy"], "standby_degraded")
        # The staged manifest + Pup brief get the mock instead.
        self.assertIs(staged["hostRequirementsMocked"], True)
        mocked = staged["manifest"]["hostRequirements"]
        self.assertEqual(mocked, pm.MOCK_HOST_REQUIREMENTS)
        self.assertTrue(mocked["mocked"])
        self.assertEqual(mocked["binaries"], [])
        self.assertEqual(mocked["hardwareProbes"], [])
        self.assertEqual(mocked["offlinePolicy"], "standby_degraded")

    def test_brief_carries_index_moves_intent_and_contract_diff(self):
        ctx = self._context()
        worktree = self.runner.prepare_worktree(ctx)
        staged = self.runner.stage_zone_b(ctx, worktree)
        brief = self.runner.build_brief(ctx, worktree, staged)

        self.assertEqual(brief["schema"], pm.MIGRATION_BRIEF_SCHEMA)
        self.assertEqual(brief["pluginId"], CANARY_ID)
        self.assertEqual(brief["intent"], CANARY_L4_PATCH["intent"])
        self.assertTrue(brief["briefSha256"])
        # source-index of the resolved anchor file (injected deterministic runner)
        self.assertEqual(brief["sourceIndex"], "index[team-den-layout.js]")
        # deterministic remap from core-symbol-moves.json
        self.assertEqual(len(brief["symbolMoves"]), 1)
        self.assertEqual(
            brief["symbolMoves"][0]["from"],
            {"file": "packages/wolfeden/index.html", "symbol": "compact-thread-header"},
        )
        self.assertEqual(
            brief["symbolMoves"][0]["to"],
            {"file": "packages/wolfeden/js/team-den-layout.js",
             "symbol": "compact-thread-header"},
        )
        # the resolved anchor: moved, no cycle, real digest of the target file
        self.assertFalse(brief["anchor"]["cycleDetected"])
        self.assertTrue(brief["anchor"]["moved"])
        self.assertRegex(brief["anchor"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertNotEqual(brief["anchor"]["sha256"], CANARY_L4_PATCH["expectedAnchorSha256"])
        # contract diff against the core registry
        self.assertTrue(brief["contractDiff"]["ok"])
        # Zone B only
        self.assertEqual(brief["zoneB"]["files"][0], "plugin.json")

    def test_brief_is_deterministic(self):
        ctx = self._context()
        worktree = self.runner.prepare_worktree(ctx)
        staged = self.runner.stage_zone_b(ctx, worktree)
        first = self.runner.build_brief(ctx, worktree, staged)
        second = self.runner.build_brief(ctx, worktree, staged)
        self.assertEqual(first.pop("briefSha256"), second.pop("briefSha256"))
        self.assertEqual(first, second)

    def test_run_migration_produces_a_verified_patch_and_never_applies(self):
        result = self.runner.run_migration(self._context())

        self.assertEqual(result["schema"], pm.MIGRATION_RESULT_SCHEMA)
        self.assertEqual(result["status"], pm.STATUS_MIGRATED, result["verification"])
        # THE hard rule: nothing is written to live Zone B without Tier-3.
        self.assertFalse(result["applied"])
        self.assertIsNone(result["appliedAt"])
        self.assertEqual(
            json.loads((self.plugin_dir / "plugin.json").read_text(encoding="utf-8"))
            ["contributes"]["l4Patches"][0].get("migratedBy"),
            None,
            "the runner wrote to live Zone B without an approval",
        )

        self.assertEqual(result["patch"]["changedFiles"], ["plugin.json"])
        self.assertRegex(result["patch"]["patchSha256"], r"^[0-9a-f]{64}$")
        checks = result["verification"]["checks"]
        self.assertTrue(all(c["ok"] for c in checks), checks)
        names = {c["name"] for c in checks}
        self.assertIn("manifest_valid", names)
        self.assertIn("anchor_sha_matches", names)
        self.assertIn("zone_b_path:plugin.json", names)

        # The overlay was cached and the worktree cleaned up.
        self.assertIsNotNone(result["overlay"])
        self.assertEqual(result["overlay"]["ttlReleases"], 3)
        self.assertTrue(result["worktreeRemoved"])
        self.assertFalse(pathlib.Path(result["worktree"]).exists())

    def test_gate_card_is_tier3_and_offers_no_auto_apply(self):
        result = self.runner.run_migration(self._context())
        card = result["gate"]

        self.assertEqual(card["schema"], pm.MIGRATION_GATE_SCHEMA)
        self.assertTrue(card["updateGateCompatible"])
        self.assertEqual(card["tier"], pm.TIER3)
        self.assertTrue(card["requiresHuman"])
        self.assertFalse(card["autoApply"])
        self.assertEqual(card["status"], "AWAITING_TIER3_APPROVAL")
        self.assertEqual(card["patchSha256"], result["patch"]["patchSha256"])

        condition = card["conditions"][0]
        self.assertEqual(condition["class"], pm.CLASS_AUTO_MIGRATABLE)
        self.assertEqual(condition["mode"], pm.MODE_PUP_WORKTREE_TIER3)
        self.assertFalse(condition["migration"]["autoApply"])
        self.assertEqual(condition["migration"]["overlayKey"], result["overlay"]["key"])

        self.assertEqual(len(card["actions"]), 3)
        for action in card["actions"]:
            self.assertEqual(action["tier"], pm.TIER3)
        approve = card["actions"][0]
        self.assertTrue(approve["label"].startswith("Approve"))
        self.assertEqual(
            approve["requires"],
            {"approved": True, "tier": 3, "patchSha256": result["patch"]["patchSha256"]},
        )
        self.assertIn("/quarantine/", card["actions"][2]["api"])

    def test_apply_requires_tier3_approval_bound_to_the_exact_diff(self):
        result = self.runner.run_migration(self._context())
        sha = result["patch"]["patchSha256"]

        for approval, needle in (
            ({"approved": False, "tier": 3, "decidedBy": "Dion", "patchSha256": sha}, "approved"),
            ({"approved": True, "tier": 2, "decidedBy": "Dion", "patchSha256": sha}, "Tier-3"),
            ({"approved": True, "tier": 3, "decidedBy": "", "patchSha256": sha}, "decidedBy"),
            ({"approved": True, "tier": 3, "decidedBy": "Dion", "patchSha256": "f" * 64}, "mismatch"),
        ):
            with self.assertRaises(pm.MigrationPupError) as ctx:
                self.runner.apply_approved_patch(result, approval=approval)
            self.assertIn(needle, str(ctx.exception))

        # Live Zone B is still untouched after every refused attempt.
        self.assertNotIn("migratedBy", json.loads(
            (self.plugin_dir / "plugin.json").read_text(encoding="utf-8")
        )["contributes"]["l4Patches"][0])

        applied = self.runner.apply_approved_patch(result, approval={
            "approved": True, "tier": 3, "decidedBy": "Dion", "patchSha256": sha,
        })
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["written"], ["plugin.json"])
        self.assertEqual(applied["decidedBy"], "Dion")
        self.assertFalse(applied["rolledBack"])

        live = json.loads((self.plugin_dir / "plugin.json").read_text(encoding="utf-8"))
        patch_entry = live["contributes"]["l4Patches"][0]
        self.assertEqual(patch_entry["migratedBy"], "migration-pup")
        self.assertEqual(patch_entry["targetFile"], "packages/wolfeden/js/team-den-layout.js")
        self.assertEqual(patch_entry["expectedAnchorSha256"], result["brief"]["anchor"]["sha256"])

    def test_apply_refuses_a_failed_migration(self):
        def bad_pup(brief):
            return {"ok": False, "files": {}, "notes": ["anchor not found"]}

        runner = pm.MigrationPupRunner(
            plugins_dir=self.plugins_root, local_dir=self.local,
            worktree_root=self.root / "wt-bad", git_runner=_fake_git(self.git_calls),
            pup_runner=bad_pup,
            core_contracts=pc.load_core_contracts(),
            symbol_moves=SYMBOL_MOVES,
            env=self.env,
        )
        result = runner.run_migration(self._context())
        self.assertEqual(result["status"], pm.STATUS_FAILED)
        self.assertFalse(result["applied"])
        self.assertIsNone(result["overlay"])
        self.assertEqual(result["gate"]["status"], "GATE_BLOCKED")
        with self.assertRaises(pm.MigrationPupError):
            runner.apply_approved_patch(result, approval={
                "approved": True, "tier": 3, "decidedBy": "Dion",
                "patchSha256": result["patch"]["patchSha256"],
            })

    def test_worktree_is_isolated_and_removed(self):
        ctx = self._context()
        worktree = self.runner.prepare_worktree(ctx)
        self.assertTrue(worktree.is_dir())
        self.assertTrue(any(c[:2] == ["worktree", "add"] for c in self.git_calls))
        self.assertTrue(self.runner.remove_worktree(worktree))
        self.assertFalse(worktree.exists())
        self.assertTrue(any(c[:2] == ["worktree", "remove"] for c in self.git_calls))


# ---------------------------------------------------------------------------
# wp-3qi.7 deliverable 1 — OverlayCache
# ---------------------------------------------------------------------------
class TestOverlayCache(_CanaryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.cache = pm.OverlayCache(self.zone_c)

    def test_key_is_content_addressed_and_stable(self):
        key = pm.OverlayCache.build_key("core123", "origin-main", "compact-thread-header")
        self.assertEqual(key, "core123-origin-main-compact-thread-header")
        self.assertEqual(key, pm.OverlayCache.build_key("core123", "origin-main",
                                                        "compact-thread-header"))

        entry_a = self.cache.put(core="core123", target="origin-main",
                                 patch="compact-thread-header",
                                 payload={"patch": {"files": {"plugin.json": "{}"} }},
                                 release=0)
        entry_b = self.cache.put(core="core123", target="origin-main",
                                 patch="compact-thread-header",
                                 payload={"patch": {"files": {"plugin.json": "{}"} }},
                                 release=0)
        # Identical content => identical blob, no second write.
        self.assertEqual(entry_a["blobSha256"], entry_b["blobSha256"])
        self.assertRegex(entry_a["blobSha256"], r"^[0-9a-f]{64}$")

        # Different content => a different blob under the SAME key.
        entry_c = self.cache.put(core="core123", target="origin-main",
                                 patch="compact-thread-header",
                                 payload={"patch": {"files": {"plugin.json": '{"a":1}'}}},
                                 release=1)
        self.assertNotEqual(entry_a["blobSha256"], entry_c["blobSha256"])
        self.assertEqual(entry_c["key"], key)

        got = self.cache.get(key)
        self.assertEqual(got["payload"]["patch"]["files"]["plugin.json"], '{"a":1}')
        self.assertTrue(self.cache.has(key))
        self.assertIn(key, self.cache.list_keys())

    def test_over_long_key_components_are_compressed_deterministically(self):
        # A realistic run_migration key: 56-char core sha + ref + patch id.
        long_core = "9f3a1ce" * 8
        key = pm.OverlayCache.build_key(long_core, "origin-main", "compact-thread-header")
        self.assertLessEqual(len(key), 64)
        self.assertLess(len(key), 56 + 11 + 21 + 2, "the over-long join was not compressed")
        self.assertEqual(
            key, pm.OverlayCache.build_key(long_core, "origin-main", "compact-thread-header")
        )
        # A different long core cannot collide on the surviving prefix.
        other = pm.OverlayCache.build_key("7c4e2ba" * 8, "origin-main", "compact-thread-header")
        self.assertNotEqual(key, other)
        # The compressed key still round-trips through entry_dir validation.
        entry = self.cache.put(core=long_core, target="origin-main",
                               patch="compact-thread-header", payload={"n": 1}, release=0)
        self.assertEqual(entry["key"], key)
        self.assertTrue(self.cache.has(key))
        self.assertEqual(self.cache.get(key)["payload"], {"n": 1})

    def test_ref_to_component_normalizes_but_never_traverses(self):
        self.assertEqual(pm.ref_to_component("origin/main"), "origin-main")
        self.assertEqual(pm.ref_to_component("origin/feature/x"), "origin-feature-x")
        long_ref = pm.ref_to_component("a" * 200)
        self.assertLessEqual(len(long_ref), 64)
        self.assertNotIn("/", long_ref)
        with self.assertRaises(pm.OverlayCacheError):
            pm.ref_to_component("   ")

    def test_traversal_and_control_characters_are_rejected(self):
        bad = [
            "../etc", "..", ".", "a/b", "a\\b", "ok\x00name", "ok\nname", ".hidden",
            "x" * 70, "", "   ", "a%2fb", "%2e%2e",
        ]
        for value in bad:
            with self.assertRaises(pm.OverlayCacheError, msg=repr(value)):
                pm.OverlayCache.build_key(value, "target", "patch")
            with self.assertRaises(pm.OverlayCacheError, msg=repr(value)):
                pm.OverlayCache.build_key("core", value, "patch")
            with self.assertRaises(pm.OverlayCacheError, msg=repr(value)):
                pm.OverlayCache.build_key("core", "target", value)

    def test_three_release_ttl_eviction(self):
        self.assertEqual(self.cache.ttl_releases, pm.DEFAULT_OVERLAY_TTL_RELEASES)
        self.assertEqual(pm.DEFAULT_OVERLAY_TTL_RELEASES, 3)

        entry = self.cache.put(core="core1", target="origin-main", patch="p1",
                               payload={"n": 1}, release=4)
        key = entry["key"]
        self.assertEqual(entry["addedRelease"], 4)

        # 6 - 4 = 2 releases old: still inside the 3-release TTL.
        report = self.cache.prune(current_release=6)
        self.assertEqual(report["pruned"], [])
        self.assertIn(key, report["retained"])
        self.assertIsNotNone(self.cache.get(key))

        # 7 - 4 = 3 releases old: evicted.
        report = self.cache.prune(current_release=7)
        self.assertEqual(report["pruned"], [key])
        self.assertIsNone(self.cache.get(key))
        self.assertFalse(self.cache.has(key))
        self.assertFalse(self.cache.entry_dir(key).exists())

    def test_ttl_is_configurable_and_at_least_one(self):
        with self.assertRaises(pm.OverlayCacheError):
            pm.OverlayCache(self.zone_c, ttl_releases=0)
        tight = pm.OverlayCache(self.zone_c / "tight", ttl_releases=1)
        key = tight.put(core="c", target="t", patch="p", payload={"n": 1}, release=0)["key"]
        self.assertEqual(tight.prune(current_release=0)["pruned"], [])
        self.assertEqual(tight.prune(current_release=1)["pruned"], [key])

    def test_corrupt_blob_is_detected_on_read(self):
        key = self.cache.put(core="core1", target="t1", patch="p1",
                             payload={"n": 1}, release=0)["key"]
        blob = next((self.cache.entry_dir(key) / self.cache.BLOB_DIR).glob("*.json"))
        blob.write_text('{"n": 999}', encoding="utf-8")
        with self.assertRaises(pm.OverlayCacheError):
            self.cache.get(key)

    def test_entries_live_under_the_documented_layout(self):
        entry = self.cache.put(core="core1", target="origin-main", patch="p1",
                               payload={"n": 1}, release=0,
                               meta={"txId": "tx_hue_mig"})
        key = entry["key"]
        entry_dir = self.cache.entry_dir(key)
        self.assertEqual(entry_dir, self.cache.root / key)
        self.assertTrue((entry_dir / self.cache.ENTRY_NAME).is_file())
        stored = json.loads((entry_dir / self.cache.ENTRY_NAME).read_text(encoding="utf-8"))
        self.assertEqual(stored["schema"], pm.OVERLAY_CACHE_SCHEMA)
        self.assertEqual(stored["meta"]["txId"], "tx_hue_mig")
        self.assertEqual(stored["ttlReleases"], 3)
        blob = self.cache.blob_path(key, entry["blobSha256"])
        self.assertTrue(blob.is_file())
        self.assertEqual(self.cache.stats()["entries"], 1)


if __name__ == "__main__":
    unittest.main()