"""Hermetic tests for Compute & Model Node Adapter discovery (Bead wp-3qi.15, Wave 3A).

Covers:
1. ``TestDiscoveryAndOverride`` -- bundled + user discovery, defaults, deterministic
   ``(pluginId, id)`` ordering, non-compute plugin passthrough, env override, and
   user-over-bundled replacement by ``pluginId``.
2. ``TestCollisionAndValidation`` -- cross-plugin duplicate provider ID refusal
   (``DUPLICATE_PROVIDER_ID``, first winner kept), declarative runtime rejection,
   missing contract / invalid manifest isolation, and ``PREFLIGHT_NOT_READY``.
3. ``TestSymlinkAndCrashIsolation`` -- ``is_symlink()`` checked BEFORE ``is_dir()``,
   symlinked directory & manifest escape, ``PLUGIN_DIR_ESCAPES_ROOT``,
   ``MANIFEST_TOO_LARGE``, ``RecursionError`` isolation, BOM rejection,
   host-path redaction, and 100-error cap.
4. ``TestValidateProviderBaseUrl`` -- all three SSRF policies (``localhost_only``,
   ``lan_private``, ``https_only``), cloud metadata/link-local/unspecified blocks
   (including IPv4-mapped IPv6), userinfo rejection, control chars, malformed URLs,
   and invalid policies.
5. ``TestHttpEndpoint`` -- exact-match ``handle_get_plugin_compute_providers``
   returning ``200`` + ``Cache-Control: no-store`` and ``False`` for unrelated paths.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import plugin_compute_providers as pcp  # noqa: E402
import plugin_contracts as pc  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mk_provider(provider_id: str = "rtx-5090", **overrides) -> dict:
    provider = {
        "id": provider_id,
        "label": "RTX 5090 Local",
        "transport": "http",
        "baseUrlPolicy": "localhost_only",
        "capabilities": ["build", "review"],
        "maxConcurrency": 2,
        "healthCheckRpc": "rpc:compute.health",
    }
    provider.update(overrides)
    return provider


def _mk_manifest(
    plugin_id: str = "local.compute-demo",
    providers: list | None = None,
    **overrides,
) -> dict:
    manifest = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": plugin_id,
        "name": f"Plugin {plugin_id}",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": {"compute.provider": "^1.0.0"},
        "runtime": {"kind": "subprocess_rpc", "entry": "worker.py"},
        "contributes": {
            "computeProviders": providers if providers is not None else [_mk_provider()],
        },
    }
    manifest.update(overrides)
    return manifest


def _write_plugin(root: pathlib.Path, dirname: str, manifest: dict) -> pathlib.Path:
    plugin_dir = root / dirname
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = plugin_dir / "plugin.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest_path


def _codes(result: dict) -> set[str]:
    return {e["code"] for e in result.get("errors", [])}


class _FakeHandler:
    def __init__(self) -> None:
        self.calls: list[tuple[int, dict, dict | None]] = []

    def _json(self, status: int, payload: dict, extra_headers: dict | None = None) -> None:
        self.calls.append((status, payload, extra_headers))


# ---------------------------------------------------------------------------
# 1. Bundled + user discovery & override
# ---------------------------------------------------------------------------


class TestDiscoveryAndOverride(unittest.TestCase):
    def test_bundled_and_user_discovery_defaults_and_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled = pathlib.Path(tmpdir) / "bundled"
            user = pathlib.Path(tmpdir) / "user"
            bundled.mkdir()
            user.mkdir()

            minimal = {
                "id": "m4-pro",
                "label": "M4 Pro LAN",
                "transport": "quic",
                "capabilities": ["chat"],
                "healthCheckRpc": "rpc:compute.ping",
            }
            _write_plugin(
                bundled,
                "z_dir",
                _mk_manifest(
                    "local.zeta",
                    providers=[
                        _mk_provider("zeta-b", capabilities=["embed"], maxConcurrency=4),
                        _mk_provider("zeta-a", baseUrlPolicy="https_only"),
                    ],
                ),
            )
            _write_plugin(
                user,
                "a_dir",
                _mk_manifest("local.alpha", version="2.1.0", providers=[minimal]),
            )
            # Non-compute plugin must be skipped silently without errors.
            _write_plugin(
                bundled,
                "theme_only",
                {
                    "schema": pc.MANIFEST_SCHEMA,
                    "id": "local.theme-only",
                    "name": "Theme Only",
                    "version": "1.0.0",
                    "origin": "local",
                    "trustTier": "local_trusted",
                    "contracts": {"ui.themes": "^1.0.0"},
                    "runtime": {"kind": "declarative"},
                    "contributes": {},
                },
            )

            res = pcp.discover_compute_providers(bundled_dir=bundled, user_dir=user)
            self.assertTrue(res["ok"])
            self.assertEqual(res["schema"], "wolfeden-plugin-compute-providers.v1")
            self.assertEqual(res["errors"], [])

            self.assertEqual(
                [(p["pluginId"], p["id"]) for p in res["providers"]],
                [
                    ("local.alpha", "m4-pro"),
                    ("local.zeta", "zeta-a"),
                    ("local.zeta", "zeta-b"),
                ],
            )

            alpha = res["providers"][0]
            self.assertEqual(
                alpha,
                {
                    "id": "m4-pro",
                    "key": "provider:local.alpha:m4-pro",
                    "pluginId": "local.alpha",
                    "pluginName": "Plugin local.alpha",
                    "pluginVersion": "2.1.0",
                    "source": "user",
                    "label": "M4 Pro LAN",
                    "transport": "quic",
                    "baseUrlPolicy": "localhost_only",
                    "capabilities": ["chat"],
                    "maxConcurrency": 2,
                    "healthCheckRpc": "rpc:compute.ping",
                },
            )
            self.assertEqual(res["providers"][1]["source"], "bundled")
            self.assertEqual(res["providers"][1]["baseUrlPolicy"], "https_only")
            self.assertEqual(res["providers"][2]["maxConcurrency"], 4)

    def test_user_plugin_overrides_bundled_same_plugin_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled = pathlib.Path(tmpdir) / "bundled"
            user = pathlib.Path(tmpdir) / "user"
            bundled.mkdir()
            user.mkdir()

            _write_plugin(
                bundled,
                "local.shared",
                _mk_manifest(
                    "local.shared",
                    version="1.0.0",
                    providers=[_mk_provider("old-one"), _mk_provider("shared-id")],
                ),
            )
            _write_plugin(
                user,
                "local.shared",
                _mk_manifest(
                    "local.shared",
                    version="2.0.0",
                    providers=[_mk_provider("shared-id", label="User Override", maxConcurrency=8)],
                ),
            )

            res = pcp.discover_compute_providers(bundled_dir=bundled, user_dir=user)
            self.assertEqual(res["errors"], [])
            self.assertEqual(len(res["providers"]), 1)
            prov = res["providers"][0]
            self.assertEqual(prov["source"], "user")
            self.assertEqual(prov["pluginVersion"], "2.0.0")
            self.assertEqual(prov["label"], "User Override")
            self.assertEqual(prov["maxConcurrency"], 8)

    def test_missing_roots_return_empty_ok_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = pathlib.Path(tmpdir) / "does-not-exist"
            res = pcp.discover_compute_providers(bundled_dir=missing, user_dir=missing)
            self.assertEqual(
                res,
                {
                    "ok": True,
                    "schema": "wolfeden-plugin-compute-providers.v1",
                    "providers": [],
                    "errors": [],
                },
            )

    def test_env_override_for_default_user_plugins_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": tmpdir}):
                self.assertEqual(pcp.default_user_plugins_dir(), pathlib.Path(tmpdir))


# ---------------------------------------------------------------------------
# 2. Collision & validation isolation
# ---------------------------------------------------------------------------


class TestCollisionAndValidation(unittest.TestCase):
    def test_cross_plugin_duplicate_provider_id_keeps_first_winner(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled = pathlib.Path(tmpdir) / "bundled"
            user = pathlib.Path(tmpdir) / "user"
            bundled.mkdir()
            user.mkdir()

            _write_plugin(
                bundled,
                "p_first",
                _mk_manifest("local.alpha", providers=[_mk_provider("shared-gpu", label="Alpha GPU")]),
            )
            _write_plugin(
                bundled,
                "p_second",
                _mk_manifest("local.beta", providers=[_mk_provider("shared-gpu", label="Beta GPU")]),
            )
            _write_plugin(
                user,
                "p_user",
                _mk_manifest(
                    "local.gamma",
                    providers=[
                        _mk_provider("shared-gpu", label="Gamma GPU"),
                        _mk_provider("gamma-unique", label="Gamma Unique"),
                    ],
                ),
            )

            res = pcp.discover_compute_providers(bundled_dir=bundled, user_dir=user)
            self.assertEqual(
                [(p["pluginId"], p["id"]) for p in res["providers"]],
                [("local.alpha", "shared-gpu"), ("local.gamma", "gamma-unique")],
            )
            dup_errors = [e for e in res["errors"] if e["code"] == "DUPLICATE_PROVIDER_ID"]
            self.assertEqual(len(dup_errors), 2)
            self.assertEqual({e["pluginId"] for e in dup_errors}, {"local.beta", "local.gamma"})

    def test_invalid_and_declarative_plugins_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled = pathlib.Path(tmpdir) / "bundled"
            user = pathlib.Path(tmpdir) / "user"
            bundled.mkdir()
            user.mkdir()

            _write_plugin(
                bundled,
                "decl-bad",
                _mk_manifest(
                    "local.decl-bad",
                    trustTier="local_trusted",
                    runtime={"kind": "declarative"},
                ),
            )
            _write_plugin(
                bundled,
                "missing-contract",
                _mk_manifest("local.no-contract", contracts={"ui.themes": "^1.0.0"}),
            )
            _write_plugin(
                bundled,
                "good",
                _mk_manifest("local.good", providers=[_mk_provider("good-gpu")]),
            )

            res = pcp.discover_compute_providers(bundled_dir=bundled, user_dir=user)
            self.assertEqual([p["id"] for p in res["providers"]], ["good-gpu"])
            codes = _codes(res)
            self.assertIn("DECLARATIVE_CONTRIBUTION_NOT_ALLOWED", codes)
            self.assertIn("MISSING_REQUIRED_CONTRACT", codes)

    def test_preflight_not_ready_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled = pathlib.Path(tmpdir) / "bundled"
            user = pathlib.Path(tmpdir) / "user"
            bundled.mkdir()
            user.mkdir()
            _write_plugin(bundled, "blocked", _mk_manifest("local.blocked"))

            with mock.patch.object(pc, "preflight_plugin", return_value={"verdict": "BLOCKED"}):
                res = pcp.discover_compute_providers(bundled_dir=bundled, user_dir=user)
            self.assertEqual(res["providers"], [])
            self.assertIn("PREFLIGHT_NOT_READY", _codes(res))


# ---------------------------------------------------------------------------
# 3. Symlink, size, crash, redaction, and error-cap isolation
# ---------------------------------------------------------------------------


class TestSymlinkAndCrashIsolation(unittest.TestCase):
    def test_symlink_checked_before_is_dir_and_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled = pathlib.Path(tmpdir) / "bundled"
            user = pathlib.Path(tmpdir) / "user"
            bundled.mkdir()
            user.mkdir()
            evil_dir = bundled / "evil-link"
            evil_dir.mkdir()
            _write_plugin(bundled, "good", _mk_manifest("local.good"))

            call_order: list[str] = []
            orig_is_symlink = pathlib.Path.is_symlink
            orig_is_dir = pathlib.Path.is_dir

            def spy_is_symlink(self_path: pathlib.Path) -> bool:
                if self_path == evil_dir:
                    call_order.append("is_symlink")
                    return True
                return orig_is_symlink(self_path)

            def spy_is_dir(self_path: pathlib.Path) -> bool:
                if self_path == evil_dir:
                    call_order.append("is_dir")
                return orig_is_dir(self_path)

            with (
                mock.patch.object(pathlib.Path, "is_symlink", spy_is_symlink),
                mock.patch.object(pathlib.Path, "is_dir", spy_is_dir),
            ):
                res = pcp.discover_compute_providers(bundled_dir=bundled, user_dir=user)

            self.assertEqual(call_order, ["is_symlink"])
            self.assertIn("PLUGIN_SYMLINK_SKIPPED", _codes(res))
            self.assertEqual([p["pluginId"] for p in res["providers"]], ["local.good"])

    def test_manifest_symlink_escape_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled = pathlib.Path(tmpdir) / "bundled"
            user = pathlib.Path(tmpdir) / "user"
            bundled.mkdir()
            user.mkdir()
            outside = pathlib.Path(tmpdir) / "secret.json"
            outside.write_text(json.dumps(_mk_manifest("local.secret")), encoding="utf-8")

            link_plugin = bundled / "escape-plugin"
            link_plugin.mkdir()
            manifest_path = link_plugin / "plugin.json"
            manifest_path.write_text("{}", encoding="utf-8")

            orig_resolve = pathlib.Path.resolve

            def fake_resolve(self_path: pathlib.Path, strict: bool = False) -> pathlib.Path:
                if self_path == manifest_path:
                    return outside
                return orig_resolve(self_path, strict=strict)

            with mock.patch.object(pathlib.Path, "resolve", fake_resolve):
                res = pcp.discover_compute_providers(bundled_dir=bundled, user_dir=user)

            self.assertEqual(res["providers"], [])
            self.assertIn("MANIFEST_SYMLINK_ESCAPE", _codes(res))

    def test_manifest_too_large_recursion_bom_and_path_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled = pathlib.Path(tmpdir) / "bundled"
            user = pathlib.Path(tmpdir) / "user"
            bundled.mkdir()
            user.mkdir()

            # Oversized manifest (> 1,000,000 bytes)
            big_dir = bundled / "too-big"
            big_dir.mkdir()
            (big_dir / "plugin.json").write_bytes(b" " * (1_000_001))

            # BOM manifest
            bom_dir = bundled / "has-bom"
            bom_dir.mkdir()
            (bom_dir / "plugin.json").write_bytes(b"\xef\xbb\xbf{}")

            # Deeply nested JSON triggering RecursionError
            rec_dir = bundled / "too-deep"
            rec_dir.mkdir()
            nested = "[" * 2500 + "]" * 2500
            (rec_dir / "plugin.json").write_text(nested, encoding="utf-8")

            # Good plugin still loads
            _write_plugin(bundled, "good", _mk_manifest("local.good"))

            res = pcp.discover_compute_providers(bundled_dir=bundled, user_dir=user)
            self.assertEqual([p["pluginId"] for p in res["providers"]], ["local.good"])
            codes = _codes(res)
            self.assertIn("MANIFEST_TOO_LARGE", codes)
            self.assertIn("MANIFEST_PARSE_ERROR", codes)

            # Verify host-path redaction helper
            redacted = pcp._redact_paths(r"failed C:\Users\alice\secret\plugin.json and /home/alice/x")
            self.assertNotIn("alice", redacted)
            self.assertEqual(redacted.count("<path>"), 2)

    def test_error_cap_at_100(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled = pathlib.Path(tmpdir) / "bundled"
            user = pathlib.Path(tmpdir) / "user"
            bundled.mkdir()
            user.mkdir()

            for i in range(120):
                pdir = bundled / f"bad-{i:03d}"
                pdir.mkdir()
                (pdir / "plugin.json").write_text("{not-json", encoding="utf-8")

            res = pcp.discover_compute_providers(bundled_dir=bundled, user_dir=user)
            self.assertTrue(res["ok"])
            self.assertEqual(res["providers"], [])
            self.assertEqual(len(res["errors"]), 100)


# ---------------------------------------------------------------------------
# 4. SSRF / base URL policy checker
# ---------------------------------------------------------------------------


class TestValidateProviderBaseUrl(unittest.TestCase):
    def test_localhost_only(self) -> None:
        allowed = [
            "http://localhost:8085",
            "https://localhost:8443/v1",
            "http://127.0.0.1:11434",
            "http://[::1]:8100",
        ]
        for url in allowed:
            ok, reason = pcp.validate_provider_base_url(url, "localhost_only")
            self.assertTrue(ok, f"expected allowed for {url!r}, got {reason!r}")
            self.assertIsNone(reason)

        rejected = [
            "ftp://localhost:21",
            "http://127.0.0.2:8085",
            "http://192.168.1.50:8085",
            "http://10.0.0.5:8085",
            "http://169.254.169.254/latest/meta-data",
            "http://0.0.0.0:8085",
            "http://[::]:8085",
            "http://[fe80::1]:8085",
            "http://[::ffff:127.0.0.1]:8085",
            "http://example.com",
            "http://foo.localhost:8085",
            "http://user:pass@localhost:8085",
            "http://user@127.0.0.1:8085",
        ]
        for url in rejected:
            ok, reason = pcp.validate_provider_base_url(url, "localhost_only")
            self.assertFalse(ok, f"expected rejected for {url!r}")
            self.assertIsInstance(reason, str)

    def test_lan_private(self) -> None:
        allowed = [
            "http://localhost:8085",
            "http://127.0.0.1:8085",
            "http://[::1]:8085",
            "http://10.1.2.3:8085",
            "http://172.16.0.1:8085",
            "http://172.31.255.254:8085",
            "http://192.168.1.42:11434/v1",
            "https://[fd00::1]:8443",
            "http://[fc00::42]:8085",
        ]
        for url in allowed:
            ok, reason = pcp.validate_provider_base_url(url, "lan_private")
            self.assertTrue(ok, f"expected allowed for {url!r}, got {reason!r}")
            self.assertIsNone(reason)

        rejected = [
            "http://8.8.8.8:8085",
            "http://172.15.255.254:8085",
            "http://172.32.0.1:8085",
            "http://169.254.169.254/latest/meta-data",
            "http://[::ffff:169.254.169.254]/latest",
            "http://[fe80::1]:8085",
            "http://0.0.0.0:8085",
            "http://example.com:8085",
            "https://my-mac.local:8085",
            "http://[2606:4700:4700::1111]:8085",
            "http://user:pass@192.168.1.10:8085",
            "ws://192.168.1.10:8085",
        ]
        for url in rejected:
            ok, reason = pcp.validate_provider_base_url(url, "lan_private")
            self.assertFalse(ok, f"expected rejected for {url!r}")
            self.assertIsInstance(reason, str)

    def test_https_only(self) -> None:
        allowed = [
            "https://api.example.com/v1",
            "https://8.8.8.8:8443",
            "https://[2606:4700:4700::1111]:443",
        ]
        for url in allowed:
            ok, reason = pcp.validate_provider_base_url(url, "https_only")
            self.assertTrue(ok, f"expected allowed for {url!r}, got {reason!r}")
            self.assertIsNone(reason)

        rejected = [
            "http://api.example.com/v1",
            "https://localhost:8443",
            "https://sub.localhost:8443",
            "https://127.0.0.1:8443",
            "https://[::1]:8443",
            "https://169.254.169.254/latest/meta-data",
            "https://[::ffff:169.254.169.254]/latest",
            "https://[fe80::1]:8443",
            "https://0.0.0.0:8443",
            "https://[::]:8443",
            "https://user:pass@api.example.com/v1",
        ]
        for url in rejected:
            ok, reason = pcp.validate_provider_base_url(url, "https_only")
            self.assertFalse(ok, f"expected rejected for {url!r}")
            self.assertIsInstance(reason, str)

    def test_malformed_inputs_and_invalid_policy(self) -> None:
        bad_inputs = [
            None,
            123,
            "",
            "http://localhost:8085\r\nX-Injected: 1",
            "http://localhost:8085\x00",
            "http://localhost:8085 /bad",
            "http:///no-host",
            "http://localhost:99999",
            "http://[::1",
            "localhost:8085",
            "http://[fe80::1%25eth0]:8085",
        ]
        for url in bad_inputs:
            ok, reason = pcp.validate_provider_base_url(url, "localhost_only")  # type: ignore[arg-type]
            self.assertFalse(ok, f"expected rejected for {url!r}")
            self.assertIsInstance(reason, str)

        ok, reason = pcp.validate_provider_base_url("http://localhost:8085", "public_any")
        self.assertFalse(ok)
        self.assertIsInstance(reason, str)


# ---------------------------------------------------------------------------
# 5. HTTP endpoint delegation
# ---------------------------------------------------------------------------


class TestHttpEndpoint(unittest.TestCase):
    def test_exact_match_serves_200_no_store(self) -> None:
        handler = _FakeHandler()
        fake_payload = {
            "ok": True,
            "schema": "wolfeden-plugin-compute-providers.v1",
            "providers": [],
            "errors": [],
        }
        with mock.patch.object(pcp, "discover_compute_providers", return_value=fake_payload):
            handled = pcp.handle_get_plugin_compute_providers(handler, "/api/plugins/compute-providers")

        self.assertTrue(handled)
        self.assertEqual(len(handler.calls), 1)
        status, payload, headers = handler.calls[0]
        self.assertEqual(status, 200)
        self.assertEqual(payload, fake_payload)
        self.assertEqual(headers, {"Cache-Control": "no-store"})

    def test_unrelated_paths_return_false(self) -> None:
        handler = _FakeHandler()
        for other in (
            "/api/plugins/composer-actions",
            "/api/plugins/compute-providers/",
            "/api/plugins/compute-providers?x=1",
            "/api/health",
        ):
            self.assertFalse(pcp.handle_get_plugin_compute_providers(handler, other))
        self.assertEqual(handler.calls, [])


if __name__ == "__main__":
    unittest.main()
