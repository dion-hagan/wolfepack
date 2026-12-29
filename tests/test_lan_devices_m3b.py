"""Hermetic & real-HTTP tests for Mobile Companion M3-B (wp-kzl.7).

Covers:
- Sliding 30d / 90d-cap rotating refresh tokens with single-use replay detection.
- Per-device 24h auto-expiring Operator scope opt-in and auto-downgrade.
- Server-side enforcement of mobile device bearer tokens (``Authorization: Bearer``
  and ``X-WolfeDen-Device-Token``).
- Structurally ungrantable Tier-3 refusal matrix (every route refused even with
  active 24h Operator opt-in).
- Tier-1 read-only enforcement (``403 mobile_scope_required``).
- Tier-2 Operator allowlist + fail-closed default deny (``403 mobile_route_forbidden``).
- ``GET /api/mobile/me`` self-check.
- Human-only enforcement on ``POST /api/mobile/devices/<id>/scope``.
"""

from __future__ import annotations

import base64
import json
import pathlib
import re
import subprocess
import tempfile
import threading
import time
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


class TestRefreshTokenRotationAndReplay(unittest.TestCase):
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

    def _pair(self, label: str = "Dion iPhone", now: float = 1_700_000_000.0) -> dict:
        ch = self.reg.create_challenge("http://127.0.0.1:4100", now=now)
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig_b64 = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        ok, body, status = self.reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret=ch["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=sig_b64,
            label=label,
            sas_confirmed=True,
            now=now + 1,
        )
        self.assertTrue(ok, body)
        self.assertEqual(status, 201)
        return body

    def test_refresh_rotates_sliding_30d_capped_at_90d(self) -> None:
        t0 = 1_700_000_000.0
        paired = self._pair(now=t0)
        pair_ts = t0 + 1
        rt1 = paired["refresh_token"]
        abs_exp = int(pair_ts + lan_devices.REFRESH_TOKEN_ABSOLUTE_TTL_SEC)

        # Rotate at +20 days -> new sliding exp = +50 days (< 90d cap).
        t1 = pair_ts + 20 * 86400
        ok1, body1, st1 = self.reg.refresh_session(rt1, now=t1)
        self.assertTrue(ok1, body1)
        self.assertEqual(st1, 200)
        self.assertNotEqual(body1["refresh_token"], rt1)
        self.assertEqual(body1["refresh_expires_at"], int(t1 + 30 * 86400))
        self.assertEqual(body1["refresh_abs_expires_at"], abs_exp)
        self.assertEqual(body1["scopes"], ["read"])
        self.assertFalse(body1["tier3_grantable"])

        # Rotate at +45 days -> +75d.
        t2 = pair_ts + 45 * 86400
        ok2, body2, st2 = self.reg.refresh_session(body1["refresh_token"], now=t2)
        self.assertTrue(ok2, body2)
        self.assertEqual(st2, 200)
        self.assertEqual(body2["refresh_expires_at"], int(t2 + 30 * 86400))

        # Rotate at +70 days -> capped at +90d absolute cap!
        t3 = pair_ts + 70 * 86400
        ok3, body3, st3 = self.reg.refresh_session(body2["refresh_token"], now=t3)
        self.assertTrue(ok3, body3)
        self.assertEqual(st3, 200)
        self.assertEqual(body3["refresh_expires_at"], abs_exp)
        self.assertEqual(body3["refresh_abs_expires_at"], abs_exp)

        # Past +90d absolute cap -> rejected with refresh_token_absolute_expired.
        t4 = pair_ts + 90 * 86400 + 5
        ok4, body4, st4 = self.reg.refresh_session(body3["refresh_token"], now=t4)
        self.assertFalse(ok4)
        self.assertEqual(st4, 401)
        self.assertIn(body4["code"], ("refresh_token_expired", "refresh_token_absolute_expired"))

    def test_refresh_replay_revokes_device_epoch_and_kills_all_tokens(self) -> None:
        t0 = 1_700_000_000.0
        paired = self._pair(now=t0)
        rt1 = paired["refresh_token"]
        st1 = paired["session_token"]

        ok_rot, rot, status = self.reg.refresh_session(rt1, now=t0 + 10)
        self.assertTrue(ok_rot, rot)
        self.assertEqual(status, 200)
        rt2 = rot["refresh_token"]
        st2 = rot["session_token"]

        # Both session tokens are valid right before replay.
        self.assertTrue(self.reg.verify_session_token(st2, now=t0 + 15)[0])

        # Replay already-spent rt1 -> IMMEDIATE revocation + 401 refresh_token_reused.
        ok_rep, rep, rep_st = self.reg.refresh_session(rt1, now=t0 + 20)
        self.assertFalse(ok_rep)
        self.assertEqual(rep_st, 401)
        self.assertEqual(rep["code"], "refresh_token_reused")

        # Old AND newly minted session tokens AND rt2 are all dead!
        self.assertFalse(self.reg.verify_session_token(st1, now=t0 + 25)[0])
        self.assertFalse(self.reg.verify_session_token(st2, now=t0 + 25)[0])
        ok_rt2, _b_rt2, st_rt2 = self.reg.refresh_session(rt2, now=t0 + 25)
        self.assertFalse(ok_rt2)
        self.assertEqual(st_rt2, 401)

        # Audit log records refresh_replay_detected without leaking tokens/jtis.
        raw_audit = self.audit_path.read_text(encoding="utf-8")
        self.assertNotIn(rt1, raw_audit)
        self.assertNotIn(rt2, raw_audit)
        self.assertNotIn(st1, raw_audit)
        self.assertNotIn(st2, raw_audit)
        self.assertNotIn("refresh_jti", raw_audit)
        events = self.reg.list_audit_events(limit=20)
        self.assertTrue(any(e.get("event") == "refresh_replay_detected" for e in events))

    def test_scope_opt_in_validation_and_auto_downgrade(self) -> None:
        t0 = 1_700_000_000.0
        paired = self._pair(now=t0)
        dev_id = paired["device"]["device_id"]

        # Tier-3/admin/secrets rejected with 403 mobile_tier3_forbidden.
        for bad_mode in ("tier3", "tier_3", "admin", "secrets", "root", "billing"):
            ok, body, status = self.reg.update_device_scope(
                dev_id, mode=bad_mode, confirm=True, now=t0 + 2
            )
            self.assertFalse(ok)
            self.assertEqual(status, 403)
            self.assertEqual(body["code"], "mobile_tier3_forbidden")

        # Strict bool required on confirm.
        for bad_confirm in (False, "true", 1, None):
            ok, body, status = self.reg.update_device_scope(
                dev_id, mode="operate", confirm=bad_confirm, now=t0 + 2
            )
            self.assertFalse(ok)
            self.assertEqual(status, 400)
            self.assertEqual(body["code"], "confirm_required")

        # TTL clamped to 1..24h.
        ok_hi, body_hi, st_hi = self.reg.update_device_scope(
            dev_id, mode="operate", ttl_hours=999, confirm=True, now=t0 + 10
        )
        self.assertTrue(ok_hi, body_hi)
        self.assertEqual(st_hi, 200)
        self.assertEqual(body_hi["ttl_hours"], 24.0)
        self.assertEqual(body_hi["scopes"], ["read", "operate"])

        # Refresh picks up active operate scope.
        ok_ref, ref_body, _ = self.reg.refresh_session(paired["refresh_token"], now=t0 + 20)
        self.assertTrue(ok_ref, ref_body)
        self.assertEqual(ref_body["scopes"], ["read", "operate"])
        op_tok = ref_body["session_token"]

        # Within 24h: operate is active.
        v_ok, v_claims, _ = self.reg.verify_session_token(op_tok, now=t0 + 30)
        self.assertTrue(v_ok)
        self.assertEqual(v_claims["effective_scopes"], ["read", "operate"])

        # After 24h: auto-downgrades to read-only even with older operate session token.
        after_24h = t0 + 10 + 24 * 3600 + 1
        self.assertEqual(
            lan_devices.effective_device_scopes(
                {"scopes": ["read", "operate"], "operator_expires_at": body_hi["operator_expires_at"]},
                now=after_24h,
            ),
            ["read"],
        )
        # Re-mint a token with operate claim expiring after 24h to simulate clock drift/long window.
        state = json.loads(self.devices_path.read_text(encoding="utf-8"))
        key = lan_devices._b64url_decode(state["signing_key_b64"])
        later_tok = lan_devices._sign_token(
            key,
            {
                "kind": "session",
                "device_id": dev_id,
                "epoch": 1,
                "scopes": ["read", "operate"],
                "iat": int(after_24h - 60),
                "exp": int(after_24h + 600),
            },
        )
        v2_ok, v2_claims, _ = self.reg.verify_session_token(later_tok, now=after_24h)
        self.assertTrue(v2_ok)
        self.assertEqual(v2_claims["effective_scopes"], ["read"])
        self.assertIsNone(v2_claims["operator_expires_at"])

        # Audit recorded auto-downgrade.
        events = self.reg.list_audit_events(limit=20)
        self.assertTrue(any(e.get("event") == "operator_auto_downgraded" for e in events))

    def test_manual_downgrade_to_read_clears_operator_immediately(self) -> None:
        t0 = 1_700_000_000.0
        paired = self._pair(now=t0)
        dev_id = paired["device"]["device_id"]
        self.reg.update_device_scope(dev_id, mode="operate", ttl_hours=24, confirm=True, now=t0 + 2)
        ok_ref, ref, _ = self.reg.refresh_session(paired["refresh_token"], now=t0 + 5)
        self.assertTrue(ok_ref)
        op_tok = ref["session_token"]

        ok_dn, dn, st_dn = self.reg.update_device_scope(dev_id, mode="read", now=t0 + 10)
        self.assertTrue(ok_dn, dn)
        self.assertEqual(st_dn, 200)
        self.assertEqual(dn["scopes"], ["read"])
        self.assertIsNone(dn["operator_expires_at"])

        v_ok, v_claims, _ = self.reg.verify_session_token(op_tok, now=t0 + 12)
        self.assertTrue(v_ok)
        self.assertEqual(v_claims["effective_scopes"], ["read"])


class TestMobileTokenEnforcementRealHTTP(unittest.TestCase):
    """Real ThreadingHTTPServer + WolfeDenHandler M3-B security matrix tests."""

    def setUp(self) -> None:
        _isolation.install_test_sandbox()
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

        self.human_headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        tok = _server._issue_thread_token(
            "harness:pup-m3b-test",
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

    def _enable_operator(self, device_id: str, ttl_hours: int = 24) -> dict:
        status, data = self._http_req(
            "POST",
            f"/api/mobile/devices/{device_id}/scope",
            body={"mode": "operate", "ttl_hours": ttl_hours, "confirm": True},
            headers=self.human_headers,
        )
        self.assertEqual(status, 200, data)
        return data

    def test_lan_hub_exempt_paths_include_refresh_only(self) -> None:
        self.assertTrue(lan_hub.is_exempt_path("POST", "/api/mobile/session/refresh"))
        self.assertFalse(lan_hub.is_exempt_path("GET", "/api/mobile/session/refresh"))
        self.assertFalse(lan_hub.is_exempt_path("POST", "/api/mobile/devices/dev_1/scope"))
        self.assertFalse(lan_hub.is_exempt_path("GET", "/api/mobile/me"))

    def test_scope_route_requires_human_caller(self) -> None:
        paired = self._pair_http_device("Scope Gate Phone")
        dev_id = paired["device"]["device_id"]
        path = f"/api/mobile/devices/{dev_id}/scope"

        st_u, d_u = self._http_req("POST", path, body={"mode": "operate", "confirm": True})
        self.assertEqual(st_u, 401, d_u)
        self.assertEqual(d_u.get("code"), "human_auth_required")

        st_a, d_a = self._http_req(
            "POST", path, body={"mode": "operate", "confirm": True}, headers=self.agent_headers
        )
        self.assertEqual(st_a, 403, d_a)
        self.assertEqual(d_a.get("code"), "human_approval_required")

    def test_read_only_device_reads_safe_routes_and_blocks_mutations(self) -> None:
        paired = self._pair_http_device("RO Phone")
        dev_id = paired["device"]["device_id"]
        bearer = {"Authorization": f"Bearer {paired['session_token']}"}
        dev_hdr = {"X-WolfeDen-Device-Token": paired["session_token"]}

        for hdrs in (bearer, dev_hdr):
            st_me, me = self._http_req("GET", "/api/mobile/me", headers=hdrs)
            self.assertEqual(st_me, 200, me)
            self.assertEqual(me["device_id"], dev_id)
            self.assertEqual(me["name"], "RO Phone")
            self.assertEqual(me["effective_scopes"], ["read"])
            self.assertIsNone(me["operator_expires_at"])
            self.assertFalse(me["tier3_grantable"])

            st_health, health = self._http_req("GET", "/api/health", headers=hdrs)
            self.assertEqual(st_health, 200, health)

            st_sess, _sess = self._http_req("GET", "/api/sessions", headers=hdrs)
            self.assertEqual(st_sess, 200)

            for mut_path, mut_body in (
                ("/api/sessions/sess_1/reply", {"text": "hi"}),
                ("/api/beads", {"title": "New bead"}),
            ):
                st_m, d_m = self._http_req("POST", mut_path, body=mut_body, headers=hdrs)
                self.assertEqual(st_m, 403, d_m)
                self.assertEqual(d_m.get("code"), "mobile_scope_required")
                self.assertEqual(d_m.get("required_scope"), "operate")
                self.assertEqual(d_m.get("current_scopes"), ["read"])

    def test_operator_allowlist_and_auto_expiry_over_http(self) -> None:
        paired = self._pair_http_device("Op Phone")
        dev_id = paired["device"]["device_id"]
        self._enable_operator(dev_id, ttl_hours=24)

        st_ref, ref = self._http_req(
            "POST",
            "/api/mobile/session/refresh",
            body={"refresh_token": paired["refresh_token"]},
        )
        self.assertEqual(st_ref, 200, ref)
        self.assertEqual(ref["scopes"], ["read", "operate"])
        op_hdrs = {"Authorization": f"Bearer {ref['session_token']}"}

        # Self-check shows active Operator scope.
        st_me, me = self._http_req("GET", "/api/mobile/me", headers=op_hdrs)
        self.assertEqual(st_me, 200, me)
        self.assertEqual(me["effective_scopes"], ["read", "operate"])
        self.assertIsNotNone(me["operator_expires_at"])

        # Allowlisted Tier-2 route passes the mobile auth gate (not 401/403 mobile_*).
        st_rep, d_rep = self._http_req(
            "POST",
            "/api/sessions/nonexistent_sess/reply",
            body={"text": "ping"},
            headers=op_hdrs,
        )
        self.assertNotIn(
            d_rep.get("code"),
            ("mobile_token_invalid", "mobile_scope_required", "mobile_tier3_forbidden", "mobile_route_forbidden"),
            f"unexpected mobile gate denial: status={st_rep} body={d_rep}",
        )

        # Unlisted mutating route is denied fail-closed (403 mobile_route_forbidden).
        st_un, d_un = self._http_req(
            "POST",
            "/api/unlisted/dangerous-action",
            body={},
            headers=op_hdrs,
        )
        self.assertEqual(st_un, 403, d_un)
        self.assertEqual(d_un.get("code"), "mobile_route_forbidden")

        # Expire operator_expires_at on disk to simulate advancing past 24h.
        state = json.loads(lan_devices.DEFAULT_DEVICES_PATH.read_text(encoding="utf-8"))
        state["devices"][dev_id]["operator_expires_at"] = time.time() - 5.0
        lan_devices.DEFAULT_DEVICES_PATH.write_text(json.dumps(state), encoding="utf-8")

        st_exp, d_exp = self._http_req(
            "POST",
            "/api/sessions/nonexistent_sess/reply",
            body={"text": "after expiry"},
            headers=op_hdrs,
        )
        self.assertEqual(st_exp, 403, d_exp)
        self.assertEqual(d_exp.get("code"), "mobile_scope_required")
        self.assertEqual(d_exp.get("required_scope"), "operate")

    def test_tier3_negative_matrix_blocked_even_with_active_operator(self) -> None:
        paired = self._pair_http_device("Tier3 Test Phone")
        dev_id = paired["device"]["device_id"]
        self._enable_operator(dev_id, ttl_hours=24)

        st_ref, ref = self._http_req(
            "POST",
            "/api/mobile/session/refresh",
            body={"refresh_token": paired["refresh_token"]},
        )
        self.assertEqual(st_ref, 200, ref)
        op_hdrs = {"Authorization": f"Bearer {ref['session_token']}"}

        matrix = [
            ("POST", "/api/fleet/apply", {}),
            ("POST", "/api/fleet/policy", {}),
            ("PATCH", "/api/fleet/policy", {}),
            ("POST", "/api/server/restart", {}),
            ("POST", "/api/lan-hub/rotate", {}),
            ("POST", "/api/mobile/pair/challenge", {}),
            ("POST", f"/api/mobile/devices/{dev_id}/revoke", {"confirm_label": "Tier3 Test Phone"}),
            ("POST", f"/api/mobile/devices/{dev_id}/scope", {"mode": "read"}),
            ("GET", "/api/profiles", None),
            ("POST", "/api/profiles", {}),
            ("GET", "/api/settings", None),
            ("POST", "/api/settings", {}),
            ("POST", "/api/janitor/run", {}),
            ("POST", "/api/projects/p1/failover", {}),
            ("DELETE", "/api/sessions/x", None),
            ("GET", "/api/secrets", None),
            ("GET", "/api/billing", None),
            ("POST", "/api/den-lead/assign", {}),
        ]
        for method, path, payload in matrix:
            with self.subTest(method=method, path=path):
                status, data = self._http_req(method, path, body=payload, headers=op_hdrs)
                self.assertEqual(status, 403, f"{method} {path} -> {status} {data}")
                self.assertEqual(data.get("code"), "mobile_tier3_forbidden", data)

    def test_refresh_http_oversized_demo_and_replay(self) -> None:
        oversized = json.dumps({"refresh_token": "x" * 5000}).encode("utf-8")
        st_big, d_big = self._http_req("POST", "/api/mobile/session/refresh", body=oversized)
        self.assertEqual(st_big, 413, d_big)
        self.assertEqual(d_big.get("code"), "payload_too_large")

        with mock.patch.object(_server, "DEMO_MODE", True):
            st_demo, d_demo = self._http_req(
                "POST", "/api/mobile/session/refresh", body={"refresh_token": "abc"}
            )
            self.assertEqual(st_demo, 403, d_demo)
            self.assertEqual(d_demo.get("code"), "demo_mode")

        paired = self._pair_http_device("Replay Phone")
        rt1 = paired["refresh_token"]
        st1, d1 = self._http_req("POST", "/api/mobile/session/refresh", body={"refresh_token": rt1})
        self.assertEqual(st1, 200, d1)
        new_sess = d1["session_token"]

        # Replay rt1 over HTTP -> 401 refresh_token_reused + kills new_sess.
        st_rep, d_rep = self._http_req("POST", "/api/mobile/session/refresh", body={"refresh_token": rt1})
        self.assertEqual(st_rep, 401, d_rep)
        self.assertEqual(d_rep.get("code"), "refresh_token_reused")

        st_me, d_me = self._http_req(
            "GET", "/api/mobile/me", headers={"Authorization": f"Bearer {new_sess}"}
        )
        self.assertEqual(st_me, 401, d_me)
        self.assertEqual(d_me.get("code"), "mobile_token_invalid")

    def test_invalid_device_token_header_fails_closed(self) -> None:
        for hdrs in (
            {"X-WolfeDen-Device-Token": ""},
            {"X-WolfeDen-Device-Token": "not-a-valid-token"},
        ):
            st, data = self._http_req("GET", "/api/mobile/me", headers=hdrs)
            self.assertEqual(st, 401, data)
            self.assertEqual(data.get("code"), "mobile_token_invalid")


class TestMobileCompanionM3BStaticUI(unittest.TestCase):
    def test_js_syntax_and_css_tokens_only(self) -> None:
        repo = pathlib.Path(__file__).resolve().parent.parent
        js_path = repo / "packages" / "wolfeden" / "js" / "mobile-companion-settings.js"
        css_path = repo / "packages" / "wolfeden" / "css" / "mobile-companion-settings.css"

        proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        js_text = js_path.read_text(encoding="utf-8")
        self.assertIn("WolfeDenImpactConfirm", js_text)
        self.assertIn("/scope", js_text)
        self.assertIn("Operator", js_text)

        css_text = css_path.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css_text), "CSS must use var(--...) tokens only")
        self.assertIsNone(re.search(r"\brgba?\(", css_text), "CSS must use var(--...) tokens only")


if __name__ == "__main__":
    unittest.main()
