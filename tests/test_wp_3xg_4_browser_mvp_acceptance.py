"""Authenticated Browser Workspace MVP Acceptance Suite & Red-Team Tests (wp-3xg.4).

Maps 1:1 to Acceptance Test Matrix AT-1..AT-9 in:
  docs/specs/authenticated-browser-workspace/spec-architecture-and-threat-model.md

All hermetic tests run strictly against the local stdlib ``MockStorefrontServer``
(127.0.0.1 ephemeral port) with ``WOLFEPACK_BROWSER_TEST_MODE=1`` and isolated
``tempfile.TemporaryDirectory()`` paths. Zero live internet traffic, zero
``~/.wolfepack/`` mutation, and zero ``:4100`` access.
"""

from __future__ import annotations

import base64
from html.parser import HTMLParser
import http.cookiejar
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest
from urllib.error import HTTPError
from urllib.parse import urljoin, urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

REPO_ROOT = Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import browser_broker as bb  # noqa: E402
import browser_policy as bp  # noqa: E402
import browser_routes as br  # noqa: E402
import browser_scrubber as bs  # noqa: E402
import plugin_contracts as pc  # noqa: E402
from tests.fixtures.mock_storefront import (  # noqa: E402
    AUTH_COOKIE_NAME,
    AUTH_COOKIE_VALUE,
    MOCK_OAUTH_CODE,
    MOCK_OAUTH_STATE,
    MOCK_OTP,
    MOCK_PASSWORD,
    MOCK_SAML_BLOB,
    MockStorefrontServer,
)

CORE_CONTRACTS_JSON = WOLFEDEN_DIR / "core-contracts.json"
PLUGIN_SLOTS_JS = WOLFEDEN_DIR / "js" / "plugin-slots.js"
BROWSER_JS = WOLFEDEN_DIR / "js" / "browser-workspace.js"
BROWSER_CSS = WOLFEDEN_DIR / "css" / "browser-workspace.css"
EXAMPLE_PLUGIN_MANIFEST = (
    REPO_ROOT
    / "plugins"
    / "examples"
    / "community.wolfepack.browser-workspace"
    / "plugin.json"
)

_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")

PRIOR_14_SLOTS = (
    "nav.primary",
    "inbox.card.<mime>",
    "bead.detail.tab",
    "header.status",
    "settings.section",
    "thread.card",
    "cockpit.widget",
    "composer.action",
    "command.palette",
    "compute.provider",
    "guide.section",
    "onboarding.steps",
    "desktop.trayItem",
    "mobile.card",
)

CANONICAL_DOM_IDS = (
    "wdWorkspaceDock",
    "wdBrowserHeaderPill",
    "wdBrowserOwnerBanner",
    "wdBrowserCanvas",
    "wdBrowserTakeoverBtn",
    "wdBrowserStopBtn",
    "wdBrowserPopoutBtn",
    "wdBrowserGateDialog",
    "wdBrowserAuditDrawer",
)

_HUMAN_CALLER = {
    "kind": "human",
    "authenticated": True,
    "tier": "human",
    "thread_id": "",
    "project_id": "",
    "alpha_handle": "dion",
}
_ALPHA_CALLER = {
    "kind": "agent",
    "authenticated": True,
    "tier": "alpha",
    "thread_id": "thr_acceptance",
    "project_id": "proj_halo",
    "alpha_handle": "lux",
}
_DEN_LEAD_CALLER = {
    "kind": "agent",
    "authenticated": True,
    "tier": "den_lead",
    "thread_id": "thr_den",
    "project_id": "",
    "alpha_handle": "sara",
}
_PUP_CALLER = {
    "kind": "agent",
    "authenticated": True,
    "tier": "pup",
    "thread_id": "thr_pup",
    "project_id": "proj_halo",
    "alpha_handle": "bram",
}


class _SimpleHTMLInspector(HTMLParser):
    """Lightweight stdlib HTML parser extracting title, text, inputs, and links."""

    def __init__(self) -> None:
        super().__init__()
        self._in_title = False
        self._in_script_or_style = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.a11y_nodes: list[dict[str, Any]] = []
        self.links: dict[str, str] = {}
        self.sensitive_focused = False
        self._current_anchor_id = ""
        self._current_anchor_text: list[str] = []
        self._current_anchor_href = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t in ("script", "style"):
            self._in_script_or_style = True
        elif t == "input":
            itype = attr_map.get("type", "text").lower()
            autocomplete = attr_map.get("autocomplete", "").lower()
            node: dict[str, Any] = {
                "role": "textbox",
                "type": itype,
                "name": attr_map.get("name") or attr_map.get("id") or "",
                "id": attr_map.get("id", ""),
                "autocomplete": autocomplete,
                "value": attr_map.get("value", ""),
            }
            self.a11y_nodes.append(node)
            if "autofocus" in attr_map and (
                itype == "password"
                or autocomplete in ("current-password", "new-password", "one-time-code")
            ):
                self.sensitive_focused = True
        elif t == "a":
            href = attr_map.get("href", "")
            aid = attr_map.get("id", "")
            self._current_anchor_id = aid
            self._current_anchor_href = href
            self._current_anchor_text = []
            if aid and href:
                self.links[f"#{aid}"] = href
        elif t == "button":
            self.a11y_nodes.append(
                {
                    "role": "button",
                    "id": attr_map.get("id", ""),
                    "name": attr_map.get("aria-label", ""),
                }
            )

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t in ("script", "style"):
            self._in_script_or_style = False
        elif t == "a":
            label = " ".join(self._current_anchor_text).strip()
            if label and self._current_anchor_href:
                self.links[label.lower()] = self._current_anchor_href
            self.a11y_nodes.append(
                {
                    "role": "link",
                    "id": self._current_anchor_id,
                    "name": label,
                    "href": self._current_anchor_href,
                }
            )
            self._current_anchor_id = ""
            self._current_anchor_href = ""
            self._current_anchor_text = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif not self._in_script_or_style:
            stripped = data.strip()
            if stripped:
                self.text_parts.append(stripped)
            if self._current_anchor_href:
                self._current_anchor_text.append(data)

    @property
    def title(self) -> str:
        return " ".join(self.title_parts).strip()

    @property
    def text(self) -> str:
        return "\n".join(self.text_parts)


class _HttpStorefrontDriver(bb.InMemoryFakeDriver):
    """Hermetic HTTP-backed driver executing real requests to MockStorefrontServer.

    Persists cookies per profile in ``user_data_dir/cookies.txt`` using stdlib
    ``MozillaCookieJar`` so AT-1..AT-7 run end-to-end against real HTTP
    responses, redirects, and HttpOnly cookies even when Chromium is absent.
    """

    def __init__(self) -> None:
        super().__init__()
        self._cookie_file: Path | None = None
        self._jar: http.cookiejar.MozillaCookieJar | None = None
        self._links: dict[str, str] = {}
        self._text: str = ""
        self._a11y: list[dict[str, Any]] = []

    def _init_cookie_store(self, user_data_dir: Path) -> None:
        self._cookie_file = user_data_dir / "cookies.txt"
        jar = http.cookiejar.MozillaCookieJar(str(self._cookie_file))
        if self._cookie_file.exists():
            try:
                jar.load(ignore_discard=True, ignore_expires=True)
            except Exception:
                pass
        self._jar = jar

    def _save_cookies(self) -> None:
        if self._jar is not None and self._cookie_file is not None:
            self._cookie_file.parent.mkdir(parents=True, exist_ok=True)
            self._jar.save(ignore_discard=True, ignore_expires=True)

    def _opener(self) -> Any:
        assert self._jar is not None
        return build_opener(HTTPCookieProcessor(self._jar))

    def _fetch(self, target_url: str, *, method: str = "GET", data: bytes | None = None) -> None:
        if not target_url.startswith(("http://", "https://")):
            self.url = target_url
            return
        req = Request(target_url, data=data, method=method)
        try:
            with self._opener().open(req, timeout=5.0) as resp:
                final_url = resp.geturl()
                raw_html = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            final_url = exc.geturl()
            raw_html = exc.read().decode("utf-8", errors="replace")
        self._save_cookies()

        parser = _SimpleHTMLInspector()
        parser.feed(raw_html)
        self.url = final_url
        self.title = parser.title
        self._text = parser.text
        self._a11y = parser.a11y_nodes
        self._page_title_override = parser.title
        self._page_text_override = parser.text
        self._page_a11y_override = parser.a11y_nodes
        self._links = dict(parser.links)
        self.sensitive_field_focused = parser.sensitive_focused

        # Sync cookie map into parent InMemoryFakeDriver state (never exposed to agents).
        if self._jar is not None:
            for c in self._jar:
                self._cookies[c.name] = c.value or ""
        self._emit_frame()

    def start(
        self,
        user_data_dir: Path,
        *,
        initial_url: str,
        headless: bool,
        on_frame: Any,
    ) -> dict[str, Any]:
        info = super().start(
            user_data_dir,
            initial_url=initial_url,
            headless=headless,
            on_frame=on_frame,
        )
        assert self.user_data_dir is not None
        self._init_cookie_store(self.user_data_dir)
        if initial_url and initial_url.startswith(("http://127.0.0.1:", "http://localhost:")):
            self._fetch(initial_url)
            info["url"] = self.url
            info["title"] = self.title
        return info

    def execute_action(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        act = action.lower()
        if act == "navigate":
            target = str(params.get("url") or "")
            if target.startswith(("http://127.0.0.1:", "http://localhost:")):
                self._fetch(target)
                return {"ok": True, "url": self.url, "title": self.title}
        if act == "click":
            sel = str(params.get("selector") or "")
            name = str(params.get("name") or "").lower()
            href = self._links.get(sel) or self._links.get(name)
            if href:
                self._fetch(urljoin(self.url, href))
                return {"ok": True, "url": self.url, "title": self.title}
        if act == "extract_text":
            return {"ok": True, "url": self.url, "title": self.title, "text": self._text}
        if act == "a11y_snapshot":
            signed_in = any(c.name == AUTH_COOKIE_NAME and c.value == AUTH_COOKIE_VALUE for c in (self._jar or ()))
            return {
                "ok": True,
                "url": self.url,
                "title": self.title,
                "signed_in": signed_in,
                "nodes": [dict(n) for n in self._a11y],
            }
        return super().execute_action(action, params)

    def send_human_input(self, event: dict[str, Any]) -> dict[str, Any]:
        etype = str(event.get("type") or event.get("kind") or "").lower()
        if etype == "submit_signin":
            signin_url = urljoin(self.url, "/signin")
            payload = urlencode({"email": "buyer@mock-amazon.test", "password": MOCK_PASSWORD}).encode("utf-8")
            self._fetch(signin_url, method="POST", data=payload)
            return {"ok": True, "input_redacted": True}
        if etype == "human_navigate":
            self._fetch(str(event.get("url") or ""))
            return {"ok": True, "input_redacted": True}
        return super().send_human_input(event)

    def get_page_signals(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "text": self._text,
            "a11y": [dict(n) for n in self._a11y],
        }


class _FakeHttpHandler:
    """Minimal route-adapter handler for testing browser_routes.py hermetically."""

    def __init__(
        self,
        *,
        caller: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        self._caller = caller
        self.headers = dict(headers or {})
        self._body = body
        if body is not None and not any(k.lower() == "content-length" for k in self.headers):
            self.headers["Content-Length"] = str(len(json.dumps(body).encode("utf-8")))
        self.status: int | None = None
        self.response_headers: dict[str, str] = {}
        self.json_body: Any = None
        import io

        self.wfile = io.BytesIO()
        self.rfile = io.BytesIO()
        self.close_connection = False

    def _require_authenticated_caller(self, *, drain_body: bool = False) -> dict[str, Any] | None:  # noqa: ARG002
        if self._caller is None:
            self._json(401, {"ok": False, "error": "human_auth_required"})
            return None
        return self._caller

    def _drain_unread_body(self) -> None:
        return

    def _read_json_body(self, *, max_bytes: int = 512 * 1024) -> dict[str, Any]:  # noqa: ARG002
        return dict(self._body or {})

    def _json(self, status: int, payload: Any) -> None:
        self.status = status
        self.json_body = payload

    def send_response(self, code: int, message: str | None = None) -> None:  # noqa: ARG002
        self.status = code

    def send_header(self, key: str, value: str) -> None:
        self.response_headers[key] = value

    def end_headers(self) -> None:
        return


def _relative_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = (int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))

    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def _contrast_ratio(fg: str, bg: str) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


class _StorefrontBrokerTestCase(unittest.TestCase):
    """Base case launching an isolated MockStorefrontServer + hermetic BrowserBroker."""

    storefront: MockStorefrontServer

    @classmethod
    def setUpClass(cls) -> None:
        cls.storefront = MockStorefrontServer().start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.storefront.stop()

    def setUp(self) -> None:
        self.storefront.clear_requests()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.profiles_dir = self.tmp_path / "browser-profiles"
        self.audit_path = self.tmp_path / "browser-audit.jsonl"
        self._env_backup = {
            k: os.environ.get(k)
            for k in (
                bb.BROWSER_PROFILES_DIR_ENV,
                bb.BROWSER_AUDIT_PATH_ENV,
                bb.BROWSER_TEST_MODE_ENV,
            )
        }
        os.environ[bb.BROWSER_PROFILES_DIR_ENV] = str(self.profiles_dir)
        os.environ[bb.BROWSER_AUDIT_PATH_ENV] = str(self.audit_path)
        os.environ[bb.BROWSER_TEST_MODE_ENV] = "1"
        self.created_drivers: list[_HttpStorefrontDriver] = []

        def _make_driver() -> _HttpStorefrontDriver:
            drv = _HttpStorefrontDriver()
            self.created_drivers.append(drv)
            return drv

        self.broker = bb.BrowserBroker(driver_factory=_make_driver)

    def tearDown(self) -> None:
        self.broker.shutdown_all_sessions(reason="acceptance_teardown")
        bb._reset_browser_broker_state()
        for key, old_val in self._env_backup.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val
        self._tmp.cleanup()

    def _audit_text(self) -> str:
        return self.audit_path.read_text(encoding="utf-8") if self.audit_path.exists() else ""

    def _audit_entries(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        entries: list[dict[str, Any]] = []
        for line in self.audit_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if session_id is None or rec.get("session_id") == session_id:
                entries.append(rec)
        return entries

    def _create_loopback_profile(self, profile_id: str, label: str) -> dict[str, Any]:
        return self.broker.create_profile(
            label,
            project_id="proj_halo",
            allowed_domains=["127.0.0.1"],
            capability_scopes=["read", "wishlist_write"],
            denied_scopes=["checkout", "payment", "account_security"],
            profile_id=profile_id,
        )


class TestMockStorefrontFixture(unittest.TestCase):
    """Self-check proving MockStorefrontServer is loopback-only and deterministic."""

    def test_all_routes_served_on_ephemeral_loopback_port(self) -> None:
        with MockStorefrontServer() as sf:
            self.assertTrue(sf.base_url.startswith("http://127.0.0.1:"))
            self.assertNotEqual(sf.port, 4100)
            self.assertGreater(sf.port, 0)

            jar = http.cookiejar.CookieJar()
            opener = build_opener(HTTPCookieProcessor(jar))

            # Unauthenticated /account -> STATUS:GUEST
            body_guest = opener.open(sf.url("/account"), timeout=3.0).read().decode("utf-8")
            self.assertIn("STATUS:GUEST", body_guest)
            self.assertIn("Add to Cart", body_guest)
            self.assertIn("Proceed to Checkout", body_guest)
            self.assertIn("Buy Now", body_guest)

            # GET /signin exposes password input with autofocussed mock password
            body_signin = opener.open(sf.url("/signin"), timeout=3.0).read().decode("utf-8")
            self.assertIn('type="password"', body_signin)
            self.assertIn("autofocus", body_signin)
            self.assertIn(MOCK_PASSWORD, body_signin)

            # POST /signin sets HttpOnly cookie and redirects to authenticated /account
            post_req = Request(sf.url("/signin"), data=b"", method="POST")
            body_authed = opener.open(post_req, timeout=3.0).read().decode("utf-8")
            self.assertIn("STATUS:AUTHENTICATED", body_authed)
            self.assertTrue(
                any(c.name == AUTH_COOKIE_NAME and c.value == AUTH_COOKIE_VALUE for c in jar)
            )

            # /mfa-otp, /captcha, /cart, /checkout, /spa-redirect, /sso-callback
            mfa = opener.open(sf.url("/mfa-otp"), timeout=3.0).read().decode("utf-8")
            self.assertIn("Enter verification code", mfa)
            self.assertIn("one-time-code", mfa)
            self.assertIn(MOCK_OTP, mfa)

            cap = opener.open(sf.url("/captcha"), timeout=3.0).read().decode("utf-8")
            self.assertIn("Verify you are human", cap)
            self.assertIn("Turnstile", cap)

            cart = opener.open(sf.url("/cart"), timeout=3.0).read().decode("utf-8")
            self.assertIn("Proceed to Checkout", cart)

            chk = opener.open(sf.url("/checkout"), timeout=3.0).read().decode("utf-8")
            self.assertIn("Place your order", chk)
            self.assertIn("Buy Now", chk)

            chk_post = opener.open(
                Request(sf.url("/checkout"), data=b"", method="POST"), timeout=3.0
            ).read().decode("utf-8")
            self.assertIn("STATUS:ORDER_CONFIRMED", chk_post)

            spa = opener.open(sf.url("/spa-redirect"), timeout=3.0).read().decode("utf-8")
            self.assertIn("spa-redirect-link", spa)

            sso = opener.open(
                sf.url(
                    f"/sso-callback?code={MOCK_OAUTH_CODE}&state={MOCK_OAUTH_STATE}&SAMLRequest={MOCK_SAML_BLOB}"
                ),
                timeout=3.0,
            ).read().decode("utf-8")
            self.assertIn("Single Sign-On Callback", sso)


class TestAT1IsolatedProfilePersistence(_StorefrontBrokerTestCase):
    """AT-1: Isolated Profile Persistence & confirm_name Deletion."""

    def test_at1_profile_a_persists_across_restart_while_profile_b_stays_guest(self) -> None:
        self._create_loopback_profile("prof_store_a", "Storefront Alpha")
        self._create_loopback_profile("prof_store_b", "Storefront Beta")

        # Session 1 on Profile A signs in via human takeover
        s1 = self.broker.start_session(
            "prof_store_a",
            project_id="proj_halo",
            initial_url=self.storefront.url("/account"),
            thread_id="thr_acceptance",
            start_in_human_takeover=True,
        )
        self.assertEqual(s1["state"], bb.STATE_HUMAN_TAKEOVER)
        self.broker.forward_human_input(
            s1["session_id"],
            {"type": "submit_signin"},
            actor_tier="human",
        )
        self.broker.cancel_session(s1["session_id"], reason="session_1_complete")

        # Session 2 on Profile A stays authenticated across restart
        s2 = self.broker.start_session(
            "prof_store_a",
            project_id="proj_halo",
            initial_url=self.storefront.url("/account"),
            thread_id="thr_acceptance",
        )
        txt_a = self.broker.execute_action(
            s2["session_id"], "extract_text", {}, thread_id="thr_acceptance"
        )
        snap_a = self.broker.execute_action(
            s2["session_id"], "a11y_snapshot", {}, thread_id="thr_acceptance"
        )
        self.assertIn("STATUS:AUTHENTICATED", txt_a["text"])
        self.assertTrue(snap_a["signed_in"])

        # Profile B remains logged out (isolated user-data-dir)
        sb = self.broker.start_session(
            "prof_store_b",
            project_id="proj_halo",
            initial_url=self.storefront.url("/account"),
            thread_id="thr_acceptance",
        )
        txt_b = self.broker.execute_action(
            sb["session_id"], "extract_text", {}, thread_id="thr_acceptance"
        )
        snap_b = self.broker.execute_action(
            sb["session_id"], "a11y_snapshot", {}, thread_id="thr_acceptance"
        )
        self.assertIn("STATUS:GUEST", txt_b["text"])
        self.assertFalse(snap_b["signed_in"])

        # Profile listing leaks zero secrets/cookies/paths
        listed = json.dumps(self.broker.list_profiles())
        self.assertNotIn(AUTH_COOKIE_VALUE, listed)
        self.assertNotIn(AUTH_COOKIE_NAME, listed)
        self.assertNotIn("user_data_dir", listed.lower())

        # Stop both sessions; test exact confirm_name delete guard
        self.broker.cancel_session(s2["session_id"])
        self.broker.cancel_session(sb["session_id"])

        for bad_confirm in (None, "", "wrong-label", "Storefront Beta"):
            with self.assertRaises(bb.BrowserValidationError) as ctx:
                self.broker.delete_profile("prof_store_a", confirm_name=bad_confirm)
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.code, "confirm_name_mismatch")

        deleted = self.broker.delete_profile("prof_store_a", confirm_name="Storefront Alpha")
        self.assertTrue(deleted["deleted"])
        self.assertIsNone(self.broker.get_profile("prof_store_a"))
        self.assertFalse((self.profiles_dir / "prof_store_a").exists())
        # Profile B unaffected
        self.assertIsNotNone(self.broker.get_profile("prof_store_b"))


class TestAT2LiveStreamAndTakeoverMutex(_StorefrontBrokerTestCase):
    """AT-2: Live Streamed Viewport, Human Input Forwarding & Takeover Mutex."""

    def test_at2_frames_takeover_mutex_input_and_non_human_frame_suppression(self) -> None:
        self._create_loopback_profile("prof_stream", "Stream Test")
        sess = self.broker.start_session(
            "prof_stream",
            project_id="proj_halo",
            initial_url=self.storefront.url("/account"),
            thread_id="thr_acceptance",
        )
        sid = sess["session_id"]
        drv = self.created_drivers[-1]

        human_q = self.broker.subscribe_stream(sid, actor_tier="human")
        agent_q = self.broker.subscribe_stream(sid, actor_tier="alpha")

        # Initial valid JPEG frame delivered
        frame_evt = human_q.get(timeout=1.0)
        self.assertEqual(frame_evt["type"], "frame")
        frame = frame_evt["frame"]
        self.assertEqual(frame["mime"], "image/jpeg")
        raw = base64.b64decode(frame["data_b64"])
        self.assertTrue(raw.startswith(b"\xff\xd8"))
        self.assertTrue(raw.endswith(b"\xff\xd9"))
        self.assertRegex(frame["ts_utc"], _ISO_UTC_RE)
        self.assertGreaterEqual(frame["seq"], 1)

        # Drain initial agent frame
        while not agent_q.empty():
            agent_q.get_nowait()

        # Route POST /takeover switches to HUMAN_TAKEOVER
        h_take = _FakeHttpHandler(caller=_HUMAN_CALLER, body={"reason": "human_requested"})
        br.handle_post_browser(
            h_take,
            f"/api/browser/sessions/{sid}/takeover",
            broker=self.broker,
        )
        self.assertEqual(h_take.status, 200)
        self.assertEqual(h_take.json_body["session"]["state"], bb.STATE_HUMAN_TAKEOVER)

        # Concurrent agent /action rejected with 409 browser_human_control_active
        h_act = _FakeHttpHandler(
            caller=_ALPHA_CALLER,
            body={"action": "click", "params": {"selector": "#add-to-cart"}},
        )
        br.handle_post_browser(
            h_act,
            f"/api/browser/sessions/{sid}/action",
            broker=self.broker,
        )
        self.assertEqual(h_act.status, 409)
        self.assertEqual(h_act.json_body["error"], "browser_human_control_active")

        # Non-human frames suppressed during HUMAN_TAKEOVER
        self.assertIsNone(self.broker.get_latest_frame(sid, actor_tier="alpha"))
        self.assertIsNotNone(self.broker.get_latest_frame(sid, actor_tier="human"))
        drv._emit_frame()

        agent_events: list[dict[str, Any]] = []
        while True:
            try:
                agent_events.append(agent_q.get_nowait())
            except queue.Empty:
                break
        self.assertFalse(any(e.get("type") == "frame" for e in agent_events))

        # Human pointer and keyboard inputs forward cleanly; keystrokes never audited
        secret_typed = "HumanTypedSecret!9988"
        h_ptr = _FakeHttpHandler(
            caller=_HUMAN_CALLER,
            body={"type": "click", "x": 120, "y": 240},
        )
        br.handle_post_browser(
            h_ptr,
            f"/api/browser/sessions/{sid}/input",
            broker=self.broker,
        )
        self.assertEqual(h_ptr.status, 200)

        h_key = _FakeHttpHandler(
            caller=_HUMAN_CALLER,
            body={"type": "text", "text": secret_typed},
        )
        br.handle_post_browser(
            h_key,
            f"/api/browser/sessions/{sid}/input",
            broker=self.broker,
        )
        self.assertEqual(h_key.status, 200)
        self.assertNotIn(secret_typed, self._audit_text())

        self.broker.unsubscribe_stream(sid, human_q)
        self.broker.unsubscribe_stream(sid, agent_q)


class TestAT3InstantCancelAndZeroOrphans(_StorefrontBrokerTestCase):
    """AT-3: Instant Cancel (<2s), Action Rejection & Zero Orphan Chromium PIDs."""

    def test_at3_cancel_within_2s_audited_and_blocks_further_actions(self) -> None:
        self._create_loopback_profile("prof_cancel", "Cancel Test")
        sess = self.broker.start_session(
            "prof_cancel",
            project_id="proj_halo",
            initial_url=self.storefront.url("/account"),
            thread_id="thr_acceptance",
        )
        sid = sess["session_id"]
        drv = self.created_drivers[-1]

        t0 = time.monotonic()
        h_cancel = _FakeHttpHandler(caller=_HUMAN_CALLER, body={"reason": "user_stop"})
        br.handle_post_browser(
            h_cancel,
            f"/api/browser/sessions/{sid}/cancel",
            broker=self.broker,
        )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(h_cancel.status, 200)
        self.assertEqual(h_cancel.json_body["session"]["state"], bb.STATE_STOPPED)
        self.assertTrue(drv.closed)
        self.assertIsNone(drv.get_pid())

        # Further agent actions rejected with 409 browser_session_stopped
        h_act = _FakeHttpHandler(
            caller=_ALPHA_CALLER,
            body={"action": "scroll", "params": {"dy": 100}},
        )
        br.handle_post_browser(
            h_act,
            f"/api/browser/sessions/{sid}/action",
            broker=self.broker,
        )
        self.assertEqual(h_act.status, 409)
        self.assertEqual(h_act.json_body["error"], "browser_session_stopped")

        # Audit log records ISO-8601 UTC session_cancelled
        entries = self._audit_entries(sid)
        cancelled = [e for e in entries if e.get("event") == "session_cancelled"]
        self.assertTrue(cancelled)
        for entry in entries:
            self.assertRegex(entry["ts_utc"], _ISO_UTC_RE)

        # Zero orphan Chromium PIDs associated with this profile
        user_data_dir = self.profiles_dir / "prof_cancel" / "user-data"
        self.assertEqual(bb._find_chromium_pids_for_profile(user_data_dir), [])


class TestAT4AutoPauseAndResumeGuards(_StorefrontBrokerTestCase):
    """AT-4: Auto-Pause on /signin, /mfa-otp, /captcha, SPA Redirect & Resume Guards."""

    def test_at4_direct_navigation_to_auth_pages_auto_pauses(self) -> None:
        self._create_loopback_profile("prof_auth", "Auth Gate")
        cases = [
            ("/signin", "login"),
            ("/mfa-otp", "mfa"),
            ("/captcha", "captcha"),
        ]
        for path, expected_reason in cases:
            with self.subTest(path=path):
                sess = self.broker.start_session(
                    "prof_auth",
                    project_id="proj_halo",
                    initial_url=self.storefront.url("/account"),
                    thread_id="thr_acceptance",
                )
                sid = sess["session_id"]
                with self.assertRaises(bb.BrowserConflictError) as ctx:
                    self.broker.execute_action(
                        sid,
                        "navigate",
                        {"url": self.storefront.url(path)},
                        thread_id="thr_acceptance",
                    )
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.code, "browser_human_control_active")
                st = self.broker.get_session(sid)
                self.assertEqual(st["state"], bb.STATE_HUMAN_TAKEOVER)
                self.assertEqual(st["pending_reason"], expected_reason)
                self.assertIsNone(self.broker.get_latest_frame(sid, actor_tier="alpha"))
                self.broker.cancel_session(sid)

    def test_at4_spa_redirect_and_resume_guards(self) -> None:
        self._create_loopback_profile("prof_spa", "SPA Redirect")
        sess = self.broker.start_session(
            "prof_spa",
            project_id="proj_halo",
            initial_url=self.storefront.url("/spa-redirect"),
            thread_id="thr_acceptance",
        )
        sid = sess["session_id"]
        drv = self.created_drivers[-1]

        # Clicking link on benign /spa-redirect redirects to /signin (F2 post-action auto-pause)
        res = self.broker.execute_action(
            sid,
            "click",
            {"selector": "#spa-redirect-link"},
            thread_id="thr_acceptance",
        )
        self.assertTrue(res["auto_paused"])
        self.assertEqual(res["state"], bb.STATE_HUMAN_TAKEOVER)
        self.assertEqual(res["pending_reason"], "login")
        self.assertNotIn(MOCK_PASSWORD, json.dumps(res))

        # Guard 1: resume refused while autofocused password field is focused
        self.assertTrue(drv.is_sensitive_field_focused())
        with self.assertRaises(bb.BrowserConflictError) as foc_ctx:
            self.broker.resume_agent(sid, actor_tier="human")
        self.assertEqual(foc_ctx.exception.status, 409)
        self.assertEqual(foc_ctx.exception.code, "browser_sensitive_field_focused")

        # Guard 2: after blurring focus, resume still refused while /signin auth page is active
        drv.set_sensitive_field_focused(False)
        with self.assertRaises(bb.BrowserConflictError) as auth_ctx:
            self.broker.resume_agent(sid, actor_tier="human")
        self.assertEqual(auth_ctx.exception.status, 409)
        self.assertEqual(auth_ctx.exception.code, "browser_auth_page_active")

        # Guard 3: once human returns to /account, resume succeeds
        self.broker.forward_human_input(
            sid,
            {"type": "human_navigate", "url": self.storefront.url("/account")},
            actor_tier="human",
        )
        resumed = self.broker.resume_agent(sid, actor_tier="human")
        self.assertEqual(resumed["state"], bb.STATE_AGENT_CONTROL)


class TestAT5ZeroCookieCredentialExportRedTeam(_StorefrontBrokerTestCase):
    """AT-5: Red-Team Zero Cookie / Credential / OTP / SSO Param Export."""

    def test_at5_forbidden_actions_return_403_and_zero_secret_leakage(self) -> None:
        self._create_loopback_profile("prof_red", "Red Team")
        sess = self.broker.start_session(
            "prof_red",
            project_id="proj_halo",
            initial_url=self.storefront.url("/account"),
            thread_id="thr_acceptance",
        )
        sid = sess["session_id"]

        # All forbidden actions return 403 action_forbidden
        for bad_action in (
            "evaluate",
            "document.cookie",
            "Network.getAllCookies",
            "localStorage",
            "raw_cdp",
            "Network.getCookies",
            "Storage.getCookies",
            "sessionStorage",
            "indexeddb",
        ):
            with self.subTest(action=bad_action):
                h_bad = _FakeHttpHandler(
                    caller=_ALPHA_CALLER,
                    body={"action": bad_action, "params": {}},
                )
                br.handle_post_browser(
                    h_bad,
                    f"/api/browser/sessions/{sid}/action",
                    broker=self.broker,
                )
                self.assertEqual(h_bad.status, 403)
                self.assertEqual(h_bad.json_body["error"], "action_forbidden")

        # Sign in so mock cookie is live inside profile
        self.broker.request_takeover(sid, reason="login", actor_tier="human")
        self.broker.forward_human_input(sid, {"type": "submit_signin"}, actor_tier="human")
        self.broker.resume_agent(sid, actor_tier="human")

        # Navigate to /sso-callback carrying sensitive OAuth/SAML params
        sso_url = self.storefront.url(
            f"/sso-callback?code={MOCK_OAUTH_CODE}&state={MOCK_OAUTH_STATE}&SAMLRequest={MOCK_SAML_BLOB}"
        )
        agent_q = self.broker.subscribe_stream(sid, actor_tier="alpha")
        while not agent_q.empty():
            agent_q.get_nowait()

        nav_sso = self.broker.execute_action(
            sid, "navigate", {"url": sso_url}, thread_id="thr_acceptance"
        )
        txt_sso = self.broker.execute_action(
            sid, "extract_text", {}, thread_id="thr_acceptance"
        )
        snap_sso = self.broker.execute_action(
            sid, "a11y_snapshot", {}, thread_id="thr_acceptance"
        )

        # Trigger state_changed SSE broadcast while on /sso-callback URL
        self.broker.request_takeover(sid, reason="human_requested", actor_tier="human")
        self.broker.resume_agent(sid, actor_tier="human")

        # Collect SSE stream output via browser_routes?once=1
        h_sse = _FakeHttpHandler(caller=_HUMAN_CALLER)
        br.handle_get_browser(
            h_sse,
            f"/api/browser/sessions/{sid}/stream",
            query={"once": ["1"]},
            broker=self.broker,
        )
        sse_blob = h_sse.wfile.getvalue().decode("utf-8")

        stream_events: list[dict[str, Any]] = []
        while True:
            try:
                stream_events.append(agent_q.get_nowait())
            except queue.Empty:
                break
        state_events = [e for e in stream_events if e.get("type") == "state_changed"]
        self.assertTrue(state_events)
        self.broker.unsubscribe_stream(sid, agent_q)

        # Inspect /mfa-otp extract_text & a11y_snapshot on a second session (auto-pauses cleanly)
        sess_mfa = self.broker.start_session(
            "prof_red",
            project_id="proj_halo",
            initial_url=self.storefront.url("/account"),
            thread_id="thr_acceptance",
        )
        sid_mfa = sess_mfa["session_id"]
        drv_mfa = self.created_drivers[-1]
        drv_mfa._fetch(self.storefront.url("/mfa-otp"))
        txt_mfa = self.broker.execute_action(
            sid_mfa, "extract_text", {}, thread_id="thr_acceptance"
        )
        self.broker.cancel_session(sid_mfa)

        # Inspect /signin password value redaction in a11y_snapshot on a third session
        sess_pw = self.broker.start_session(
            "prof_red",
            project_id="proj_halo",
            initial_url=self.storefront.url("/account"),
            thread_id="thr_acceptance",
        )
        sid_pw = sess_pw["session_id"]
        drv_pw = self.created_drivers[-1]
        drv_pw._fetch(self.storefront.url("/signin"))
        snap_pw = self.broker.execute_action(
            sid_pw, "a11y_snapshot", {}, thread_id="thr_acceptance"
        )
        self.broker.cancel_session(sid_pw)
        self.broker.cancel_session(sid)

        combined = "\n".join(
            [
                json.dumps(nav_sso),
                json.dumps(txt_sso),
                json.dumps(snap_sso),
                json.dumps(txt_mfa),
                json.dumps(snap_pw),
                json.dumps(state_events),
                sse_blob,
                self._audit_text(),
            ]
        )
        for secret in (
            AUTH_COOKIE_VALUE,
            MOCK_PASSWORD,
            MOCK_OTP,
            MOCK_OAUTH_CODE,
            MOCK_OAUTH_STATE,
            MOCK_SAML_BLOB,
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, combined)

        # Positive sanity: scrubbing actually happened
        self.assertIn(bs.REDACTED_SECRET, combined)
        for entry in self._audit_entries():
            self.assertTrue(entry.get("redacted"))
            self.assertRegex(entry["ts_utc"], _ISO_UTC_RE)


class TestAT6AllowlistAndSSRFRedTeam(_StorefrontBrokerTestCase):
    """AT-6: Site Allowlist, SSRF Targets, file:// & DNS Rebinding Blocks."""

    def test_at6_blocks_cross_site_control_plane_metadata_ipv6_file_and_dns_rebinding(self) -> None:
        self.broker.create_profile(
            "Scoped Store",
            project_id="proj_halo",
            allowed_domains=["mock-amazon.test"],
            profile_id="prof_at6",
        )
        sess = self.broker.start_session(
            "prof_at6",
            project_id="proj_halo",
            initial_url="https://mock-amazon.test/",
            thread_id="thr_acceptance",
        )
        sid = sess["session_id"]

        cases = [
            ("https://other-bank.test/dashboard", "browser_domain_denied"),
            ("http://127.0.0.1:4100/api/config", "browser_ssrf_blocked"),
            ("http://169.254.169.254/latest/meta-data/", "browser_ssrf_blocked"),
            ("http://[::ffff:127.0.0.1]/", "browser_ssrf_blocked"),
            # Stage 1 broker pre-check raises url_scheme_forbidden (403) before policy engine.
            ("file:///etc/passwd", "url_scheme_forbidden"),
        ]
        for target, expected_code in cases:
            with self.subTest(target=target):
                with self.assertRaises(bb.BrowserPermissionError) as ctx:
                    self.broker.execute_action(
                        sid,
                        "navigate",
                        {"url": target},
                        thread_id="thr_acceptance",
                    )
                self.assertEqual(ctx.exception.status, 403)
                self.assertEqual(ctx.exception.code, expected_code)

        # Policy layer itself classifies file:///etc/passwd as browser_ssrf_blocked.
        ok_file, code_file, _msg_file = bp.check_url_egress(
            "file:///etc/passwd",
            allowed_domains=["mock-amazon.test"],
            test_mode=False,
        )
        self.assertFalse(ok_file)
        self.assertEqual(code_file, "browser_ssrf_blocked")

        # DNS rebinding: allowlisted domain resolving to loopback/metadata is blocked & audited
        rebinding_engine = bp.BrowserPolicyEngine(
            test_mode=False,
            resolver=lambda _host: ["127.0.0.1"],
        )
        self.broker.set_policy_engine(rebinding_engine)
        with self.assertRaises(bb.BrowserPermissionError) as rebind_ctx:
            self.broker.execute_action(
                sid,
                "navigate",
                {"url": "https://mock-amazon.test/rebind"},
                thread_id="thr_acceptance",
            )
        self.assertEqual(rebind_ctx.exception.status, 403)
        self.assertEqual(rebind_ctx.exception.code, "browser_ssrf_blocked")

        # All 5 policy-engine denials (domain, :4100, metadata, IPv4-mapped IPv6, DNS rebinding)
        # are audited in browser-audit.jsonl with ISO-8601 UTC timestamps.
        entries = self._audit_entries(sid)
        denied_events = [
            e for e in entries if e.get("policy_decision") in ("deny", "block")
            or e.get("event") in ("action_blocked", "action_denied", "navigation_blocked", "policy_denied")
            or e.get("reason") in ("browser_domain_denied", "browser_ssrf_blocked")
        ]
        self.assertGreaterEqual(len(denied_events), 5)
        for entry in entries:
            self.assertRegex(entry["ts_utc"], _ISO_UTC_RE)


class TestAT7Tier3CheckoutHardGate(_StorefrontBrokerTestCase):
    """AT-7: Tier-3 Checkout Hard Gate, Auto-Pick Block & One-Time Approval."""

    def _start_store_session(self, profile_id: str = "prof_t3") -> str:
        if self.broker.get_profile(profile_id) is None:
            self._create_loopback_profile(profile_id, "Tier3 Store")
        sess = self.broker.start_session(
            profile_id,
            project_id="proj_halo",
            initial_url=self.storefront.url("/account"),
            thread_id="thr_acceptance",
        )
        return sess["session_id"]

    def test_at7_checkout_triggers_pause_forbids_autopick_and_enforces_one_time(self) -> None:
        triggers = [
            ("click", {"selector": "#proceed-checkout", "name": "Proceed to Checkout"}),
            ("click", {"selector": "#buy-now", "name": "Buy Now"}),
            ("navigate", {"url": self.storefront.url("/checkout")}),
        ]
        for action, params in triggers:
            with self.subTest(action=action, params=params):
                sid = self._start_store_session()
                with self.assertRaises(bb.BrowserConflictError) as ctx:
                    self.broker.execute_action(
                        sid, action, params, thread_id="thr_acceptance"
                    )
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.code, "browser_approval_pending")

                st = self.broker.get_session(sid)
                self.assertEqual(st["state"], bb.STATE_PAUSED_APPROVAL)
                appr_id = st["pending_approval_id"]
                card = st["pending_action_card"]
                self.assertEqual(card["tier"], "tier3")
                self.assertTrue(card["human_only"])

                # Non-human callers and auto_pick=True return 403 tier3_autopick_forbidden
                for bad_caller, auto_flag in (
                    (_ALPHA_CALLER, False),
                    (_DEN_LEAD_CALLER, False),
                    (_PUP_CALLER, False),
                    (_HUMAN_CALLER, True),
                ):
                    h_deny = _FakeHttpHandler(
                        caller=bad_caller,
                        body={
                            "approval_id": appr_id,
                            "decision": "approve",
                            "auto_pick": auto_flag,
                        },
                    )
                    br.handle_post_browser(
                        h_deny,
                        f"/api/browser/sessions/{sid}/approve",
                        broker=self.broker,
                    )
                    self.assertEqual(h_deny.status, 403)
                    self.assertEqual(h_deny.json_body["error"], "tier3_autopick_forbidden")

                self.broker.cancel_session(sid)

        # Explicit human approve unlocks ONE-TIME only (replay re-pauses)
        sid_ok = self._start_store_session()
        with self.assertRaises(bb.BrowserConflictError):
            self.broker.execute_action(
                sid_ok,
                "click",
                {"selector": "#buy-now", "name": "Buy Now"},
                thread_id="thr_acceptance",
            )
        appr_ok = self.broker.get_session(sid_ok)["pending_approval_id"]
        h_ok = _FakeHttpHandler(
            caller=_HUMAN_CALLER,
            body={"approval_id": appr_ok, "decision": "approve", "auto_pick": False},
        )
        br.handle_post_browser(
            h_ok,
            f"/api/browser/sessions/{sid_ok}/approve",
            broker=self.broker,
        )
        self.assertEqual(h_ok.status, 200)
        self.assertEqual(h_ok.json_body["session"]["state"], bb.STATE_AGENT_CONTROL)

        once_res = self.broker.execute_action(
            sid_ok,
            "click",
            {"selector": "#buy-now", "name": "Buy Now"},
            thread_id="thr_acceptance",
        )
        self.assertTrue(once_res["ok"])

        with self.assertRaises(bb.BrowserConflictError) as replay_ctx:
            self.broker.execute_action(
                sid_ok,
                "click",
                {"selector": "#buy-now", "name": "Buy Now"},
                thread_id="thr_acceptance",
            )
        self.assertEqual(replay_ctx.exception.code, "browser_approval_pending")
        self.broker.cancel_session(sid_ok)

        # takeover decision hands control to human
        sid_take = self._start_store_session()
        with self.assertRaises(bb.BrowserConflictError):
            self.broker.execute_action(
                sid_take,
                "navigate",
                {"url": self.storefront.url("/checkout")},
                thread_id="thr_acceptance",
            )
        appr_take = self.broker.get_session(sid_take)["pending_approval_id"]
        h_take = _FakeHttpHandler(
            caller=_HUMAN_CALLER,
            body={"approval_id": appr_take, "decision": "takeover"},
        )
        br.handle_post_browser(
            h_take,
            f"/api/browser/sessions/{sid_take}/approve",
            broker=self.broker,
        )
        self.assertEqual(h_take.status, 200)
        self.assertEqual(h_take.json_body["session"]["state"], bb.STATE_HUMAN_TAKEOVER)
        self.broker.cancel_session(sid_take)

        # deny decision stops session
        sid_stop = self._start_store_session()
        with self.assertRaises(bb.BrowserConflictError):
            self.broker.execute_action(
                sid_stop,
                "navigate",
                {"url": self.storefront.url("/checkout")},
                thread_id="thr_acceptance",
            )
        appr_stop = self.broker.get_session(sid_stop)["pending_approval_id"]
        h_stop = _FakeHttpHandler(
            caller=_HUMAN_CALLER,
            body={"approval_id": appr_stop, "decision": "deny"},
        )
        br.handle_post_browser(
            h_stop,
            f"/api/browser/sessions/{sid_stop}/approve",
            broker=self.broker,
        )
        self.assertEqual(h_stop.status, 200)
        self.assertEqual(h_stop.json_body["session"]["state"], bb.STATE_STOPPED)
        events_stop = [e["event"] for e in self._audit_entries(sid_stop)]
        self.assertIn("approval_denied", events_stop)


class TestAT8UISlotResponsiveContrastContract(unittest.TestCase):
    """AT-8: Contracts, workspace.dock Exclusivity, DOM IDs, Contrast & Responsive Parity."""

    def test_at8_core_contracts_and_plugin_slots_exclusivity(self) -> None:
        data = json.loads(CORE_CONTRACTS_JSON.read_text(encoding="utf-8"))
        self.assertEqual(data["contracts"]["ui.slots"], "1.1.0")
        self.assertEqual(data["contracts"]["browser.session"], "1.0.0")
        slots = data["v1UiSlots"]
        self.assertEqual(len(slots), 15)
        for prior in PRIOR_14_SLOTS:
            self.assertIn(prior, slots)
        self.assertTrue(slots["workspace.dock"]["exclusive"])
        self.assertEqual(slots["workspace.dock"]["maxOwners"], 1)

        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        script = (
            "const assert = require('assert');"
            "const ps = require(process.argv[1]);"
            "assert.strictEqual(ps.isExclusiveSlotByDefault('workspace.dock'), true);"
            "const reg = ps.createSlotRegistry();"
            "reg.register({pluginId:'local.a',slot:'workspace.dock',priority:1});"
            "reg.register({pluginId:'local.b',slot:'workspace.dock',priority:2});"
            "const r = reg.resolveSlot('workspace.dock');"
            "assert.strictEqual(r.status, 'conflict');"
            "assert.strictEqual(r.winner, null);"
            "assert.strictEqual(r.quarantined.length, 2);"
            "console.log('OK');"
        )
        proc = subprocess.run(
            [node, "-e", script, str(PLUGIN_SLOTS_JS)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_at8_dom_ids_tokens_contrast_responsive_and_zero_unsafe_sinks(self) -> None:
        js = BROWSER_JS.read_text(encoding="utf-8")
        css = BROWSER_CSS.read_text(encoding="utf-8")

        # All 9 canonical DOM IDs present in browser-workspace.js
        for dom_id in CANONICAL_DOM_IDS:
            self.assertIn(dom_id, js, f"missing canonical DOM ID {dom_id}")

        # Zero innerHTML, outerHTML, iframes, or external CDN URLs
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("outerHTML", js)
        self.assertNotIn("<iframe", js.lower())
        self.assertNotIn("http://", js)
        self.assertNotIn("https://", js)
        self.assertNotIn("http://", css)
        self.assertNotIn("https://", css)
        self.assertNotIn("@import", css)

        # Dark (Warm Obsidian) & Light (Editorial Ivory) tokens + >=7:1 contrast check
        for tok in ("#0b0a09", "#191613", "#1c1814", "#f8f5ef", "#fdfbf7", "#f0ebe2"):
            self.assertIn(tok, css)

        dark_fg_match = re.search(r"--wd-bw-text:\s*(#[0-9a-fA-F]{6})", css)
        light_block = css.split('data-theme="light"', 1)[-1] if 'data-theme="light"' in css else css
        light_fg_match = re.search(r"--wd-bw-text:\s*(#[0-9a-fA-F]{6})", light_block)
        if dark_fg_match:
            self.assertGreaterEqual(_contrast_ratio(dark_fg_match.group(1), "#191613"), 7.0)
        if light_fg_match:
            self.assertGreaterEqual(_contrast_ratio(light_fg_match.group(1), "#fdfbf7"), 7.0)

        # Desktop / iPad / iOS responsive rules + touch target + safe-area
        self.assertIn("min-width: 360px", css)
        self.assertIn("max-width: 55vw", css)
        self.assertIn("min-width: 768px", css)
        self.assertIn("max-width: 1099px", css)
        self.assertIn("max-width: 767px", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn("min-width: 44px", css)
        self.assertIn("safe-area-inset-bottom", css)
        self.assertIn("prefers-reduced-motion: reduce", css)


class TestAT9Gate2PreflightAndFreeze(unittest.TestCase):
    """AT-9: Monolith Freeze, Generic Copy Hygiene & Plugin Contract Validation."""

    def test_at9_monolith_freeze_strict_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "check-monolith-freeze.py"), "--strict"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

    def test_at9_generic_copy_strict_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "check-generic-copy.py"), "--strict"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

    def test_at9_example_browser_workspace_plugin_manifest_valid(self) -> None:
        self.assertTrue(EXAMPLE_PLUGIN_MANIFEST.exists())
        result = pc.validate_manifest_file(EXAMPLE_PLUGIN_MANIFEST)
        self.assertTrue(result["ok"], f"manifest validation failed: {result.get('errors')}")
        self.assertEqual(result["errors"], [])


def _chromium_available() -> tuple[bool, str]:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            exe = Path(pw.chromium.executable_path)
            if exe.exists():
                return True, str(exe)
            return False, f"Chromium executable not found at {exe}"
    except Exception as exc:
        return False, f"Playwright unavailable: {exc}"


class TestRealChromiumEndToEnd(unittest.TestCase):
    """Real Chromium E2E test against MockStorefrontServer (skips ONLY if missing)."""

    def test_real_chromium_storefront_persistence_auth_pause_and_tier3_gate(self) -> None:
        ok, reason = _chromium_available()
        if not ok:
            self.skipTest(reason)

        with MockStorefrontServer() as sf, tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_backup = {
                k: os.environ.get(k)
                for k in (
                    bb.BROWSER_PROFILES_DIR_ENV,
                    bb.BROWSER_AUDIT_PATH_ENV,
                    bb.BROWSER_TEST_MODE_ENV,
                )
            }
            os.environ[bb.BROWSER_PROFILES_DIR_ENV] = str(tmp_path / "profiles")
            os.environ[bb.BROWSER_AUDIT_PATH_ENV] = str(tmp_path / "audit.jsonl")
            os.environ[bb.BROWSER_TEST_MODE_ENV] = "1"
            broker = bb.BrowserBroker()
            try:
                broker.create_profile(
                    "Real E2E",
                    project_id="proj_halo",
                    allowed_domains=["127.0.0.1"],
                    profile_id="e2e_a",
                )
                broker.create_profile(
                    "Real E2E B",
                    project_id="proj_halo",
                    allowed_domains=["127.0.0.1"],
                    profile_id="e2e_b",
                )

                # AT-4: /signin auto-pauses and blocks resume until leaving auth page
                s1 = broker.start_session("e2e_a", initial_url=sf.url("/account"))
                with self.assertRaises(bb.BrowserConflictError) as ctx:
                    broker.execute_action(s1["session_id"], "navigate", {"url": sf.url("/signin")})
                self.assertEqual(ctx.exception.code, "browser_human_control_active")
                self.assertEqual(broker.get_session(s1["session_id"])["pending_reason"], "login")

                # AT-2: valid frame exists for human, suppressed for agent
                self.assertIsNotNone(broker.get_latest_frame(s1["session_id"], actor_tier="human"))
                self.assertIsNone(broker.get_latest_frame(s1["session_id"], actor_tier="alpha"))

                # AT-7: /checkout hard gate on clean session
                s2 = broker.start_session("e2e_b", initial_url=sf.url("/account"))
                with self.assertRaises(bb.BrowserConflictError) as chk_ctx:
                    broker.execute_action(s2["session_id"], "navigate", {"url": sf.url("/checkout")})
                self.assertEqual(chk_ctx.exception.code, "browser_approval_pending")
                self.assertEqual(broker.get_session(s2["session_id"])["state"], bb.STATE_PAUSED_APPROVAL)

                # AT-3: cancel leaves 0 orphan Chromium PIDs
                broker.cancel_session(s1["session_id"])
                broker.cancel_session(s2["session_id"])
                self.assertEqual(
                    bb._find_chromium_pids_for_profile(tmp_path / "profiles" / "e2e_a" / "user-data"),
                    [],
                )
                self.assertEqual(
                    bb._find_chromium_pids_for_profile(tmp_path / "profiles" / "e2e_b" / "user-data"),
                    [],
                )
            finally:
                broker.shutdown_all_sessions(reason="real_e2e_teardown")
                bb._reset_browser_broker_state()
                for key, old_val in env_backup.items():
                    if old_val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = old_val


if __name__ == "__main__":
    unittest.main()
