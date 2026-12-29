"""Tests for wp-1j5.12: LAN Compute Nodes API, SSRF-safe probe & Settings/Fleet UI."""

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


class TestRemoteNodesRoutes(unittest.TestCase):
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

    def _call_delete(self, path: str, caller=None):
        h = _FakeHandler(caller=caller if caller is not None else {"kind": "human"})
        handled = routes.handle_delete_remote_nodes(h, path, path.strip("/").split("/"), srv=self.srv)
        return handled, h

    def test_get_default_profile_and_spend_lock_flag(self) -> None:
        handled, h = self._call_get()
        self.assertTrue(handled)
        self.assertEqual(h.status, 200)
        self.assertTrue(h.payload["ok"])
        self.assertTrue(h.payload["rented_gpu_spend_locked"])
        prof = h.payload["default_profile"]
        self.assertEqual(prof["node_kind"], "lan_compute")
        self.assertEqual(prof["engine"], "llama-cpp")
        self.assertEqual(prof["port"], 8086)
        self.assertEqual(prof["max_slots"], 2)
        self.assertEqual(prof["context_length"], 65536)
        self.assertEqual(prof["auth_token_env"], "WOLFEPACK_LAN_M4_TOKEN")
        self.assertEqual(prof["hardware_profile"], "Apple M4 Pro · 48 GB")

    def test_crud_lan_compute_node_lifecycle(self) -> None:
        # Create
        handled, h = self._call_post("/api/remote-nodes", {
            "node_id": "m4-studio",
            "label": "Apple M4 Pro · 48 GB",
            "node_kind": "lan_compute",
            "base_url": "http://192.168.1.50:8086",
            "engine": "llama-cpp",
            "max_slots": 2,
            "context_length": 65536,
            "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
            "enabled": False,
        })
        self.assertTrue(handled)
        self.assertEqual(h.status, 200, h.payload)
        node = h.payload["node"]
        self.assertEqual(node["node_id"], "m4-studio")
        self.assertTrue(node["token_env_present"])
        self.assertNotIn("super-secret-lan-token-12345", json.dumps(h.payload))
        self.assertTrue(self.registry_path.is_file())
        self.assertNotIn("super-secret-lan-token-12345", self.registry_path.read_text(encoding="utf-8"))

        # Reject max_slots > 16 (wp-pi2.1: cap raised from 2 to 16)
        _, h_slots = self._call_post("/api/remote-nodes", {
            "label": "Bad Slots",
            "base_url": "http://192.168.1.50:8086",
            "max_slots": 17,
        })
        self.assertEqual(h_slots.status, 400)

        # Patch enable
        _, h_patch = self._call_patch("/api/remote-nodes/m4-studio", {"enabled": True, "max_slots": 1})
        self.assertEqual(h_patch.status, 200, h_patch.payload)
        self.assertTrue(h_patch.payload["node"]["enabled"])
        self.assertEqual(h_patch.payload["node"]["max_slots"], 1)

        # Fleet summary helper
        summary = routes.build_fleet_lan_summary(self.srv)
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["node_id"], "m4-studio")
        self.assertTrue(summary[0]["enabled"])
        self.assertEqual(summary[0]["max_slots"], 1)

        # Delete
        _, h_del = self._call_delete("/api/remote-nodes/m4-studio")
        self.assertEqual(h_del.status, 200)
        self.assertEqual(h_del.payload["deleted"], "m4-studio")

        # Repeat delete -> 404
        _, h_del2 = self._call_delete("/api/remote-nodes/m4-studio")
        self.assertEqual(h_del2.status, 404)

    def test_rented_gpu_spend_lock_403_refusals(self) -> None:
        # Attempt to create rented_gpu
        _, h1 = self._call_post("/api/remote-nodes", {
            "node_id": "runpod-1",
            "label": "RunPod 5090",
            "node_kind": "rented_gpu",
            "base_url": "https://pod.example.com",
            "enabled": True,
        })
        self.assertEqual(h1.status, 403)
        self.assertEqual(h1.payload["code"], "rented_gpu_spend_locked")

        # Attempt to pass spend_locked=False
        _, h2 = self._call_post("/api/remote-nodes", {
            "node_id": "m4-unlock",
            "label": "M4",
            "node_kind": "lan_compute",
            "base_url": "http://192.168.1.50:8086",
            "spend_locked": False,
        })
        self.assertEqual(h2.status, 403)
        self.assertEqual(h2.payload["code"], "rented_gpu_spend_locked")

        # Seed a rented_gpu node directly in router and ensure PATCH/probe refuse with 403
        self.router.register_node(reg.RemoteNodeSpec(
            node_id="rented-pod",
            label="Seeded Rented GPU",
            node_class="rented_gpu",
            base_url="https://pod.example.com",
            enabled=False,
        ))
        _, h3 = self._call_patch("/api/remote-nodes/rented-pod", {"enabled": True})
        self.assertEqual(h3.status, 403)
        self.assertEqual(h3.payload["code"], "rented_gpu_spend_locked")

        _, h4 = self._call_patch("/api/remote-nodes/rented-pod", {"spend_locked": False})
        self.assertEqual(h4.status, 403)
        self.assertEqual(h4.payload["code"], "rented_gpu_spend_locked")

        _, h5 = self._call_post("/api/remote-nodes/rented-pod/probe", {})
        self.assertEqual(h5.status, 403)
        self.assertEqual(h5.payload["code"], "rented_gpu_spend_locked")

        _, h6 = self._call_post("/api/remote-nodes/probe", {
            "node_kind": "rented_gpu",
            "base_url": "https://pod.example.com",
        })
        self.assertEqual(h6.status, 403)
        self.assertEqual(h6.payload["code"], "rented_gpu_spend_locked")

    def test_ssrf_blocks_public_metadata_obfuscated_and_creds(self) -> None:
        blocked_urls = [
            "http://8.8.8.8:8086",
            "http://169.254.169.254",
            "http://metadata.google.internal",
            "http://0177.0.0.1:8086",
            "http://user:pass@192.168.1.50:8086",
            "http://[fe80::1]:8086",
            "file:///etc/passwd",
            "http://192.168.1.50:8086?foo=bar",
        ]
        for bad_url in blocked_urls:
            with self.subTest(url=bad_url):
                _, h_post = self._call_post("/api/remote-nodes", {
                    "label": "Bad URL",
                    "base_url": bad_url,
                })
                self.assertEqual(h_post.status, 400, f"POST should block {bad_url}: {h_post.payload}")
                _, h_probe = self._call_post("/api/remote-nodes/probe", {"base_url": bad_url})
                self.assertEqual(h_probe.status, 400, f"PROBE should block {bad_url}: {h_probe.payload}")

    def test_raw_token_rejected_and_env_var_validated(self) -> None:
        for secret_key in ("token", "api_key", "auth_token", "bearer_token", "secret", "password"):
            with self.subTest(key=secret_key):
                _, h = self._call_post("/api/remote-nodes", {
                    "label": "M4",
                    "base_url": "http://192.168.1.50:8086",
                    secret_key: "sk-live-do-not-store",
                })
                self.assertEqual(h.status, 400)
                self.assertEqual(h.payload["code"], "raw_token_forbidden")

        # Invalid env var names
        for bad_env in ("lowercase_var", "sk-1234567890", "1BAD_START", "A" * 70):
            with self.subTest(env=bad_env):
                _, h = self._call_post("/api/remote-nodes", {
                    "label": "M4",
                    "base_url": "http://192.168.1.50:8086",
                    "auth_token_env": bad_env,
                })
                self.assertEqual(h.status, 400)

    def test_probe_success_attaches_bearer_and_redacts_secrets(self) -> None:
        seen_headers: list[dict[str, str]] = []

        def fake_transport(method, url, headers, body, timeout):
            seen_headers.append(dict(headers))
            if url.endswith("/health"):
                return 200, {}, json.dumps({"status": "ok", "slots_idle": 2}).encode("utf-8")
            if url.endswith("/v1/models"):
                return 200, {}, json.dumps({"data": [{"id": "qwen4-35b-a3b-q4"}]}).encode("utf-8")
            return 404, {}, b""

        self.srv._remote_node_probe_transport = fake_transport
        self.router.register_node(reg.RemoteNodeSpec(
            node_id="m4-lan",
            label="M4 Pro",
            node_class="lan_compute",
            base_url="http://100.64.0.12:8086",
            engine="llama-cpp",
            max_slots=2,
            context_ceiling=65536,
            credential_env_ref="WOLFEPACK_LAN_M4_TOKEN",
            enabled=True,
        ))
        _, h = self._call_post("/api/remote-nodes/m4-lan/probe", {})
        self.assertEqual(h.status, 200)
        self.assertTrue(h.payload["ok"])
        self.assertTrue(h.payload["reachable"])
        self.assertEqual(h.payload["models"], ["qwen4-35b-a3b-q4"])
        self.assertEqual(h.payload["slots"], 2)
        self.assertTrue(h.payload["token_env_present"])
        self.assertEqual(seen_headers[0].get("Authorization"), "Bearer super-secret-lan-token-12345")
        self.assertNotIn("super-secret-lan-token-12345", json.dumps(h.payload))

    def test_probe_timeout_and_error_secret_redaction(self) -> None:
        def timeout_transport(method, url, headers, body, timeout):
            raise TimeoutError("timed out sending super-secret-lan-token-12345")

        self.srv._remote_node_probe_transport = timeout_transport
        _, h = self._call_post("/api/remote-nodes/probe", {
            "base_url": "http://m4.local:8086",
            "auth_token_env": "WOLFEPACK_LAN_M4_TOKEN",
        })
        self.assertEqual(h.status, 200)
        self.assertFalse(h.payload["ok"])
        self.assertFalse(h.payload["reachable"])
        self.assertIn("[REDACTED]", h.payload["error"])
        self.assertNotIn("super-secret-lan-token-12345", json.dumps(h.payload))

    def test_probe_blocks_http_redirects(self) -> None:
        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()

            def log_message(self, format, *args):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            res = routes.probe_lan_endpoint(f"http://127.0.0.1:{port}", timeout_s=2.0)
            self.assertFalse(res["ok"])
            self.assertEqual(res["health_status"], 302)
            self.assertIn("302", res["error"] or "")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_demo_mode_and_agent_caller_refusals(self) -> None:
        # Agent caller -> 403 on mutations and probe
        agent = {"kind": "agent", "tier": "alpha"}
        for method_fn, args in (
            (self._call_post, ("/api/remote-nodes", {"label": "M4", "base_url": "http://192.168.1.50:8086"})),
            (self._call_post, ("/api/remote-nodes/probe", {"base_url": "http://192.168.1.50:8086"})),
            (self._call_patch, ("/api/remote-nodes/m4", {"enabled": True})),
            (self._call_delete, ("/api/remote-nodes/m4",)),
        ):
            _, h = method_fn(*args, caller=agent)
            self.assertEqual(h.status, 403)
            self.assertEqual(h.payload["code"], "human_approval_required")

        # DEMO_MODE -> 403 on mutations and probe, 200 on GET
        self.srv.DEMO_MODE = True
        _, h_get = self._call_get()
        self.assertEqual(h_get.status, 200)
        self.assertTrue(h_get.payload["demo_mode"])

        for method_fn, args in (
            (self._call_post, ("/api/remote-nodes", {"label": "M4", "base_url": "http://192.168.1.50:8086"})),
            (self._call_post, ("/api/remote-nodes/probe", {"base_url": "http://192.168.1.50:8086"})),
            (self._call_patch, ("/api/remote-nodes/m4", {"enabled": True})),
            (self._call_delete, ("/api/remote-nodes/m4",)),
        ):
            _, h = method_fn(*args)
            self.assertEqual(h.status, 403)
            self.assertEqual(h.payload["code"], "demo_mode_readonly")


class TestLanComputeStaticAndUI(unittest.TestCase):
    def test_js_node_check_and_no_inner_html(self) -> None:
        js_path = WOLFEDEN_DIR / "js" / "lan-compute-nodes.js"
        text = js_path.read_text(encoding="utf-8")
        # Strip JS comments before checking for innerHTML usage.
        code_only = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        code_only = re.sub(r"//.*", "", code_only)
        self.assertNotIn("innerHTML", code_only)
        self.assertNotIn("outerHTML", code_only)
        if shutil.which("node"):
            proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_css_token_purity(self) -> None:
        css_path = WOLFEDEN_DIR / "css" / "lan-compute-nodes.css"
        raw = css_path.read_text(encoding="utf-8")
        # Strip comments
        css = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css), "literal hex color found in CSS")
        self.assertIsNone(re.search(r"\brgba?\s*\(", css, re.I), "literal rgb/rgba color found in CSS")
        self.assertIsNone(re.search(r"\bhsla?\s*\(", css, re.I), "literal hsl/hsla color found in CSS")
        self.assertIsNone(re.search(r"\burl\s*\(", css, re.I), "external url() found in CSS")

    def test_playwright_ui_smoke_dark_and_light(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")

        css_themes = (WOLFEDEN_DIR / "css" / "themes.css").read_text(encoding="utf-8")
        css_lan = (WOLFEDEN_DIR / "css" / "lan-compute-nodes.css").read_text(encoding="utf-8")
        js_lan = (WOLFEDEN_DIR / "js" / "lan-compute-nodes.js").read_text(encoding="utf-8")

        nodes_store: list[dict[str, Any]] = []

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
                    self._send(200, "text/css; charset=utf-8", css_themes.encode("utf-8"))
                elif self.path == "/css/lan-compute-nodes.css":
                    self._send(200, "text/css; charset=utf-8", css_lan.encode("utf-8"))
                elif self.path == "/js/lan-compute-nodes.js":
                    self._send(200, "application/javascript; charset=utf-8", js_lan.encode("utf-8"))
                elif self.path == "/api/remote-nodes":
                    self._send(200, "application/json", json.dumps({
                        "ok": True,
                        "demo_mode": False,
                        "rented_gpu_spend_locked": True,
                        "default_profile": routes.DEFAULT_M4_PROFILE,
                        "nodes": nodes_store,
                    }).encode("utf-8"))
                else:
                    self._send(404, "application/json", b"{}")

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path == "/api/remote-nodes":
                    node = {
                        "node_id": "m4-smoke",
                        "label": body.get("label", "Apple M4 Pro · 48 GB"),
                        "node_kind": "lan_compute",
                        "node_class": "lan_compute",
                        "base_url": body.get("base_url"),
                        "engine": body.get("engine", "llama-cpp"),
                        "max_slots": body.get("max_slots", 2),
                        "context_length": body.get("context_length", 65536),
                        "auth_token_env": body.get("auth_token_env", "WOLFEPACK_LAN_M4_TOKEN"),
                        "token_env_present": True,
                        "enabled": True,
                        "spend_locked": False,
                    }
                    nodes_store.clear()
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
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with sync_playwright() as p:
                browser = launch_chromium_hermetic(p, headless=True)
                try:
                    page = browser.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    page.goto(url, wait_until="networkidle")
                    page.wait_for_selector("#sec-lan-compute-nodes")
                    self.assertIn("Local & LAN Compute Nodes", page.text_content("#sec-lan-compute-nodes"))
                    self.assertIn("Rented GPU Spend-Locked", page.text_content("#sec-lan-compute-nodes"))

                    # Fill form & add node
                    page.fill('#lanNodeForm input[name="base_url"]', "http://192.168.1.50:8086")
                    page.click("#lanNodeSaveBtn")
                    page.wait_for_selector('[data-node-id="m4-smoke"]')
                    self.assertIn("m4-smoke", page.get_attribute('[data-node-id="m4-smoke"]', "data-node-id"))
                    self.assertIn("2 slots", page.text_content("#lanComputeUsagePills"))

                    # Probe saved node
                    page.click('[data-node-id="m4-smoke"] button:has-text("Test / Probe")')
                    page.wait_for_selector(".lan-probe-result.is-ok")
                    self.assertIn("14.2 ms", page.text_content(".lan-probe-result.is-ok"))

                    # Light theme parity smoke check
                    page.evaluate("document.documentElement.setAttribute('data-theme', 'light')")
                    self.assertEqual(
                        page.evaluate("document.documentElement.getAttribute('data-theme')"),
                        "light",
                    )
                    self.assertEqual(errors, [])
                finally:
                    browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
