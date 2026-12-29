"""Tests for wp-pi2.3: the unified local + LAN compute pool (Phase 3).

Covers the three halves of the bead:

1. ``remote_node_registry`` — the new ``location`` field (``local`` / ``lan`` /
   ``rented``), its loopback enforcement for ``local``, the backward-compatible
   ``lan`` default for legacy registry files, and the untouched spend lock.
2. ``remote_nodes_routes`` — ``compute_mode`` topology (``hybrid`` /
   ``local_only`` / ``lan_only`` / ``cloud_only``) on GET, location validation
   on POST/PATCH, the uniform 403 for ``location="rented"``, and the
   ``local_runtime_available`` flag.
3. The UI — hardware-neutral copy in ``index.html`` / ``fleet_planner.py`` and
   a real (never skipped when Playwright is installed) dark+light browser pass
   over the Unified Compute Nodes card: pool badge, per-node Local/LAN badges,
   the location selector, and the zero-GPU "Cloud / Subscription" state.
"""

from __future__ import annotations

import http.server
import io
import json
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
INDEX_HTML = WOLFEDEN_DIR / "index.html"
FLEET_PLANNER_PY = WOLFEDEN_DIR / "fleet_planner.py"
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


def _lan_spec(node_id: str, base_url: str, *, location: str = "", engine: str = "llama-cpp",
              enabled: bool = True, label: str = "") -> reg.RemoteNodeSpec:
    return reg.RemoteNodeSpec(
        node_id=node_id,
        label=label or node_id,
        node_class=reg.NODE_CLASS_LAN_COMPUTE,
        base_url=base_url,
        engine=engine,
        enabled=enabled,
        location=location,
    )


# ---------------------------------------------------------------------------
# 1. Registry: the `location` field
# ---------------------------------------------------------------------------

class TestRegistryLocation(unittest.TestCase):
    def setUp(self) -> None:
        self._sandbox = install_test_sandbox()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.registry_path = pathlib.Path(self._tmpdir.name) / "remote-nodes.json"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_valid_locations_constants(self) -> None:
        self.assertEqual(reg.LOCATION_LOCAL, "local")
        self.assertEqual(reg.LOCATION_LAN, "lan")
        self.assertEqual(reg.LOCATION_RENTED, "rented")
        self.assertEqual(reg.VALID_LOCATIONS, ("local", "lan", "rented"))
        self.assertEqual(reg.VALID_LAN_COMPUTE_LOCATIONS, ("local", "lan"))

    def test_local_location_accepts_loopback_hosts(self) -> None:
        for url in ("http://127.0.0.1:8085", "http://localhost:8085", "http://[::1]:8085"):
            spec = _lan_spec("n", url, location="local")
            self.assertEqual(spec.location, "local", url)

    def test_local_location_rejects_off_host_urls(self) -> None:
        # These hosts pass the SSRF allow-list on their own (RFC1918 / CGNAT /
        # Tailscale), so only the location=local loopback rule can reject them.
        for url in ("http://192.168.1.50:8086", "http://10.0.0.9:8086",
                    "http://100.64.0.9:8086", "http://node.ts.net:8086", "http://m4.local:8086"):
            with self.assertRaises(ValueError, msg=url):
                _lan_spec("n", url, location="local")

    def test_lan_location_accepts_private_and_tailscale_hosts(self) -> None:
        for url in ("http://192.168.1.50:8086", "http://100.64.0.9:8086",
                    "http://node.ts.net:8086", "http://m4.local:8086", "http://127.0.0.1:8086"):
            spec = _lan_spec("n", url, location="lan")
            self.assertEqual(spec.location, "lan", url)

    def test_missing_or_blank_location_defaults_to_lan(self) -> None:
        self.assertEqual(_lan_spec("n", "http://192.168.1.50:8086").location, "lan")
        self.assertEqual(_lan_spec("n", "http://192.168.1.50:8086", location="").location, "lan")
        self.assertEqual(_lan_spec("n", "http://192.168.1.50:8086", location="   ").location, "lan")

    def test_location_is_case_and_space_insensitive(self) -> None:
        self.assertEqual(_lan_spec("n", "http://127.0.0.1:8085", location=" Local ").location, "local")
        self.assertEqual(_lan_spec("n", "http://192.168.1.50:8086", location="LAN").location, "lan")

    def test_unknown_or_rented_location_rejected_for_lan_compute(self) -> None:
        for bad in ("cloud", "wan", "rented"):
            with self.assertRaises(ValueError, msg=bad):
                _lan_spec("n", "http://192.168.1.50:8086", location=bad)

    def test_rented_gpu_is_forced_rented_and_stays_spend_locked(self) -> None:
        spec = reg.RemoteNodeSpec(
            node_id="pod-1", label="Pod", node_class=reg.NODE_CLASS_RENTED_GPU,
            base_url="https://pod.example.com", enabled=False,
        )
        self.assertEqual(spec.location, "rented")
        self.assertTrue(spec.spend_locked)
        spec2 = reg.RemoteNodeSpec(
            node_id="pod-2", label="Pod", node_class=reg.NODE_CLASS_RENTED_GPU,
            base_url="https://pod.example.com", enabled=False, location="rented",
        )
        self.assertEqual(spec2.location, "rented")
        self.assertTrue(spec2.spend_locked)
        with self.assertRaises(ValueError):
            reg.RemoteNodeSpec(
                node_id="pod-3", label="Pod", node_class=reg.NODE_CLASS_RENTED_GPU,
                base_url="https://pod.example.com", enabled=False, location="lan",
            )

    def test_to_dict_and_from_dict_roundtrip(self) -> None:
        spec = _lan_spec("local-box", "http://127.0.0.1:8086", location="local", engine="ollama")
        as_dict = spec.to_dict()
        self.assertEqual(as_dict["location"], "local")
        back = reg.RemoteNodeSpec.from_dict(as_dict)
        self.assertEqual(back.location, "local")
        self.assertEqual(back.node_id, "local-box")
        self.assertEqual(back.engine, "ollama")

    def test_from_dict_never_trusts_a_rented_location(self) -> None:
        # M3 pattern: untrusted JSON is coerced, never believed. A tampered file
        # claiming a lan_compute location can never smuggle in "rented"...
        tampered = _lan_spec("m4", "http://192.168.1.50:8086").to_dict()
        tampered["location"] = "cloud"
        with self.assertRaises(ValueError):
            reg.RemoteNodeSpec.from_dict(tampered)
        # ...and a rented node always reads back as rented + spend-locked.
        rented = reg.RemoteNodeSpec(
            node_id="pod-1", label="Pod", node_class=reg.NODE_CLASS_RENTED_GPU,
            base_url="https://pod.example.com", enabled=False,
        ).to_dict()
        rented["location"] = "lan"
        rented["spend_locked"] = False
        back = reg.RemoteNodeSpec.from_dict(rented)
        self.assertEqual(back.location, "rented")
        self.assertTrue(back.spend_locked)

    def test_legacy_registry_file_without_location_reloads_as_lan(self) -> None:
        router = reg.RemoteNodeRouter(registry_path=self.registry_path, load_from_disk=False)
        router.register_node(_lan_spec("legacy-1", "http://192.168.1.50:8086"), persist=True)
        router.register_node(
            _lan_spec("local-1", "http://127.0.0.1:8086", location="local"), persist=True)
        data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        self.assertTrue(data["nodes"])
        for entry in data["nodes"]:
            entry.pop("location", None)
        self.registry_path.write_text(json.dumps(data), encoding="utf-8")

        reloaded = reg.RemoteNodeRouter(registry_path=self.registry_path, load_from_disk=True)
        locations = {n.node_id: n.location for n in reloaded.list_nodes()}
        # Backward compatibility: a pre-wp-pi2.3 file reloads cleanly, and every
        # node lands in the LAN pool (the safest default — never "local").
        self.assertEqual(locations, {"legacy-1": "lan", "local-1": "lan"})


# ---------------------------------------------------------------------------
# 2. Routes: compute_mode, location validation, spend lock, fleet summary
# ---------------------------------------------------------------------------

class TestComputePoolRoutes(unittest.TestCase):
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

    def test_compute_mode_matrix(self) -> None:
        self.assertEqual(routes.compute_pool_mode(0, 0), routes.COMPUTE_MODE_CLOUD_ONLY)
        self.assertEqual(routes.compute_pool_mode(1, 0), routes.COMPUTE_MODE_LOCAL_ONLY)
        self.assertEqual(routes.compute_pool_mode(0, 1), routes.COMPUTE_MODE_LAN_ONLY)
        self.assertEqual(routes.compute_pool_mode(1, 1), routes.COMPUTE_MODE_HYBRID)
        self.assertEqual(
            (routes.COMPUTE_MODE_HYBRID, routes.COMPUTE_MODE_LOCAL_ONLY,
             routes.COMPUTE_MODE_LAN_ONLY, routes.COMPUTE_MODE_CLOUD_ONLY),
            ("hybrid", "local_only", "lan_only", "cloud_only"),
        )

    def test_get_empty_pool_is_cloud_only_with_unknown_runtime(self) -> None:
        handled, h = self._call_get()
        self.assertTrue(handled)
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload["compute_mode"], "cloud_only")
        self.assertEqual(h.payload["local_nodes_count"], 0)
        self.assertEqual(h.payload["lan_nodes_count"], 0)
        # Unknown (not False): "no nodes configured" must never read as an alarm.
        self.assertIsNone(h.payload["local_runtime_available"])

    def test_get_counts_enabled_nodes_only(self) -> None:
        _, h1 = self._call_post("/api/remote-nodes", {
            "node_id": "local-box", "label": "This Machine",
            "base_url": "http://127.0.0.1:8086", "engine": "ollama",
            "location": "local", "enabled": True,
        })
        self.assertEqual(h1.status, 200, h1.payload)
        self.assertEqual(h1.payload["node"]["location"], "local")
        self.assertEqual(h1.payload["node"]["cost_tier"], "$0 Local")
        _, h2 = self._call_post("/api/remote-nodes", {
            "node_id": "m4-studio", "label": "M4 Studio",
            "base_url": "http://192.168.1.50:8086", "location": "lan", "enabled": True,
        })
        self.assertEqual(h2.status, 200, h2.payload)
        self.assertEqual(h2.payload["node"]["location"], "lan")
        self.assertEqual(h2.payload["node"]["cost_tier"], "$0 LAN")
        _, h3 = self._call_post("/api/remote-nodes", {
            "node_id": "off-node", "label": "Off",
            "base_url": "http://10.0.0.9:8086", "location": "lan", "enabled": False,
        })
        self.assertEqual(h3.status, 200, h3.payload)

        _, h = self._call_get()
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload["compute_mode"], "hybrid")
        self.assertEqual(h.payload["local_nodes_count"], 1)
        self.assertEqual(h.payload["lan_nodes_count"], 1)
        by_id = {n["node_id"]: n for n in h.payload["nodes"]}
        self.assertEqual(by_id["local-box"]["location"], "local")
        self.assertEqual(by_id["off-node"]["location"], "lan")
        self.assertNotIn("super-secret-lan-token-12345", json.dumps(h.payload))

        # A disabled node contributes no capacity: switch everything off.
        for node_id in ("local-box", "m4-studio", "off-node"):
            _, hp = self._call_patch(f"/api/remote-nodes/{node_id}", {"enabled": False})
            self.assertEqual(hp.status, 200, hp.payload)
        _, h = self._call_get()
        self.assertEqual(h.payload["compute_mode"], "cloud_only")
        self.assertEqual(h.payload["local_nodes_count"], 0)
        self.assertEqual(h.payload["lan_nodes_count"], 0)

    def test_post_location_validation(self) -> None:
        # Unknown location -> 400 invalid_location (before anything is persisted).
        _, h = self._call_post("/api/remote-nodes", {
            "node_id": "bad-loc", "label": "Bad", "base_url": "http://192.168.1.50:8086",
            "location": "cloud",
        })
        self.assertEqual(h.status, 400)
        self.assertEqual(h.payload["code"], "invalid_location")
        # Non-string location -> same 400.
        _, h = self._call_post("/api/remote-nodes", {
            "node_id": "bad-loc2", "label": "Bad", "base_url": "http://192.168.1.50:8086",
            "location": 123,
        })
        self.assertEqual(h.status, 400)
        self.assertEqual(h.payload["code"], "invalid_location")
        # location=local with an off-host URL -> the registry refuses the spec.
        _, h = self._call_post("/api/remote-nodes", {
            "node_id": "offhost-local", "label": "Off-host local",
            "base_url": "http://192.168.1.50:8086", "location": "local",
        })
        self.assertEqual(h.status, 400)
        self.assertEqual(h.payload["code"], "invalid_node_config")
        # Nothing was persisted for any of the rejected nodes.
        for missing in ("bad-loc", "bad-loc2", "offhost-local"):
            with self.assertRaises(reg.RemoteNodeNotFoundError, msg=missing):
                self.router.get_node(missing)

    def test_post_rented_location_is_spend_locked_403(self) -> None:
        _, h_root = self._call_post("/api/remote-nodes", {
            "label": "Sneaky", "base_url": "http://127.0.0.1:8086", "location": "rented",
        })
        self.assertEqual(h_root.status, 403)
        self.assertEqual(h_root.payload["code"], "rented_gpu_spend_locked")
        # The draft probe answers the same 403.
        _, h_probe = self._call_post("/api/remote-nodes/probe", {
            "location": "rented", "base_url": "https://pod.example.com",
        })
        self.assertEqual(h_probe.status, 403)
        self.assertEqual(h_probe.payload["code"], "rented_gpu_spend_locked")
        # And so does PATCH on an existing lan_compute node.
        _, h_create = self._call_post("/api/remote-nodes", {
            "node_id": "m4-studio", "label": "M4", "base_url": "http://192.168.1.50:8086",
        })
        self.assertEqual(h_create.status, 200, h_create.payload)
        _, h_patch = self._call_patch("/api/remote-nodes/m4-studio", {"location": "rented"})
        self.assertEqual(h_patch.status, 403)
        self.assertEqual(h_patch.payload["code"], "rented_gpu_spend_locked")

    def test_patch_location_lifecycle(self) -> None:
        _, h = self._call_post("/api/remote-nodes", {
            "node_id": "m4-studio", "label": "M4 Studio",
            "base_url": "http://192.168.1.50:8086",
        })
        self.assertEqual(h.status, 200, h.payload)
        self.assertEqual(h.payload["node"]["location"], "lan")

        # local without a loopback URL is refused; the node stays where it was.
        _, h_bad = self._call_patch("/api/remote-nodes/m4-studio", {"location": "local"})
        self.assertEqual(h_bad.status, 400)
        self.assertEqual(h_bad.payload["code"], "invalid_node_config")
        self.assertEqual(self.router.get_node("m4-studio").location, "lan")

        # Unknown value -> the same 400 code as POST.
        _, h_unk = self._call_patch("/api/remote-nodes/m4-studio", {"location": "cloud"})
        self.assertEqual(h_unk.status, 400)
        self.assertEqual(h_unk.payload["code"], "invalid_location")

        # Moving to the local pool carries its loopback URL with it.
        _, h_move = self._call_patch("/api/remote-nodes/m4-studio", {
            "location": "local", "base_url": "http://127.0.0.1:8086",
        })
        self.assertEqual(h_move.status, 200, h_move.payload)
        self.assertEqual(h_move.payload["node"]["location"], "local")

        # An edit that does not mention location must not move the node.
        _, h_keep = self._call_patch("/api/remote-nodes/m4-studio", {"label": "Renamed"})
        self.assertEqual(h_keep.status, 200, h_keep.payload)
        self.assertEqual(h_keep.payload["node"]["location"], "local")
        self.assertEqual(h_keep.payload["node"]["label"], "Renamed")

    def test_pool_summary_and_runtime_flag(self) -> None:
        self.router.register_node(_lan_spec("local-box", "http://127.0.0.1:8086", location="local"))
        self.router.register_node(_lan_spec("m4", "http://192.168.1.50:8086", location="lan"))
        self.router.register_node(_lan_spec("off", "http://10.0.0.9:8086", location="lan", enabled=False))

        pool = routes.build_compute_pool_summary(
            self.srv,
            specs=[s for s in self.router.list_nodes()
                   if s.node_class == reg.NODE_CLASS_LAN_COMPUTE and s.enabled],
        )
        self.assertEqual(set(pool), {"compute_mode", "local_nodes", "lan_nodes", "local_runtime_available"})
        self.assertEqual(pool["compute_mode"], "hybrid")
        self.assertEqual((pool["local_nodes"], pool["lan_nodes"]), (1, 1))
        self.assertIsNone(pool["local_runtime_available"])

        flagged = types.SimpleNamespace(LOCAL_RUNTIME_AVAILABLE=False)
        self.assertIs(routes.build_compute_pool_summary(flagged)["local_runtime_available"], False)
        flagged.LOCAL_RUNTIME_AVAILABLE = True
        self.assertIs(routes.build_compute_pool_summary(flagged)["local_runtime_available"], True)
        self.assertIsNone(routes._local_runtime_available(None))

    def test_fleet_summary_carries_locations(self) -> None:
        self.router.register_node(_lan_spec("local-box", "http://127.0.0.1:8086", location="local"))
        self.router.register_node(_lan_spec("m4", "http://192.168.1.50:8086", location="lan"))
        summary = routes.build_fleet_lan_summary(self.srv)
        self.assertEqual(len(summary), 2)
        by_id = {entry["node_id"]: entry for entry in summary}
        self.assertEqual(by_id["local-box"]["location"], "local")
        self.assertEqual(by_id["local-box"]["cost_tier"], "$0 Local")
        self.assertEqual(by_id["m4"]["location"], "lan")
        self.assertEqual(by_id["m4"]["cost_tier"], "$0 LAN")
        # The snapshot payload stays a plain list; topology lives elsewhere.
        self.assertIsInstance(summary, list)


# ---------------------------------------------------------------------------
# 3. Static copy + real browser UI
# ---------------------------------------------------------------------------

_POOL_PAGE_HTML = (
    "<!doctype html><html data-theme='dark' data-color-theme='green-night'><head>"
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


def _ui_node(node_id: str, label: str, base_url: str, location: str, engine: str,
             active_slots: int | None = None) -> dict[str, Any]:
    node = {
        "node_id": node_id,
        "label": label,
        "node_kind": "lan_compute",
        "node_class": "lan_compute",
        "base_url": base_url,
        "engine": engine,
        "location": location,
        "max_slots": 2,
        "context_length": 65536,
        "auth_token_env": None,
        "token_env_present": False,
        "enabled": True,
        "spend_locked": False,
        "cost_tier": "$0 Local" if location == "local" else "$0 LAN",
    }
    # wp-1j5.15 live slot counts: when present the fleet pill renders the
    # location-aware "active/idle · Local|LAN" form (wp-pi2.3).
    if active_slots is not None:
        node["active_slots"] = active_slots
    return node


def _make_pool_ui_handler(state: dict[str, Any], css_themes: str, css_lan: str, js_lan: str):
    """Build a mock /api/remote-nodes + static-file server for the pool UI."""

    class _PoolUIHandler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, ctype: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/":
                self._send(200, "text/html; charset=utf-8", _POOL_PAGE_HTML.encode("utf-8"))
            elif self.path == "/css/themes.css":
                self._send(200, "text/css; charset=utf-8", css_themes.encode("utf-8"))
            elif self.path == "/css/lan-compute-nodes.css":
                self._send(200, "text/css; charset=utf-8", css_lan.encode("utf-8"))
            elif self.path == "/js/lan-compute-nodes.js":
                self._send(200, "application/javascript; charset=utf-8", js_lan.encode("utf-8"))
            elif self.path == "/api/remote-nodes":
                payload = dict(state["payload"])
                payload["nodes"] = [dict(n) for n in state["nodes"]]
                self._send(200, "application/json", json.dumps(payload).encode("utf-8"))
            else:
                self._send(404, "application/json", b"{}")

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/api/remote-nodes":
                loc = str(body.get("location") or "lan").strip().lower()
                if loc != "local":
                    loc = "lan"
                node = {
                    "node_id": str(body.get("node_id") or "ui-added"),
                    "label": body.get("label") or "UI Node",
                    "node_kind": "lan_compute",
                    "node_class": "lan_compute",
                    "base_url": body.get("base_url") or "",
                    "engine": body.get("engine") or "llama-cpp",
                    "location": loc,
                    "max_slots": body.get("max_slots") or 2,
                    "context_length": body.get("context_length") or 65536,
                    "auth_token_env": None,
                    "token_env_present": False,
                    "enabled": True,
                    "spend_locked": False,
                    "cost_tier": "$0 Local" if loc == "local" else "$0 LAN",
                }
                state["nodes"].append(node)
                self._send(200, "application/json", json.dumps({"ok": True, "node": node}).encode("utf-8"))
            else:
                self._send(404, "application/json", b"{}")

        def log_message(self, format, *args):
            pass

    return _PoolUIHandler


def _start_pool_ui(state: dict[str, Any], css_themes: str, css_lan: str, js_lan: str):
    handler_cls = _make_pool_ui_handler(state, css_themes, css_lan, js_lan)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, url


class TestUnifiedPoolStaticAndUI(unittest.TestCase):
    def test_js_node_check_and_pool_surface(self) -> None:
        js_path = WOLFEDEN_DIR / "js" / "lan-compute-nodes.js"
        text = js_path.read_text(encoding="utf-8")
        code_only = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        code_only = re.sub(r"//.*", "", code_only)
        self.assertNotIn("innerHTML", code_only)
        self.assertNotIn("outerHTML", code_only)
        # The pool surface the rest of the app (and the tests below) relies on.
        for needle in ("WolfeDenLanComputeNodes", "poolSummary", "lcnLocationSelect",
                       "lcnPoolModeBadge", "data-node-location", "Cloud / Subscription Mode"):
            self.assertIn(needle, text)
        if shutil.which("node"):
            proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_css_token_purity(self) -> None:
        css_path = WOLFEDEN_DIR / "css" / "lan-compute-nodes.css"
        css = re.sub(r"/\*.*?\*/", "", css_path.read_text(encoding="utf-8"), flags=re.S)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css), "literal hex color found in CSS")
        self.assertIsNone(re.search(r"\brgba?\s*\(", css, re.I), "literal rgb/rgba color found in CSS")
        self.assertIsNone(re.search(r"\bhsla?\s*\(", css, re.I), "literal hsl/hsla color found in CSS")
        self.assertIsNone(re.search(r"\burl\s*\(", css, re.I), "external url() found in CSS")
        self.assertIn(".lan-pill-cloud", css)

    def test_hardware_neutral_copy_in_source(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        # Display copy is hardware-neutral; the only "5090" left is the
        # lowercase search-keyword index on two settings rows.
        self.assertNotIn("RTX 5090 Slot 2", html)
        self.assertNotIn("RTX 5090 KV-thrash", html)
        for line in html.splitlines():
            if "5090" in line:
                self.assertIn("data-keywords", line, line[:120])
        self.assertIn("Primary Local Compute", html)
        self.assertIn("local-basalt (Local Basalt)", html)
        self.assertIn("local-vllm (Local vLLM)", html)
        # The zero-GPU Fleet branch reads the pool from the snapshot payload.
        self.assertIn("lan_compute_nodes", html)
        self.assertIn("Cloud / Subscription mode", html)
        # fleet_planner.py is fully hardware-neutral now (copy and comments).
        self.assertNotIn("5090", FLEET_PLANNER_PY.read_text(encoding="utf-8"))
        planner_src = FLEET_PLANNER_PY.read_text(encoding="utf-8")
        self.assertIn("primary local compute KV", planner_src)

    def test_playwright_pool_ui_hybrid_badges_and_location_form(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")

        css_themes = (WOLFEDEN_DIR / "css" / "themes.css").read_text(encoding="utf-8")
        css_lan = (WOLFEDEN_DIR / "css" / "lan-compute-nodes.css").read_text(encoding="utf-8")
        js_lan = (WOLFEDEN_DIR / "js" / "lan-compute-nodes.js").read_text(encoding="utf-8")
        state: dict[str, Any] = {
            "payload": {
                "ok": True,
                "demo_mode": False,
                "rented_gpu_spend_locked": True,
                "default_profile": routes.DEFAULT_M4_PROFILE,
                "compute_mode": "hybrid",
                "local_runtime_available": False,
            },
            "nodes": [
                _ui_node("local-box", "This Machine", "http://127.0.0.1:8086",
                         "local", "ollama", active_slots=1),
                _ui_node("m4-studio", "M4 Studio", "http://192.168.1.50:8086",
                         "lan", "llama-cpp", active_slots=0),
            ],
        }
        httpd, url = _start_pool_ui(state, css_themes, css_lan, js_lan)
        try:
            with sync_playwright() as p:
                browser = launch_chromium_hermetic(p, headless=True)
                try:
                    page = browser.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    page.goto(url, wait_until="networkidle")
                    page.wait_for_selector('[data-node-id="local-box"]')

                    # Header: one pool-mode badge, one count badge, the $0 pill.
                    mode_badge = page.locator("#lcnPoolModeBadge")
                    self.assertEqual(mode_badge.get_attribute("data-pool-mode"), "hybrid")
                    self.assertIn("lan-pill-local", mode_badge.get_attribute("class") or "")
                    self.assertEqual(mode_badge.text_content().strip(), "Hybrid Local + LAN")
                    self.assertEqual(page.text_content("#lcnPoolCounts").strip(), "1 Local · 1 LAN")
                    card_text = page.text_content("#sec-lan-compute-nodes") or ""
                    self.assertIn("$0 Compute Pool", card_text)
                    self.assertNotIn("Cloud / Subscription", card_text)

                    # Per-node location badges.
                    local_badge = page.locator('[data-node-id="local-box"] [data-node-location]')
                    self.assertEqual(local_badge.get_attribute("data-node-location"), "local")
                    self.assertEqual(local_badge.text_content().strip(), "$0 Local · ollama")
                    lan_badge = page.locator('[data-node-id="m4-studio"] [data-node-location]')
                    self.assertEqual(lan_badge.get_attribute("data-node-location"), "lan")
                    self.assertEqual(lan_badge.text_content().strip(), "$0 LAN · llama-cpp")

                    # Fleet strip pills carry the Local / LAN suffixes.
                    pills = page.text_content("#lanComputeUsagePills") or ""
                    self.assertIn("Local", pills)
                    self.assertIn("LAN", pills)
                    self.assertNotIn("Cloud / Subscription Mode", pills)

                    # Location selector: defaults to LAN, and the URL field
                    # placeholder + label follow the choice.
                    sel = page.locator("#lcnLocationSelect")
                    self.assertEqual(sel.input_value(), "lan")
                    url_input = page.locator('#lanNodeForm input[name="base_url"]')
                    self.assertEqual(
                        url_input.get_attribute("placeholder"),
                        "http://100.x.y.z:8086 or http://node.local:8086")
                    url_label = page.evaluate(
                        "() => document.querySelector('#lanNodeForm input[name=\"base_url\"]')"
                        ".previousElementSibling.textContent")
                    self.assertEqual(url_label, "Base URL (LAN / Tailscale)")
                    sel.select_option("local")
                    self.assertEqual(url_input.get_attribute("placeholder"), "http://127.0.0.1:8085")
                    self.assertEqual(
                        page.evaluate(
                            "() => document.querySelector('#lanNodeForm input[name=\"base_url\"]')"
                            ".previousElementSibling.textContent"),
                        "Base URL (Local)")

                    # Save a Local node through the form; it round-trips.
                    page.fill('#lanNodeForm input[name="label"]', "UI Local Box")
                    page.fill('#lanNodeForm input[name="base_url"]', "http://127.0.0.1:8099")
                    page.click("#lanNodeSaveBtn")
                    page.wait_for_selector('[data-node-id="ui-added"]')
                    added_badge = page.locator('[data-node-id="ui-added"] [data-node-location]')
                    self.assertEqual(added_badge.get_attribute("data-node-location"), "local")
                    self.assertEqual(added_badge.text_content().strip(), "$0 Local · llama-cpp")
                    page.wait_for_selector('#lcnPoolCounts:has-text("2 Local")')
                    self.assertEqual(page.text_content("#lcnPoolCounts").strip(), "2 Local · 1 LAN")

                    # Dark + Light theme parity: the Local pill's colour comes
                    # from theme tokens (--ok), so it must resolve and change
                    # with the palette, and nothing may throw.
                    self.assertTrue(local_badge.is_visible())
                    dark_color = local_badge.evaluate("el => getComputedStyle(el).color")
                    self.assertTrue(dark_color and dark_color != "rgba(0, 0, 0, 0)")
                    page.evaluate(
                        "() => { document.documentElement.setAttribute('data-theme', 'light');"
                        " document.documentElement.setAttribute('data-color-theme', 'green-day'); }")
                    self.assertEqual(
                        page.evaluate("document.documentElement.getAttribute('data-theme')"),
                        "light")
                    self.assertTrue(local_badge.is_visible())
                    light_color = local_badge.evaluate("el => getComputedStyle(el).color")
                    self.assertTrue(light_color and light_color != "rgba(0, 0, 0, 0)")
                    self.assertNotEqual(dark_color, light_color, "theme tokens must differ")
                    self.assertEqual(errors, [])
                finally:
                    browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_playwright_zero_gpu_cloud_mode_state(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")

        css_themes = (WOLFEDEN_DIR / "css" / "themes.css").read_text(encoding="utf-8")
        css_lan = (WOLFEDEN_DIR / "css" / "lan-compute-nodes.css").read_text(encoding="utf-8")
        js_lan = (WOLFEDEN_DIR / "js" / "lan-compute-nodes.js").read_text(encoding="utf-8")
        state: dict[str, Any] = {
            "payload": {
                "ok": True,
                "demo_mode": False,
                "rented_gpu_spend_locked": True,
                "default_profile": routes.DEFAULT_M4_PROFILE,
                "compute_mode": "cloud_only",
                "local_runtime_available": False,
            },
            "nodes": [],
        }
        httpd, url = _start_pool_ui(state, css_themes, css_lan, js_lan)
        try:
            with sync_playwright() as p:
                browser = launch_chromium_hermetic(p, headless=True)
                try:
                    page = browser.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    page.goto(url, wait_until="networkidle")

                    # Zero-GPU: a calm "Cloud / Subscription" topology, not an alarm.
                    page.wait_for_selector(".lan-nodes-empty:has-text('Cloud / Subscription mode')")
                    mode_badge = page.locator("#lcnPoolModeBadge")
                    self.assertEqual(mode_badge.get_attribute("data-pool-mode"), "cloud_only")
                    self.assertIn("lan-pill-cloud", mode_badge.get_attribute("class") or "")
                    self.assertEqual(mode_badge.text_content().strip(), "Cloud / Subscription Only")
                    self.assertEqual(page.locator("#lcnPoolCounts").count(), 0,
                                     "no Local/LAN count badge in cloud-only mode")
                    self.assertEqual(page.text_content("#lanComputeUsagePills .lan-pill-cloud").strip(),
                                     "Cloud / Subscription Mode")
                    card_text = page.text_content("#sec-lan-compute-nodes") or ""
                    self.assertIn("$0 Compute Pool", card_text)
                    self.assertNotIn("offline", card_text.lower())

                    # Light theme parity for the dashed muted cloud pill.
                    page.evaluate(
                        "() => { document.documentElement.setAttribute('data-theme', 'light');"
                        " document.documentElement.setAttribute('data-color-theme', 'green-day'); }")
                    cloud_pill = page.locator("#lanComputeUsagePills .lan-pill-cloud")
                    self.assertTrue(cloud_pill.is_visible())
                    self.assertEqual(errors, [])

                    # A local runtime that IS available must silence the claim:
                    # the fleet is not subscription-only, so no cloud pill.
                    state["payload"]["local_runtime_available"] = True
                    page.reload(wait_until="networkidle")
                    page.wait_for_selector(".lan-nodes-empty:has-text('No compute nodes configured yet')")
                    self.assertEqual(page.locator("#lanComputeUsagePills").count(), 0,
                                     "no fleet pills while a local runtime is available")
                    self.assertEqual(page.locator("#lcnPoolCounts").count(), 0)
                    self.assertEqual(errors, [])
                finally:
                    browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()