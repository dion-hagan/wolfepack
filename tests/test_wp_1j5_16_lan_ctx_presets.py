"""Tests for wp-1j5.16: LAN Compute context-size presets, per-slot readout, tooltip & drift hint."""

from __future__ import annotations

import http.server
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox, launch_chromium_hermetic  # noqa: E402

import remote_node_registry as reg  # noqa: E402
import remote_nodes_routes as routes  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False


class _FakeHandler:
    """Minimal fake BaseHTTPRequestHandler for direct route testing."""

    def __init__(self, body: dict[str, Any] | None = None, *, caller: dict[str, Any] | None = None):
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.rfile = io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw))} if body is not None else {}
        self.caller = caller if caller is not None else {"kind": "human"}
        self.status: int | None = None
        self.payload: dict[str, Any] | None = None
        self.drained = False

    def _drain_unread_body(self) -> None:
        self.drained = True

    def _read_json_body(self, max_bytes: int = 16_384) -> dict[str, Any]:
        raw = self.rfile.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError("body too large")
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        self.status = code
        self.payload = payload

    def _require_authenticated_caller(self):
        if self.caller is None:
            self._json(401, {"error": "auth required"})
            return None
        return self.caller

    def _require_human_caller(self, *, agent_code="human_approval_required", agent_msg="", drain_body=False):
        if drain_body:
            self._drain_unread_body()
        if self.caller is None:
            self._json(401, {"error": "human auth required"})
            return None
        if self.caller.get("kind") != "human":
            self._json(403, {"error": agent_msg or "human only", "code": agent_code})
            return None
        return self.caller


class TestLANContextPresetsAPI(unittest.TestCase):
    """Test backend API for context presets and /props probe."""

    def setUp(self) -> None:
        self._sandbox = install_test_sandbox()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.registry_path = pathlib.Path(self._tmpdir.name) / "remote-nodes.json"
        self.router = reg.RemoteNodeRouter(registry_path=self.registry_path, load_from_disk=False)
        self.environ: dict[str, str] = {"WOLFEPACK_LAN_M4_TOKEN": "super-secret-lan-token-12345"}
        self.srv = types.SimpleNamespace(
            DEMO_MODE=False,
            _remote_nodes_router=self.router,
            _remote_nodes_environ=self.environ,
            _remote_node_probe_transport=None,
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _call_get(self, path="/api/remote-nodes", caller=None):
        h = _FakeHandler(caller=caller if caller is not None else {"kind": "human"})
        handled = routes.handle_get_remote_nodes(h, path, path.strip("/").split("/"), {}, srv=self.srv)
        return handled, h

    def _call_post(self, path: str, body: dict[str, Any] | None = None, caller=None):
        h = _FakeHandler(body, caller=caller if caller is not None else {"kind": "human"})
        handled = routes.handle_post_remote_nodes(h, path, path.strip("/").split("/"), {}, srv=self.srv)
        return handled, h

    def _call_patch(self, path: str, body: dict[str, Any] | None = None, caller=None):
        h = _FakeHandler(body, caller=caller if caller is not None else {"kind": "human"})
        handled = routes.handle_patch_remote_nodes(h, path, path.strip("/").split("/"), srv=self.srv)
        return handled, h

    def test_context_presets_exposed_in_get(self) -> None:
        """GET /api/remote-nodes exposes context_presets with 32K..256K."""
        handled, h = self._call_get()
        self.assertTrue(handled)
        self.assertEqual(h.status, 200)
        self.assertIn("context_presets", h.payload)
        presets = h.payload["context_presets"]
        self.assertIsInstance(presets, list)
        self.assertEqual(len(presets), 6)

        # Verify all expected preset values
        values = [p["value"] for p in presets]
        self.assertIn(32768, values)
        self.assertIn(65536, values)
        self.assertIn(98304, values)
        self.assertIn(131072, values)
        self.assertIn(196608, values)
        self.assertIn(262144, values)

        # Verify per_slot_2 math (total // 2)
        for p in presets:
            self.assertEqual(p["per_slot_2"], p["value"] // 2)
            self.assertIn("label", p)
            self.assertIn("short_label", p)
            self.assertIn("hint", p)

    def test_patch_persists_preset_context_length(self) -> None:
        """PATCH /api/remote-nodes/<id> persists preset context_length."""
        # Create node
        self._call_post("/api/remote-nodes", {
            "node_id": "m4-test",
            "label": "Test M4",
            "base_url": "http://192.168.1.100:8086",
            "max_slots": 2,
            "context_length": 65536,
        })

        # Patch to 128K preset
        handled, h = self._call_patch("/api/remote-nodes/m4-test", {"context_length": 131072})
        self.assertEqual(h.status, 200, h.payload)
        self.assertEqual(h.payload["node"]["context_length"], 131072)
        self.assertEqual(h.payload["node"]["context_ceiling"], 131072)

    def test_patch_persists_custom_context_length(self) -> None:
        """PATCH /api/remote-nodes/<id> persists custom (non-preset) context_length."""
        # Create node
        self._call_post("/api/remote-nodes", {
            "node_id": "m4-custom",
            "label": "Test M4 Custom",
            "base_url": "http://192.168.1.101:8086",
            "max_slots": 1,
            "context_length": 65536,
        })

        # Patch to custom 100K
        handled, h = self._call_patch("/api/remote-nodes/m4-custom", {"context_length": 100000})
        self.assertEqual(h.status, 200, h.payload)
        self.assertEqual(h.payload["node"]["context_length"], 100000)

    def test_probe_parses_props_n_ctx(self) -> None:
        """probe_lan_endpoint parses the real llama.cpp /props contract.

        Probed against the Apple M4 Pro llama-server (-c 65536 -np 2):
        default_generation_settings.n_ctx=32768 is ALREADY the per-slot context
        (65536 / 2 slots) and total_slots=2 -> live total 65536, per-slot 32768.
        """
        def mock_transport(method, url, headers, body, timeout):
            if "/props" in url:
                props_data = {
                    "default_generation_settings": {"n_ctx": 32768},
                    "total_slots": 2,
                }
                return 200, {}, json.dumps(props_data).encode("utf-8")
            elif "/health" in url:
                return 200, {}, b"{}"
            elif "/v1/models" in url:
                return 200, {}, json.dumps({"data": [{"id": "test-model"}]}).encode("utf-8")
            return 404, {}, b""

        result = routes.probe_lan_endpoint(
            "http://192.168.1.100:8086",
            max_slots=2,
            environ=self.environ,
            transport=mock_transport,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["live_context_length"], 65536)  # 32768 per-slot * 2 slots
        self.assertEqual(result["live_total_slots"], 2)
        self.assertEqual(result["live_per_slot_ctx"], 32768)  # n_ctx is already per-slot

    def test_probe_live_ctx_drift_mismatch_saved_presets(self) -> None:
        """Drift contract: the UI compares live_context_length against the saved value.

        With the real -c 65536 -np 2 /props payload the live total is 65536:
        equal to a saved 64K preset (zero false-positive drift banner) and
        different from saved 96K/128K presets (genuine drift -> banner shown).
        """
        def mock_transport(method, url, headers, body, timeout):
            if "/props" in url:
                props_data = {
                    "default_generation_settings": {"n_ctx": 32768},
                    "total_slots": 2,
                }
                return 200, {}, json.dumps(props_data).encode("utf-8")
            elif "/health" in url:
                return 200, {}, b"{}"
            elif "/v1/models" in url:
                return 200, {}, json.dumps({"data": [{"id": "test-model"}]}).encode("utf-8")
            return 404, {}, b""

        result = routes.probe_lan_endpoint(
            "http://192.168.1.100:8086",
            max_slots=2,
            environ=self.environ,
            transport=mock_transport,
        )
        live = result["live_context_length"]
        self.assertEqual(live, 65536)
        # Saved 64K matches the live total -> no drift banner.
        self.assertEqual(live, 65536)
        # Saved 96K / 128K presets differ -> drift banner is correct here.
        for saved in (98304, 131072):
            self.assertNotEqual(live, saved)

    def test_probe_handles_props_404_non_fatal(self) -> None:
        """probe_lan_endpoint handles /props 404 without failing the probe."""
        def mock_transport(method, url, headers, body, timeout):
            if "/props" in url:
                return 404, {}, b"Not Found"
            elif "/health" in url:
                return 200, {}, b"{}"
            elif "/v1/models" in url:
                return 200, {}, json.dumps({"data": [{"id": "test-model"}]}).encode("utf-8")
            return 404, {}, b""

        result = routes.probe_lan_endpoint(
            "http://192.168.1.100:8086",
            max_slots=2,
            environ=self.environ,
            transport=mock_transport,
        )
        # Probe should still succeed
        self.assertTrue(result["ok"])
        self.assertIsNone(result["live_context_length"])
        self.assertIsNone(result["live_total_slots"])

    def test_probe_handles_props_timeout_non_fatal(self) -> None:
        """probe_lan_endpoint handles /props timeout without failing the probe."""
        def mock_transport(method, url, headers, body, timeout):
            if "/props" in url:
                raise TimeoutError("connection timeout")
            elif "/health" in url:
                return 200, {}, b"{}"
            elif "/v1/models" in url:
                return 200, {}, json.dumps({"data": [{"id": "test-model"}]}).encode("utf-8")
            return 404, {}, b""

        result = routes.probe_lan_endpoint(
            "http://192.168.1.100:8086",
            max_slots=2,
            environ=self.environ,
            transport=mock_transport,
        )
        # Probe should still succeed
        self.assertTrue(result["ok"])
        self.assertIsNone(result["live_context_length"])

    def test_probe_redacts_bearer_token_in_props_errors(self) -> None:
        """probe_lan_endpoint redacts bearer tokens in /props error messages."""
        def mock_transport(method, url, headers, body, timeout):
            if "/props" in url:
                # Simulate an error that might echo the token
                raise Exception("auth failed for Bearer super-secret-lan-token-12345")
            elif "/health" in url:
                return 200, {}, b"{}"
            elif "/v1/models" in url:
                return 200, {}, json.dumps({"data": [{"id": "test-model"}]}).encode("utf-8")
            return 404, {}, b""

        result = routes.probe_lan_endpoint(
            "http://192.168.1.100:8086",
            auth_token_env="WOLFEPACK_LAN_M4_TOKEN",
            max_slots=2,
            environ=self.environ,
            transport=mock_transport,
        )
        # Probe should still succeed (props error is non-fatal)
        self.assertTrue(result["ok"])
        # Error message should not contain the raw token
        if result.get("error"):
            self.assertNotIn("super-secret-lan-token-12345", result["error"])

    def test_extract_props_handles_nested_and_top_level(self) -> None:
        """_extract_props handles nested default_generation_settings.n_ctx (per-slot)
        and top-level n_ctx (total)."""
        # Nested format (real llama.cpp /props): n_ctx is ALREADY per-slot,
        # so the live total is n_ctx * total_slots.
        nested = json.dumps({
            "default_generation_settings": {"n_ctx": 131072},
            "total_slots": 2,
        }).encode("utf-8")
        ctx, slots, per_slot = routes._extract_props(nested, node_max_slots=2)
        self.assertEqual(ctx, 262144)  # 131072 per-slot * 2 slots
        self.assertEqual(slots, 2)
        self.assertEqual(per_slot, 131072)

        # Top-level format (fallback): n_ctx here is the TOTAL context.
        top_level = json.dumps({"n_ctx": 98304, "n_parallel": 1}).encode("utf-8")
        ctx, slots, per_slot = routes._extract_props(top_level, node_max_slots=1)
        self.assertEqual(ctx, 98304)
        self.assertEqual(slots, 1)
        self.assertEqual(per_slot, 98304)

    def test_extract_props_uses_node_max_slots_fallback(self) -> None:
        """Nested per-slot n_ctx without total_slots multiplies by node_max_slots;
        a top-level n_ctx (no default_generation_settings) is treated as the total."""
        # Nested per-slot n_ctx, no total_slots -> total = n_ctx * node_max_slots
        nested = json.dumps({"default_generation_settings": {"n_ctx": 32768}}).encode("utf-8")
        ctx, slots, per_slot = routes._extract_props(nested, node_max_slots=2)
        self.assertEqual(ctx, 65536)
        self.assertIsNone(slots)
        self.assertEqual(per_slot, 32768)

        # Top-level n_ctx only -> treated as TOTAL; per-slot divides by node_max_slots
        props = json.dumps({"n_ctx": 65536}).encode("utf-8")
        ctx, slots, per_slot = routes._extract_props(props, node_max_slots=2)
        self.assertEqual(ctx, 65536)
        self.assertIsNone(slots)
        self.assertEqual(per_slot, 32768)  # 65536 // 2


def _lan_ui_skeleton_html() -> str:
    """Minimal Settings skeleton for the hermetic UI harness (mirrors
    tests/test_wp_1j5_12_lan_compute_ui_api.py). lan-compute-nodes.js mounts
    #sec-lan-compute-nodes right before #sec-lan-hub inside it."""
    return (
        "<!doctype html><html data-theme='dark'><head>"
        "<link rel='stylesheet' href='/css/themes.css'>"
        "<link rel='stylesheet' href='/css/lan-compute-nodes.css'>"
        "</head><body>"
        "<div id='beadsFleetStrip'><div class='fleet-strip-metrics'></div></div>"
        "<div id='usageFleetPanel'><div><span id='usageFleetStatusPill'>ok</span></div></div>"
        "<div id='settingsView'><div class='settings-inner'>"
        "<nav id='settingsNav'><button data-settings-jump='sec-lan-hub'>LAN Hub</button></nav>"
        "<div id='sec-lan-hub' class='settings-card'></div>"
        "</div></div>"
        "<script src='/js/lan-compute-nodes.js'></script>"
        "</body></html>"
    )


def _start_mock_lan_ui_server(nodes_store: list[dict[str, Any]]):
    """Serve the REAL lan-compute-nodes CSS/JS over a minimal Settings skeleton
    with a mocked /api/remote-nodes API. Hermetic: never touches the live
    :4100 WolfeDen server or its state.

    The mocked probe endpoint runs the real routes._extract_props over the real
    Apple M4 Pro llama-server /props contract (n_ctx=32768 per-slot,
    total_slots=2 -> live total 65536), so the UI drift banner sees exactly
    what a live node reports. Returns (httpd, base_url); the caller shuts both
    down in tearDownClass.
    """
    themes_css = (WOLFEDEN_DIR / "css" / "themes.css").read_text(encoding="utf-8")
    lan_css = (WOLFEDEN_DIR / "css" / "lan-compute-nodes.css").read_text(encoding="utf-8")
    lan_js = (WOLFEDEN_DIR / "js" / "lan-compute-nodes.js").read_text(encoding="utf-8")

    class MockLANUIHandler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, ctype: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/":
                self._send(200, "text/html; charset=utf-8", _lan_ui_skeleton_html().encode("utf-8"))
            elif self.path == "/css/themes.css":
                self._send(200, "text/css; charset=utf-8", themes_css.encode("utf-8"))
            elif self.path == "/css/lan-compute-nodes.css":
                self._send(200, "text/css; charset=utf-8", lan_css.encode("utf-8"))
            elif self.path == "/js/lan-compute-nodes.js":
                self._send(200, "application/javascript; charset=utf-8", lan_js.encode("utf-8"))
            elif self.path == "/api/remote-nodes":
                payload = {
                    "ok": True,
                    "demo_mode": False,
                    "rented_gpu_spend_locked": True,
                    "default_profile": routes.DEFAULT_M4_PROFILE,
                    "context_presets": routes.CONTEXT_PRESETS,
                    "nodes": nodes_store,
                }
                self._send(200, "application/json", json.dumps(payload).encode("utf-8"))
            else:
                self._send(404, "application/json", b"{}")

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/api/remote-nodes":
                node = {
                    "node_id": str(body.get("node_id") or "m4-mock"),
                    "label": body.get("label", "Apple M4 Pro · 48 GB"),
                    "node_kind": "lan_compute",
                    "node_class": "lan_compute",
                    "base_url": body.get("base_url", "http://192.168.1.50:8086"),
                    "engine": body.get("engine", "llama-cpp"),
                    "max_slots": body.get("max_slots", 2),
                    "context_length": body.get("context_length", 65536),
                    "auth_token_env": body.get("auth_token_env", "WOLFEPACK_LAN_M4_TOKEN"),
                    "token_env_present": True,
                    "enabled": True,
                    "spend_locked": False,
                }
                nodes_store[:] = [n for n in nodes_store if n.get("node_id") != node["node_id"]]
                nodes_store.append(node)
                self._send(200, "application/json", json.dumps({"ok": True, "node": node}).encode("utf-8"))
            elif self.path.endswith("/probe"):
                # Real llama.cpp /props contract from the live M4 Pro probe
                # (-c 65536 -np 2): n_ctx=32768 is per-slot, total_slots=2.
                props_body = json.dumps({
                    "default_generation_settings": {"n_ctx": 32768},
                    "total_slots": 2,
                }).encode("utf-8")
                live_ctx, live_slots, live_per = routes._extract_props(props_body, node_max_slots=2)
                payload = {
                    "ok": True,
                    "reachable": True,
                    "latency_ms": 14.2,
                    "slots": live_slots,
                    "models": ["qwen4-35b-a3b-q4"],
                    "live_context_length": live_ctx,
                    "live_total_slots": live_slots,
                    "live_per_slot_ctx": live_per,
                    "token_env_name": "WOLFEPACK_LAN_M4_TOKEN",
                    "token_env_present": True,
                }
                self._send(200, "application/json", json.dumps(payload).encode("utf-8"))
            else:
                self._send(404, "application/json", b"{}")

        def log_message(self, format, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockLANUIHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


@unittest.skipUnless(HAS_PLAYWRIGHT, "Playwright not available")
class TestLANContextPresetsUI(unittest.TestCase):
    """Test UI for context presets, per-slot readout, tooltip & drift hint (Playwright).

    Runs hermetically against a local mock server (never the live :4100
    WolfeDen): the real js/lan-compute-nodes.js + css served over a minimal
    Settings skeleton with a mocked /api/remote-nodes API.
    """

    @classmethod
    def setUpClass(cls) -> None:
        # install_test_sandbox() returns a pathlib.Path that atexit removes;
        # it is NOT a TemporaryDirectory and has no .cleanup().
        cls._sandbox = install_test_sandbox()
        cls._nodes_store: list[dict[str, Any]] = []
        cls._httpd, cls._server_url = _start_mock_lan_ui_server(cls._nodes_store)
        cls._playwright = sync_playwright().start()
        try:
            cls._browser = launch_chromium_hermetic(cls._playwright, headless=True)
        except Exception:
            cls._playwright.stop()
            cls._httpd.shutdown()
            cls._httpd.server_close()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls._browser.close()
        finally:
            cls._playwright.stop()
            cls._httpd.shutdown()
            cls._httpd.server_close()
            # The sandbox Path is removed via atexit by install_test_sandbox();
            # calling .cleanup() on it would raise AttributeError.

    def setUp(self) -> None:
        self.page = self._browser.new_page()
        self.page.set_viewport_size({"width": 1280, "height": 800})

    def tearDown(self) -> None:
        self.page.close()

    def _navigate_to_lan_compute_settings(self) -> None:
        """Open the hermetic mock server and wait until the LAN Compute card is
        mounted AND /api/remote-nodes has populated the preset selector.

        The JS init() renders the card synchronously, then loadNodes() re-renders
        it once the API response arrives; waiting for the populated preset select
        (6 presets + Custom) synchronizes every test past that race.
        """
        self.page.goto(self._server_url, wait_until="load")
        self.page.wait_for_selector("#sec-lan-compute-nodes", state="visible", timeout=10000)
        self.page.wait_for_function(
            "() => { const sel = document.getElementById('lanCtxPresetSel');"
            " return sel && sel.options.length >= 7; }",
            timeout=10000,
        )

    def test_preset_select_visible_with_all_options(self) -> None:
        """Preset select shows all 6 presets + Custom option."""
        self._navigate_to_lan_compute_settings()
        # The add form is always rendered inside the card (no toggle to click).
        preset_sel = self.page.locator("#lanCtxPresetSel")
        options = preset_sel.locator("option")
        count = options.count()
        self.assertGreaterEqual(count, 7)  # 6 presets + Custom

        # Verify preset values
        values = []
        for i in range(count):
            val = options.nth(i).get_attribute("value")
            values.append(val)
        self.assertIn("32768", values)
        self.assertIn("65536", values)
        self.assertIn("262144", values)
        self.assertIn("custom", values)

    def test_custom_input_revealed_when_custom_selected(self) -> None:
        """Custom numeric input appears when Custom preset is selected."""
        self._navigate_to_lan_compute_settings()

        # Select Custom
        self.page.select_option("#lanCtxPresetSel", "custom")
        custom_input = self.page.locator("#lanCtxCustomInput")
        self.assertTrue(custom_input.is_visible())

        # Select a preset
        self.page.select_option("#lanCtxPresetSel", "65536")
        self.assertFalse(custom_input.is_visible())

    def test_per_slot_readout_updates_on_change(self) -> None:
        """Per-slot readout updates when preset or max_slots changes."""
        self._navigate_to_lan_compute_settings()

        # Default: 64K at 2 slots = 32K/slot
        self.page.wait_for_function(
            "() => document.getElementById('lanCtxPerSlotReadout').textContent.includes('32K/slot')",
            timeout=10000,
        )

        # Change to 128K
        self.page.select_option("#lanCtxPresetSel", "131072")
        self.page.wait_for_function(
            "() => document.getElementById('lanCtxPerSlotReadout').textContent.includes('64K/slot')",
            timeout=10000,
        )

        # Change slots to 1
        self.page.fill("input[name='max_slots']", "1")
        self.page.dispatch_event("input[name='max_slots']", "change")
        self.page.wait_for_function(
            "() => document.getElementById('lanCtxPerSlotReadout').textContent.includes('128K/slot')",
            timeout=10000,
        )

    def test_tooltip_opens_on_click_and_closes_on_escape(self) -> None:
        """Tooltip opens on click, closes on Escape."""
        self._navigate_to_lan_compute_settings()

        tooltip_btn = self.page.locator(".lan-ctx-tooltip-btn")
        tooltip = self.page.locator("#lan-ctx-tooltip-popover")

        # Initially hidden
        self.assertEqual(tooltip.get_attribute("aria-hidden"), "true")

        # Click to open
        tooltip_btn.click()
        self.page.wait_for_function(
            "() => document.getElementById('lan-ctx-tooltip-popover').getAttribute('aria-hidden') === 'false'",
            timeout=10000,
        )

        # Press Escape to close (the trigger click leaves focus inside the form)
        self.page.keyboard.press("Escape")
        self.page.wait_for_function(
            "() => document.getElementById('lan-ctx-tooltip-popover').getAttribute('aria-hidden') === 'true'",
            timeout=10000,
        )

    def _create_node_via_mock_api(self, node_id: str, context_length: int) -> None:
        """POST a node to the mock API, reload, and wait for its row."""
        self.page.evaluate(
            """async ([id, ctx]) => {
                const resp = await fetch('/api/remote-nodes', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({
                        node_id: id,
                        label: 'Test ' + id,
                        base_url: 'http://192.168.1.200:8086',
                        max_slots: 2,
                        context_length: ctx
                    })
                });
                return await resp.json();
            }""",
            [node_id, context_length],
        )
        self.page.reload()
        self.page.wait_for_selector(f"[data-node-id='{node_id}']", timeout=10000)

    def test_inline_quick_switcher_on_node_row(self) -> None:
        """Saved node rows have inline context preset quick-switcher."""
        self._navigate_to_lan_compute_settings()
        self._create_node_via_mock_api("test-quick-switch", 65536)

        # Check for quick-switcher preselected to the saved 64K preset
        row = self.page.locator("[data-node-id='test-quick-switch']")
        quick_switcher = row.locator(".lan-ctx-quick-switcher")
        self.assertEqual(quick_switcher.count(), 1)
        self.assertEqual(quick_switcher.input_value(), "65536")

    def test_drift_banner_shows_when_live_ctx_differs(self) -> None:
        """Drift banner appears when probe live_context_length differs from saved."""
        self._navigate_to_lan_compute_settings()

        # Saved 96K differs from the mocked live total (65536, from the real
        # -c 65536 -np 2 llama.cpp /props contract) -> banner + restart command.
        self._create_node_via_mock_api("test-drift", 98304)
        self.page.click("[data-node-id='test-drift'] button:has-text('Test / Probe')")
        self.page.wait_for_selector(".lan-ctx-drift-banner", timeout=10000)
        banner = self.page.text_content(".lan-ctx-drift-banner")
        self.assertIn("64K vs saved 96K", banner)
        self.assertIn("restart to apply", banner)
        self.assertIn("--ctx 98304", banner)

        # Zero false positives: a node saved at the live total (64K) probes ok
        # with NO drift banner.
        self._create_node_via_mock_api("test-no-drift", 65536)
        self.page.click("[data-node-id='test-no-drift'] button:has-text('Test / Probe')")
        self.page.wait_for_selector(
            "[data-node-id='test-no-drift'] .lan-probe-result.is-ok", timeout=10000
        )
        row = self.page.locator("[data-node-id='test-no-drift']")
        self.assertEqual(row.locator(".lan-ctx-drift-banner").count(), 0)


class TestLANContextPresetsCSS(unittest.TestCase):
    """Test CSS token purity (zero hardcoded colors)."""

    def test_css_uses_only_theme_tokens(self) -> None:
        """lan-compute-nodes.css uses only var(--...) theme tokens, no hardcoded hex/rgb/rgba."""
        css_path = ROOT / "packages" / "wolfeden" / "css" / "lan-compute-nodes.css"
        self.assertTrue(css_path.is_file())

        css_content = css_path.read_text(encoding="utf-8")

        # Check for hardcoded hex colors (except in comments)
        # Remove comments first
        css_no_comments = re.sub(r"/\*.*?\*/", "", css_content, flags=re.DOTALL)

        # Look for hex colors like #fff, #ffffff, #333
        hex_matches = re.findall(r"#[0-9a-fA-F]{3,8}\b", css_no_comments)
        self.assertEqual(len(hex_matches), 0, f"Found hardcoded hex colors: {hex_matches}")

        # Look for rgb/rgba
        rgb_matches = re.findall(r"\brgba?\s*\(", css_no_comments)
        self.assertEqual(len(rgb_matches), 0, f"Found hardcoded rgb/rgba: {rgb_matches}")

        # Verify var(--...) tokens are used
        var_matches = re.findall(r"var\(--[a-zA-Z0-9-]+\)", css_no_comments)
        self.assertGreater(len(var_matches), 20, "Expected many var(--...) theme tokens")


class TestLANContextPresetsJS(unittest.TestCase):
    """Test JS syntax and innerHTML purity."""

    def test_js_syntax_valid(self) -> None:
        """lan-compute-nodes.js passes node --check."""
        js_path = ROOT / "packages" / "wolfeden" / "js" / "lan-compute-nodes.js"
        self.assertTrue(js_path.is_file())

        result = subprocess.run(
            ["node", "--check", str(js_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, f"node --check failed: {result.stderr}")

    def test_js_zero_innerHTML(self) -> None:
        """lan-compute-nodes.js uses zero innerHTML (createElement/textContent only)."""
        js_path = ROOT / "packages" / "wolfeden" / "js" / "lan-compute-nodes.js"
        self.assertTrue(js_path.is_file())

        js_content = js_path.read_text(encoding="utf-8")

        # Look for innerHTML usage
        innerHTML_matches = re.findall(r"\.innerHTML\s*=", js_content)
        self.assertEqual(len(innerHTML_matches), 0, f"Found innerHTML assignments: {innerHTML_matches}")

        # Verify createElement and textContent are used
        self.assertIn("createElement", js_content)
        self.assertIn("textContent", js_content)


if __name__ == "__main__":
    unittest.main()