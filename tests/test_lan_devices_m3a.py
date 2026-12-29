"""Hermetic tests for Mobile Companion M3-A device pairing (wp-kzl.6)."""

from __future__ import annotations

import base64
import json
import pathlib
import re
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import tests._isolation as _isolation  # noqa: F401 — installs sandbox before wolfeden imports

import lan_devices
import lan_devices_routes
import lan_hub
import server as _server


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _new_keypair() -> tuple[Ed25519PrivateKey, bytes, str]:
    priv = Ed25519PrivateKey.generate()
    pub_bytes = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return priv, pub_bytes, _b64u(pub_bytes)


def _sign_pair(priv: Ed25519PrivateKey, challenge_id: str, secret: str, pub_bytes: bytes) -> str:
    msg = lan_devices.build_pair_proof_message(challenge_id, secret, pub_bytes)
    return _b64u(priv.sign(msg))


class _FakeHandler:
    """Minimal stand-in for server.py's HTTP handler used by route modules."""

    def __init__(self, *, is_human: bool = True, body: dict | None = None):
        self.is_human = is_human
        self._body = body or {}
        self.status: int | None = None
        self.payload: dict | None = None
        self.headers: dict[str, str] = {}

    def _json(self, status: int, payload: dict, extra_headers=None) -> None:
        self.status = status
        self.payload = payload

    def _read_json_body(self) -> dict:
        return self._body

    def _drain_unread_body(self) -> None:
        return None

    def _lan_hub_bound_host(self) -> str:
        return "127.0.0.1"

    def _lan_hub_bound_port(self) -> int:
        return 8765

    def _require_human_caller(self, *, agent_code="human_approval_required", agent_msg="", drain_body=False):
        if self.is_human:
            return {"authenticated": True, "kind": "human"}
        self._json(403, {"ok": False, "error": agent_code, "code": agent_code, "message": agent_msg})
        return None


class TestLanDevicesRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self.devices_path = root / "lan-devices.json"
        self.audit_path = root / "lan-devices-audit.jsonl"
        self.reg = lan_devices.DevicePairingRegistry(
            devices_path=self.devices_path,
            audit_path=self.audit_path,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _pair_device(self, label: str = "Dion's iPhone", now: float = 1_700_000_000.0):
        ch = self.reg.create_challenge("http://192.168.1.10:8765", now=now)
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig_b64 = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        ok, body, status = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret=ch["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=sig_b64,
            label=label,
            sas_confirmed=True,
            now=now + 5,
        )
        self.assertTrue(ok, body)
        self.assertEqual(status, 201)
        return ch, body

    def test_derive_sas_deterministic_and_crockford(self) -> None:
        sas1 = lan_devices.derive_sas("ch_abc123", "secret_xyz")
        sas2 = lan_devices.derive_sas("ch_abc123", "secret_xyz")
        sas3 = lan_devices.derive_sas("ch_abc123", "secret_other")
        self.assertEqual(sas1, sas2)
        self.assertNotEqual(sas1, sas3)
        self.assertRegex(sas1, r"^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")
        for forbidden in ("I", "L", "O", "U"):
            self.assertNotIn(forbidden, sas1)

    def test_full_pairing_lifecycle_and_verify(self) -> None:
        now = 1_700_000_000.0
        ch, body = self._pair_device("Test Phone", now=now)
        self.assertIn("<svg", ch["qr_svg"])
        self.assertEqual(body["scopes"], ["read"])
        self.assertEqual(body["expires_in"], lan_devices.SESSION_TOKEN_TTL_SEC)
        self.assertNotIn("signing_key_b64", body["device"])
        self.assertNotIn("refresh_jti", body["device"])

        ok, claims, code = self.reg.verify_session_token(body["session_token"], now=now + 10)
        self.assertTrue(ok, code)
        self.assertEqual(claims["device_id"], body["device"]["device_id"])
        self.assertEqual(claims["scopes"], ["read"])

        # Expired session token fails closed.
        ok2, _c2, code2 = self.reg.verify_session_token(
            body["session_token"],
            now=now + lan_devices.SESSION_TOKEN_TTL_SEC + 10,
        )
        self.assertFalse(ok2)
        self.assertEqual(code2, "session_expired")

        # Audit log never leaks challenge secret, tokens, or signing key.
        raw_audit = self.audit_path.read_text(encoding="utf-8")
        self.assertNotIn(ch["secret"], raw_audit)
        self.assertNotIn(body["session_token"], raw_audit)
        self.assertNotIn(body["refresh_token"], raw_audit)
        raw_state = json.loads(self.devices_path.read_text(encoding="utf-8"))
        self.assertNotIn(raw_state["signing_key_b64"], raw_audit)

    def test_rejects_missing_sas_confirmation(self) -> None:
        now = 1_700_000_000.0
        ch = self.reg.create_challenge("http://127.0.0.1:8765", now=now)
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig_b64 = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        ok, body, status = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret=ch["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=sig_b64,
            label="Phone",
            sas_confirmed=False,
            now=now + 1,
        )
        self.assertFalse(ok)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "sas_confirmation_required")

    def test_rejects_expired_and_replayed_challenge(self) -> None:
        now = 1_700_000_000.0
        ch = self.reg.create_challenge("http://127.0.0.1:8765", now=now)
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig_b64 = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)

        ok, body, status = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret=ch["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=sig_b64,
            label="Late Phone",
            sas_confirmed=True,
            now=now + 61.0,
        )
        self.assertFalse(ok)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "challenge_expired")

        ch2, _paired = self._pair_device("First Use", now=now)
        ok2, body2, status2 = self.reg.accept_pairing(
            challenge_id=ch2["challenge_id"],
            secret=ch2["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=_sign_pair(priv, ch2["challenge_id"], ch2["secret"], pub_bytes),
            label="Replay Phone",
            sas_confirmed=True,
            now=now + 10,
        )
        self.assertFalse(ok2)
        self.assertEqual(status2, 409)
        self.assertEqual(body2["error"], "challenge_already_used")

    def test_rejects_wrong_secret_and_wrong_signature(self) -> None:
        now = 1_700_000_000.0
        ch = self.reg.create_challenge("http://127.0.0.1:8765", now=now)
        priv, pub_bytes, pub_b64 = _new_keypair()
        bad_priv, _bp, _bpb = _new_keypair()

        # Wrong secret
        sig_ok = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        ok, body, status = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret="wrong-secret-value",
            pubkey_b64=pub_b64,
            proof_sig_b64=sig_ok,
            label="Phone",
            sas_confirmed=True,
            now=now + 1,
        )
        self.assertFalse(ok)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "invalid_challenge_secret")

        # Wrong Ed25519 signature (signed by different private key)
        bad_sig = _sign_pair(bad_priv, ch["challenge_id"], ch["secret"], pub_bytes)
        ok2, body2, status2 = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret=ch["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=bad_sig,
            label="Phone",
            sas_confirmed=True,
            now=now + 2,
        )
        self.assertFalse(ok2)
        self.assertEqual(status2, 401)
        self.assertEqual(body2["error"], "invalid_proof_signature")

    def test_brute_force_secret_locks_out_challenge(self) -> None:
        now = 1_700_000_000.0
        ch = self.reg.create_challenge("http://127.0.0.1:8765", now=now)
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig_ok = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        for _ in range(lan_devices.MAX_FAILED_ATTEMPTS_PER_CHALLENGE):
            self.reg.accept_pairing(
                challenge_id=ch["challenge_id"],
                secret="wrong",
                pubkey_b64=pub_b64,
                proof_sig_b64=sig_ok,
                label="Phone",
                sas_confirmed=True,
                now=now + 1,
            )
        # Even the real secret is now rejected as already used.
        ok, body, status = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret=ch["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=sig_ok,
            label="Phone",
            sas_confirmed=True,
            now=now + 2,
        )
        self.assertFalse(ok)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "challenge_already_used")

    def test_revoke_single_device_keeps_other_alive(self) -> None:
        now = 1_700_000_000.0
        _c1, d1 = self._pair_device("Phone One", now=now)
        _c2, d2 = self._pair_device("Phone Two", now=now + 1)

        ok, body, status = self.reg.revoke_device(d1["device"]["device_id"], confirm_label="wrong")
        self.assertFalse(ok)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "confirm_label_mismatch")

        ok2, _b2, status2 = self.reg.revoke_device(d1["device"]["device_id"], confirm_label="Phone One")
        self.assertTrue(ok2)
        self.assertEqual(status2, 200)

        v1_ok, _c, v1_code = self.reg.verify_session_token(d1["session_token"], now=now + 5)
        self.assertFalse(v1_ok)
        self.assertEqual(v1_code, "human_auth_required")

        v2_ok, _c2, v2_code = self.reg.verify_session_token(d2["session_token"], now=now + 5)
        self.assertTrue(v2_ok, v2_code)

    def test_revoke_all_devices_kills_every_token(self) -> None:
        now = 1_700_000_000.0
        _c1, d1 = self._pair_device("Phone A", now=now)
        _c2, d2 = self._pair_device("Phone B", now=now + 1)
        out = self.reg.revoke_all_devices(reason="hub_token_rotated", now=now + 2)
        self.assertEqual(out["revoked_count"], 2)
        for d in (d1, d2):
            ok, _claims, code = self.reg.verify_session_token(d["session_token"], now=now + 5)
            self.assertFalse(ok)
            self.assertEqual(code, "human_auth_required")

    def test_tier3_scope_structurally_rejected(self) -> None:
        now = 1_700_000_000.0
        _ch, d = self._pair_device("Scope Test", now=now)
        state = json.loads(self.devices_path.read_text(encoding="utf-8"))
        key = lan_devices._b64url_decode(state["signing_key_b64"])
        forged = lan_devices._sign_token(
            key,
            {
                "kind": "session",
                "device_id": d["device"]["device_id"],
                "epoch": 1,
                "scopes": ["tier3"],
                "iat": int(now),
                "exp": int(now + 600),
            },
        )
        ok, _claims, code = self.reg.verify_session_token(forged, now=now + 5)
        self.assertFalse(ok)
        self.assertEqual(code, "forbidden_scope")

    def test_non_ascii_secret_returns_401_and_audits(self) -> None:
        now = 1_700_000_000.0
        ch = self.reg.create_challenge("http://127.0.0.1:8765", now=now)
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig_ok = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        ok, body, status = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret="pâss",
            pubkey_b64=pub_b64,
            proof_sig_b64=sig_ok,
            label="Phone",
            sas_confirmed=True,
            now=now + 1,
        )
        self.assertFalse(ok)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "invalid_challenge_secret")
        events = self.reg.list_audit_events(limit=10)
        failed = [e for e in events if e.get("event") == "pairing_failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["failed_attempts"], 1)
        self.assertEqual(failed[0]["reason"], "invalid_challenge_secret")

    def test_brute_force_bad_signature_locks_out_challenge(self) -> None:
        now = 1_700_000_000.0
        ch = self.reg.create_challenge("http://127.0.0.1:8765", now=now)
        priv, pub_bytes, pub_b64 = _new_keypair()
        bad_priv, _bp, _bpb = _new_keypair()
        bad_sig = _sign_pair(bad_priv, ch["challenge_id"], ch["secret"], pub_bytes)
        sig_ok = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        for idx in range(lan_devices.MAX_FAILED_ATTEMPTS_PER_CHALLENGE):
            ok, body, status = self.reg.accept_pairing(
                challenge_id=ch["challenge_id"],
                secret=ch["secret"],
                pubkey_b64=pub_b64,
                proof_sig_b64=bad_sig,
                label="Phone",
                sas_confirmed=True,
                now=now + 1 + idx,
            )
            self.assertFalse(ok)
            self.assertEqual(status, 401)
            self.assertEqual(body["error"], "invalid_proof_signature")
        # Even the valid signature is now rejected as locked out / already used.
        ok2, body2, status2 = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret=ch["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=sig_ok,
            label="Phone",
            sas_confirmed=True,
            now=now + 10,
        )
        self.assertFalse(ok2)
        self.assertEqual(status2, 409)
        self.assertEqual(body2["error"], "challenge_already_used")
        events = self.reg.list_audit_events(limit=20)
        self.assertTrue(any(e.get("event") == "challenge_locked_out" for e in events))

    def test_verify_signed_token_rejects_non_canonical_mac(self) -> None:
        key = b"k" * 32
        tok = lan_devices._sign_token(key, {"kind": "session", "device_id": "dev_1"})
        self.assertIsNotNone(lan_devices._verify_signed_token(key, tok))
        # Extra base64url padding makes it non-canonical.
        body_b64, sig_b64 = tok.split(".")
        self.assertIsNone(lan_devices._verify_signed_token(key, f"{body_b64}.{sig_b64}="))
        # Truncated MAC must fail.
        self.assertIsNone(lan_devices._verify_signed_token(key, f"{body_b64}.{sig_b64[:-2]}"))
        # Non-ASCII MAC / body must fail cleanly without raising.
        self.assertIsNone(lan_devices._verify_signed_token(key, f"{body_b64}.pâss"))

    def test_audit_truncates_oversized_challenge_id(self) -> None:
        now = 1_700_000_000.0
        priv, _pub_bytes, pub_b64 = _new_keypair()
        long_cid = "c" * 500
        ok, body, status = self.reg.accept_pairing(
            challenge_id=long_cid,
            secret="any-secret",
            pubkey_b64=pub_b64,
            proof_sig_b64=_b64u(priv.sign(b"x")),
            label="Phone",
            sas_confirmed=True,
            now=now,
        )
        self.assertFalse(ok)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "challenge_not_found")
        events = self.reg.list_audit_events(limit=5)
        self.assertEqual(len(events), 1)
        self.assertEqual(len(events[0]["challenge_id"]), 80)
        self.assertEqual(events[0]["challenge_id"], "c" * 80)


class TestLanDevicesRoutesAndStatic(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self._orig_dev = lan_devices.DEFAULT_DEVICES_PATH
        self._orig_aud = lan_devices.DEFAULT_DEVICES_AUDIT_PATH
        lan_devices.DEFAULT_DEVICES_PATH = root / "lan-devices.json"
        lan_devices.DEFAULT_DEVICES_AUDIT_PATH = root / "lan-devices-audit.jsonl"
        self.srv = SimpleNamespace(DEMO_MODE=False, _read_wolfeden_config=lambda: {})

    def tearDown(self) -> None:
        lan_devices.DEFAULT_DEVICES_PATH = self._orig_dev
        lan_devices.DEFAULT_DEVICES_AUDIT_PATH = self._orig_aud
        self._tmp.cleanup()

    def test_lan_hub_exempt_paths(self) -> None:
        self.assertTrue(lan_hub.is_exempt_path("POST", "/api/mobile/pair/accept"))
        self.assertFalse(lan_hub.is_exempt_path("POST", "/api/mobile/pair/challenge"))
        self.assertFalse(lan_hub.is_exempt_path("GET", "/api/mobile/devices"))
        self.assertFalse(lan_hub.is_exempt_path("GET", "/api/mobile/devices/audit"))
        self.assertFalse(lan_hub.is_exempt_path("POST", "/api/mobile/devices/dev_1/revoke"))

    def test_agent_caller_gets_403_on_human_routes(self) -> None:
        h = _FakeHandler(is_human=False)
        self.assertTrue(
            lan_devices_routes.handle_post_mobile_devices(
                h, "/api/mobile/pair/challenge", ["api", "mobile", "pair", "challenge"], srv=self.srv
            )
        )
        self.assertEqual(h.status, 403)

        h2 = _FakeHandler(is_human=False)
        self.assertTrue(
            lan_devices_routes.handle_get_mobile_devices(
                h2, "/api/mobile/devices", ["api", "mobile", "devices"], {}, srv=self.srv
            )
        )
        self.assertEqual(h2.status, 403)

        h3 = _FakeHandler(is_human=False)
        self.assertTrue(
            lan_devices_routes.handle_get_mobile_devices(
                h3, "/api/mobile/devices/audit", ["api", "mobile", "devices", "audit"], {}, srv=self.srv
            )
        )
        self.assertEqual(h3.status, 403)

        h4 = _FakeHandler(is_human=False, body={"confirm_label": "X"})
        self.assertTrue(
            lan_devices_routes.handle_post_mobile_devices(
                h4,
                "/api/mobile/devices/dev_123/revoke",
                ["api", "mobile", "devices", "dev_123", "revoke"],
                srv=self.srv,
            )
        )
        self.assertEqual(h4.status, 403)

    def test_demo_mode_gets_403(self) -> None:
        demo_srv = SimpleNamespace(DEMO_MODE=True, _read_wolfeden_config=lambda: {})
        h = _FakeHandler(is_human=True)
        lan_devices_routes.handle_post_mobile_devices(
            h, "/api/mobile/pair/challenge", ["api", "mobile", "pair", "challenge"], srv=demo_srv
        )
        self.assertEqual(h.status, 403)

    def test_challenge_response_omits_raw_secret_and_revoke_checks_confirm_label(self) -> None:
        h = _FakeHandler(is_human=True)
        lan_devices_routes.handle_post_mobile_devices(
            h, "/api/mobile/pair/challenge", ["api", "mobile", "pair", "challenge"], srv=self.srv
        )
        self.assertEqual(h.status, 201)
        self.assertNotIn("secret", h.payload)
        self.assertIn("qr_svg", h.payload)
        self.assertIn("sas", h.payload)

        # Pair a device via registry directly to test HTTP revoke validation
        reg = lan_devices.get_registry()
        ch = reg.create_challenge("http://127.0.0.1:8765")
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        accept_h = _FakeHandler(
            is_human=False,
            body={
                "challenge_id": ch["challenge_id"],
                "secret": ch["secret"],
                "pubkey": pub_b64,
                "proof_signature": sig,
                "label": "My iPad",
                "sas_confirmed": True,
            },
        )
        lan_devices_routes.handle_post_mobile_devices(
            accept_h, "/api/mobile/pair/accept", ["api", "mobile", "pair", "accept"], srv=self.srv
        )
        self.assertEqual(accept_h.status, 201)
        dev_id = accept_h.payload["device"]["device_id"]

        bad_rev = _FakeHandler(is_human=True, body={"confirm_label": "my ipad"})
        lan_devices_routes.handle_post_mobile_devices(
            bad_rev,
            f"/api/mobile/devices/{dev_id}/revoke",
            ["api", "mobile", "devices", dev_id, "revoke"],
            srv=self.srv,
        )
        self.assertEqual(bad_rev.status, 400)
        self.assertEqual(bad_rev.payload["error"], "confirm_label_mismatch")

        good_rev = _FakeHandler(is_human=True, body={"confirm_label": "My iPad"})
        lan_devices_routes.handle_post_mobile_devices(
            good_rev,
            f"/api/mobile/devices/{dev_id}/revoke",
            ["api", "mobile", "devices", dev_id, "revoke"],
            srv=self.srv,
        )
        self.assertEqual(good_rev.status, 200)
        self.assertTrue(good_rev.payload["revoked"])

    def test_static_ui_js_css_and_index_mount(self) -> None:
        repo = pathlib.Path(__file__).resolve().parent.parent
        js_path = repo / "packages" / "wolfeden" / "js" / "mobile-companion-settings.js"
        css_path = repo / "packages" / "wolfeden" / "css" / "mobile-companion-settings.css"
        index_path = repo / "packages" / "wolfeden" / "index.html"

        proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        css_text = css_path.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css_text), "CSS must use var(--...) tokens only")
        self.assertIsNone(re.search(r"\brgba?\(", css_text), "CSS must use var(--...) tokens only")
        self.assertIn("var(--", css_text)

        index_text = index_path.read_text(encoding="utf-8")
        self.assertIn('id="sec-mobile-companion"', index_text)
        self.assertIn("/css/mobile-companion-settings.css", index_text)
        self.assertIn("/js/mobile-companion-settings.js", index_text)
        self.assertIn('"sec-mobile-companion"', index_text)


class TestLanDevicesRealHTTP(unittest.TestCase):
    """Real ThreadingHTTPServer + server.WolfeDenHandler auth gate tests (M2/S3/M1)."""

    def setUp(self) -> None:
        self._sandbox_root = _isolation.install_test_sandbox()
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self._orig_dev = lan_devices.DEFAULT_DEVICES_PATH
        self._orig_aud = lan_devices.DEFAULT_DEVICES_AUDIT_PATH
        lan_devices.DEFAULT_DEVICES_PATH = root / "lan-devices.json"
        lan_devices.DEFAULT_DEVICES_AUDIT_PATH = root / "lan-devices-audit.jsonl"
        lan_devices._SINGLETON_REGISTRY = None
        lan_devices._SINGLETON_PATHS = None

        self._patch_log = mock.patch.object(_server.WolfeDenHandler, "log_message", return_value=None)
        self._patch_log.start()
        self._patch_demo = mock.patch.object(_server, "DEMO_MODE", False)
        self._patch_demo.start()
        self._patch_tokens = mock.patch.object(_server, "RUNTIME_TOKENS_PATH", root / "runtime-tokens.json")
        self._patch_tokens.start()
        _server._reset_runtime_tokens_cache()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

        tok = _server._issue_thread_token(
            "harness:pup-m3a-test",
            tier="pup",
            project_id="proj_test",
            alpha_handle="",
        )
        self.agent_headers = {"Authorization": f"Bearer {tok}"}

    def tearDown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)
        _server._reset_runtime_tokens_cache()
        self._patch_tokens.stop()
        self._patch_demo.stop()
        self._patch_log.stop()
        lan_devices._SINGLETON_REGISTRY = None
        lan_devices._SINGLETON_PATHS = None
        lan_devices.DEFAULT_DEVICES_PATH = self._orig_dev
        lan_devices.DEFAULT_DEVICES_AUDIT_PATH = self._orig_aud
        self._tmp.cleanup()

    def _http_req(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        req_headers = dict(headers or {})
        data: bytes | None = None
        if isinstance(body, bytes):
            data = body
            req_headers.setdefault("Content-Type", "application/json")
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=req_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_human_routes_reject_unauthenticated_401_and_agent_403(self) -> None:
        routes = [
            ("GET", "/api/mobile/devices", None),
            ("GET", "/api/mobile/devices/audit", None),
            ("POST", "/api/mobile/pair/challenge", {}),
            ("POST", "/api/mobile/devices/dev_123/revoke", {"confirm_label": "Phone"}),
        ]
        for method, path, payload in routes:
            with self.subTest(caller="unauthenticated", method=method, path=path):
                status, data = self._http_req(method, path, body=payload, headers={})
                self.assertEqual(status, 401, data)
                self.assertEqual(data.get("code"), "human_auth_required")
            with self.subTest(caller="agent", method=method, path=path):
                status, data = self._http_req(method, path, body=payload, headers=self.agent_headers)
                self.assertEqual(status, 403, data)
                self.assertEqual(data.get("code"), "human_approval_required")

    def test_pair_accept_oversized_body_returns_413(self) -> None:
        oversized = json.dumps({"pad": "x" * 5000}).encode("utf-8")
        self.assertGreater(len(oversized), lan_devices_routes.MAX_PAIR_ACCEPT_BODY_BYTES)
        status, data = self._http_req(
            "POST",
            "/api/mobile/pair/accept",
            body=oversized,
            headers={},
        )
        self.assertEqual(status, 413, data)
        self.assertFalse(data.get("ok"))
        self.assertEqual(data.get("code"), "payload_too_large")

    def test_pair_accept_non_ascii_secret_returns_401_over_http(self) -> None:
        reg = lan_devices.get_registry()
        ch = reg.create_challenge("http://127.0.0.1:8765")
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig_ok = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        status, data = self._http_req(
            "POST",
            "/api/mobile/pair/accept",
            body={
                "challenge_id": ch["challenge_id"],
                "secret": "pâss",
                "pubkey": pub_b64,
                "proof_signature": sig_ok,
                "label": "Phone",
                "sas_confirmed": True,
            },
            headers={},
        )
        self.assertEqual(status, 401, data)
        self.assertEqual(data.get("code"), "invalid_challenge_secret")


if __name__ == "__main__":
    unittest.main()
