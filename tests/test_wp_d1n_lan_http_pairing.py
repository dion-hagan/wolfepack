#!/usr/bin/env python3
"""Hermetic tests for Bead wp-d1n (Bridge brg_2792618c64): LAN/Tailscale
plain-HTTP pairing failed with 401 "Human session token or authenticated agent
Bearer token required".

Root cause: browsers never send ``Sec-Fetch-*`` headers on plain-HTTP
non-loopback origins (``http://100.x.y.z:4100``), so
``_serve_html_with_human_token`` rejected the owner's browser navigation after
``/pair`` and the page never received the human-session token/cookie; every
human-gated API call then 401'd.

Fixes under test:
1. ``WolfeDenHandler._send`` emits list/tuple ``extra_headers`` values as
   separate header lines (multiple ``Set-Cookie`` -- never comma-joined).
2. Verified ``GET /pair`` and ``POST /api/lan-hub/pair`` mint BOTH the
   ``wolfeden_lan_auth`` and ``wolfeden_human_session`` cookies (the human
   cookie is omitted for agent-header callers); invalid/missing tokens mint
   nothing.
3. A non-loopback plain-HTTP ``GET /`` with a verified ``wolfeden_lan_auth``
   cookie and NO ``Sec-Fetch-*`` headers receives the human-token meta tag +
   ``Set-Cookie: wolfeden_human_session``; the follow-up human-only API call
   then succeeds instead of 401 ``human_auth_required``.
4. Conflicting Fetch Metadata (cross-site / cors / iframe / empty dest) still
   denies the token even with a valid LAN cookie.
5. Loopback bare-curl ``GET /`` (no ``Sec-Fetch-*``) still denies the token.
6. ``tailscale serve`` HTTPS (loopback remote + ``X-Forwarded-Proto: https`` +
   strict ``*.ts.net`` Host) passes Host validation and gets ``Secure``
   cookies; spoofed hosts and malformed ts.net labels are rejected.
7. Security review hardening: ``/pair`` human-cookie minting is browser-gated
   via ``routes_static._can_mint_human_cookie_on_pair`` (GET: HTML Accept +
   navigation Fetch Metadata; POST: site/mode checks), ``Sec-Fetch-User``
   must be ``?1`` when present, ``POST /api/lan-hub/pair`` sends
   ``Referrer-Policy: no-referrer``, and the relaxed plain-HTTP HTML path
   explicitly requires a LAN bind.

All HTTP tests bind strictly to ``127.0.0.1:0`` (never a public socket) and
mock non-loopback client IPs / bind-host state hermetically.
"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import lan_hub as _lan_hub  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import quota_calibration as _quota_cal  # noqa: E402
import routes_static as _routes_static  # noqa: E402
import server as _server  # noqa: E402

LAN_REMOTE = "192.168.1.77"
LAN_BIND = "0.0.0.0"

HTML_ACCEPT = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
BROWSER_NAV = {
    **HTML_ACCEPT,
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Site": "none",
}
# tailscale serve: TLS terminated on-box, proxied via loopback with
# X-Forwarded-Proto: https and the machine's *.ts.net Host.
TS_SERVE_NAV = {
    **HTML_ACCEPT,
    "Host": "mybox.tail1234.ts.net",
    "X-Forwarded-Proto": "https",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Site": "same-origin",
}

_META_TAG_PREFIX = '<meta name="wolfeden-human-token" content="'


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
        _server._CODEX_QUOTA_CACHE.update({"ts": 0.0, "data": None, "backoff_until": 0.0})


# ---------------------------------------------------------------------------
# 1. Unit: _send list/tuple extra_headers (fix: multiple Set-Cookie lines)
# ---------------------------------------------------------------------------


class TestSendMultipleSetCookieLines(unittest.TestCase):
    """wp-d1n fix 1: list/tuple extra_headers emit one header line per element."""

    class _StubHandler:
        def __init__(self):
            self.headers_sent: list[tuple[str, str]] = []
            self.wfile = io.BytesIO()

        def send_response(self, status):
            pass

        def send_header(self, key, value):
            self.headers_sent.append((str(key), str(value)))

        def end_headers(self):
            pass

        def _maybe_send_server_timing_header(self, extra_headers=None):
            pass

    def test_list_value_emits_one_header_line_per_element(self):
        stub = self._StubHandler()
        _server.WolfeDenHandler._send(
            stub,
            302,
            b"",
            content_type="text/plain; charset=utf-8",
            extra_headers={
                "Location": "/",
                "Set-Cookie": ["lan=1; Path=/", "human=2; Path=/"],
                "X-Tuple": ("t1", "t2"),
            },
        )
        sent = stub.headers_sent
        self.assertEqual([v for k, v in sent if k == "Set-Cookie"], ["lan=1; Path=/", "human=2; Path=/"])
        self.assertEqual([v for k, v in sent if k == "X-Tuple"], ["t1", "t2"])
        # Never comma-joined into a single header line.
        for _k, v in sent:
            self.assertNotIn(",", v)

    def test_single_element_list(self):
        stub = self._StubHandler()
        _server.WolfeDenHandler._send(stub, 200, b"", extra_headers={"Set-Cookie": ["only=1; Path=/"]})
        self.assertEqual([v for k, v in stub.headers_sent if k == "Set-Cookie"], ["only=1; Path=/"])

    def test_scalar_value_still_emits_single_line(self):
        stub = self._StubHandler()
        _server.WolfeDenHandler._send(stub, 200, b"", extra_headers={"Referrer-Policy": "no-referrer"})
        self.assertIn(("Referrer-Policy", "no-referrer"), stub.headers_sent)


# ---------------------------------------------------------------------------
# 2. Unit: plain-HTTP Fetch Metadata + strict ts.net Host helpers
# ---------------------------------------------------------------------------


class TestPlainHttpFetchMetadataHelper(unittest.TestCase):
    """wp-d1n: ``_fetch_metadata_allows_plain_http_lan`` semantics."""

    _allows = staticmethod(_routes_static._fetch_metadata_allows_plain_http_lan)

    def test_absent_metadata_is_allowed(self):
        # Browsers send NO Sec-Fetch-* on plain-HTTP non-loopback origins.
        self.assertTrue(self._allows({}))
        self.assertTrue(self._allows({"Accept": "text/html"}))

    def test_navigation_compatible_metadata_is_allowed(self):
        self.assertTrue(self._allows({
            "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "none",
        }))
        self.assertTrue(self._allows({
            "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin",
        }))
        self.assertTrue(self._allows({"Sec-Fetch-Mode": "Navigate", "Sec-Fetch-Dest": "Document"}))
        # A lone compatible header does not conflict.
        self.assertTrue(self._allows({"Sec-Fetch-Mode": "navigate"}))

    def test_conflicting_metadata_is_rejected(self):
        self.assertFalse(self._allows({"Sec-Fetch-Mode": "cors"}))
        self.assertFalse(self._allows({"Sec-Fetch-Dest": "iframe"}))
        self.assertFalse(self._allows({"Sec-Fetch-Dest": "empty"}))
        self.assertFalse(self._allows({"Sec-Fetch-Site": "cross-site"}))
        self.assertFalse(self._allows({"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "cross-site"}))
        self.assertFalse(self._allows({
            "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin",
        }))
        self.assertFalse(self._allows({
            "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-site",
        }))

    def test_sec_fetch_user_must_be_user_activated(self):
        # Security review: Sec-Fetch-User, when present, must be the genuine
        # user-activation marker "?1"; any other value rejects.
        self.assertTrue(self._allows({"Sec-Fetch-User": "?1"}))
        self.assertTrue(self._allows({
            "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1",
        }))
        self.assertFalse(self._allows({"Sec-Fetch-User": "?0"}))
        self.assertFalse(self._allows({"Sec-Fetch-User": "invalid"}))
        self.assertFalse(self._allows({
            "Sec-Fetch-Mode": "navigate", "Sec-Fetch-User": "?0",
        }))


class TestTailscaleHostHelper(unittest.TestCase):
    """wp-d1n: strict ``*.ts.net`` Host validation for tailscale serve."""

    _is_ts = staticmethod(_routes_static._is_tailscale_serve_host)

    def test_strict_ts_net_hosts_accepted(self):
        for host in (
            "mybox.tail1234.ts.net",
            "mybox.ts.net",
            "a-b.ts.net",
            "MyBox.Tail1234.TS.NET",  # case-normalized
            "mybox.tail1234.ts.net:443",  # explicit port stripped
            "x" * 63 + ".ts.net",  # 63-char label boundary
        ):
            self.assertTrue(self._is_ts(host), host)

    def test_spoofed_or_malformed_hosts_rejected(self):
        for host in (
            None,
            "",
            "evil.com",
            "mybox.ts.net.evil.com",  # suffix spoof
            "nots.net",  # lookalike, not *.ts.net
            "ts.net",
            ".ts.net",
            "foo..ts.net",  # empty label
            "-bad.ts.net",  # leading hyphen
            "bad-.ts.net",  # trailing hyphen
            "my box.ts.net",  # space
            "mybox.ts.net/x",  # path
            "mybox.tail1234.ts.net:99999",  # invalid port
            "x" * 64 + ".ts.net",  # 64-char label
        ):
            self.assertFalse(self._is_ts(host), repr(host))


# ---------------------------------------------------------------------------
# 3. Hermetic HTTP base: 127.0.0.1:0 server + LAN pairing fixtures
# ---------------------------------------------------------------------------


class _LanPairingHttpTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.config_path = self.root / "wolfeden.json"
        self.token_path = self.root / "lan-hub-token.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.pdir = self.root / "projects"
        self.pdir.mkdir(parents=True, exist_ok=True)

        _write_json(self.config_path, {"lan_hub_enabled": True, "lan_hub_host": "0.0.0.0"})
        _write_json(self.root / "wolfeden-projects.json", {"projects": [], "thread_projects": {}})
        _write_json(self.root / "wolfeden-alphas.json", {"alphas": []})
        _write_json(self.root / "wolfeden-profiles.json", {"profiles": [{"id": "claude", "name": "Claude", "slots": {}}]})

        self._stack = contextlib.ExitStack()
        enter = self._stack.enter_context
        enter(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        enter(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        enter(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        enter(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.root / "runtime-tokens.json"))
        enter(mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.root / "tasks.json"))
        enter(mock.patch.object(_server, "DEMO_MODE", False))
        enter(mock.patch.object(_server, "_SERVER_HOST", "127.0.0.1"))
        enter(mock.patch.object(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False))
        enter(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        enter(mock.patch.object(_server, "_query_ccr_usage", lambda *a, **kw: None))
        enter(mock.patch.object(_server, "_query_ccr_daily_usage", lambda *a, **kw: None))
        enter(mock.patch.object(_server, "_APPROVALS", _server._ApprovalRegistry()))
        enter(mock.patch.object(_lan_hub, "DEFAULT_LAN_TOKEN_PATH", self.token_path))
        enter(mock.patch.object(_lan_hub, "discover_lan_ips", lambda: ["192.168.1.55"]))
        enter(mock.patch.object(_quota_cal, "DEFAULT_QUOTA_HISTORY_PATH", self.root / "quota-history.json"))
        enter(mock.patch.object(_projects, "PROJECTS_PATH", self.root / "wolfeden-projects.json"))
        enter(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        enter(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.root / "bridge-log.jsonl"))
        enter(mock.patch.object(_council, "ALPHAS_PATH", self.root / "wolfeden-alphas.json"))
        enter(mock.patch.object(_providers, "PROFILES_PATH", self.root / "wolfeden-profiles.json"))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            enter(mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: []))
        # Hermetic env: no strict-pairing opt-in and no token-path override leaking in.
        enter(mock.patch.dict(os.environ, {}, clear=False))
        os.environ.pop("WOLFEDEN_STRICT_HUMAN_PAIRING", None)
        os.environ.pop("WOLFEPACK_LAN_TOKEN_PATH", None)

        _reset_caches()

        # Deterministic 256-bit pairing token + its session-cookie value.
        self.lan_token, _upd = _lan_hub.ensure_lan_token(cfg={"lan_hub_enabled": True})
        self.lan_cookie_value = _lan_hub.compute_session_cookie_value(self.lan_token)
        self.lan_cookie_header = f"{_lan_hub.LAN_AUTH_COOKIE_NAME}={self.lan_cookie_value}"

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
            self._thread.join(timeout=5)
            _reset_caches()
            self._stack.close()
            self._tmp.cleanup()

    # -- request helpers ---------------------------------------------------

    def _req(self, method: str, path: str, body=None, headers: dict | None = None):
        """Raw request; returns ``(status, header_list, decoded_body)``.

        ``header_list`` keeps duplicate ``Set-Cookie`` lines (a dict would
        collapse them -- wp-d1n asserts the two cookies stay separate).
        """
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

    def _set_cookies(self, header_list) -> list:
        return [str(v) for k, v in header_list if str(k).lower() == "set-cookie"]

    def _cookie_value(self, cookies: list, name: str) -> str:
        for c in cookies:
            if c.startswith(name + "="):
                return c.split(";", 1)[0][len(name) + 1:]
        return ""

    def _header_map(self, header_list) -> dict:
        return {str(k).lower(): str(v) for k, v in header_list}

    def _lan_client_mocks(self) -> None:
        """Simulate a non-loopback LAN client hitting a 0.0.0.0 bind."""
        self._stack.enter_context(
            mock.patch.object(_server.WolfeDenHandler, "_lan_hub_bound_host", return_value=LAN_BIND))
        self._stack.enter_context(
            mock.patch.object(_server.WolfeDenHandler, "_lan_hub_remote_addr", return_value=LAN_REMOTE))

    @property
    def human_token(self) -> str:
        return _server.get_human_session_token()

    def _pair_url(self) -> str:
        return "/pair?token=" + urllib.parse.quote(self.lan_token, safe="")


# ---------------------------------------------------------------------------
# 4. HTTP: pairing endpoints mint both cookies (fix 2)
# ---------------------------------------------------------------------------


class TestPairEndpointDualCookies(_LanPairingHttpTestBase):
    def test_get_pair_valid_token_emits_both_cookies_separately(self):
        # Security review: the human cookie requires a browser Accept header.
        st, hdrs, _raw = self._req("GET", self._pair_url(), headers=dict(HTML_ACCEPT))
        self.assertEqual(st, 302)
        hmap = self._header_map(hdrs)
        self.assertEqual(hmap.get("location"), "/")
        self.assertEqual(hmap.get("referrer-policy"), "no-referrer")
        cookies = self._set_cookies(hdrs)
        self.assertEqual(len(cookies), 2, cookies)
        lan_c = next(c for c in cookies if c.startswith(_lan_hub.LAN_AUTH_COOKIE_NAME + "="))
        human_c = next(c for c in cookies if c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "="))
        # Each line carries exactly one cookie: never comma-joined (fix 1).
        self.assertNotIn(",", lan_c)
        self.assertNotIn(",", human_c)
        self.assertEqual(lan_c.split(";", 1)[0], self.lan_cookie_header)
        self.assertIn("HttpOnly", lan_c)
        self.assertIn("SameSite=Lax", lan_c)
        self.assertIn("Path=/", lan_c)
        self.assertEqual(
            self._cookie_value([human_c], _server.HUMAN_SESSION_COOKIE_NAME),
            _server._human_session_cookie_value(),
        )
        self.assertIn("HttpOnly", human_c)
        self.assertIn("SameSite=Strict", human_c)
        self.assertIn("Path=/", human_c)
        self.assertNotIn("Secure", human_c)  # plain-HTTP pairing origin

    def test_get_pair_agent_headers_omit_human_session_cookie(self):
        agent_sets = (
            {"Authorization": "Bearer " + self.lan_token},
            {"X-WolfeDen-Thread-Id": "harness:pup-1"},
            {"X-WolfeDen-Role": "pup"},
            {"X-WolfeDen-Actor": "pup"},
            {"X-WolfeDen-Scope": "agent"},
        )
        for agent_hdrs in agent_sets:
            with self.subTest(headers=agent_hdrs):
                # HTML Accept present so the AGENT-HEADER branch (not the
                # Accept check) is what denies the human cookie.
                st, hdrs, _raw = self._req("GET", self._pair_url(), headers={**HTML_ACCEPT, **agent_hdrs})
                self.assertEqual(st, 302)
                cookies = self._set_cookies(hdrs)
                self.assertEqual(len(cookies), 1, cookies)
                self.assertTrue(cookies[0].startswith(_lan_hub.LAN_AUTH_COOKIE_NAME + "="))

    def test_get_pair_invalid_or_missing_token_emits_no_cookies(self):
        st, hdrs, raw = self._req("GET", "/pair?token=definitely-not-the-token")
        self.assertEqual(st, 401)
        self.assertEqual(self._set_cookies(hdrs), [])
        self.assertNotIn(self.lan_token, raw)

        st2, hdrs2, _raw2 = self._req("GET", "/pair")
        self.assertEqual(st2, 401)
        self.assertEqual(self._set_cookies(hdrs2), [])

    def test_post_pair_valid_token_emits_both_cookies_separately(self):
        st, hdrs, raw = self._req("POST", "/api/lan-hub/pair", body={"token": self.lan_token})
        self.assertEqual(st, 200)
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertTrue(body["authenticated"])
        cookies = self._set_cookies(hdrs)
        self.assertEqual(len(cookies), 2, cookies)
        self.assertTrue(any(c.startswith(_lan_hub.LAN_AUTH_COOKIE_NAME + "=") for c in cookies))
        human_c = next(c for c in cookies if c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "="))
        self.assertNotIn(",", human_c)
        self.assertEqual(
            self._cookie_value([human_c], _server.HUMAN_SESSION_COOKIE_NAME),
            _server._human_session_cookie_value(),
        )

    def test_post_pair_agent_headers_omit_human_cookie(self):
        st, hdrs, _raw = self._req(
            "POST", "/api/lan-hub/pair", body={"token": self.lan_token}, headers={"X-WolfeDen-Actor": "pup"})
        self.assertEqual(st, 200)
        cookies = self._set_cookies(hdrs)
        self.assertEqual(len(cookies), 1, cookies)
        self.assertTrue(cookies[0].startswith(_lan_hub.LAN_AUTH_COOKIE_NAME + "="))

    def test_post_pair_invalid_token_emits_no_cookies(self):
        st, hdrs, raw = self._req("POST", "/api/lan-hub/pair", body={"token": "wrong-token"})
        self.assertEqual(st, 401)
        self.assertEqual(json.loads(raw)["error"], "invalid_lan_token")
        self.assertEqual(self._set_cookies(hdrs), [])

    def test_pair_https_forwarded_proto_sets_secure_cookies(self):
        st, hdrs, _raw = self._req(
            "GET", self._pair_url(), headers={**HTML_ACCEPT, "X-Forwarded-Proto": "https"})
        self.assertEqual(st, 302)
        cookies = self._set_cookies(hdrs)
        self.assertEqual(len(cookies), 2, cookies)
        for c in cookies:
            self.assertIn("Secure", c)

    def test_get_pair_browser_navigation_mints_both_cookies(self):
        # Positive control: a full browser navigation (HTTPS/loopback style,
        # Sec-Fetch-Mode: navigate / Dest: document / Site: none) passes the
        # gate cleanly alongside the HTML Accept.
        st, hdrs, _raw = self._req("GET", self._pair_url(), headers=dict(BROWSER_NAV))
        self.assertEqual(st, 302)
        cookies = self._set_cookies(hdrs)
        self.assertEqual(len(cookies), 2, cookies)
        self.assertTrue(any(c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in cookies))

    def test_get_pair_non_browser_callers_omit_human_cookie(self):
        # Security review: bare curl (no Accept: text/html) and conflicting
        # Fetch Metadata get the LAN cookie only -- never wolfeden_human_session.
        cases = {
            "cross_site": {"Sec-Fetch-Site": "cross-site"},
            "cors_mode": {"Sec-Fetch-Mode": "cors"},
            "iframe_dest": {"Sec-Fetch-Dest": "iframe"},
            "invalid_user_marker": {"Sec-Fetch-User": "?0"},
        }
        for label, extra_hdrs in cases.items():
            with self.subTest(case=label):
                st, hdrs, _raw = self._req(
                    "GET", self._pair_url(), headers={**HTML_ACCEPT, **extra_hdrs})
                self.assertEqual(st, 302)
                cookies = self._set_cookies(hdrs)
                self.assertEqual(len(cookies), 1, cookies)
                self.assertTrue(cookies[0].startswith(_lan_hub.LAN_AUTH_COOKIE_NAME + "="))
        # Bare curl with NO Accept at all: still paired (LAN cookie), no human cookie.
        st, hdrs, _raw = self._req("GET", self._pair_url())
        self.assertEqual(st, 302)
        cookies = self._set_cookies(hdrs)
        self.assertEqual(len(cookies), 1, cookies)
        self.assertTrue(cookies[0].startswith(_lan_hub.LAN_AUTH_COOKIE_NAME + "="))

    def test_strict_pairing_env_suppresses_human_cookie_on_both_endpoints(self):
        # Security review: WOLFEDEN_STRICT_HUMAN_PAIRING=1 still pairs the LAN
        # session but never mints wolfeden_human_session -- on GET or POST.
        with mock.patch.dict(os.environ, {"WOLFEDEN_STRICT_HUMAN_PAIRING": "1"}):
            st1, hdrs1, _raw1 = self._req("GET", self._pair_url(), headers=dict(HTML_ACCEPT))
            self.assertEqual(st1, 302)
            cookies1 = self._set_cookies(hdrs1)
            self.assertEqual(len(cookies1), 1, cookies1)
            self.assertTrue(cookies1[0].startswith(_lan_hub.LAN_AUTH_COOKIE_NAME + "="))
            st2, hdrs2, raw2 = self._req("POST", "/api/lan-hub/pair", body={"token": self.lan_token})
            self.assertEqual(st2, 200)
            self.assertTrue(json.loads(raw2)["authenticated"])
            cookies2 = self._set_cookies(hdrs2)
            self.assertEqual(len(cookies2), 1, cookies2)
            self.assertTrue(cookies2[0].startswith(_lan_hub.LAN_AUTH_COOKIE_NAME + "="))

    def test_post_pair_sends_referrer_policy_and_gates_fetch_metadata(self):
        # Security review: POST /api/lan-hub/pair mirrors GET /pair's
        # Referrer-Policy, and rejects the human cookie on cross-site /
        # same-site / no-cors fetch metadata while a genuine same-origin
        # fetch() (cors mode, same-origin site) still passes.
        st, hdrs, _raw = self._req("POST", "/api/lan-hub/pair", body={"token": self.lan_token})
        self.assertEqual(st, 200)
        self.assertEqual(self._header_map(hdrs).get("referrer-policy"), "no-referrer")
        rejected = (
            {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
            {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
            {"Sec-Fetch-Mode": "no-cors"},
            {"Sec-Fetch-Site": "cross-site"},
        )
        for fetch_hdrs in rejected:
            with self.subTest(fetch=fetch_hdrs):
                st_x, hdrs_x, _raw_x = self._req(
                    "POST", "/api/lan-hub/pair", body={"token": self.lan_token}, headers=fetch_hdrs)
                self.assertEqual(st_x, 200)
                cookies_x = self._set_cookies(hdrs_x)
                self.assertEqual(len(cookies_x), 1, cookies_x)
                self.assertTrue(cookies_x[0].startswith(_lan_hub.LAN_AUTH_COOKIE_NAME + "="))
        # Same-origin JS fetch(): cors mode + same-origin site -> allowed.
        st_ok, hdrs_ok, _raw_ok = self._req(
            "POST", "/api/lan-hub/pair", body={"token": self.lan_token},
            headers={"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(st_ok, 200)
        cookies_ok = self._set_cookies(hdrs_ok)
        self.assertEqual(len(cookies_ok), 2, cookies_ok)
        self.assertTrue(any(c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in cookies_ok))

    def test_demo_mode_blocks_pair_endpoints_without_cookies(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            st1, hdrs1, _ = self._req("GET", self._pair_url())
            st2, hdrs2, _ = self._req("POST", "/api/lan-hub/pair", body={"token": self.lan_token})
        self.assertEqual(st1, 403)
        self.assertEqual(st2, 403)
        self.assertEqual(self._set_cookies(hdrs1), [])
        self.assertEqual(self._set_cookies(hdrs2), [])


# ---------------------------------------------------------------------------
# 5. HTTP: the wp-d1n bug -- plain-HTTP LAN browser gets the human token
# ---------------------------------------------------------------------------


class TestLanPlainHttpBrowserToken(_LanPairingHttpTestBase):
    def test_lan_plain_http_root_mints_token_and_follow_up_call_succeeds(self):
        self._lan_client_mocks()
        tok = self.human_token
        # 1. Owner pairs via the token URL on the plain-HTTP LAN origin
        #    (browser navigation: Accept: text/html, no Sec-Fetch-* on plain HTTP).
        st_pair, hdrs_pair, _ = self._req("GET", self._pair_url(), headers=dict(HTML_ACCEPT))
        self.assertEqual(st_pair, 302)
        self.assertEqual(len(self._set_cookies(hdrs_pair)), 2)
        # 2. Browser follows the redirect: a plain-HTTP origin sends NO
        #    Sec-Fetch-* headers, only the verified LAN cookie + Accept.
        st, hdrs, raw = self._req("GET", "/", headers={"Cookie": self.lan_cookie_header, **HTML_ACCEPT})
        self.assertEqual(st, 200)
        self.assertIn(f'{_META_TAG_PREFIX}{tok}">', raw)
        cookies = self._set_cookies(hdrs)
        human_c = next((c for c in cookies if c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=")), "")
        self.assertNotEqual(human_c, "", cookies)
        self.assertNotIn("Secure", human_c)  # plain-HTTP origin
        # Control: the pre-fix 401 -- the LAN cookie alone cannot call human APIs.
        st_only, _h_only, raw_only = self._req("GET", "/api/approvals", headers={"Cookie": self.lan_cookie_header})
        self.assertEqual(st_only, 401)
        body_only = json.loads(raw_only)
        self.assertEqual(body_only["code"], "human_auth_required")
        self.assertIn("Human session token or authenticated agent Bearer token required", body_only["error"])
        # 3. Follow-up human-only API call with both cookies succeeds.
        both_cookies = f"{self.lan_cookie_header}; {human_c.split(';', 1)[0]}"
        st_appr, _h_appr, raw_appr = self._req("GET", "/api/approvals", headers={"Cookie": both_cookies})
        self.assertEqual(st_appr, 200, raw_appr)
        # Human-only mutation: rotation accepts the human session cookie.
        st_rot, _h_rot, raw_rot = self._req("POST", "/api/lan-hub/rotate-token", headers={"Cookie": both_cookies})
        self.assertEqual(st_rot, 200, raw_rot)
        self.assertTrue(json.loads(raw_rot)["rotated"])

    def test_lan_plain_http_conflicting_fetch_metadata_denied(self):
        self._lan_client_mocks()
        cases = {
            "cross_site_site": {
                "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "cross-site",
            },
            "cors_mode": {
                "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty", "Sec-Fetch-Site": "same-origin",
            },
            "iframe_dest": {
                "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "none",
            },
            "cross_site_only": {"Sec-Fetch-Site": "cross-site"},
            "empty_dest_only": {"Sec-Fetch-Dest": "empty"},
            "cors_mode_only": {"Sec-Fetch-Mode": "cors"},
        }
        for label, fetch_hdrs in cases.items():
            with self.subTest(case=label):
                st, hdrs, raw = self._req(
                    "GET", "/", headers={"Cookie": self.lan_cookie_header, **HTML_ACCEPT, **fetch_hdrs})
                self.assertEqual(st, 200)
                self.assertNotIn(_META_TAG_PREFIX, raw)
                self.assertFalse(any(
                    c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))

    def test_lan_plain_http_partial_compatible_fetch_metadata_allowed(self):
        # wp-d1n spec: present headers must not conflict; a lone compatible
        # Sec-Fetch-Mode: navigate does not conflict with a navigation.
        self._lan_client_mocks()
        st, _hdrs, raw = self._req(
            "GET", "/", headers={"Cookie": self.lan_cookie_header, **HTML_ACCEPT, "Sec-Fetch-Mode": "navigate"})
        self.assertEqual(st, 200)
        self.assertIn(f'{_META_TAG_PREFIX}{self.human_token}">', raw)

    def test_lan_plain_http_no_cookie_denied_by_gate(self):
        self._lan_client_mocks()
        st, hdrs, raw = self._req("GET", "/", headers=dict(HTML_ACCEPT))
        # The LAN gate 401s first: the relaxed browser path is never reached.
        self.assertEqual(st, 401)
        self.assertIn("text/html", self._header_map(hdrs).get("content-type", ""))
        self.assertNotIn(_META_TAG_PREFIX, raw)

    def test_lan_plain_http_agent_headers_denied(self):
        self._lan_client_mocks()
        agent_sets = (
            {"X-WolfeDen-Role": "pup"},
            {"X-WolfeDen-Thread-Id": "harness:pup-1"},
            {"X-WolfeDen-Actor": "pup"},
            {"Authorization": "Bearer not-the-pairing-token"},
        )
        for agent_hdrs in agent_sets:
            with self.subTest(headers=agent_hdrs):
                st, hdrs, raw = self._req(
                    "GET", "/", headers={"Cookie": self.lan_cookie_header, **HTML_ACCEPT, **agent_hdrs})
                self.assertEqual(st, 200)
                self.assertNotIn(_META_TAG_PREFIX, raw)
                self.assertFalse(any(
                    c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))

    def test_lan_plain_http_bearer_only_denied(self):
        # The relaxed browser path fires ONLY for a verified
        # wolfeden_lan_auth cookie (via == "cookie"), never bearer callers.
        self._lan_client_mocks()
        st, hdrs, raw = self._req(
            "GET", "/", headers={"Authorization": "Bearer " + self.lan_token, **HTML_ACCEPT})
        self.assertEqual(st, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw)
        self.assertFalse(any(
            c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))

    def test_lan_plain_http_strict_pairing_env_denied(self):
        self._lan_client_mocks()
        with mock.patch.dict(os.environ, {"WOLFEDEN_STRICT_HUMAN_PAIRING": "1"}):
            st, hdrs, raw = self._req("GET", "/", headers={"Cookie": self.lan_cookie_header, **HTML_ACCEPT})
        self.assertEqual(st, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw)
        self.assertFalse(any(
            c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))

    def test_lan_plain_http_demo_mode_denied(self):
        self._lan_client_mocks()
        with mock.patch.object(_server, "DEMO_MODE", True):
            st, _hdrs, raw = self._req("GET", "/", headers={"Cookie": self.lan_cookie_header, **HTML_ACCEPT})
        self.assertEqual(st, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw)


# ---------------------------------------------------------------------------
# 6. HTTP: loopback walls unchanged (bare curl still gets no token)
# ---------------------------------------------------------------------------


class TestLoopbackWallsStillHold(_LanPairingHttpTestBase):
    def test_loopback_bare_curl_html_gets_no_token(self):
        st, hdrs, raw = self._req("GET", "/", headers=dict(HTML_ACCEPT))
        self.assertEqual(st, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw)
        self.assertFalse(any(
            c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))

    def test_loopback_with_lan_cookie_but_no_sec_fetch_gets_no_token(self):
        # The relaxed plain-HTTP path is non-loopback-only.
        st, hdrs, raw = self._req("GET", "/", headers={"Cookie": self.lan_cookie_header, **HTML_ACCEPT})
        self.assertEqual(st, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw)
        self.assertFalse(any(
            c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))

    def test_loopback_remote_on_lan_bind_bare_curl_gets_no_token(self):
        # 0.0.0.0 bind, caller is the local machine: strict Host/nav walls.
        with mock.patch.object(_server.WolfeDenHandler, "_lan_hub_bound_host", return_value=LAN_BIND):
            st, hdrs, raw = self._req("GET", "/", headers={"Cookie": self.lan_cookie_header, **HTML_ACCEPT})
        self.assertEqual(st, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw)
        self.assertFalse(any(
            c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))

    def test_loopback_browser_navigation_still_mints_token(self):
        st, hdrs, raw = self._req("GET", "/", headers=dict(BROWSER_NAV))
        self.assertEqual(st, 200)
        self.assertIn(f'{_META_TAG_PREFIX}{self.human_token}">', raw)
        self.assertTrue(any(
            c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))


# ---------------------------------------------------------------------------
# 7. HTTP: tailscale serve HTTPS + strict *.ts.net Host validation
# ---------------------------------------------------------------------------


class TestTailscaleServeHttps(_LanPairingHttpTestBase):
    def test_tailscale_serve_loopback_bind_mints_secure_token(self):
        # tailscale serve proxies via loopback to a 127.0.0.1 bind.
        st, hdrs, raw = self._req("GET", "/", headers=dict(TS_SERVE_NAV))
        self.assertEqual(st, 200)
        self.assertIn(f'{_META_TAG_PREFIX}{self.human_token}">', raw)
        cookies = self._set_cookies(hdrs)
        human_c = next((c for c in cookies if c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=")), "")
        self.assertNotEqual(human_c, "", cookies)
        self.assertIn("Secure", human_c)  # TLS-terminated origin

    def test_tailscale_serve_lan_bind_loopback_remote_mints_secure_token(self):
        # 0.0.0.0 bind with tailscale serve proxying via loopback.
        with mock.patch.object(_server.WolfeDenHandler, "_lan_hub_bound_host", return_value=LAN_BIND):
            st, hdrs, raw = self._req("GET", "/", headers=dict(TS_SERVE_NAV))
        self.assertEqual(st, 200)
        self.assertIn(f'{_META_TAG_PREFIX}{self.human_token}">', raw)
        cookies = self._set_cookies(hdrs)
        human_c = next((c for c in cookies if c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=")), "")
        self.assertNotEqual(human_c, "", cookies)
        self.assertIn("Secure", human_c)

    def test_tailscale_spoofed_hosts_rejected(self):
        bad_hosts = (
            "evil.com",
            "mybox.ts.net.evil.com",  # suffix spoof
            "nots.net",  # lookalike
            "mybox.tail1234.ts.net:99999",  # invalid port
        )
        for host in bad_hosts:
            with self.subTest(host=host):
                st, hdrs, raw = self._req("GET", "/", headers={**TS_SERVE_NAV, "Host": host})
                self.assertEqual(st, 200)
                self.assertNotIn(_META_TAG_PREFIX, raw)
                self.assertFalse(any(
                    c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))

    def test_tailscale_host_without_https_proto_rejected(self):
        # Plain HTTP + ts.net Host (no X-Forwarded-Proto: https): untrusted.
        hdrs = {k: v for k, v in TS_SERVE_NAV.items() if k != "X-Forwarded-Proto"}
        st, _h, raw = self._req("GET", "/", headers=hdrs)
        self.assertEqual(st, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw)

    def test_tailscale_cross_site_still_rejected(self):
        # Secure transport does not relax the navigation walls.
        st, _h, raw = self._req("GET", "/", headers={**TS_SERVE_NAV, "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw)

    def test_tailscale_serve_without_sec_fetch_denied(self):
        # Security review regression: tailscale serve (loopback remote +
        # X-Forwarded-Proto: https + strict *.ts.net Host) passes Host
        # validation, but WITHOUT Sec-Fetch-* navigation headers the strict
        # navigation check still applies -- no meta tag, no human cookie.
        ts_no_meta = {k: v for k, v in TS_SERVE_NAV.items() if not k.startswith("Sec-Fetch-")}
        # 127.0.0.1 bind (tailscale serve proxies to loopback).
        st, hdrs, raw = self._req("GET", "/", headers=dict(ts_no_meta))
        self.assertEqual(st, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw)
        self.assertFalse(any(
            c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs)))
        # 0.0.0.0 LAN bind with a loopback remote (same tailscale serve path):
        # host_ok passes via ts.net + https, but the relaxed plain-HTTP path
        # never fires -- no LAN cookie verification on loopback remotes.
        with mock.patch.object(_server.WolfeDenHandler, "_lan_hub_bound_host", return_value=LAN_BIND):
            st2, hdrs2, raw2 = self._req("GET", "/", headers=dict(ts_no_meta))
        self.assertEqual(st2, 200)
        self.assertNotIn(_META_TAG_PREFIX, raw2)
        self.assertFalse(any(
            c.startswith(_server.HUMAN_SESSION_COOKIE_NAME + "=") for c in self._set_cookies(hdrs2)))


if __name__ == "__main__":
    unittest.main(verbosity=2)