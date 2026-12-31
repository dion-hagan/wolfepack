"""Hermetic, real-HTTP, and static tests for wp-kzl.5 Slice 2:
Self-Service Device Unlink API, Emergency Revoke-All & Mobile Privacy UI.
"""

from __future__ import annotations

import base64
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import lan_devices  # noqa: E402
import mobile_companion  # noqa: E402
import server as _server  # noqa: E402
from tests import _isolation  # noqa: E402

MOBILE_HTML = WOLFEDEN_DIR / "mobile.html"
MOBILE_CSS = WOLFEDEN_DIR / "css" / "mobile-companion-shell.css"
REVOKE_JS = WOLFEDEN_DIR / "js" / "mobile-device-revoke.js"


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _new_keypair() -> tuple[Ed25519PrivateKey, bytes, str]:
    priv = Ed25519PrivateKey.generate()
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv, pub_bytes, _b64u(pub_bytes)


def _sign_pair(
    priv: Ed25519PrivateKey, challenge_id: str, secret: str, pub_bytes: bytes
) -> str:
    msg = lan_devices.build_pair_proof_message(challenge_id, secret, pub_bytes)
    return _b64u(priv.sign(msg))


class TestDeviceRevokeRegistryUnit(unittest.TestCase):
    """Unit tests for self_revoke_device and revoke_all_devices."""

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

    def _pair(self, label: str, now: float = 1_700_000_000.0) -> dict:
        ch = self.reg.create_challenge("http://127.0.0.1:4100", now=now)
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        ok, body, status = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret=ch["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=sig,
            label=label,
            sas_confirmed=True,
            now=now + 1,
        )
        self.assertTrue(ok, body)
        self.assertEqual(status, 201)
        return body

    def test_self_revoke_only_target_and_idempotent(self) -> None:
        now = 1_700_000_000.0
        d1 = self._pair("iPhone One", now=now)
        d2 = self._pair("iPad Two", now=now + 2)
        id1 = d1["device"]["device_id"]
        id2 = d2["device"]["device_id"]

        res = self.reg.self_revoke_device(id1, now=now + 10)
        self.assertTrue(res["ok"])
        self.assertTrue(res["revoked"])
        self.assertEqual(res["device_id"], id1)
        self.assertEqual(res["revoked_by"], "self")

        # Calling again on already-revoked device is idempotent.
        res_again = self.reg.self_revoke_device(id1, now=now + 11)
        self.assertTrue(res_again["ok"])
        self.assertFalse(res_again["revoked"])
        self.assertTrue(res_again["already_revoked"])

        # Unknown and empty device IDs fail closed.
        res_unknown = self.reg.self_revoke_device("dev_missing", now=now + 12)
        self.assertFalse(res_unknown["ok"])
        self.assertEqual(res_unknown["code"], "device_not_found")
        res_empty = self.reg.self_revoke_device("", now=now + 12)
        self.assertFalse(res_empty["ok"])
        self.assertEqual(res_empty["code"], "invalid_device_id")

        # Target tokens invalidated; sibling remains valid.
        v1_ok, _c1, _r1 = self.reg.verify_session_token(d1["session_token"], now=now + 15)
        self.assertFalse(v1_ok)
        ref1_ok, _b1, ref1_st = self.reg.refresh_session(d1["refresh_token"], now=now + 15)
        self.assertFalse(ref1_ok)
        self.assertEqual(ref1_st, 401)
        v2_ok, _c2, _r2 = self.reg.verify_session_token(d2["session_token"], now=now + 15)
        self.assertTrue(v2_ok)

        events = self.reg.list_audit_events(device_id=id1, limit=10)
        self.assertTrue(any(ev.get("event") == "mobile_device_self_revoked" for ev in events))

    def test_revoke_all_devices_records_timestamps_and_audit(self) -> None:
        now = 1_700_000_000.0
        d1 = self._pair("Phone A", now=now)
        d2 = self._pair("Phone B", now=now + 1)
        ids = sorted([d1["device"]["device_id"], d2["device"]["device_id"]])

        out = self.reg.revoke_all_devices(
            actor="human",
            reason="emergency_revoke_all",
            now=now + 20,
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["revoked_count"], 2)
        self.assertEqual(out["revoked_device_ids"], ids)

        state = json.loads(self.devices_path.read_text(encoding="utf-8"))
        self.assertEqual(state["devices"], {})
        self.assertTrue(state.get("last_revoked_all_at"))
        for did in ids:
            self.assertIn(did, state.get("revoked_at", {}))

        events = self.reg.list_audit_events(limit=10)
        all_ev = [ev for ev in events if ev.get("event") == "mobile_devices_revoked_all"]
        self.assertEqual(len(all_ev), 1)
        self.assertEqual(all_ev[0].get("revoked_count"), 2)
        self.assertEqual(all_ev[0].get("device_ids"), ids)


class TestDeviceRevokeRealHTTP(unittest.TestCase):
    """Real ThreadingHTTPServer + WolfeDenHandler tests for wp-kzl.5 Slice 2."""

    def setUp(self) -> None:
        _isolation.install_test_sandbox()
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)

        self._orig_dev = lan_devices.DEFAULT_DEVICES_PATH
        self._orig_aud = lan_devices.DEFAULT_DEVICES_AUDIT_PATH
        self._orig_prefs = mobile_companion.DEFAULT_NOTIFICATION_PREFS_PATH
        lan_devices.DEFAULT_DEVICES_PATH = root / "lan-devices.json"
        lan_devices.DEFAULT_DEVICES_AUDIT_PATH = root / "lan-devices-audit.jsonl"
        mobile_companion.DEFAULT_NOTIFICATION_PREFS_PATH = root / "mobile-notification-prefs.json"
        lan_devices._SINGLETON_REGISTRY = None
        lan_devices._SINGLETON_PATHS = None
        mobile_companion._PREFS_STORE = None
        mobile_companion._PREFS_STORE_PATH = None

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

        self.human_headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        alpha_tok = _server._issue_thread_token(
            "harness:alpha-kzl5-test",
            tier="alpha",
            project_id="proj_test",
            alpha_handle="testalpha",
        )
        pup_tok = _server._issue_thread_token(
            "harness:pup-kzl5-test",
            tier="pup",
            project_id="proj_test",
            alpha_handle="",
        )
        self.alpha_headers = {"Authorization": f"Bearer {alpha_tok}"}
        self.pup_headers = {"Authorization": f"Bearer {pup_tok}"}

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
        mobile_companion._PREFS_STORE = None
        mobile_companion._PREFS_STORE_PATH = None
        mobile_companion.DEFAULT_NOTIFICATION_PREFS_PATH = self._orig_prefs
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
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, (json.loads(raw) if raw else {})
            except ValueError:
                return exc.code, {"raw": raw}

    def _pair_http_device(self, label: str = "Test iPhone") -> dict:
        reg = lan_devices.get_registry()
        ch = reg.create_challenge(self.base_url)
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig_b64 = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        status, data = self._http_req(
            "POST",
            "/api/mobile/pair/accept",
            body={
                "challenge_id": ch["challenge_id"],
                "secret": ch["secret"],
                "pubkey": pub_b64,
                "proof_signature": sig_b64,
                "label": label,
                "sas_confirmed": True,
            },
        )
        self.assertEqual(status, 201, data)
        return data

    def test_self_revoke_readonly_device_and_isolation(self) -> None:
        dev_a = self._pair_http_device("Readonly Phone A")
        dev_b = self._pair_http_device("Readonly Phone B")
        id_a = dev_a["device"]["device_id"]
        id_b = dev_b["device"]["device_id"]
        hdrs_a = {"Authorization": f"Bearer {dev_a['session_token']}"}
        hdrs_b = {"Authorization": f"Bearer {dev_b['session_token']}"}

        # Seed notification prefs for both devices.
        prefs_store = mobile_companion.get_notification_prefs_store()
        prefs_store.update(id_a, {"enabled": True, "incidents_p0": True})
        prefs_store.update(id_b, {"enabled": True, "milestone_ships": True})

        # Non-mobile caller is rejected cleanly.
        st_human, d_human = self._http_req(
            "POST",
            "/api/mobile/me/revoke",
            body={"confirm": True},
            headers=self.human_headers,
        )
        self.assertEqual(st_human, 401, d_human)
        self.assertEqual(d_human.get("code"), "mobile_device_required")

        # Missing or false confirm is rejected with 400.
        st_empty, _ = self._http_req("POST", "/api/mobile/me/revoke", body=b"", headers=hdrs_a)
        self.assertEqual(st_empty, 400)
        st_false, d_false = self._http_req(
            "POST", "/api/mobile/me/revoke", body={"confirm": False}, headers=hdrs_a
        )
        self.assertEqual(st_false, 400, d_false)
        self.assertEqual(d_false.get("code"), "confirm_required")
        st_missing, d_missing = self._http_req(
            "POST", "/api/mobile/me/revoke", body={}, headers=hdrs_a
        )
        self.assertEqual(st_missing, 400, d_missing)
        self.assertEqual(d_missing.get("code"), "confirm_required")

        # DEMO_MODE rejects self-revoke with 403.
        with mock.patch.object(_server, "DEMO_MODE", True):
            st_demo, d_demo = self._http_req(
                "POST", "/api/mobile/me/revoke", body={"confirm": True}, headers=hdrs_a
            )
            self.assertEqual(st_demo, 403, d_demo)

        # Read-only device can unlink itself with confirm: true.
        st_ok, d_ok = self._http_req(
            "POST", "/api/mobile/me/revoke", body={"confirm": True}, headers=hdrs_a
        )
        self.assertEqual(st_ok, 200, d_ok)
        self.assertEqual(
            d_ok,
            {
                "ok": True,
                "revoked": True,
                "device_id": id_a,
                "revoked_by": "self",
            },
        )

        # Both session token AND refresh token for Device A immediately fail with 401.
        st_me_a, _ = self._http_req("GET", "/api/mobile/me", headers=hdrs_a)
        self.assertEqual(st_me_a, 401)
        st_ref_a, _ = self._http_req(
            "POST",
            "/api/mobile/session/refresh",
            body={"refresh_token": dev_a["refresh_token"]},
        )
        self.assertEqual(st_ref_a, 401)

        # Device A notification prefs wiped; Device B prefs and session remain intact.
        self.assertFalse(prefs_store.get(id_a)["enabled"])
        self.assertTrue(prefs_store.get(id_b)["enabled"])
        st_me_b, d_me_b = self._http_req("GET", "/api/mobile/me", headers=hdrs_b)
        self.assertEqual(st_me_b, 200, d_me_b)
        self.assertEqual(d_me_b.get("device_id"), id_b)

        # Audit event recorded.
        events = lan_devices.get_registry().list_audit_events(device_id=id_a, limit=10)
        self.assertTrue(
            any(
                ev.get("event") == "mobile_device_self_revoked"
                and ev.get("revoked_by") == "self"
                for ev in events
            ),
            events,
        )

    def test_emergency_revoke_all_auth_confirm_and_invalidation(self) -> None:
        dev_a = self._pair_http_device("Phone Alpha")
        dev_b = self._pair_http_device("iPad Beta")
        id_a = dev_a["device"]["device_id"]
        id_b = dev_b["device"]["device_id"]
        hdrs_a = {"Authorization": f"Bearer {dev_a['session_token']}"}
        hdrs_b = {"Authorization": f"Bearer {dev_b['session_token']}"}

        # Seed notification prefs for both devices and human_desktop.
        prefs_store = mobile_companion.get_notification_prefs_store()
        prefs_store.update(id_a, {"enabled": True})
        prefs_store.update(id_b, {"enabled": True})
        prefs_store.update("human_desktop", {"enabled": True})

        # Alpha, Pup, and Mobile device are all blocked (403).
        for label, hdrs in (
            ("alpha", self.alpha_headers),
            ("pup", self.pup_headers),
            ("mobile", hdrs_a),
        ):
            with self.subTest(caller=label):
                st, data = self._http_req(
                    "POST",
                    "/api/mobile/devices/revoke-all",
                    body={"confirm_text": "REVOKE ALL DEVICES"},
                    headers=hdrs,
                )
                self.assertEqual(st, 403, f"{label}: {st} {data}")

        # DEMO_MODE blocked (403).
        with mock.patch.object(_server, "DEMO_MODE", True):
            st_demo, d_demo = self._http_req(
                "POST",
                "/api/mobile/devices/revoke-all",
                body={"confirm_text": "REVOKE ALL DEVICES"},
                headers=self.human_headers,
            )
            self.assertEqual(st_demo, 403, d_demo)

        # Case-sensitive confirm_text strictly required (including non-ASCII -> 400, never 500).
        for bad in (
            {},
            {"confirm_text": "revoke all devices"},
            {"confirm_text": "REVOKE"},
            {"confirm_text": "REVOK\u00c9 ALL DEVICES"},
        ):
            with self.subTest(confirm_body=bad):
                st_bad, d_bad = self._http_req(
                    "POST",
                    "/api/mobile/devices/revoke-all",
                    body=bad,
                    headers=self.human_headers,
                )
                self.assertEqual(st_bad, 400, d_bad)
                self.assertEqual(d_bad.get("code"), "confirm_required")

        # Human caller with exact confirmation revokes all paired devices atomically.
        st_ok, d_ok = self._http_req(
            "POST",
            "/api/mobile/devices/revoke-all",
            body={"confirm_text": "REVOKE ALL DEVICES"},
            headers=self.human_headers,
        )
        self.assertEqual(st_ok, 200, d_ok)
        self.assertTrue(d_ok["ok"])
        self.assertEqual(d_ok["revoked_count"], 2)
        self.assertEqual(sorted(d_ok["revoked_device_ids"]), sorted([id_a, id_b]))

        # Every device's session + refresh tokens immediately fail with 401.
        for label, hdrs, ref_tok in (
            ("A", hdrs_a, dev_a["refresh_token"]),
            ("B", hdrs_b, dev_b["refresh_token"]),
        ):
            with self.subTest(device=label):
                st_me, _ = self._http_req("GET", "/api/mobile/me", headers=hdrs)
                self.assertEqual(st_me, 401)
                st_ref, _ = self._http_req(
                    "POST",
                    "/api/mobile/session/refresh",
                    body={"refresh_token": ref_tok},
                )
                self.assertEqual(st_ref, 401)

        # Device prefs wiped; human_desktop prefs preserved.
        self.assertFalse(prefs_store.get(id_a)["enabled"])
        self.assertFalse(prefs_store.get(id_b)["enabled"])
        self.assertTrue(prefs_store.get("human_desktop")["enabled"])

        # Audit event logged with count and device_ids.
        events = lan_devices.get_registry().list_audit_events(limit=10)
        revoked_all_events = [
            ev for ev in events if ev.get("event") == "mobile_devices_revoked_all"
        ]
        self.assertEqual(len(revoked_all_events), 1, events)
        self.assertEqual(revoked_all_events[0].get("revoked_count"), 2)
        self.assertEqual(
            sorted(revoked_all_events[0].get("device_ids") or []),
            sorted([id_a, id_b]),
        )

    def test_mobile_device_revoke_js_served(self) -> None:
        with urllib.request.urlopen(self.base_url + "/js/mobile-device-revoke.js", timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("javascript", str(resp.headers.get("Content-Type") or "").lower())
            body = resp.read().decode("utf-8")
            self.assertIn("WolfeDenMobilePrivacy", body)


class TestDeviceRevokeStaticContracts(unittest.TestCase):
    """Static security and wiring contracts for mobile-device-revoke.js."""

    def test_js_node_check_no_innerhtml_and_no_external_urls(self) -> None:
        self.assertTrue(REVOKE_JS.is_file(), "mobile-device-revoke.js missing")
        js = REVOKE_JS.read_text(encoding="utf-8")
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(sink, js, f"forbidden DOM sink found: {sink}")
        self.assertNotIn("http://", js)
        self.assertNotIn("https://", js)
        self.assertIn("WolfeDenMobilePrivacy", js)
        self.assertIn("/api/mobile/me/revoke", js)
        self.assertIn("/api/mobile/me", js)
        node = shutil.which("node")
        self.assertIsNotNone(node, "node binary required for syntax verification")
        res = subprocess.run([node, "--check", str(REVOKE_JS)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)

    def test_mobile_html_links_revoke_script_and_css_tokens_only(self) -> None:
        html = MOBILE_HTML.read_text(encoding="utf-8")
        self.assertIn('<script src="/js/mobile-device-revoke.js" defer></script>', html)
        self.assertIn('id="mcPrivacyBtn"', html)

        css = MOBILE_CSS.read_text(encoding="utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", stripped), "hardcoded hex color found")
        self.assertIsNone(re.search(r"\b(?:rgb|rgba|hsl|hsla)\s*\(", stripped, re.I), "hardcoded rgb/hsl found")


if __name__ == "__main__":
    unittest.main()
