"""Tests for P1 Bead wp-1j5.13: $0 M4 Pro LAN Compute spillover & circuit-breaker."""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import providers  # noqa: E402
import remote_basalt_adapter as rba  # noqa: E402
import remote_node_registry as rnr  # noqa: E402


def _write_registry(tmp_dir: str, nodes: list[dict]) -> pathlib.Path:
    path = pathlib.Path(tmp_dir) / "remote-nodes.json"
    path.write_text(json.dumps({"version": 1, "nodes": nodes}), encoding="utf-8")
    return path


class TestM4LanSpillover(unittest.TestCase):
    def setUp(self) -> None:
        rba.reset_lan_circuit_breaker()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = self._tmp.name

    def tearDown(self) -> None:
        rba.reset_lan_circuit_breaker()
        self._tmp.cleanup()

    def _m4_node(self, **overrides) -> dict:
        node = {
            "node_id": "m4-pro-48g",
            "label": "MacBook Pro M4 Pro 48GB",
            "node_class": "lan_compute",
            "base_url": "http://100.88.12.34:8086",
            "engine": "llama-cpp",
            "max_slots": 2,
            "context_ceiling": 65536,
            "credential_env_ref": "WOLFEPACK_LAN_M4_TOKEN",
            "enabled": True,
        }
        node.update(overrides)
        return node

    def test_rented_gpu_spend_lock_untouched(self) -> None:
        self.assertTrue(rnr.RENTED_GPU_SPEND_LOCKED)
        reg = _write_registry(
            self.tmp_dir,
            [
                {
                    "node_id": "runpod-5090",
                    "label": "RunPod 5090",
                    "node_class": "rented_gpu",
                    "base_url": "https://pod.example.com",
                    "engine": "vllm",
                    "max_slots": 4,
                    "enabled": True,
                    "spend_locked": False,
                }
            ],
        )
        res = rba.select_lan_compute_spillover_target(
            role="pup",
            label="docs-cleanup",
            registry_path=reg,
            probe_fn=lambda *a, **kw: (True, ""),
        )
        self.assertFalse(res["selected"])
        self.assertEqual(res["reason"], "no_enabled_lan_node")
        self.assertEqual(res["fallback"], "helium")

    def test_selects_enabled_lan_compute_with_env_token_and_fingerprint(self) -> None:
        reg = _write_registry(self.tmp_dir, [self._m4_node(max_slots=8)])
        secret = "super-secret-m4-lan-token-12345"
        res = rba.select_lan_compute_spillover_target(
            role="pup",
            label="refactor-docs-helper",
            active_lan_slots=1,
            registry_path=reg,
            environ={"WOLFEPACK_LAN_M4_TOKEN": secret},
            probe_fn=lambda url, auth_token, timeout_s, **kw: (auth_token == secret and timeout_s <= 2.0, ""),
        )
        self.assertTrue(res["selected"])
        self.assertEqual(res["reason"], "lan_compute_selected")
        target = res["target"]
        self.assertEqual(target["node_id"], "m4-pro-48g")
        self.assertEqual(target["node_class"], "lan_compute")
        # wp-pi2.2: the operator's cap is honoured (clamped 1..16), the old
        # hard "<= 2" cap is gone.
        self.assertEqual(target["max_slots"], 8)
        self.assertEqual(target["bearer_token"], secret)
        self.assertTrue(target["token_fingerprint"].startswith("sha256:"))
        self.assertNotIn(secret, res["detail"])

    def test_slot_cap_is_the_operators_up_to_sixteen(self) -> None:
        """wp-pi2.2: per-node ``max_slots`` clamped 1..16, no hard 2-cap."""
        reg = _write_registry(self.tmp_dir, [self._m4_node(max_slots=8)])
        probe = lambda *a, **kw: (True, "")  # noqa: E731

        # An 8-slot node at 8 active is full; at 7 it is selected and reports 8.
        res = rba.select_lan_compute_spillover_target(
            role="pup", label="ui-polish", active_lan_slots=8,
            registry_path=reg, probe_fn=probe,
        )
        self.assertFalse(res["selected"])
        self.assertEqual(res["reason"], "lan_slots_full")
        self.assertEqual(res["fallback"], "helium")

        res_map = rba.select_lan_compute_spillover_target(
            role="pup", label="ui-polish", active_lan_slots={"m4-pro-48g": 8},
            registry_path=reg, probe_fn=probe,
        )
        self.assertFalse(res_map["selected"])
        self.assertEqual(res_map["reason"], "lan_slots_full")

        room = rba.select_lan_compute_spillover_target(
            role="pup", label="ui-polish", active_lan_slots=7,
            registry_path=reg, probe_fn=probe,
        )
        self.assertTrue(room["selected"])
        self.assertEqual(room["target"]["max_slots"], 8)

        # Above the 16 ceiling the cap clamps; below it the floor holds.
        huge_dir = os.path.join(self.tmp_dir, "huge")
        os.makedirs(huge_dir, exist_ok=True)
        huge = _write_registry(huge_dir, [self._m4_node(max_slots=99)])
        over = rba.select_lan_compute_spillover_target(
            role="pup", label="ui-polish", active_lan_slots=16,
            registry_path=huge, probe_fn=probe,
        )
        self.assertFalse(over["selected"])
        self.assertEqual(over["reason"], "lan_slots_full")
        under = rba.select_lan_compute_spillover_target(
            role="pup", label="ui-polish", active_lan_slots=15,
            registry_path=huge, probe_fn=probe,
        )
        self.assertTrue(under["selected"])
        self.assertEqual(under["target"]["max_slots"], rba.LAN_MAX_SLOTS_CAP)

        single_dir = os.path.join(self.tmp_dir, "single")
        os.makedirs(single_dir, exist_ok=True)
        single = _write_registry(single_dir, [self._m4_node(max_slots=1)])
        one = rba.select_lan_compute_spillover_target(
            role="pup", label="ui-polish", active_lan_slots=1,
            registry_path=single, probe_fn=probe,
        )
        self.assertFalse(one["selected"])
        self.assertEqual(one["reason"], "lan_slots_full")

    def test_ssrf_and_public_ip_rejected(self) -> None:
        bad_urls = [
            "http://8.8.8.8:8086",
            "https://api.openai.com",
            "http://169.254.169.254/latest/meta-data",
            "http://metadata.google.internal",
            "http://user:pass@192.168.1.20:8086",
            "file:///etc/passwd",
            "http://0x7f000001:8086",
            "http://192.168.1.20:8086?foo=bar",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                reg = _write_registry(self.tmp_dir, [self._m4_node(base_url=url)])
                res = rba.select_lan_compute_spillover_target(
                    role="pup",
                    label="routine-task",
                    registry_path=reg,
                    probe_fn=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("probe must not be called")),
                )
                self.assertFalse(res["selected"])
                self.assertEqual(res["reason"], "no_enabled_lan_node")
                self.assertEqual(res["fallback"], "helium")

    def test_private_lan_variants_allowed(self) -> None:
        good_urls = [
            "http://192.168.1.42:8086",
            "http://10.0.0.9:8086",
            "http://172.16.4.5:8086",
            "http://100.70.1.2:8086",
            "http://macbook.tailnet.ts.net:8086",
            "http://m4-pro.local:8086",
            "http://127.0.0.1:8086",
        ]
        for url in good_urls:
            with self.subTest(url=url):
                reg = _write_registry(self.tmp_dir, [self._m4_node(base_url=url)])
                res = rba.select_lan_compute_spillover_target(
                    role="pup",
                    label="routine-task",
                    registry_path=reg,
                    probe_fn=lambda *a, **kw: (True, ""),
                )
                self.assertTrue(res["selected"], f"expected {url} to be allowed: {res}")

    def test_circuit_breaker_opens_on_consecutive_failures_and_recovers(self) -> None:
        reg = _write_registry(self.tmp_dir, [self._m4_node()])
        clock = [100.0]
        calls = [0]

        def failing_probe(*a, **kw):
            calls[0] += 1
            return False, "connection timed out"

        r1 = rba.select_lan_compute_spillover_target(
            role="pup",
            label="routine-task",
            registry_path=reg,
            probe_fn=failing_probe,
            now_fn=lambda: clock[0],
            failure_threshold=2,
            cooldown_s=60.0,
        )
        self.assertFalse(r1["selected"])
        self.assertEqual(r1["reason"], "lan_unreachable")
        self.assertEqual(calls[0], 1)

        r2 = rba.select_lan_compute_spillover_target(
            role="pup",
            label="routine-task",
            registry_path=reg,
            probe_fn=failing_probe,
            now_fn=lambda: clock[0],
            failure_threshold=2,
            cooldown_s=60.0,
        )
        self.assertFalse(r2["selected"])
        self.assertEqual(r2["reason"], "lan_circuit_open")
        self.assertEqual(calls[0], 2)

        # Inside cooldown window: probe is NOT called again.
        clock[0] = 130.0
        r3 = rba.select_lan_compute_spillover_target(
            role="pup",
            label="routine-task",
            registry_path=reg,
            probe_fn=failing_probe,
            now_fn=lambda: clock[0],
            failure_threshold=2,
            cooldown_s=60.0,
        )
        self.assertFalse(r3["selected"])
        self.assertEqual(r3["reason"], "lan_circuit_open")
        self.assertEqual(r3["fallback"], "helium")
        self.assertEqual(calls[0], 2)

        # After cooldown expires: probe runs again and recovers.
        clock[0] = 161.0
        r4 = rba.select_lan_compute_spillover_target(
            role="pup",
            label="routine-task",
            registry_path=reg,
            probe_fn=lambda *a, **kw: (True, ""),
            now_fn=lambda: clock[0],
            failure_threshold=2,
            cooldown_s=60.0,
        )
        self.assertTrue(r4["selected"])
        self.assertEqual(r4["reason"], "lan_compute_selected")

    def test_workload_exclusions(self) -> None:
        reg = _write_registry(self.tmp_dir, [self._m4_node()])
        blocked_cases = [
            {"priority": "P0", "label": "urgent-fix"},
            {"label": "security-audit"},
            {"label": "fix-oauth-refresh"},
            {"label": "auth-middleware"},
            {"label": "billing-webhook"},
            {"label": "payment-retry"},
            {"label": "stripe-checkout"},
            {"label": "rotate-secret"},
            {"label": "credential-store"},
            {"label": "cve-2026-1234"},
            {"label": "rbac-policy"},
            {"label": "tier-3-approval"},
            {"workload_class": "security"},
        ]
        for kwargs in blocked_cases:
            with self.subTest(kwargs=kwargs):
                res = rba.select_lan_compute_spillover_target(
                    registry_path=reg,
                    probe_fn=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("probe must not run for blocked task")),
                    **kwargs,
                )
                self.assertFalse(res["selected"])
                self.assertEqual(res["reason"], "workload_blocked")
                self.assertEqual(res["fallback"], "helium")

        # Benign word containing "auth" substring ("authoring") is allowed.
        ok_res = rba.select_lan_compute_spillover_target(
            role="pup",
            label="authoring-guide-docs",
            priority="P2",
            registry_path=reg,
            probe_fn=lambda *a, **kw: (True, ""),
        )
        self.assertTrue(ok_res["selected"])

    def test_token_redacted_in_errors_and_details(self) -> None:
        secret = "wp_lan_tok_VERY_SECRET_VALUE_999"
        reg = _write_registry(self.tmp_dir, [self._m4_node()])
        res = rba.select_lan_compute_spillover_target(
            role="pup",
            label="docs-update",
            registry_path=reg,
            environ={"WOLFEPACK_LAN_M4_TOKEN": secret},
            probe_fn=lambda *a, **kw: (False, f"HTTP 401 for Authorization: Bearer {secret}"),
        )
        self.assertFalse(res["selected"])
        self.assertNotIn(secret, res["detail"])
        self.assertIn("[REDACTED-SECRET]", res["detail"])
        self.assertNotIn(secret, rba.redact_token_value(f"token={secret}", secret))

    def test_providers_helpers(self) -> None:
        self.assertTrue(providers.is_lan_m4_model("lan-m4"))
        self.assertTrue(providers.is_lan_m4_model("lan-m4/qwen4-35b-a3b"))
        self.assertFalse(providers.is_lan_m4_model("local-basalt"))
        reg = _write_registry(self.tmp_dir, [self._m4_node()])
        res = providers.resolve_lan_compute_spillover(
            role="pup",
            label="helper-task",
            registry_path=reg,
            probe_fn=lambda *a, **kw: (True, ""),
        )
        self.assertTrue(res["selected"])
        self.assertEqual(res["target"]["node_id"], "m4-pro-48g")

    def test_probe_lan_node_health_refuses_redirects(self) -> None:
        target_hits: list[str] = []

        class _TargetHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                target_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
        target_port = target_srv.server_address[1]
        target_thread = threading.Thread(target=target_srv.serve_forever, daemon=True)
        target_thread.start()

        try:
            for code in (302, 307):
                with self.subTest(redirect_code=code):
                    target_hits.clear()

                    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
                        def do_GET(self) -> None:  # noqa: N802
                            self.send_response(code)
                            self.send_header("Location", f"http://127.0.0.1:{target_port}/health")
                            self.end_headers()

                        def log_message(self, format: str, *args) -> None:  # noqa: A002
                            return

                    redir_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
                    redir_port = redir_srv.server_address[1]
                    redir_thread = threading.Thread(target=redir_srv.serve_forever, daemon=True)
                    redir_thread.start()
                    try:
                        secret = "super-secret-lan-token=="
                        ok, err = rba.probe_lan_node_health(
                            f"http://127.0.0.1:{redir_port}",
                            auth_token=secret,
                            timeout_s=2.0,
                        )
                        self.assertFalse(ok)
                        self.assertIn("http_redirect_refused", err)
                        self.assertIn(str(code), err)
                        self.assertNotIn(secret, err)
                        self.assertEqual(target_hits, [], f"redirect target must receive 0 hits for HTTP {code}")
                    finally:
                        redir_srv.shutdown()
                        redir_srv.server_close()
                        redir_thread.join(timeout=2.0)
        finally:
            target_srv.shutdown()
            target_srv.server_close()
            target_thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
