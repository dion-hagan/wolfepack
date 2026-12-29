"""Tests for wp-pi2.1: Hardware-neutral Compute Nodes UI, presets, unclamped slots, memory advisory."""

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


class TestHardwareAgnosticSlotsAndPresets(unittest.TestCase):
    """Test backend API for unclamped slots, hardware presets, memory advisory."""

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

    def test_slots_1_to_16_accepted(self) -> None:
        """Slots 1..16 are accepted (wp-pi2.1: cap raised from 2 to 16)."""
        for slots in (1, 2, 4, 8, 16):
            with self.subTest(slots=slots):
                _, h = self._call_post("/api/remote-nodes", {
                    "node_id": f"test-slots-{slots}",
                    "label": f"Test Slots {slots}",
                    "base_url": "http://192.168.1.50:8086",
                    "max_slots": slots,
                })
                self.assertEqual(h.status, 200, f"slots={slots} should be accepted: {h.payload}")
                self.assertEqual(h.payload["node"]["max_slots"], slots)

    def test_slots_0_and_17_rejected(self) -> None:
        """Slots 0 and 17 are rejected."""
        for bad_slots in (0, 17, -1, 100):
            with self.subTest(slots=bad_slots):
                _, h = self._call_post("/api/remote-nodes", {
                    "label": "Bad Slots",
                    "base_url": "http://192.168.1.50:8086",
                    "max_slots": bad_slots,
                })
                self.assertEqual(h.status, 400, f"slots={bad_slots} should be rejected")

    def test_hardware_presets_returned_in_get(self) -> None:
        """GET /api/remote-nodes returns hardware_presets catalog including ollama and lmstudio."""
        handled, h = self._call_get()
        self.assertTrue(handled)
        self.assertEqual(h.status, 200)
        self.assertIn("hardware_presets", h.payload)
        presets = h.payload["hardware_presets"]
        self.assertIsInstance(presets, list)
        self.assertGreaterEqual(len(presets), 8)

        # Verify all expected preset IDs are present
        preset_ids = [p["id"] for p in presets]
        self.assertIn("custom", preset_ids)
        self.assertIn("apple-silicon-48g", preset_ids)
        self.assertIn("apple-silicon-128g", preset_ids)
        self.assertIn("nvidia-24g", preset_ids)
        self.assertIn("nvidia-32g", preset_ids)
        self.assertIn("amd-unified-64g", preset_ids)
        self.assertIn("ollama", preset_ids)
        self.assertIn("lmstudio", preset_ids)

        # Verify ollama preset details
        ollama = next(p for p in presets if p["id"] == "ollama")
        self.assertEqual(ollama["engine"], "ollama")
        self.assertEqual(ollama["port"], 11434)
        self.assertEqual(ollama["max_slots"], 2)

        # Verify lmstudio preset details
        lmstudio = next(p for p in presets if p["id"] == "lmstudio")
        self.assertEqual(lmstudio["engine"], "lmstudio")
        self.assertEqual(lmstudio["port"], 1234)

    def test_all_engines_accepted(self) -> None:
        """All engine values are accepted: llama-cpp, mlx-lm, vllm, basalt, ollama, lmstudio, openai-compat."""
        engines = ["llama-cpp", "mlx-lm", "vllm", "basalt", "ollama", "lmstudio", "openai-compat"]
        for eng in engines:
            with self.subTest(engine=eng):
                _, h = self._call_post("/api/remote-nodes", {
                    "node_id": f"test-engine-{eng}",
                    "label": f"Test {eng}",
                    "base_url": "http://192.168.1.50:8086",
                    "engine": eng,
                })
                self.assertEqual(h.status, 200, f"engine={eng} should be accepted: {h.payload}")
                self.assertEqual(h.payload["node"]["engine"], eng)

    def test_memory_gb_accepted_and_advisory_computed(self) -> None:
        """memory_gb is accepted and memory_advisory is computed in the response."""
        _, h = self._call_post("/api/remote-nodes", {
            "node_id": "test-memory",
            "label": "Test Memory",
            "base_url": "http://192.168.1.50:8086",
            "memory_gb": 48,
            "max_slots": 2,
            "context_length": 65536,
            "engine": "llama-cpp",
        })
        self.assertEqual(h.status, 200)
        node = h.payload["node"]
        self.assertEqual(node["memory_gb"], 48)
        self.assertIn("memory_advisory", node)
        advisory = node["memory_advisory"]
        self.assertIn(advisory["status"], ("healthy", "tight", "swap_risk", "unknown"))
        self.assertIn("message", advisory)
        self.assertIn("per_slot_ctx", advisory)
        self.assertIn("slot_splitting", advisory)

    def test_memory_advisory_scales_across_memory_sizes(self) -> None:
        """memory_advisory scales accurately across 24 GB / 48 GB / 128 GB / unknown."""
        # 24 GB with small context -> healthy
        adv_24 = routes.compute_memory_advisory("llama-cpp", 2, 32768, 24)
        self.assertIn(adv_24["status"], ("healthy", "tight"))

        # 48 GB with moderate context -> healthy
        adv_48 = routes.compute_memory_advisory("llama-cpp", 2, 65536, 48)
        self.assertEqual(adv_48["status"], "healthy")

        # 128 GB with large context -> healthy
        adv_128 = routes.compute_memory_advisory("llama-cpp", 4, 131072, 128)
        self.assertEqual(adv_128["status"], "healthy")

        # Unknown memory -> unknown
        adv_unknown = routes.compute_memory_advisory("llama-cpp", 2, 65536, None)
        self.assertEqual(adv_unknown["status"], "unknown")

    def test_memory_advisory_slot_splitting_vs_paged_kv(self) -> None:
        """memory_advisory distinguishes slot-splitting vs paged-KV engines."""
        # Slot-splitting (llama-cpp): context is shared
        adv_split = routes.compute_memory_advisory("llama-cpp", 4, 131072, 48)
        self.assertTrue(adv_split["slot_splitting"])

        # Paged-KV (basalt): context is independent per slot
        adv_paged = routes.compute_memory_advisory("basalt", 4, 131072, 48)
        self.assertFalse(adv_paged["slot_splitting"])

    def test_backward_compat_m4_pro_48g_and_token(self) -> None:
        """Existing m4-pro-48g node and WOLFEPACK_LAN_M4_TOKEN still work."""
        # Create a node with the legacy profile
        _, h = self._call_post("/api/remote-nodes", {
            "node_id": "m4-pro-48g",
            "label": "Apple M4 Pro · 48 GB",
            "base_url": "http://192.168.1.50:8086",
            "engine": "llama-cpp",
            "max_slots": 2,
            "context_length": 65536,
            "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
        })
        self.assertEqual(h.status, 200)
        node = h.payload["node"]
        self.assertEqual(node["node_id"], "m4-pro-48g")
        self.assertTrue(node["token_env_present"])
        self.assertEqual(node["auth_token_env"], "WOLFEPACK_LAN_M4_TOKEN")

    def test_rented_gpu_spend_lock_still_403(self) -> None:
        """RENTED_GPU_SPEND_LOCKED is still enforced (403 on rented_gpu)."""
        _, h = self._call_post("/api/remote-nodes", {
            "node_id": "runpod-1",
            "label": "RunPod 5090",
            "node_kind": "rented_gpu",
            "base_url": "https://pod.example.com",
            "enabled": True,
        })
        self.assertEqual(h.status, 403)
        self.assertEqual(h.payload["code"], "rented_gpu_spend_locked")

    def test_default_profile_backward_compat(self) -> None:
        """DEFAULT_M4_PROFILE and DEFAULT_PROFILE alias are still exported."""
        self.assertEqual(routes.DEFAULT_M4_PROFILE["hardware_profile"], "Apple M4 Pro · 48 GB")
        self.assertEqual(routes.DEFAULT_PROFILE["hardware_profile"], "Apple M4 Pro · 48 GB")
        self.assertEqual(routes.DEFAULT_M4_PROFILE, routes.DEFAULT_PROFILE)


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
class TestHardwareAgnosticUI(unittest.TestCase):
    """Test UI for hardware-neutral labels, preset dropdown, memory advisory (Playwright)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._sandbox = install_test_sandbox()
        cls._nodes_store: list[dict[str, Any]] = []
        cls._httpd, cls._server_url = _start_mock_ui_server(cls._nodes_store)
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

    def setUp(self) -> None:
        self.page = self._browser.new_page()
        self.page.set_viewport_size({"width": 1280, "height": 800})

    def tearDown(self) -> None:
        self.page.close()

    def _navigate_to_compute_settings(self) -> None:
        self.page.goto(self._server_url, wait_until="load")
        self.page.wait_for_selector("#sec-lan-compute-nodes", state="visible", timeout=10000)
        self.page.wait_for_function(
            "() => { const sel = document.getElementById('lanCtxPresetSel');"
            " return sel && sel.options.length >= 7; }",
            timeout=10000,
        )

    def test_hardware_neutral_labels(self) -> None:
        """UI uses hardware-neutral labels (no hardcoded 'Apple M4 Pro · 48 GB')."""
        self._navigate_to_compute_settings()

        # Nav button should say "Compute Nodes"
        nav_btn = self.page.locator("#lanComputeNavBtn")
        self.assertIn("Compute Nodes", nav_btn.text_content())

        # Card header should say "Local & LAN Compute Nodes"
        card_title = self.page.locator("#sec-lan-compute-nodes h2")
        self.assertIn("Local & LAN Compute Nodes", card_title.text_content())

        # Form title should say "Add Compute Node" (not "Add Apple M4 Pro · 48 GB Node")
        form_title = self.page.locator("#lanNodeForm .lan-form-title span")
        self.assertIn("Add Compute Node", form_title.text_content())

    def test_preset_dropdown_populated(self) -> None:
        """Starter Preset dropdown is populated from hardware_presets."""
        self._navigate_to_compute_settings()

        preset_select = self.page.locator("#lcnPresetSelect")
        self.assertEqual(preset_select.count(), 1)

        # Check that preset options are present
        options = preset_select.locator("option")
        count = options.count()
        self.assertGreater(count, 1)  # At least default + some presets

        # Check for ollama and lmstudio presets
        option_texts = []
        for i in range(count):
            option_texts.append(options.nth(i).text_content())

        # The preset dropdown should have ollama and lmstudio options
        # (exact text depends on the preset label, but the value should be present)
        preset_values = []
        for i in range(count):
            preset_values.append(options.nth(i).get_attribute("value"))

        self.assertIn("ollama", preset_values)
        self.assertIn("lmstudio", preset_values)

    def test_slots_input_1_to_16(self) -> None:
        """Slots input has min=1, max=16."""
        self._navigate_to_compute_settings()

        slots_input = self.page.locator("input[name='max_slots']")
        self.assertEqual(slots_input.get_attribute("min"), "1")
        self.assertEqual(slots_input.get_attribute("max"), "16")

    def test_memory_advisory_displayed(self) -> None:
        """Memory advisory badge is displayed when memory_gb is set."""
        self._navigate_to_compute_settings()

        # Fill memory_gb
        memory_input = self.page.locator("#lcnMemoryInput")
        memory_input.fill("48")
        memory_input.dispatch_event("input")

        # Wait for advisory to appear
        self.page.wait_for_function(
            "() => { const el = document.getElementById('lcnMemoryAdvisory');"
            " return el && el.style.display !== 'none'; }",
            timeout=5000,
        )

        # Check that advisory badge is visible
        advisory = self.page.locator("#lcnMemoryAdvisory")
        self.assertTrue(advisory.is_visible())

        # Check that it contains a status pill
        pill = advisory.locator(".lan-memory-advisory-pill")
        self.assertEqual(pill.count(), 1)
        pill_text = pill.text_content()
        self.assertIn(pill_text, ("Healthy", "Tight", "Swap Risk"))


def _start_mock_ui_server(nodes_store: list[dict[str, Any]]):
    """Serve the REAL lan-compute-nodes CSS/JS over a minimal Settings skeleton
    with a mocked /api/remote-nodes API."""
    themes_css = (WOLFEDEN_DIR / "css" / "themes.css").read_text(encoding="utf-8")
    lan_css = (WOLFEDEN_DIR / "css" / "lan-compute-nodes.css").read_text(encoding="utf-8")
    lan_js = (WOLFEDEN_DIR / "js" / "lan-compute-nodes.js").read_text(encoding="utf-8")

    class MockUIHandler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, ctype: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/":
                html = (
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
                self._send(200, "text/html; charset=utf-8", html.encode("utf-8"))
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
                    "hardware_presets": routes.HARDWARE_PRESETS,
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
                    "node_id": str(body.get("node_id") or "test-node"),
                    "label": body.get("label", "Test Node"),
                    "node_kind": "lan_compute",
                    "node_class": "lan_compute",
                    "base_url": body.get("base_url", "http://192.168.1.50:8086"),
                    "engine": body.get("engine", "llama-cpp"),
                    "max_slots": body.get("max_slots", 2),
                    "context_length": body.get("context_length", 65536),
                    "auth_token_env": body.get("auth_token_env", "WOLFEPACK_LAN_M4_TOKEN"),
                    "memory_gb": body.get("memory_gb"),
                    "token_env_present": True,
                    "enabled": True,
                    "spend_locked": False,
                }
                nodes_store[:] = [n for n in nodes_store if n.get("node_id") != node["node_id"]]
                nodes_store.append(node)
                self._send(200, "application/json", json.dumps({"ok": True, "node": node}).encode("utf-8"))
            elif self.path.endswith("/probe"):
                self._send(200, "application/json", json.dumps({
                    "ok": True,
                    "reachable": True,
                    "latency_ms": 14.2,
                    "slots": 2,
                    "models": ["qwen4-35b-a3b-q4"],
                    "token_env_name": "WOLFEPACK_LAN_M4_TOKEN",
                    "token_env_present": True,
                }).encode("utf-8"))
            else:
                self._send(404, "application/json", b"{}")

        def log_message(self, format, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockUIHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


@unittest.skipUnless(HAS_PLAYWRIGHT, "Playwright not available")
class TestHardwareAgnosticPresetQuickFill(unittest.TestCase):
    """Test preset quick-fill behavior (Playwright)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._sandbox = install_test_sandbox()
        cls._nodes_store: list[dict[str, Any]] = []
        cls._httpd, cls._server_url = _start_mock_ui_server(cls._nodes_store)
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

    def setUp(self) -> None:
        self.page = self._browser.new_page()
        self.page.set_viewport_size({"width": 1280, "height": 800})

    def tearDown(self) -> None:
        self.page.close()

    def _navigate_to_compute_settings(self) -> None:
        self.page.goto(self._server_url, wait_until="load")
        self.page.wait_for_selector("#sec-lan-compute-nodes", state="visible", timeout=10000)
        self.page.wait_for_function(
            "() => { const sel = document.getElementById('lcnPresetSelect');"
            " return sel && sel.options.length >= 3; }",
            timeout=10000,
        )

    def test_ollama_preset_quick_fill(self) -> None:
        """Selecting Ollama preset fills engine, port hint, slots, context."""
        self._navigate_to_compute_settings()

        # Select Ollama preset
        self.page.select_option("#lcnPresetSelect", "ollama")

        # Check that engine is set to ollama
        engine_sel = self.page.locator("select[name='engine']")
        self.assertEqual(engine_sel.input_value(), "ollama")

        # Check that slots is 2
        slots_input = self.page.locator("input[name='max_slots']")
        self.assertEqual(slots_input.input_value(), "2")

    def test_mac_studio_128g_preset_quick_fill(self) -> None:
        """Selecting Mac Studio 128 GB preset fills engine, slots, context, memory."""
        self._navigate_to_compute_settings()

        # Select Mac Studio 128 GB preset
        self.page.select_option("#lcnPresetSelect", "apple-silicon-128g")

        # Check that engine is set to llama-cpp
        engine_sel = self.page.locator("select[name='engine']")
        self.assertEqual(engine_sel.input_value(), "llama-cpp")

        # Check that slots is 4
        slots_input = self.page.locator("input[name='max_slots']")
        self.assertEqual(slots_input.input_value(), "4")

        # Check that memory is 128
        memory_input = self.page.locator("#lcnMemoryInput")
        self.assertEqual(memory_input.input_value(), "128")

        # Check that context is 131072
        ctx_input = self.page.locator("#lanCtxCustomInput")
        self.assertEqual(ctx_input.input_value(), "131072")


if __name__ == "__main__":
    unittest.main()