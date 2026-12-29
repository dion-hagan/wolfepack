#!/usr/bin/env python3
"""Hermetic unit, HTTP, isolation, and UI/JS tests for Bead wp-u06:
1. Same-Network LAN / Tailscale Hub Mode & Token Auth Gate (`packages/wolfeden/lan_hub.py`).
2. Multi-Device Quota-Delta Burn-Rate Calibration & Plan-Baseline Floor Guard (`packages/wolfeden/quota_calibration.py`).
3. Settings LAN Hub UI, Usage 'Other-device / web usage' indicator, Guide & Docs.

All HTTP tests bind strictly to `127.0.0.1:0` (never a public socket) and mock
non-loopback client IPs / bind-host state hermetically.
"""
from __future__ import annotations

import contextlib
import datetime
import http.client
import io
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
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
LAN_HUB_DOC = ROOT / "docs" / "lan-hub.md"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import (  # noqa: E402
    REAL_CLAUDE_DIR,
    REAL_WOLFE_DIR,
    install_test_sandbox,
    is_under_live_home_state,
)

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import lan_hub as _lan_hub  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import quota_calibration as _quota_cal  # noqa: E402
import server as _server  # noqa: E402

_NOW_DT = datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)
_NOW_EPOCH = _NOW_DT.timestamp()


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _reset_caches() -> None:
    _server._invalidate_spend_guard_cache()
    with _server._CLAUDE_QUOTA_LOCK:
        _server._CLAUDE_QUOTA_CACHE.update({"ts": 0.0, "data": None, "oauth_attempt_ts": 0.0})
    with _server._ANTIGRAVITY_QUOTA_LOCK:
        _server._ANTIGRAVITY_QUOTA_CACHE.update({"ts": 0.0, "data": None, "attempt_ts": 0.0, "backoff_until": 0.0})
    with _server._CODEX_QUOTA_LOCK:
        _server._CODEX_QUOTA_CACHE.update({"ts": 0.0, "data": None, "oauth_attempt_ts": 0.0, "backoff_until": 0.0})


# ---------------------------------------------------------------------------
# 1. LAN Hub Module Unit Tests
# ---------------------------------------------------------------------------


class TestLanHubModule(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.token_path = self.root / "lan-hub-token.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loopback_and_bind_host_classification(self) -> None:
        for addr in ("127.0.0.1", "127.0.1.1", "::1", "[::1]", "::ffff:127.0.0.1"):
            self.assertTrue(_lan_hub.is_loopback_address(addr), addr)
        for addr in ("", "0.0.0.0", "192.168.1.25", "10.0.0.5", "100.64.0.12", "2001:db8::1", "not-an-ip"):
            self.assertFalse(_lan_hub.is_loopback_address(addr), addr)

        self.assertFalse(_lan_hub.is_non_loopback_bind_host("127.0.0.1"))
        self.assertFalse(_lan_hub.is_non_loopback_bind_host("localhost"))
        self.assertFalse(_lan_hub.is_non_loopback_bind_host("::1"))
        self.assertTrue(_lan_hub.is_non_loopback_bind_host("0.0.0.0"))
        self.assertTrue(_lan_hub.is_non_loopback_bind_host("::"))
        self.assertTrue(_lan_hub.is_non_loopback_bind_host("192.168.1.42"))
        self.assertTrue(_lan_hub.is_non_loopback_bind_host("100.77.12.5"))

        self.assertEqual(_lan_hub.validate_lan_bind_host(""), "0.0.0.0")
        self.assertEqual(_lan_hub.validate_lan_bind_host("192.168.1.10"), "192.168.1.10")
        with self.assertRaises(ValueError):
            _lan_hub.validate_lan_bind_host("evil.example.com")

        self.assertEqual(_lan_hub.effective_bind_host({"lan_hub_enabled": False}), "127.0.0.1")
        self.assertEqual(_lan_hub.effective_bind_host({"lan_hub_enabled": True}), "0.0.0.0")
        self.assertEqual(
            _lan_hub.effective_bind_host({"lan_hub_enabled": True, "lan_hub_host": "100.64.1.9"}),
            "100.64.1.9",
        )
        self.assertEqual(
            _lan_hub.effective_bind_host({"lan_hub_enabled": True}, cli_host="127.0.0.1"),
            "127.0.0.1",
        )

    def test_token_generation_rotation_and_hmac_cookie_invalidation(self) -> None:
        tok1, upd1 = _lan_hub.ensure_lan_token(token_path=self.token_path)
        self.assertGreaterEqual(len(tok1), 32)
        self.assertTrue(self.token_path.is_file())
        self.assertIsNotNone(upd1)

        # Idempotent subsequent read returns same token.
        tok1_again, _ = _lan_hub.ensure_lan_token(token_path=self.token_path)
        self.assertEqual(tok1, tok1_again)

        cookie1 = _lan_hub.compute_session_cookie_value(tok1)
        self.assertNotIn(tok1, cookie1)
        self.assertTrue(_lan_hub.verify_pairing_token(tok1, tok1))
        self.assertFalse(_lan_hub.verify_pairing_token(tok1 + "x", tok1))
        self.assertTrue(_lan_hub.verify_session_cookie(cookie1, tok1))

        hdr = _lan_hub.build_auth_cookie_header(tok1)
        self.assertIn("wolfeden_lan_auth=", hdr)
        self.assertIn("HttpOnly", hdr)
        self.assertIn("SameSite=Lax", hdr)
        self.assertIn("Path=/", hdr)

        # Rotate immediately invalidates old token & old HMAC cookie.
        tok2, _ = _lan_hub.rotate_lan_token(token_path=self.token_path)
        self.assertNotEqual(tok1, tok2)
        self.assertFalse(_lan_hub.verify_pairing_token(tok1, tok2))
        self.assertFalse(_lan_hub.verify_session_cookie(cookie1, tok2))
        self.assertTrue(_lan_hub.verify_session_cookie(_lan_hub.compute_session_cookie_value(tok2), tok2))

    def test_qr_svg_generator_and_status_secret_gating(self) -> None:
        url = "http://192.168.1.42:4100/pair?token=sample_token_value_1234567890abcdef"
        svg = _lan_hub.generate_qr_svg(url)
        self.assertTrue(svg.startswith("<svg "))
        self.assertIn('fill="#ffffff"', svg)
        self.assertIn('fill="#111111"', svg)
        self.assertIn("<path d=", svg)
        self.assertNotIn("https://", svg)
        self.assertNotIn("<script", svg.lower())
        self.assertNotIn("href=", svg.lower())
        self.assertNotIn("src=", svg.lower())

        # Secret omission when include_secret=False.
        st_pub = _lan_hub.build_lan_hub_status(
            cfg={"lan_hub_enabled": True},
            bound_host="127.0.0.1",
            port=4100,
            include_secret=False,
            token_path=self.token_path,
            lan_ips=["192.168.1.42", "100.70.1.5"],
        )
        self.assertTrue(st_pub["enabled"])
        self.assertTrue(st_pub["requires_restart"])
        self.assertNotIn("pairing_url", st_pub)
        self.assertNotIn("qr_svg", st_pub)
        self.assertEqual(st_pub["lan_urls"], ["http://192.168.1.42:4100", "http://100.70.1.5:4100"])

        # Secret included when include_secret=True and bound to 0.0.0.0 -> no restart required.
        st_sec = _lan_hub.build_lan_hub_status(
            cfg={"lan_hub_enabled": True},
            bound_host="0.0.0.0",
            port=4100,
            include_secret=True,
            token_path=self.token_path,
            lan_ips=["192.168.1.42"],
        )
        self.assertFalse(st_sec["requires_restart"])
        self.assertIn("/pair?token=", st_sec["pairing_url"])
        self.assertTrue(st_sec["qr_svg"].startswith("<svg "))


# ---------------------------------------------------------------------------
# 2. Hermetic HTTP Server Tests for LAN Auth Gate & Pairing Flow
# ---------------------------------------------------------------------------


class TestLanHubHttpGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.config_path = self.root / "wolfeden.json"
        self.token_path = self.root / "lan-hub-token.json"
        self.history_path = self.root / "quota-history.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.pdir = self.root / "projects"
        self.pdir.mkdir(parents=True, exist_ok=True)

        _write_json(self.config_path, {"lan_hub_enabled": True, "lan_hub_host": "0.0.0.0"})
        _write_json(self.root / "wolfeden-projects.json", {"projects": [], "thread_projects": {}})
        _write_json(self.root / "wolfeden-alphas.json", {"alphas": []})
        _write_json(self.root / "wolfeden-profiles.json", {"profiles": [{"id": "claude", "name": "Claude", "slots": {}}]})

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.root / "runtime-tokens.json"))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.root / "tasks.json"))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_SERVER_HOST", "127.0.0.1"))
        self._stack.enter_context(mock.patch.object(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        self._stack.enter_context(mock.patch.object(_server, "_query_ccr_usage", lambda *a, **kw: None))
        self._stack.enter_context(mock.patch.object(_server, "_query_ccr_daily_usage", lambda *a, **kw: None))
        self._stack.enter_context(mock.patch.object(_lan_hub, "DEFAULT_LAN_TOKEN_PATH", self.token_path))
        self._stack.enter_context(mock.patch.object(_lan_hub, "discover_lan_ips", lambda: ["192.168.1.55"]))
        self._stack.enter_context(mock.patch.object(_quota_cal, "DEFAULT_QUOTA_HISTORY_PATH", self.history_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.root / "wolfeden-projects.json"))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.root / "bridge-log.jsonl"))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.root / "wolfeden-alphas.json"))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.root / "wolfeden-profiles.json"))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: []))

        _reset_caches()
        # Strictly hermetic loopback bind on ephemeral port :0.
        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            _reset_caches()
            self._stack.close()
            self._tmp.cleanup()

    def _raw_req(self, method: str, path: str, body=None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            req_headers = dict(headers or {})
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def _raw_req_hdr_list(self, method: str, path: str, body=None, headers: dict[str, str] | None = None):
        """wp-d1n: like ``_raw_req`` but returns the full ``(name, value)`` header
        list, so duplicate ``Set-Cookie`` lines survive (``dict()`` collapses them)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            req_headers = dict(headers or {})
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, list(resp.getheaders()), raw
        finally:
            conn.close()

    def test_loopback_trusted_and_config_never_leaks_secret(self) -> None:
        st, _hdrs, raw = self._raw_req("GET", "/api/config")
        self.assertEqual(st, 200)
        cfg = json.loads(raw)
        self.assertTrue(cfg["lan_hub_enabled"])
        self.assertEqual(cfg["lan_hub_host"], "0.0.0.0")
        self.assertNotIn("lan_hub_token", cfg)
        self.assertNotIn("pairing_url", cfg["lan_hub_status"])
        self.assertNotIn("qr_svg", cfg["lan_hub_status"])

        # Loopback /api/lan-hub/status returns pairing URL + QR SVG.
        st2, _hdrs2, raw2 = self._raw_req("GET", "/api/lan-hub/status")
        self.assertEqual(st2, 200)
        lh = json.loads(raw2)
        self.assertTrue(lh["enabled"])
        self.assertIn("/pair?token=", lh["pairing_url"])
        self.assertTrue(lh["qr_svg"].startswith("<svg "))

    def test_non_loopback_blocked_then_paired_via_cookie_bearer_and_revoked_on_rotate(self) -> None:
        # Obtain active token from loopback status first.
        st0, _, raw0 = self._raw_req("GET", "/api/lan-hub/status")
        self.assertEqual(st0, 200)
        lh0 = json.loads(raw0)
        parsed = urllib.parse.urlsplit(lh0["pairing_url"])
        token = urllib.parse.parse_qs(parsed.query)["token"][0]
        self.assertGreaterEqual(len(token), 32)

        # Simulate a non-loopback LAN client (192.168.1.77).
        with mock.patch.object(_server.WolfeDenHandler, "_lan_hub_remote_addr", return_value="192.168.1.77"):
            # Minimal health remains accessible.
            st_h, _, raw_h = self._raw_req("GET", "/api/health")
            self.assertEqual(st_h, 200)
            self.assertEqual(json.loads(raw_h), {"ok": True})

            # Unauthenticated API routes -> 401 JSON, zero token leakage.
            for method, path in (
                ("GET", "/api/config"),
                ("GET", "/api/lan-hub/status"),
                ("POST", "/api/lan-hub/rotate-token"),
                ("POST", "/api/config"),
                ("PATCH", "/api/config"),
            ):
                st_u, _, raw_u = self._raw_req(method, path, body={} if method != "GET" else None)
                self.assertEqual(st_u, 401, f"{method} {path}")
                body_u = json.loads(raw_u)
                self.assertEqual(body_u.get("error"), "lan_auth_required")
                self.assertNotIn(token, raw_u)

            # Unauthenticated HTML page navigation -> 401 pairing HTML page.
            st_p, hdrs_p, raw_p = self._raw_req("GET", "/")
            self.assertEqual(st_p, 401)
            self.assertIn("text/html", hdrs_p.get("Content-Type", ""))
            self.assertIn("Pair with WolfeDen LAN Hub", raw_p)
            self.assertNotIn(token, raw_p)

            # Invalid token rejected on /pair and /api/lan-hub/pair.
            st_bad1, hdrs_bad1, _ = self._raw_req("GET", "/pair?token=definitely-wrong")
            self.assertEqual(st_bad1, 401)
            self.assertNotIn("Set-Cookie", hdrs_bad1)

            st_bad2, _, raw_bad2 = self._raw_req("POST", "/api/lan-hub/pair", body={"token": "wrong"})
            self.assertEqual(st_bad2, 401)
            self.assertEqual(json.loads(raw_bad2)["error"], "invalid_lan_token")

            # Bearer token auth works on non-loopback.
            st_b, _, raw_b = self._raw_req("GET", "/api/config", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(st_b, 200)
            self.assertTrue(json.loads(raw_b)["lan_hub_enabled"])

            st_b_bad, _, _ = self._raw_req("GET", "/api/config", headers={"Authorization": "Bearer wrong-token"})
            self.assertEqual(st_b_bad, 401)

            # GET /pair?token=<valid> sets HttpOnly; SameSite=Lax cookie and redirects to /.
            # wp-d1n: also mints the human session cookie as a SECOND Set-Cookie line.
            # Security review: the human cookie requires a browser Accept: text/html
            # (bare-curl /pair callers get the LAN cookie only).
            st_ok, hdrs_ok_list, _ = self._raw_req_hdr_list(
                "GET", f"/pair?token={urllib.parse.quote(token, safe='')}",
                headers={"Accept": "text/html"},
            )
            self.assertEqual(st_ok, 302)
            hdrs_ok = {k.lower(): v for k, v in hdrs_ok_list}
            self.assertEqual(hdrs_ok.get("location"), "/")
            set_cookies = [v for k, v in hdrs_ok_list if k.lower() == "set-cookie"]
            self.assertTrue(any("wolfeden_lan_auth=" in c for c in set_cookies), set_cookies)
            set_cookie = next(c for c in set_cookies if "wolfeden_lan_auth=" in c)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Lax", set_cookie)
            self.assertIn("Path=/", set_cookie)
            cookie_pair = set_cookie.split(";", 1)[0]
            # The pairing redirect must also carry the human session cookie so the
            # post-redirect / load can call human-gated APIs over plain-HTTP LAN.
            self.assertTrue(any("wolfeden_human_session=" in c for c in set_cookies), set_cookies)

            # Cookie authenticates subsequent non-loopback requests.
            st_c, _, raw_c = self._raw_req("GET", "/api/lan-hub/status", headers={"Cookie": cookie_pair})
            self.assertEqual(st_c, 200)
            self.assertTrue(json.loads(raw_c)["ok"])

            # POST /api/lan-hub/pair also sets cookie(s) and returns 200 JSON.
            st_pp, hdrs_pp_list, raw_pp = self._raw_req_hdr_list(
                "POST", "/api/lan-hub/pair", body={"token": token}
            )
            self.assertEqual(st_pp, 200)
            self.assertTrue(json.loads(raw_pp)["authenticated"])
            set_cookies_pp = [v for k, v in hdrs_pp_list if k.lower() == "set-cookie"]
            self.assertTrue(any("wolfeden_lan_auth=" in c for c in set_cookies_pp), set_cookies_pp)
            self.assertTrue(any("HttpOnly" in c for c in set_cookies_pp), set_cookies_pp)
            self.assertTrue(any("wolfeden_human_session=" in c for c in set_cookies_pp), set_cookies_pp)

        # Rotate token from loopback (with Human Session Token) -> immediately revokes old non-loopback cookie!
        human_hdr = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        st_rot, _, raw_rot = self._raw_req("POST", "/api/lan-hub/rotate-token", headers=human_hdr)
        self.assertEqual(st_rot, 200)
        rot_body = json.loads(raw_rot)
        self.assertTrue(rot_body["rotated"])
        new_token = urllib.parse.parse_qs(urllib.parse.urlsplit(rot_body["pairing_url"]).query)["token"][0]
        self.assertNotEqual(token, new_token)

        with mock.patch.object(_server.WolfeDenHandler, "_lan_hub_remote_addr", return_value="192.168.1.77"):
            st_revoked, _, _ = self._raw_req("GET", "/api/config", headers={"Cookie": cookie_pair})
            self.assertEqual(st_revoked, 401)
            st_old_bearer, _, _ = self._raw_req("GET", "/api/config", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(st_old_bearer, 401)
            st_new_bearer, _, _ = self._raw_req("GET", "/api/config", headers={"Authorization": f"Bearer {new_token}"})
            self.assertEqual(st_new_bearer, 200)

    def test_non_loopback_bound_host_activates_gate_even_when_config_toggle_false(self) -> None:
        _write_json(self.config_path, {"lan_hub_enabled": False})
        with mock.patch.object(_server, "_SERVER_HOST", "0.0.0.0"), \
             mock.patch.object(_server.WolfeDenHandler, "_lan_hub_remote_addr", return_value="10.0.0.88"):
            st, _, raw = self._raw_req("GET", "/api/config")
            self.assertEqual(st, 401)
            self.assertEqual(json.loads(raw)["error"], "lan_auth_required")

    def test_post_config_validates_lan_hub_keys(self) -> None:
        human_hdr = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        st_ok, _, raw_ok = self._raw_req(
            "POST", "/api/config", body={"lan_hub_enabled": False, "lan_hub_host": "100.64.2.3"}, headers=human_hdr
        )
        self.assertEqual(st_ok, 200)
        body_ok = json.loads(raw_ok)
        self.assertFalse(body_ok["lan_hub_enabled"])
        self.assertEqual(body_ok["lan_hub_host"], "100.64.2.3")

        st_bad1, _, _ = self._raw_req("POST", "/api/config", body={"lan_hub_enabled": "yes"}, headers=human_hdr)
        self.assertEqual(st_bad1, 400)
        st_bad2, _, _ = self._raw_req("POST", "/api/config", body={"lan_hub_host": "not-an-ip-host"}, headers=human_hdr)
        self.assertEqual(st_bad2, 400)

    def test_pairing_token_redacted_from_server_logs_and_demo_mode_blocks_pair(self) -> None:
        st0, _, raw0 = self._raw_req("GET", "/api/lan-hub/status")
        self.assertEqual(st0, 200)
        token = urllib.parse.parse_qs(urllib.parse.urlsplit(json.loads(raw0)["pairing_url"]).query)["token"][0]
        wrong_token = "wrong-secret-token-value-987654"

        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf), \
             mock.patch.object(_server.WolfeDenHandler, "_lan_hub_remote_addr", return_value="192.168.1.77"):
            st_ok, _, _ = self._raw_req("GET", f"/pair?token={urllib.parse.quote(token, safe='')}")
            self.assertEqual(st_ok, 302)
            st_bad, _, _ = self._raw_req("GET", f"/pair?token={wrong_token}")
            self.assertEqual(st_bad, 401)

        log_output = buf.getvalue()
        self.assertIn("token=[REDACTED]", log_output)
        self.assertNotIn(token, log_output)
        self.assertNotIn(wrong_token, log_output)

        # Demo mode blocks /pair and /api/lan-hub/pair without creating a token file.
        demo_tok_path = self.root / "demo-never-created-token.json"
        with mock.patch.object(_server, "DEMO_MODE", True), \
             mock.patch.object(_lan_hub, "DEFAULT_LAN_TOKEN_PATH", demo_tok_path):
            st_d1, _, _ = self._raw_req("GET", "/pair?token=anything")
            st_d2, _, _ = self._raw_req("POST", "/api/lan-hub/pair", body={"token": "anything"})
            self.assertEqual(st_d1, 403)
            self.assertEqual(st_d2, 403)
            self.assertFalse(demo_tok_path.exists())

    def test_config_skips_lan_ip_discovery_when_disabled_on_loopback(self) -> None:
        _write_json(self.config_path, {"lan_hub_enabled": False})
        disc_mock = mock.Mock(return_value=["192.168.1.55"])
        with mock.patch.object(_lan_hub, "discover_lan_ips", disc_mock):
            st, _, raw = self._raw_req("GET", "/api/config")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["lan_hub_status"]["lan_urls"], [])
            disc_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Multi-Device Quota-Delta Calibration & Floor Guard Tests
# ---------------------------------------------------------------------------


class TestQuotaDeltaCalibrationAndFloorGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.history_path = self.root / "wolfeden-quota-history.json"
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_quota_cal, "DEFAULT_QUOTA_HISTORY_PATH", self.history_path))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CLAUDE_QUOTA_PATH", self.root / "claude-q.json"))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_ANTIGRAVITY_QUOTA_PATH", self.root / "agy-q.json"))
        _reset_caches()

    def tearDown(self) -> None:
        _reset_caches()
        self._stack.close()
        self._tmp.cleanup()

    def test_ring_buffer_bounds_at_200_and_deduplicates_rapid_noise(self) -> None:
        base_t = _NOW_EPOCH - 500 * 3600.0
        for i in range(230):
            ok = _quota_cal.record_quota_snapshot(
                "claude",
                float(i % 100),
                ts_epoch=base_t + i * 120.0,
                history_path=self.history_path,
            )
            self.assertTrue(ok)
        hist = _quota_cal.load_quota_history(self.history_path)
        self.assertEqual(len(hist["claude"]), 200)

        # Rapid identical write within 60s is skipped.
        last_t = base_t + 229 * 120.0
        last_pct = float(229 % 100)
        skipped = _quota_cal.record_quota_snapshot(
            "claude",
            last_pct,
            ts_epoch=last_t + 15.0,
            history_path=self.history_path,
        )
        self.assertFalse(skipped)

    def test_delta_burn_rate_monotonic_and_window_reset_handling(self) -> None:
        # Fewer than 2 snapshots -> None (triggers fallback).
        _quota_cal.record_quota_snapshot("claude", 20.0, ts_epoch=_NOW_EPOCH - 3600.0, history_path=self.history_path)
        res_one = _quota_cal.compute_delta_burn_rate("claude", now_epoch=_NOW_EPOCH, history_path=self.history_path)
        self.assertIsNone(res_one["burn_rate_pct_per_day"])

        # Add a second snapshot 6h later (+12% in 0.25d = 48.0%/day).
        _quota_cal.record_quota_snapshot("claude", 32.0, ts_epoch=_NOW_EPOCH - 3600.0 + 6 * 3600.0, history_path=self.history_path)
        res_two = _quota_cal.compute_delta_burn_rate(
            "claude", now_epoch=_NOW_EPOCH + 5 * 3600.0, history_path=self.history_path
        )
        self.assertEqual(res_two["source"], "quota_delta")
        self.assertEqual(res_two["burn_rate_pct_per_day"], 48.0)
        self.assertFalse(res_two["window_reset_detected"])

        # Window reset: 85% -> 92% -> drop to 4% -> rise to 16% over 6h => 48.0%/day ignoring pre-reset points!
        reset_path = self.root / "reset-history.json"
        t0 = _NOW_EPOCH - 12 * 3600.0
        _quota_cal.record_quota_snapshot("antigravity", 85.0, ts_epoch=t0, resets_at="2026-12-20T04:00:00Z", history_path=reset_path)
        _quota_cal.record_quota_snapshot("antigravity", 92.0, ts_epoch=t0 + 2 * 3600.0, resets_at="2026-12-20T04:00:00Z", history_path=reset_path)
        _quota_cal.record_quota_snapshot("antigravity", 4.0, ts_epoch=t0 + 6 * 3600.0, resets_at="2026-12-27T04:00:00Z", history_path=reset_path)
        _quota_cal.record_quota_snapshot("antigravity", 16.0, ts_epoch=t0 + 12 * 3600.0, resets_at="2026-12-27T04:00:00Z", history_path=reset_path)
        res_reset = _quota_cal.compute_delta_burn_rate("antigravity", now_epoch=_NOW_EPOCH, history_path=reset_path)
        self.assertTrue(res_reset["window_reset_detected"])
        self.assertEqual(res_reset["sample_count"], 2)
        self.assertEqual(res_reset["burn_rate_pct_per_day"], 48.0)

        # Only 1 snapshot after reset -> None (clean fallback to local pace).
        fresh_reset_path = self.root / "fresh-reset.json"
        _quota_cal.record_quota_snapshot("codex", 75.0, ts_epoch=t0, history_path=fresh_reset_path)
        _quota_cal.record_quota_snapshot("codex", 3.0, ts_epoch=t0 + 3600.0, history_path=fresh_reset_path)
        res_fresh = _quota_cal.compute_delta_burn_rate("codex", now_epoch=_NOW_EPOCH, history_path=fresh_reset_path)
        self.assertTrue(res_fresh["window_reset_detected"])
        self.assertIsNone(res_fresh["burn_rate_pct_per_day"])

        # Minor intra-window jitter (40.0 -> 40.6 -> 39.8 -> 41.0 over 9h, same resets_at)
        # must NOT be misclassified as a quota reset (~2.67%/day, not 9.6%/day).
        jitter_path = self.root / "jitter-history.json"
        jt0 = _NOW_EPOCH - 9 * 3600.0
        for offset_h, val in ((0, 40.0), (3, 40.6), (6, 39.8), (9, 41.0)):
            _quota_cal.record_quota_snapshot(
                "claude", val, ts_epoch=jt0 + offset_h * 3600.0, resets_at="2026-12-27T00:00:00Z", history_path=jitter_path
            )
        res_jitter = _quota_cal.compute_delta_burn_rate("claude", now_epoch=_NOW_EPOCH, history_path=jitter_path)
        self.assertFalse(res_jitter["window_reset_detected"])
        self.assertEqual(res_jitter["sample_count"], 4)
        self.assertEqual(res_jitter["source"], "quota_delta")
        self.assertAlmostEqual(res_jitter["burn_rate_pct_per_day"], 2.67, delta=0.05)

    def test_weekly_limit_plan_baseline_floor_guard_prevents_shrinking(self) -> None:
        # Local spent only $15 while live quota is 50% (naive implied = $30 << $200 plan baseline).
        lim, cal = _server._weekly_limit_for_platform(
            "claude",
            sg={"quota_live": True, "seven_day_pct": 50.0, "weekly_claude_usd": 15.0},
            cfg={},
        )
        self.assertEqual(lim, 200.0)
        self.assertFalse(cal)

        # Antigravity custom baseline $700: $50 local at 40% (naive $125) stays at $700.
        lim_agy, cal_agy = _server._weekly_limit_for_platform(
            "antigravity",
            sg={"quota_live": True, "seven_day_pct": 40.0, "weekly_usd": 50.0},
            cfg={"antigravity_weekly_limit_usd": 700.0},
        )
        self.assertEqual(lim_agy, 700.0)
        self.assertFalse(cal_agy)

        # Codex default baseline $250: $25 local at 50% (naive $50) stays at $250.
        lim_cdx, cal_cdx = _server._weekly_limit_for_platform(
            "codex",
            sg={"quota_live": True, "seven_day_pct": 50.0, "weekly_usd": 25.0},
            cfg={},
        )
        self.assertEqual(lim_cdx, 250.0)
        self.assertFalse(cal_cdx)

        # Calibrating UP above baseline still works ($150 at 50% -> $300).
        lim_up, cal_up = _server._weekly_limit_for_platform(
            "claude",
            sg={"quota_live": True, "seven_day_pct": 50.0, "weekly_claude_usd": 150.0},
            cfg={},
        )
        self.assertEqual(lim_up, 300.0)
        self.assertTrue(cal_up)

    def test_compute_platform_cloud_usage_uses_delta_burn_and_surfaces_other_device_share(self) -> None:
        # Seed two Claude quota snapshots: 38% -> 50% over 12h => 24.0%/day.
        _quota_cal.record_quota_snapshot(
            "claude", 38.0, ts_epoch=_NOW_EPOCH - 12 * 3600.0, resets_at="2026-12-24T00:00:00Z", history_path=self.history_path
        )
        _quota_cal.record_quota_snapshot(
            "claude", 50.0, ts_epoch=_NOW_EPOCH, resets_at="2026-12-24T00:00:00Z", history_path=self.history_path
        )
        quota = {
            "live_available": True,
            "source": "claude_oauth",
            "seven_day_pct": 50.0,
            "seven_day_resets_at": "2026-12-24T00:00:00Z",
        }
        # Local spent only $20 (10% of $200 baseline) while live is 50% -> 80% external share!
        usage_7d = {"summary": {"claude_api_equiv_usd": 20.0}, "by_model": []}
        usage_24h = {"summary": {"claude_api_equiv_usd": 4.0}, "by_model": []}

        cu = _server._compute_platform_cloud_usage(
            usage_24h=usage_24h, usage_7d=usage_7d, quota=quota, cfg={}, now_epoch=_NOW_EPOCH
        )
        cl = cu["claude"]
        self.assertEqual(cl["weekly_limit_usd"], 200.0)
        self.assertFalse(cl["weekly_limit_calibrated"])
        self.assertTrue(cl["weekly_limit_floor_guarded"])
        self.assertEqual(cl["burn_rate_source"], "quota_delta")
        self.assertEqual(cl["burn_rate_pct_per_day"], 24.0)
        self.assertEqual(cl["other_device_share_pct"], 80.0)
        self.assertEqual(cl["other_device_pct_points"], 40.0)
        self.assertIn("other devices / web chat", cl["other_device_note"])

    def test_save_claude_quota_snapshot_records_ring_buffer(self) -> None:
        _server._save_claude_quota_snapshot({"five_hour_pct": 12.0, "seven_day_pct": 34.5})
        hist = _quota_cal.load_quota_history(self.history_path)
        self.assertEqual(len(hist["claude"]), 1)
        self.assertEqual(hist["claude"][0]["live_pct"], 34.5)

    def test_http_usage_exposes_other_device_share_pct_and_note(self) -> None:
        runs_dir = self.root / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = self.root / "wolfeden.json"
        _write_json(cfg_path, {})
        _write_json(self.root / "wolfeden-projects.json", {"projects": [], "thread_projects": {}})
        _write_json(self.root / "wolfeden-alphas.json", {"alphas": []})
        _write_json(self.root / "wolfeden-profiles.json", {"profiles": [{"id": "claude", "name": "Claude", "slots": {}}]})

        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
             mock.patch.object(_server, "RUNS_DIR", runs_dir), \
             mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
             mock.patch.object(_server, "DEMO_MODE", False), \
             mock.patch.object(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False), \
             mock.patch.object(_server, "_list_claude_sessions", lambda: []), \
             mock.patch.object(_server, "_query_ccr_usage", lambda *a, **kw: None), \
             mock.patch.object(_server, "_query_ccr_daily_usage", lambda *a, **kw: None), \
             mock.patch.object(_projects, "PROJECTS_PATH", self.root / "wolfeden-projects.json"), \
             mock.patch.object(_projects, "PROJECTS_DIR", self.root / "projects"), \
             mock.patch.object(_council, "ALPHAS_PATH", self.root / "wolfeden-alphas.json"), \
             mock.patch.object(_providers, "PROFILES_PATH", self.root / "wolfeden-profiles.json"), \
             mock.patch.object(_server, "_fetch_claude_code_quota", lambda *a, **kw: {
                 "source": "claude_oauth",
                 "source_label": "Claude Code Live (OAuth)",
                 "live_available": True,
                 "is_stale": False,
                 "five_hour_pct": 14.0,
                 "seven_day_pct": 45.0,
                 "seven_day_resets_at": "2026-12-24T00:00:00Z",
                 "updated_at": "2026-12-20T12:00:00Z",
             }):
            httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{httpd.server_address[1]}/api/usage?window=7d"
                with urllib.request.urlopen(url, timeout=15) as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertGreater(data["other_device_share_pct"], 5.0)
                self.assertIn("other devices / web chat", data["other_device_note"])
                self.assertIn("other_device_share_pct", data["provider_quotas"]["claude"])
                self.assertGreater(data["provider_quotas"]["claude"]["other_device_share_pct"], 5.0)
            finally:
                httpd.shutdown()
                httpd.server_close()


# ---------------------------------------------------------------------------
# 4. Sandbox Isolation, Frontend UI/JS (`node --check`), and Docs Tests
# ---------------------------------------------------------------------------


class TestIsolationFrontendAndDocs(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.guide = GUIDE_HTML.read_text(encoding="utf-8")
        cls.doc = LAN_HUB_DOC.read_text(encoding="utf-8")
        cls.node_bin = shutil.which("node")

    def test_standing_rule_7_isolation_for_new_modules(self) -> None:
        self.assertFalse(is_under_live_home_state(_lan_hub.DEFAULT_LAN_TOKEN_PATH))
        self.assertFalse(is_under_live_home_state(_quota_cal.DEFAULT_QUOTA_HISTORY_PATH))
        self.assertNotIn(REAL_WOLFE_DIR, pathlib.Path(_lan_hub.DEFAULT_LAN_TOKEN_PATH).resolve().parents)
        self.assertNotIn(REAL_CLAUDE_DIR, pathlib.Path(_quota_cal.DEFAULT_QUOTA_HISTORY_PATH).resolve().parents)

    def test_index_html_dom_anchors_and_node_check(self) -> None:
        for dom_id in (
            'id="sec-lan-hub"',
            'id="lanHubEnabledToggle"',
            'id="lanHubRestartNotice"',
            'id="lanHubUrlInput"',
            'id="lanHubPairUrlInput"',
            'id="lanHubQrContainer"',
            'id="rotateLanHubTokenBtn"',
            'id="usageOtherDeviceBanner"',
        ):
            self.assertIn(dom_id, self.html, f"Missing DOM anchor {dom_id}")

        if not self.node_bin:
            self.skipTest("node not available on PATH")
        blocks = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreaterEqual(len(blocks), 1)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            for idx, src in enumerate(blocks):
                js_path = pathlib.Path(tmp) / f"block_{idx}.js"
                js_path.write_text(src, encoding="utf-8", newline="\n")
                proc = subprocess.run([self.node_bin, "--check", str(js_path)], capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, msg=f"script block {idx} syntax error: {proc.stderr}")

    def test_quota_helper_renders_other_device_badge_safely(self) -> None:
        if not self.node_bin:
            self.skipTest("node not available on PATH")
        start = self.html.index("// ---- Live provider quotas (wp-15p)")
        end = self.html.index("window._wolfedenQuotaHelpers = {", start)
        end = self.html.index("};", end) + 2
        snippet = self.html[start:end]
        harness = (
            "const window = {};\n"
            "function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/\"/g,'&quot;');}\n"
            "function fmtQuotaReset(){return '';}\n"
            "function relTime(){return '1m';}\n"
            + snippet
            + "\nconst h = window._wolfedenQuotaHelpers;\n"
            "const withOd = h.renderProviderQuotaCardHtml('claude', {live_available:true, seven_day_pct:50, other_device_share_pct:72, other_device_note:'<script>alert(1)</script> external'});\n"
            "const noOd = h.renderProviderQuotaCardHtml('claude', {live_available:true, seven_day_pct:50, other_device_share_pct:3});\n"
            "console.log(JSON.stringify({withOd, noOd}));\n"
        )
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            js_path = pathlib.Path(tmp) / "test_od.js"
            js_path.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run([self.node_bin, str(js_path)], capture_output=True, text=True, timeout=15, check=True)
            out = json.loads(proc.stdout)
        self.assertIn("Other-device / web usage", out["withOd"])
        self.assertIn("~72%", out["withOd"])
        self.assertNotIn("<script>alert(1)</script>", out["withOd"])
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", out["withOd"])
        self.assertNotIn("Other-device / web usage", out["noOd"])

    def test_guide_and_docs_cover_single_hub_and_no_cloud_sync_warning(self) -> None:
        self.assertIn('id="lan-hub"', self.guide)
        self.assertIn("Dropbox", self.guide)
        self.assertIn("Syncthing", self.guide)
        self.assertIn("Tailscale", self.guide)
        self.assertIn("Single-Hub", self.doc)
        self.assertIn("Dropbox", self.doc)
        self.assertIn("Syncthing", self.doc)
        self.assertIn("~/.wolfepack/", self.doc)


if __name__ == "__main__":
    unittest.main()
