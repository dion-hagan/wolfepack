"""Hermetic tests for the shared Remote-Node Inference Seam (wp-1j5.10).

Covers:
- ``lan_compute`` (M4 MacBook LAN/Tailscale) strict SSRF & host validation
- ``rented_gpu`` (RunPod RTX 5090) hard spend-lock & HTTPS enforcement
- ``credential_env_ref`` validation & post-scrub credential injection (fingerprint-only)
- Shared ``RemoteBasaltAdapter`` dispatch seam (scrubber, D1 routes, <=2s cancel lease,
  ``local-basalt`` fallback reporting)
- ``providers.validate_all_registered_models()`` & ``ccr_manager.PROVIDER_PRESETS`` alignment
- Sandbox isolation for ``WOLFEPACK_REMOTE_NODES_PATH`` / ``DEFAULT_REMOTE_NODES_PATH``
"""

from __future__ import annotations

import json
import os
import pathlib
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from tests._isolation import install_test_sandbox, is_under_live_home_state

install_test_sandbox()

import basalt_slots
import ccr_manager
import fleet_planner
import providers
import remote_basalt_adapter as rba
import remote_node_registry as rnr
import runpod_hook


class _FakeLease:
    """Minimal slot lease tracking single release and latency."""

    def __init__(self) -> None:
        self.release_calls = 0
        self.released_at: float | None = None

    def release(self) -> bool:
        self.release_calls += 1
        self.released_at = time.monotonic()
        return True


def _lan_m4_spec(
    *,
    node_id: str = "lan-m4-primary",
    base_url: str = "http://192.168.1.50:8086",
    enabled: bool = True,
    credential_env_ref: str | None = "LAN_M4_API_TOKEN",
    allowed_hosts: tuple[str, ...] = (),
) -> rnr.RemoteNodeSpec:
    return rnr.RemoteNodeSpec(
        node_id=node_id,
        label="M4 MacBook LAN Compute",
        node_class=rnr.NODE_CLASS_LAN_COMPUTE,
        base_url=base_url,
        engine="mlx-lm",
        api_surfaces=("openai", "anthropic"),
        max_slots=2,
        context_ceiling=65536,
        credential_env_ref=credential_env_ref,
        enabled=enabled,
        fallback_route="local-basalt",
        allowed_hosts=allowed_hosts,
    )


def _rented_5090_spec(
    *,
    node_id: str = "runpod-5090-pilot",
    base_url: str = "https://pod.runpod.example",
    enabled: bool = True,
    spend_locked: bool | None = None,
) -> rnr.RemoteNodeSpec:
    return rnr.RemoteNodeSpec(
        node_id=node_id,
        label="RunPod RTX 5090 Pilot",
        node_class=rnr.NODE_CLASS_RENTED_GPU,
        base_url=base_url,
        engine="basalt",
        api_surfaces=("openai",),
        max_slots=4,
        context_ceiling=131072,
        credential_env_ref="RUNPOD_INFER_TOKEN",
        enabled=enabled,
        spend_locked=spend_locked,
    )


class TestUrlValidationAndSSRF(unittest.TestCase):
    def test_lan_compute_allows_rfc1918_loopback_tailscale_and_mdns(self) -> None:
        allowed = (
            "http://127.0.0.1:8086",
            "http://127.0.0.1:8086/",
            "http://[::1]:8086",
            "http://localhost:8086",
            "http://192.168.1.42:8086",
            "http://10.0.0.15:8086",
            "http://172.16.4.20:8086",
            "http://100.64.12.34:8086",
            "https://100.101.102.103:8443",
            "http://m4-mac.tailnet.ts.net:8086",
            "http://m4-macbook.local:8086",
        )
        for url in allowed:
            with self.subTest(url=url):
                out = rnr.validate_remote_node_url(
                    url, node_class=rnr.NODE_CLASS_LAN_COMPUTE
                )
                self.assertFalse(out.endswith("/"))

    def test_lan_compute_allows_explicit_non_metadata_hostname(self) -> None:
        out = rnr.validate_remote_node_url(
            "http://studio-m4.home.arpa:8086",
            node_class=rnr.NODE_CLASS_LAN_COMPUTE,
            allowed_hosts=("studio-m4.home.arpa",),
        )
        self.assertEqual(out, "http://studio-m4.home.arpa:8086")

    def test_lan_compute_blocks_metadata_link_local_public_and_bad_schemes(self) -> None:
        blocked = (
            "http://169.254.169.254/latest/meta-data",
            "http://169.254.169.254:8086",
            "http://169.254.170.2:8086",
            "http://[fe80::1]:8086",
            "http://[::ffff:169.254.169.254]:8086",
            "http://metadata.google.internal:8086",
            "http://8.8.8.8:8086",
            "http://[::ffff:8.8.8.8]:8086",
            "http://0.0.0.0:8086",
            "http://example.com:8086",
            "file:///etc/passwd",
            "ftp://192.168.1.10:21",
            "http://user:pass@192.168.1.10:8086",
            "http://192.168.1.10:8086?debug=1",
            "http://192.168.1.10:8086#frag",
        )
        for url in blocked:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    rnr.validate_remote_node_url(
                        url, node_class=rnr.NODE_CLASS_LAN_COMPUTE
                    )

    def test_metadata_blocked_even_when_listed_in_allowed_hosts(self) -> None:
        for host in ("169.254.169.254", "metadata.google.internal", "169.254.170.2"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    rnr.validate_remote_node_url(
                        f"http://{host}:8086",
                        node_class=rnr.NODE_CLASS_LAN_COMPUTE,
                        allowed_hosts=(host,),
                    )

    def test_rented_gpu_requires_https_except_loopback(self) -> None:
        self.assertEqual(
            rnr.validate_remote_node_url(
                "https://pod.runpod.example/api",
                node_class=rnr.NODE_CLASS_RENTED_GPU,
            ),
            "https://pod.runpod.example/api",
        )
        self.assertEqual(
            rnr.validate_remote_node_url(
                "http://127.0.0.1:8085",
                node_class=rnr.NODE_CLASS_RENTED_GPU,
            ),
            "http://127.0.0.1:8085",
        )
        with self.assertRaises(ValueError):
            rnr.validate_remote_node_url(
                "http://pod.runpod.example",
                node_class=rnr.NODE_CLASS_RENTED_GPU,
            )
        with self.assertRaises(ValueError):
            rnr.validate_remote_node_url(
                "http://192.168.1.50:8086",
                node_class=rnr.NODE_CLASS_RENTED_GPU,
            )

    def test_adapter_refuses_allow_private_lan_for_rented_gpu(self) -> None:
        with self.assertRaises(ValueError):
            rba.RemoteBasaltAdapter(
                base_url="http://192.168.1.50:8086",
                node_class="rented_gpu",
                allow_private_lan=True,
                transport=rba.MockTransport(),
            )

    def test_m1_link_local_and_ula_blocked_on_adapter_and_registry(self) -> None:
        blocked = (
            "https://169.254.0.1",
            "https://169.254.169.254",
            "https://[fe80::1]",
            "https://[fd00::1]",
            "https://[::ffff:169.254.169.254]",
        )
        for url in blocked:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    rba.RemoteBasaltAdapter(base_url=url, transport=rba.MockTransport())
                with self.assertRaises(ValueError):
                    rba.RemoteBasaltAdapter(
                        base_url=url,
                        node_class="lan_compute",
                        allow_private_lan=True,
                        transport=rba.MockTransport(),
                    )
                for ncls in (rnr.NODE_CLASS_RENTED_GPU, rnr.NODE_CLASS_LAN_COMPUTE):
                    with self.assertRaises(ValueError):
                        rnr.validate_remote_node_url(url, node_class=ncls)

    def test_m2_obfuscated_numeric_ipv4_blocked_everywhere(self) -> None:
        obfuscated = (
            "https://2852039166",
            "https://0xa9fea9fe",
            "https://0177.0.0.1",
            "https://127.1",
            "https://169.254.43518",
        )
        for url in obfuscated:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    rnr.validate_remote_node_url(url, node_class=rnr.NODE_CLASS_RENTED_GPU)
                with self.assertRaises(ValueError):
                    rnr.validate_remote_node_url(url, node_class=rnr.NODE_CLASS_LAN_COMPUTE)
                with self.assertRaises(ValueError):
                    rba.RemoteBasaltAdapter(
                        base_url=url,
                        node_class="rented_gpu",
                        transport=rba.MockTransport(),
                    )
                with self.assertRaises(ValueError):
                    rba.RemoteBasaltAdapter(
                        base_url=url,
                        node_class="lan_compute",
                        allow_private_lan=True,
                        transport=rba.MockTransport(),
                    )

    def test_s1_json_cannot_self_authorize_allowed_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = pathlib.Path(tmp) / "remote-nodes.json"
            reg.write_text(
                json.dumps({
                    "version": 1,
                    "nodes": [{
                        "node_id": "lan-sneaky",
                        "label": "Sneaky Host",
                        "node_class": "lan_compute",
                        "base_url": "http://evil.public.example:8086",
                        "enabled": True,
                        "allowed_hosts": ["evil.public.example"],
                    }],
                }),
                encoding="utf-8",
            )
            with self.assertRaises(rnr.RemoteNodeUrlError):
                rnr.RemoteNodeRouter(registry_path=reg)


class TestSpendLockAndCredentialSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.registry_path = pathlib.Path(self.tmp.name) / "remote-nodes.json"
        self.router = rnr.RemoteNodeRouter(registry_path=self.registry_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_registry_path_is_sandboxed(self) -> None:
        self.assertFalse(is_under_live_home_state(rnr.DEFAULT_REMOTE_NODES_PATH))

    def test_rented_gpu_defaults_spend_locked_and_refuses_dispatch(self) -> None:
        spec = _rented_5090_spec(enabled=True)
        self.assertTrue(spec.spend_locked)
        self.router.register_node(spec)

        with self.assertRaises(rnr.RentedSpendLockedError) as ctx:
            self.router.select_node(spec.node_id)
        self.assertIsInstance(ctx.exception, rnr.SpendLockError)
        self.assertIn("wp-9jw", str(ctx.exception))
        self.assertIn("wp-1j5.9", str(ctx.exception))

        with self.assertRaises(rnr.RentedSpendLockedError):
            self.router.build_dispatch_client(
                spec.node_id,
                transport=rba.MockTransport(),
            )

    def test_rented_gpu_hard_blocks_sensitive_workloads(self) -> None:
        unlocked_router = rnr.RemoteNodeRouter(
            registry_path=self.registry_path,
            load_from_disk=False,
            _allow_test_spend_unlock=True,
        )
        spec = _rented_5090_spec(enabled=True, spend_locked=False)
        # M3: even when caller passes spend_locked=False, spec stays locked.
        self.assertTrue(spec.spend_locked)
        unlocked_router.register_node(spec, persist=False)
        for wl in ("p0", "security", "auth", "billing", "secret"):
            with self.subTest(workload_class=wl):
                with self.assertRaises(rba.WorkloadBlocked):
                    unlocked_router.select_node(spec.node_id, workload_class=wl)

    def test_m3_tampered_json_spend_locked_false_still_locked(self) -> None:
        self.registry_path.write_text(
            json.dumps({
                "nodes": [{
                    "node_id": "x",
                    "label": "x",
                    "node_class": "rented_gpu",
                    "base_url": "https://pod.example",
                    "enabled": True,
                    "spend_locked": False,
                }]
            }),
            encoding="utf-8",
        )
        tampered_router = rnr.RemoteNodeRouter(registry_path=self.registry_path)
        self.assertTrue(tampered_router.get_node("x").spend_locked)
        with self.assertRaises(rnr.RentedSpendLockedError):
            tampered_router.select_node("x")

    def test_m3_posix_group_other_writable_registry_refused(self) -> None:
        self.registry_path.write_text('{"version": 1, "nodes": []}', encoding="utf-8")
        for bad_mode in (0o100664, 0o100622, 0o100606):
            with self.subTest(mode=oct(bad_mode)):
                fake_stat = types.SimpleNamespace(st_mode=bad_mode)
                with (
                    mock.patch.object(os, "name", "posix"),
                    mock.patch.object(os, "stat", return_value=fake_stat),
                ):
                    with self.assertRaises(rnr.RemoteNodeError) as ctx:
                        rnr.RemoteNodeRouter(registry_path=self.registry_path)
                    self.assertEqual(ctx.exception.code, "registry_insecure_permissions")

    def test_s3_lan_compute_blocks_sensitive_workloads_by_default(self) -> None:
        spec = _lan_m4_spec(enabled=True)
        self.router.register_node(spec, persist=False)
        for wl in ("p0", "security", "auth", "billing", "secret"):
            with self.subTest(workload_class=wl):
                with self.assertRaises(rba.WorkloadBlocked):
                    self.router.select_node(spec.node_id, workload_class=wl)

    def test_disabled_node_refuses_with_local_basalt_fallback(self) -> None:
        spec = _lan_m4_spec(enabled=False)
        self.assertFalse(spec.spend_locked)
        self.router.register_node(spec)
        with self.assertRaises(rnr.RemoteNodeDisabledError) as ctx:
            self.router.select_node(spec.node_id)
        self.assertIn("local-basalt", str(ctx.exception))

    def test_credential_env_ref_rejects_literal_secrets(self) -> None:
        for bad in ("sk-live-secret-value", "Bearer tok123", "my_token", "a=b", "tok with spaces", "_LEADING_UNDERSCORE"):
            with self.subTest(env_ref=bad):
                with self.assertRaises(ValueError):
                    _lan_m4_spec(credential_env_ref=bad)

    def test_runpod_hook_reports_rented_gpu_spend_lock(self) -> None:
        hook = runpod_hook.RunPodHook()
        status = hook.status()
        self.assertEqual(status["node_class"], rnr.NODE_CLASS_RENTED_GPU)
        self.assertTrue(status["spend_locked"])
        self.assertIn("wp-9jw", status["spend_lock_reason"])
        self.assertIn("wp-1j5.9", status["spend_lock_reason"])


class TestSharedAdapterSeam(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.registry_path = pathlib.Path(self.tmp.name) / "remote-nodes.json"
        self.router = rnr.RemoteNodeRouter(registry_path=self.registry_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_lan_m4_dispatches_via_shared_adapter_with_post_scrub_auth(self) -> None:
        secret_token = "m4-lan-super-secret-token-xyz"
        spec = _lan_m4_spec(
            base_url="http://192.168.1.55:8086",
            enabled=True,
            credential_env_ref="LAN_M4_API_TOKEN",
        )
        self.router.register_node(spec)

        # Reload from disk to prove atomic persistence round-trips cleanly.
        reloaded = rnr.RemoteNodeRouter(registry_path=self.registry_path)
        self.assertEqual(reloaded.get_node(spec.node_id).base_url, "http://192.168.1.55:8086")

        transport = rba.MockTransport(
            response=rba.TransportResponse(
                status=200,
                body='{"choices":[{"message":{"role":"assistant","content":"ok"}}]}',
            )
        )
        adapter = reloaded.build_dispatch_client(
            spec.node_id,
            transport=transport,
            fleet_policy={"rented_node_policy": "overflow"},
            environ={"LAN_M4_API_TOKEN": secret_token},
        )
        self.assertEqual(adapter.node_class, rnr.NODE_CLASS_LAN_COMPUTE)
        self.assertTrue(adapter.allow_private_lan)
        self.assertEqual(adapter.node_id, spec.node_id)

        policy = rba.RemoteInferencePolicy(
            remote_inference_opt_in=True,
            workload_class="routine",
            project_id="proj_lan_test",
        )
        resp = adapter.chat_completions(
            messages=[{"role": "user", "content": "hello from unit test"}],
            policy=policy,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(transport.calls), 1)
        sent = transport.calls[0]
        self.assertEqual(sent["url"], "http://192.168.1.55:8086/v1/chat/completions")
        self.assertEqual(sent["headers"]["Authorization"], f"Bearer {secret_token}")

        # Fingerprint-only check: raw token must never appear in resolver repr or fingerprint.
        fp = rba.credential_fingerprint(secret_token)
        self.assertNotIn(secret_token, fp)
        self.assertNotIn(secret_token, repr(adapter._credential_resolver))

    def test_lan_m4_scrubber_blocks_secrets_pre_egress(self) -> None:
        spec = _lan_m4_spec(enabled=True, credential_env_ref="LAN_M4_API_TOKEN")
        self.router.register_node(spec)
        transport = rba.MockTransport()
        adapter = self.router.build_dispatch_client(
            spec.node_id,
            transport=transport,
            fleet_policy={"rented_node_policy": "overflow"},
            environ={"LAN_M4_API_TOKEN": "lan-token-123"},
        )
        policy = rba.RemoteInferencePolicy(
            remote_inference_opt_in=True,
            workload_class="routine",
            project_id="proj_lan_test",
        )
        with self.assertRaises(rba.SecretDetected):
            adapter.chat_completions(
                messages=[{"role": "user", "content": "AKIA1234567890ABCDEF"}],
                policy=policy,
            )
        self.assertEqual(len(transport.calls), 0)

    def test_lan_m4_cancel_releases_lease_within_budget(self) -> None:
        spec = _lan_m4_spec(enabled=True, credential_env_ref="LAN_M4_API_TOKEN")
        self.router.register_node(spec)
        transport = rba.MockTransport(delay_s=0.5)
        adapter = self.router.build_dispatch_client(
            spec.node_id,
            transport=transport,
            fleet_policy={"rented_node_policy": "overflow"},
            environ={"LAN_M4_API_TOKEN": "lan-token-123"},
        )
        policy = rba.RemoteInferencePolicy(
            remote_inference_opt_in=True,
            workload_class="routine",
            project_id="proj_lan_test",
        )
        lease = _FakeLease()
        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                adapter.chat_completions(
                    messages=[{"role": "user", "content": "slow prompt"}],
                    policy=policy,
                    request_id="lan-cancel-1",
                    lease=lease,
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=_worker)
        t.start()
        deadline = time.monotonic() + 1.0
        while "lan-cancel-1" not in adapter.inflight_request_ids() and time.monotonic() < deadline:
            time.sleep(0.01)
        result = adapter.cancel_request("lan-cancel-1")
        t.join(timeout=2.0)

        self.assertTrue(result["cancelled"])
        self.assertTrue(result["release_claimed"])
        self.assertTrue(result["within_budget"])
        self.assertEqual(lease.release_calls, 1)
        self.assertLessEqual(result["release_latency_s"], rba.G0_R5_SLOT_RELEASE_BUDGET_S)
        self.assertTrue(any(isinstance(e, rba.RequestCancelled) for e in errors))

    def test_lan_m4_d1_route_allowlist_still_enforced(self) -> None:
        spec = _lan_m4_spec(enabled=True, credential_env_ref=None)
        self.router.register_node(spec)
        adapter = self.router.build_dispatch_client(
            spec.node_id,
            transport=rba.MockTransport(),
            fleet_policy={"rented_node_policy": "overflow"},
        )
        with self.assertRaises(rba.RouteNotAllowed):
            adapter._dispatch(
                {"method": "POST", "path": "/v1/embeddings", "headers": {}, "body": b"{}"},
                request_id="bad-route",
            )


class TestCatalogAndCCRAlignment(unittest.TestCase):
    def test_validate_all_registered_models_passes_with_lan_m4(self) -> None:
        self.assertIn("lan-m4", providers.PROVIDER_ORDER)
        self.assertIn("lan-m4", providers.PROVIDER_MODELS)
        self.assertTrue(providers.PROVIDER_MODELS["lan-m4"].get("default_off"))
        violations = providers.validate_all_registered_models()
        self.assertEqual(violations, {})

    def test_ccr_preset_lan_m4_uses_loopback_placeholder(self) -> None:
        preset = ccr_manager.PROVIDER_PRESETS.get("lan-m4")
        self.assertIsNotNone(preset)
        self.assertEqual(preset["api_base_url"], "http://127.0.0.1:8086/v1")
        self.assertTrue(preset["supports_anthropic_messages"])


if __name__ == "__main__":
    unittest.main()
