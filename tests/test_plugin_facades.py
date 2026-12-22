#!/usr/bin/env python3
"""Hermetic unit tests for v1 plugin backend facades and iframe slot runtime (wp-3qi.4).

Covers:
1. ``TestPluginRouterFencing`` — plugin ID validation, ``/api/plugins/<id>/*``
   routing (exact, ``{param}``, trailing ``*``), read-only ``GET /api/plugins``
   catalog, ``handle_plugin_http_request`` mount facade returning ``None`` for
   non-plugin paths, hard 403/ValueError refusal for reserved core prefixes
   (``/api/beads``, ``/api/permissions``, ``/api/updates``, ``/api/pulse``),
   cross-plugin shadowing, path traversal (``..``, ``%2e``, double-encoded,
   backslashes, null bytes, ``//``), SSE responses, and handler fault isolation.
2. ``TestPluginEventBus`` — ``events.schema@1`` envelope contract, all 5 v1
   core sources (``beads_store``, ``projects``, ``pulse``, ``visual_inbox``,
   ``scheduler``), deep-frozen immutability across nested dicts/lists/caller
   mutation, per-plugin event pattern + source filtering, bounded queue
   eviction counter, non-blocking slow-subscriber isolation, and fault isolation
   when a subscriber raises.
3. ``TestPluginSlotsHygieneAndRuntime`` — file hygiene (UTF-8, no BOM, LF),
   ``node --check`` syntax gate, static invariants (strict
   ``sandbox="allow-scripts"`` with NO ``allow-same-origin``, strict CSP
   blocking external origins), and live Node.js execution tests for the v1 slot
   registry + exclusive ``slot-bindings.json`` quarantine, ``ui.bridge@1``
   scoped path fencing + capability enforcement + source-iframe check + theme
   broadcast, L0 theme override validator with WCAG contrast check, and
   schema-driven ``settings.section`` renderer masking Tier-3 ``$secret`` vault
   inputs without echoing secret values.

Hermeticity: zero access to ``~/.wolfepack``, ``~/.claude``, or port ``:4100``;
temporary Node runner scripts live in ``tempfile.TemporaryDirectory()``.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
PLUGIN_ROUTER_PY = WOLFEDEN_DIR / "plugin_router.py"
PLUGIN_SLOTS_JS = WOLFEDEN_DIR / "js" / "plugin-slots.js"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import plugin_router as pr  # noqa: E402


class TestPluginRouterFencing(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = pr.PluginEventBus(async_dispatch=True)
        self.router = pr.PluginRouter(event_bus=self.bus)

    def tearDown(self) -> None:
        self.bus.close()

    def test_valid_plugin_ids(self) -> None:
        self.assertEqual(pr.validate_plugin_id("local.hue-alerts"), "local.hue-alerts")
        self.assertEqual(pr.validate_plugin_id("core.status_pill"), "core.status_pill")
        self.assertEqual(
            pr.validate_plugin_id("community.alice.board-view"),
            "community.alice.board-view",
        )
        for bad in ("", "noslot", "Local.Caps", "local..bad", "local/bad", "../x.y", "local.a\\b"):
            with self.subTest(bad=bad):
                with self.assertRaises(pr.PluginRouteError):
                    pr.validate_plugin_id(bad)

    def test_register_and_dispatch_exact_param_wildcard_and_trailing_slash(self) -> None:
        self.router.register_route(
            "local.hue-alerts",
            "GET",
            "/api/plugins/local.hue-alerts/",
            lambda req: {"ok": True, "root": True},
        )
        self.router.register_route(
            "local.hue-alerts",
            "GET",
            "/api/plugins/local.hue-alerts/status",
            lambda req: {"ok": True, "subpath": req.subpath, "q": req.query.get("room", "")},
        )
        self.router.register_route(
            "local.hue-alerts",
            "POST",
            "/api/plugins/local.hue-alerts/lights/{light_id}",
            lambda req: (201, {"light": req.path_params["light_id"], "body": req.json()}),
        )
        self.router.register_route(
            "local.hue-alerts",
            "GET",
            "/api/plugins/local.hue-alerts/assets/*",
            lambda req: {"wildcard": req.path_params["wildcard"]},
        )

        r0 = self.router.dispatch("GET", "/api/plugins/local.hue-alerts")
        self.assertEqual(r0.status, 200)
        self.assertTrue(json.loads(r0.body_bytes())["root"])

        r1 = self.router.dispatch("GET", "/api/plugins/local.hue-alerts/status?room=desk")
        self.assertEqual(r1.status, 200)
        self.assertEqual(json.loads(r1.body_bytes()), {"ok": True, "subpath": "/status", "q": "desk"})

        r2 = self.router.dispatch(
            "POST",
            "/api/plugins/local.hue-alerts/lights/lamp-1",
            body=json.dumps({"on": True}),
        )
        self.assertEqual(r2.status, 201)
        self.assertEqual(json.loads(r2.body_bytes()), {"light": "lamp-1", "body": {"on": True}})

        r3 = self.router.dispatch("GET", "/api/plugins/local.hue-alerts/assets/icons/bulb.svg")
        self.assertEqual(r3.status, 200)
        self.assertEqual(json.loads(r3.body_bytes()), {"wildcard": "icons/bulb.svg"})

        # Wrong method -> 405 with Allow header
        r4 = self.router.dispatch("DELETE", "/api/plugins/local.hue-alerts/status")
        self.assertEqual(r4.status, 405)
        self.assertIn("GET", r4.response_headers().get("Allow", ""))

        # Missing route -> 404
        r5 = self.router.dispatch("GET", "/api/plugins/local.hue-alerts/nope")
        self.assertEqual(r5.status, 404)

    def test_rejects_reserved_prefixes_and_cross_plugin_shadowing(self) -> None:
        forbidden_paths = [
            "/api/beads",
            "/api/beads/list",
            "/api/permissions",
            "/api/permissions/approve",
            "/api/updates",
            "/api/updates/tx/123",
            "/api/pulse",
            "/api/pulse/status",
            "/api/plugins/local.other/status",
            "/api/sessions",
        ]
        for path in forbidden_paths:
            with self.subTest(path=path):
                with self.assertRaises(pr.PluginRouteError) as ctx:
                    self.router.register_route("local.hue-alerts", "GET", path, lambda r: {})
                self.assertEqual(ctx.exception.status, 403)

                resp = self.router.dispatch("GET", path)
                if path.startswith("/api/plugins/local.other"):
                    self.assertEqual(resp.status, 404)
                else:
                    self.assertEqual(resp.status, 403)

    def test_rejects_traversal_and_encoding_tricks(self) -> None:
        traversal_paths = [
            "/api/plugins/local.hue-alerts/../local.other/secret",
            "/api/plugins/local.hue-alerts/../../beads",
            "/api/plugins/local.hue-alerts/%2e%2e/%2e%2e/beads",
            "/api/plugins/local.hue-alerts/%252e%252e/beads",
            "/api/plugins/local.hue-alerts/foo%2fbar",
            "/api/plugins/local.hue-alerts/foo\\bar",
            "/api/plugins/local.hue-alerts/foo%5cbar",
            "/api/plugins/local.hue-alerts/foo\x00bar",
            "/api/plugins/local.hue-alerts//double",
            "/api/plugins/local.hue-alerts/./status",
        ]
        for path in traversal_paths:
            with self.subTest(path=path):
                with self.assertRaises(pr.PluginRouteError) as ctx:
                    self.router.register_route("local.hue-alerts", "GET", path, lambda r: {})
                self.assertEqual(ctx.exception.status, 403)

                resp = self.router.dispatch("GET", path)
                self.assertEqual(resp.status, 403)

                facade_resp = pr.handle_plugin_http_request("GET", path, router=self.router)
                self.assertIsNotNone(facade_resp)
                assert facade_resp is not None
                self.assertEqual(facade_resp.status, 403)

    def test_handle_plugin_http_request_facade_and_catalog(self) -> None:
        # Non-plugin paths pass through (return None) for server.py.
        for core_path in ("/api/beads", "/api/permissions", "/api/updates/status", "/api/pulse/status", "/"):
            self.assertIsNone(pr.handle_plugin_http_request("GET", core_path, router=self.router))

        self.router.register_manifest(
            {
                "id": "local.hue-alerts",
                "name": "Hue Incident Lights",
                "version": "1.2.0",
                "trustTier": "local_trusted",
                "contracts": {"http.plugin_router": "^1.0", "events.schema": "^1.0"},
                "contributes": {
                    "routes": ["/api/plugins/local.hue-alerts/*"],
                    "uiSlots": [
                        {
                            "slot": "header.status",
                            "id": "hue-pill",
                            "mode": "sandboxed-iframe",
                            "entry": "ui/pill.html",
                        }
                    ],
                    "events": ["incident.raised.v1"],
                },
            }
        )
        cat_resp = pr.handle_plugin_http_request("GET", "/api/plugins", router=self.router)
        self.assertIsNotNone(cat_resp)
        assert cat_resp is not None
        self.assertEqual(cat_resp.status, 200)
        cat = json.loads(cat_resp.body_bytes())
        self.assertEqual(cat["schema"], pr.PLUGIN_CATALOG_SCHEMA)
        self.assertEqual(cat["eventsSchema"], pr.EVENTS_SCHEMA_VERSION)
        self.assertEqual(len(cat["plugins"]), 1)
        self.assertEqual(cat["plugins"][0]["id"], "local.hue-alerts")
        self.assertEqual(cat["slots"][0]["slot"], "header.status")

        # Catalog endpoint is read-only.
        post_cat = pr.handle_plugin_http_request("POST", "/api/plugins", router=self.router)
        self.assertIsNotNone(post_cat)
        assert post_cat is not None
        self.assertEqual(post_cat.status, 405)

    def test_sse_route_and_handler_fault_isolation(self) -> None:
        ev = pr.PluginEvent(
            source="pulse",
            event="pulse.tick.v1",
            payload={"phase": "sprint"},
        )
        self.router.register_route(
            "local.sse-demo",
            "GET",
            "/api/plugins/local.sse-demo/events",
            lambda req: [ev],
            is_sse=True,
        )
        self.router.register_route(
            "local.sse-demo",
            "GET",
            "/api/plugins/local.sse-demo/boom",
            lambda req: (_ for _ in ()).throw(RuntimeError("secret stack detail")),
        )

        sse_resp = self.router.dispatch("GET", "/api/plugins/local.sse-demo/events")
        self.assertEqual(sse_resp.status, 200)
        self.assertTrue(sse_resp.is_sse)
        self.assertIn("text/event-stream", sse_resp.response_headers()["Content-Type"])
        sse_text = sse_resp.body_bytes().decode("utf-8")
        self.assertIn("event: pulse.tick.v1", sse_text)
        self.assertIn('"schema":"events.schema.v1"', sse_text)

        err_resp = self.router.dispatch("GET", "/api/plugins/local.sse-demo/boom")
        self.assertEqual(err_resp.status, 500)
        err_body = err_resp.body_bytes().decode("utf-8")
        self.assertNotIn("secret stack detail", err_body)
        self.assertIn("RuntimeError", err_body)


class TestPluginEventBus(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = pr.PluginEventBus(default_max_queue_size=4, async_dispatch=True)

    def tearDown(self) -> None:
        self.bus.close()

    def test_all_five_v1_sources_and_envelope_validation(self) -> None:
        expected = {"beads_store", "projects", "pulse", "visual_inbox", "scheduler"}
        self.assertEqual(set(pr.CORE_EVENT_SOURCES), expected)
        for src in sorted(expected):
            ev = self.bus.publish(source=src, event=f"{src}.updated.v1", payload={"ok": True})
            self.assertEqual(ev.schema, "events.schema.v1")
            self.assertTrue(ev.ts_utc.endswith("Z"))
            self.assertEqual(ev.source, src)

        with self.assertRaises(pr.PluginEventError):
            self.bus.publish(source="unknown_source", event="x.y", payload={})

        with self.assertRaises(pr.PluginEventError):
            self.bus.subscribe("local.bad", sources=["not_a_core_source"])

        with self.assertRaises(pr.PluginEventError):
            pr.validate_event_envelope({"schema": "events.schema.v99", "event": "a", "ts_utc": "2026-01-01T00:00:00Z", "source": "pulse", "payload": {}})

    def test_deep_immutability_prevents_cross_subscriber_and_core_mutation(self) -> None:
        original = {"title": "hello", "nested": {"tags": ["alpha", "beta"]}}
        sub_a = self.bus.subscribe("local.sub-a", events=["beads.*"], sources=["beads_store"])
        sub_b = self.bus.subscribe("local.sub-b", events=["beads.*"], sources=["beads_store"])

        self.bus.publish(source="beads_store", event="beads.updated.v1", payload=original)
        # Mutating caller's original dict after publish cannot affect delivered events.
        original["title"] = "mutated-by-caller"
        original["nested"]["tags"].append("gamma")

        events_a = self.bus.drain(sub_a)
        events_b = self.bus.drain(sub_b)
        self.assertEqual(len(events_a), 1)
        self.assertEqual(len(events_b), 1)

        ev_a = events_a[0]
        ev_b = events_b[0]
        self.assertIsInstance(ev_a.payload, types.MappingProxyType)
        self.assertIsInstance(ev_a.payload["nested"], types.MappingProxyType)
        self.assertIsInstance(ev_a.payload["nested"]["tags"], tuple)
        self.assertEqual(ev_a.payload["title"], "hello")
        self.assertEqual(ev_a.payload["nested"]["tags"], ("alpha", "beta"))

        with self.assertRaises(TypeError):
            ev_a.payload["title"] = "hacked"  # type: ignore[index]
        with self.assertRaises(TypeError):
            ev_a.payload["nested"]["tags"] = ("evil",)  # type: ignore[index]
        with self.assertRaises(AttributeError):
            ev_a.payload["nested"]["tags"].append("evil")  # type: ignore[attr-defined]

        # Subscriber B remains untouched.
        self.assertEqual(ev_b.payload["title"], "hello")
        self.assertEqual(ev_b.payload["nested"]["tags"], ("alpha", "beta"))

    def test_source_and_event_filtering_plus_bounded_queue(self) -> None:
        sub_pulse = self.bus.subscribe(
            "local.pulse-only",
            events=["pulse.wind_down.*"],
            sources=["pulse"],
            max_queue_size=2,
        )
        self.bus.publish(source="beads_store", event="pulse.wind_down.fake", payload={})
        self.bus.publish(source="pulse", event="pulse.tick.v1", payload={})
        for i in range(4):
            self.bus.publish(source="pulse", event="pulse.wind_down.v1", payload={"seq": i})

        got = self.bus.drain(sub_pulse)
        self.assertEqual([e.payload["seq"] for e in got], [2, 3])
        st = self.bus.stats(sub_pulse)
        self.assertEqual(st["dropped"], 2)

    def test_fault_isolation_and_non_blocking_slow_subscriber(self) -> None:
        good_events: list[pr.PluginEvent] = []
        good_done = threading.Event()
        slow_entered = threading.Event()
        slow_release = threading.Event()

        def broken_cb(ev: pr.PluginEvent) -> None:
            raise ValueError("boom in subscriber")

        def slow_cb(ev: pr.PluginEvent) -> None:
            slow_entered.set()
            slow_release.wait(timeout=2.0)

        def good_cb(ev: pr.PluginEvent) -> None:
            good_events.append(ev)
            good_done.set()

        sub_bad = self.bus.subscribe("local.bad-sub", events=["scheduler.*"], callback=broken_cb)
        self.bus.subscribe("local.slow-sub", events=["scheduler.*"], callback=slow_cb)
        self.bus.subscribe("local.good-sub", events=["scheduler.*"], callback=good_cb)

        t0 = time.monotonic()
        self.bus.publish(source="scheduler", event="scheduler.fired.v1", payload={"job": "heartbeat"})
        elapsed = time.monotonic() - t0
        # Core publish MUST return immediately without waiting for slow_cb.
        self.assertLess(elapsed, 0.25)

        self.assertTrue(slow_entered.wait(timeout=1.0))
        self.assertTrue(good_done.wait(timeout=1.0))
        self.assertEqual(len(good_events), 1)
        self.assertEqual(good_events[0].payload["job"], "heartbeat")

        slow_release.set()
        self.assertTrue(self.bus.flush(timeout=2.0))
        bad_stats = self.bus.stats(sub_bad)
        self.assertEqual(bad_stats["errors"], 1)
        self.assertIn("ValueError", bad_stats["last_error"])


class TestPluginSlotsHygieneAndRuntime(unittest.TestCase):
    def test_file_hygiene_utf8_no_bom_lf(self) -> None:
        for path in (PLUGIN_ROUTER_PY, PLUGIN_SLOTS_JS, pathlib.Path(__file__)):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {path}")
            raw.decode("utf-8")

    def test_static_sandbox_and_csp_invariants(self) -> None:
        js_src = PLUGIN_SLOTS_JS.read_text(encoding="utf-8")
        # Must strictly forbid allow-same-origin in sandbox attribute.
        self.assertIn('const IFRAME_SANDBOX = "allow-scripts";', js_src)
        code_without_comments = "\n".join(
            line for line in js_src.splitlines() if not line.strip().startswith("*") and not line.strip().startswith("//")
        )
        self.assertNotIn("allow-same-origin", code_without_comments)
        self.assertIn("default-src 'none'", js_src)
        self.assertIn("img-src data: blob:", js_src)
        for token in (
            "--bg",
            "--surface",
            "--surface-2",
            "--border",
            "--text",
            "--muted",
            "--accent",
            "--ok",
            "--warn",
            "--danger",
        ):
            self.assertIn(token, js_src)

    def test_js_syntax_and_runtime_invariants_in_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")

        chk = subprocess.run(
            [node, "--check", str(PLUGIN_SLOTS_JS)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr or chk.stdout)

        script = r"""
const assert = require("assert");
const ps = require(process.argv[2]);

(async () => {
  // 1. v1 slot validation & v2 rejection
  assert.deepStrictEqual(ps.V1_SLOTS, [
    "nav.primary",
    "inbox.card.<mime>",
    "bead.detail.tab",
    "header.status",
    "settings.section",
  ]);
  assert.strictEqual(ps.isSupportedSlot("nav.primary"), true);
  assert.strictEqual(ps.isSupportedSlot("inbox.card.application/pdf"), true);
  assert.strictEqual(ps.isSupportedSlot("inbox.card.markdown"), true);
  assert.strictEqual(ps.isSupportedSlot("bead.detail.tab"), true);
  assert.strictEqual(ps.isSupportedSlot("header.status"), true);
  assert.strictEqual(ps.isSupportedSlot("settings.section"), true);
  assert.strictEqual(ps.isSupportedSlot("thread.card"), false);
  assert.strictEqual(ps.isSupportedSlot("inbox.card..evil"), false);

  const reg = ps.createSlotRegistry();
  assert.strictEqual(reg.register({ pluginId: "local.v2test", slot: "thread.card" }).ok, false);
  assert.strictEqual(reg.register({ pluginId: "local.a", slot: "inbox.card.html", priority: 10 }).ok, true);
  assert.strictEqual(reg.register({ pluginId: "local.b", slot: "inbox.card.html", priority: 20 }).ok, true);
  const clash = reg.resolveSlot("inbox.card.html");
  assert.strictEqual(clash.status, "conflict");
  assert.strictEqual(clash.winner, null);
  assert.strictEqual(clash.quarantined.length, 2);

  reg.setSlotBinding("inbox.card.html", "local.b");
  const bound = reg.resolveSlot("inbox.card.html");
  assert.strictEqual(bound.status, "bound");
  assert.strictEqual(bound.winner.pluginId, "local.b");
  assert.strictEqual(bound.quarantined.length, 1);

  // 2. Sandboxed srcdoc invariants (CSP + theme vars + no allow-same-origin)
  const srcdoc = ps.buildSandboxedSrcdoc("<div id='ok'>Hi</div>", {
    theme: "light",
    tokens: { "--accent": "#123456" },
  });
  assert.ok(srcdoc.includes('data-theme="light"'));
  assert.ok(srcdoc.includes("default-src &#39;none&#39;") || srcdoc.includes("default-src 'none'"));
  assert.ok(srcdoc.includes("--accent: #123456;"));
  assert.ok(srcdoc.includes("--bg:"));
  assert.ok(srcdoc.includes("--surface:"));
  assert.ok(srcdoc.includes("--surface-2:"));
  assert.ok(srcdoc.includes("--border:"));
  assert.ok(srcdoc.includes("--text:"));
  assert.ok(srcdoc.includes("--muted:"));
  assert.ok(srcdoc.includes("--ok:"));
  assert.ok(srcdoc.includes("--warn:"));
  assert.ok(srcdoc.includes("--danger:"));
  assert.ok(srcdoc.includes("window.WolfeDenBridge"));
  assert.strictEqual(srcdoc.includes("allow-same-origin"), false);

  // 3. L0 declarative theme validation + WCAG contrast check
  const badTheme = ps.validateThemeOverride({
    "--bg": "#000000",
    "--text": "#050505",
    "--evil-prop": "url(https://evil.test/x)",
    "--accent": "red; background:url(https://x)",
  });
  assert.strictEqual(badTheme.ok, false);
  assert.strictEqual(badTheme.rejected.length, 2);
  assert.ok(badTheme.contrastIssues.length >= 1);

  const goodTheme = ps.validateThemeOverride({
    "--bg": "#111111",
    "--surface": "#1c1c1c",
    "--text": "#f5f5f5",
    "--muted": "#b8b8b8",
    "--accent": "#e89c52",
  });
  assert.strictEqual(goodTheme.ok, true);
  assert.strictEqual(goodTheme.rejected.length, 0);
  assert.strictEqual(goodTheme.contrastIssues.length, 0);

  // 4. ui.bridge@1 path fencing, source validation, capabilities & live theme sync
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "/api/plugins/local.hue/lights").ok, true);
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "/api/plugins/local.other/lights").ok, false);
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "/api/beads").ok, false);
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "/api/permissions").ok, false);
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "/api/updates/tx/1").ok, false);
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "/api/pulse/status").ok, false);
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "/api/plugins/local.hue/../local.other/x").ok, false);
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "/api/plugins/local.hue/%2e%2e/beads").ok, false);
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "https://evil.example/api/plugins/local.hue/x").ok, false);
  assert.strictEqual(ps.validateScopedPluginApiPath("local.hue", "//evil.example/x").ok, false);

  const replies = [];
  const fetchedCalls = [];
  const fakeWin = { postMessage: (msg) => replies.push(msg) };
  const fakeIframe = { contentWindow: fakeWin, style: {} };
  const bridge = ps.createBridgeHost({
    getTheme: () => ({ theme: "dark", tokens: ps.DEFAULT_THEME_TOKENS.dark }),
    fetchImpl: async (url, init) => {
      fetchedCalls.push({ url, init });
      return { status: 200, ok: true, text: async () => JSON.stringify({ room: "office" }) };
    },
  });
  bridge.registerIframe(fakeIframe, "local.hue", ["resize", "theme.read", "api.fetch"]);

  // Unknown source rejected
  const unk = await bridge.handleMessage({
    source: { postMessage: () => {} },
    data: { jsonrpc: "2.0", protocol: "ui.bridge.v1", id: "1", method: "theme.read" },
  });
  assert.strictEqual(unk.handled, false);

  // Scoped fetch allowed & forbidden headers stripped
  const okFetch = await bridge.handleMessage({
    source: fakeWin,
    data: {
      jsonrpc: "2.0",
      protocol: "ui.bridge.v1",
      id: "2",
      method: "api.fetch",
      params: {
        path: "/api/plugins/local.hue/rooms",
        headers: { "X-WolfeDen-Human-Token": "spoof", "Authorization": "Bearer x", "X-Custom": "1" },
      },
    },
  });
  assert.strictEqual(okFetch.ok, true);
  assert.strictEqual(fetchedCalls.length, 1);
  assert.strictEqual(fetchedCalls[0].init.headers["x-wolfeden-human-token"], undefined);
  assert.strictEqual(fetchedCalls[0].init.headers["authorization"], undefined);
  assert.strictEqual(fetchedCalls[0].init.headers["x-custom"], "1");

  // Core URL blocked via bridge
  const blockedFetch = await bridge.handleMessage({
    source: fakeWin,
    data: {
      jsonrpc: "2.0",
      protocol: "ui.bridge.v1",
      id: "3",
      method: "api.fetch",
      params: { path: "/api/beads" },
    },
  });
  assert.strictEqual(blockedFetch.ok, false);
  assert.strictEqual(blockedFetch.error.code, -32002);
  assert.strictEqual(fetchedCalls.length, 1);

  // Capability denied (toast not granted)
  const deniedToast = await bridge.handleMessage({
    source: fakeWin,
    data: {
      jsonrpc: "2.0",
      protocol: "ui.bridge.v1",
      id: "4",
      method: "toast",
      params: { message: "hi" },
    },
  });
  assert.strictEqual(deniedToast.ok, false);
  assert.strictEqual(deniedToast.error.code, -32001);

  // Resize clamped
  const resized = await bridge.handleMessage({
    source: fakeWin,
    data: {
      jsonrpc: "2.0",
      protocol: "ui.bridge.v1",
      id: "5",
      method: "resize",
      params: { height: 99999 },
    },
  });
  assert.strictEqual(resized.ok, true);
  assert.strictEqual(fakeIframe.style.height, "4000px");

  // Live theme toggle broadcast
  const note = bridge.broadcastTheme("light", ps.DEFAULT_THEME_TOKENS.light);
  assert.strictEqual(note.method, "theme.changed");
  assert.strictEqual(replies[replies.length - 1].params.theme, "light");

  // 5. Schema-driven settings.section masks $secret fields and never echoes secret values
  const schema = {
    title: "Hue Settings",
    required: ["bridge_ip"],
    properties: {
      bridge_ip: { type: "string", title: "Bridge IP" },
      api_key: { type: "string", title: "Bridge API Key", "x-secret": true },
      raw_secret: { type: "string", title: "Raw Token", format: "secret" },
      enabled: { type: "boolean", title: "Enabled" },
      mode: { type: "string", title: "Mode", enum: ["calm", "alert"] },
    },
  };
  const cfg = {
    bridge_ip: "192.168.1.10",
    api_key: { "$secret": "wolfepack.plugin.local.hue.bridge_key" },
    raw_secret: "SUPER_SECRET_SHOULD_NEVER_APPEAR",
    enabled: true,
    mode: "alert",
  };
  const model = ps.buildSettingsFormModel("local.hue", schema, cfg);
  const apiField = model.fields.find((f) => f.key === "api_key");
  const rawField = model.fields.find((f) => f.key === "raw_secret");
  assert.strictEqual(apiField.isSecret, true);
  assert.strictEqual(apiField.inputType, "password");
  assert.strictEqual(apiField.value, "");
  assert.strictEqual(apiField.secretRef, "wolfepack.plugin.local.hue.bridge_key");
  assert.strictEqual(apiField.hasStoredSecret, true);
  assert.strictEqual(rawField.value, "");

  const html = ps.renderSettingsSectionHtml("local.hue", schema, cfg);
  assert.ok(html.includes('type="password"'));
  assert.ok(html.includes('data-secret-field="true"'));
  assert.ok(html.includes('data-tier3-vault="true"'));
  assert.ok(html.includes("var(--surface)"));
  assert.strictEqual(html.includes("SUPER_SECRET_SHOULD_NEVER_APPEAR"), false);

  console.log("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            runner = pathlib.Path(tmpdir) / "run_plugin_slots_test.js"
            runner.write_text(script, encoding="utf-8")
            proc = subprocess.run(
                [node, str(runner), str(PLUGIN_SLOTS_JS)],
                capture_output=True,
                text=True,
                timeout=15,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
