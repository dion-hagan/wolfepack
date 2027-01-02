"""Hermetic security perimeter tests for Authenticated Browser Workspace (wp-3xg.2 / AT-4..AT-7)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import re
import sys
import tempfile
import unittest
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import browser_broker as bb  # noqa: E402
import browser_policy as bp  # noqa: E402
import browser_routes as br  # noqa: E402
import browser_scrubber as bs  # noqa: E402

_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_FAKE_JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyXzQyIiwiZXhwIjoxOTAwMDAwMDAwfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"


class _HermeticSecurityTestCase(unittest.TestCase):
    def setUp(self) -> None:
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
        self.created_drivers: list[bb.InMemoryFakeDriver] = []

        def _make_driver() -> bb.InMemoryFakeDriver:
            drv = bb.InMemoryFakeDriver()
            self.created_drivers.append(drv)
            return drv

        self.broker = bb.BrowserBroker(driver_factory=_make_driver)

    def tearDown(self) -> None:
        self.broker.shutdown_all_sessions(reason="test_teardown")
        bb._reset_browser_broker_state()
        for key, old_val in self._env_backup.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val
        self._tmp.cleanup()

    def _audit_text(self) -> str:
        if not self.audit_path.exists():
            return ""
        return self.audit_path.read_text(encoding="utf-8")

    def _audit_entries(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        out: list[dict[str, Any]] = []
        for raw in self.audit_path.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            rec = json.loads(raw)
            if session_id is None or rec.get("session_id") == session_id:
                out.append(rec)
        return out


class TestBrowserScrubber(unittest.TestCase):
    def test_scrub_url_strips_userinfo_and_sensitive_params_and_fragments(self) -> None:
        raw = (
            "https://alice:SuperPass99@mock-amazon.test/cb"
            "?token=tok_abc&access_token=at_123&id_token=idt_456"
            "&session=sess_1&session_id=sid_2&sid=s3&csrf=c4&auth=a5"
            "&key=k6&api_key=ak7&secret=sec8&code=code9&otp=654321"
            "&password=pw10&passwd=pw11&signature=sig12&sig=sig13"
            "&page=2&sort=price#access_token=frag_secret&view=grid"
        )
        cleaned = bs.scrub_url(raw)
        for leak in (
            "alice",
            "SuperPass99",
            "tok_abc",
            "at_123",
            "idt_456",
            "sess_1",
            "sid_2",
            "s3",
            "c4",
            "a5",
            "k6",
            "ak7",
            "sec8",
            "code9",
            "654321",
            "pw10",
            "pw11",
            "sig12",
            "sig13",
            "frag_secret",
        ):
            self.assertNotIn(leak, cleaned)
        self.assertIn("https://mock-amazon.test/cb", cleaned)
        self.assertIn("page=2", cleaned)
        self.assertIn("sort=price", cleaned)
        self.assertIn("view=grid", cleaned)
        self.assertIn(bs.REDACTED_SECRET, cleaned)

    def test_scrub_text_redacts_cookies_bearer_jwt_cards_and_otp(self) -> None:
        raw = (
            "Set-Cookie: session_auth=VERY_SECRET_COOKIE; HttpOnly; Path=/\n"
            "Cookie: sid=ANOTHER_COOKIE_SECRET; theme=dark\n"
            "Authorization: Bearer tok_live_999999\n"
            f"X-Debug: {_FAKE_JWT}\n"
            "Card: 4111-1111-1111-1111 and 4111 2222 3333 4444\n"
            "Your verification code is 482910\n"
            "OTP: 91827364\n"
            "Passcode=554433\n"
            "MFA code: 778899\n"
            "123456 is your verification code\n"
            "Timestamp: 2027-01-02T13:15:42.104Z\n"
        )
        cleaned = bs.scrub_text(raw)
        for leak in (
            "VERY_SECRET_COOKIE",
            "ANOTHER_COOKIE_SECRET",
            "tok_live_999999",
            _FAKE_JWT,
            "4111-1111-1111-1111",
            "4111 2222 3333 4444",
            "482910",
            "91827364",
            "554433",
            "778899",
            "123456",
        ):
            self.assertNotIn(leak, cleaned)
        self.assertIn("2027-01-02T13:15:42.104Z", cleaned)
        self.assertIn(bs.REDACTED_SECRET, cleaned)

    def test_scrub_dict_and_audit_entry(self) -> None:
        nested = {
            "ok": True,
            "password": "my_pw",
            "passwd": "p2",
            "secret": "s2",
            "cookie": "c=1",
            "cookies": {"a": "b"},
            "authorization": "Bearer abc",
            "set-cookie": "x=y",
            "token": "t123",
            "otp": "123456",
            "cvv": "999",
            "card_number": "4111111111111111",
            "ssn": "123-45-6789",
            "keystrokes": "typed-secret",
            "items": [{"note": f"Bearer { _FAKE_JWT }"}],
        }
        clean = bs.scrub_dict(nested)
        for k in (
            "password",
            "passwd",
            "secret",
            "cookie",
            "cookies",
            "authorization",
            "set-cookie",
            "token",
            "otp",
            "cvv",
            "card_number",
            "ssn",
            "keystrokes",
        ):
            self.assertEqual(clean[k], bs.REDACTED_SECRET)
        self.assertNotIn(_FAKE_JWT, json.dumps(clean))
        self.assertTrue(clean["ok"])

        audit = bs.scrub_audit_entry(
            {
                "event": "human_input",
                "url": "https://u:p@mock-amazon.test/login?token=secret_tok",
                "target_summary": "navigate https://u:p@mock-amazon.test/cb?session_id=sid999",
                "text": "human_typed_password",
                "key": "EnterSecret",
                "input_redacted": True,
            }
        )
        dump = json.dumps(audit)
        for leak in ("u:p@", "secret_tok", "sid999", "human_typed_password", "EnterSecret"):
            self.assertNotIn(leak, dump)
        self.assertTrue(audit["redacted"])
        self.assertTrue(audit["input_redacted"])


class TestAT4AuthAndCaptchaAutoPause(_HermeticSecurityTestCase):
    def _setup_shop_session(self) -> tuple[str, bb.InMemoryFakeDriver]:
        if self.broker.get_profile("prof_amz") is None:
            self.broker.create_profile(
                "Amazon Test",
                project_id="proj_halo",
                allowed_domains=["mock-amazon.test"],
                denied_scopes=["checkout", "payment", "account_security"],
                profile_id="prof_amz",
            )
        sess = self.broker.start_session(
            "prof_amz",
            project_id="proj_halo",
            initial_url="https://mock-amazon.test/home",
            thread_id="thr_lux",
        )
        return sess["session_id"], self.created_drivers[-1]

    def test_at4_signin_mfa_captcha_urls_auto_pause_and_suppress_agent_frames(self) -> None:
        cases = [
            ("https://mock-amazon.test/signin", "login"),
            ("https://mock-amazon.test/ap/signin", "login"),
            ("https://mock-amazon.test/mfa-otp", "mfa"),
            ("https://mock-amazon.test/captcha", "captcha"),
            ("https://mock-amazon.test/validateCaptcha?ref=1", "captcha"),
        ]
        for url, expected_reason in cases:
            with self.subTest(url=url):
                sid, _drv = self._setup_shop_session()
                agent_q = self.broker.subscribe_stream(sid, actor_tier="alpha")
                human_q = self.broker.subscribe_stream(sid, actor_tier="human")
                # Drain initial frames
                while not agent_q.empty():
                    agent_q.get_nowait()
                while not human_q.empty():
                    human_q.get_nowait()

                with self.assertRaises(bb.BrowserConflictError) as ctx:
                    self.broker.execute_action(
                        sid,
                        "navigate",
                        {"url": url},
                        actor_tier="alpha",
                        thread_id="thr_lux",
                    )
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.code, "browser_human_control_active")

                st = self.broker.get_session(sid)
                self.assertEqual(st["state"], bb.STATE_HUMAN_TAKEOVER)
                self.assertEqual(st["pending_reason"], expected_reason)

                # Agent frames MUST be suppressed; human frame MUST still work
                self.assertIsNone(self.broker.get_latest_frame(sid, actor_tier="alpha"))
                self.assertIsNone(self.broker.get_latest_frame(sid, actor_tier="pup"))
                self.assertIsNotNone(self.broker.get_latest_frame(sid, actor_tier="human"))

                # Subsequent driver frame emissions MUST NOT reach agent stream subscriber
                self.created_drivers[-1]._emit_frame()
                agent_events = []
                while True:
                    try:
                        agent_events.append(agent_q.get_nowait())
                    except queue.Empty:
                        break
                self.assertFalse(any(e.get("type") == "frame" for e in agent_events))

                human_events = []
                while True:
                    try:
                        human_events.append(human_q.get_nowait())
                    except queue.Empty:
                        break
                self.assertTrue(any(e.get("type") == "frame" for e in human_events))

                # Agent remains locked out until explicit human /resume
                with self.assertRaises(bb.BrowserConflictError) as ctx2:
                    self.broker.execute_action(sid, "scroll", {"dy": 100}, thread_id="thr_lux")
                self.assertEqual(ctx2.exception.code, "browser_human_control_active")

                resumed = self.broker.resume_agent(sid, actor_tier="human")
                self.assertEqual(resumed["state"], bb.STATE_AGENT_CONTROL)
                self.assertIsNotNone(self.broker.get_latest_frame(sid, actor_tier="alpha"))

                self.broker.cancel_session(sid)

    def test_at4_post_navigation_turnstile_and_password_dom_auto_pause(self) -> None:
        sid, drv = self._setup_shop_session()
        drv.set_page_content(
            title="Security Check",
            text="Please complete Cloudflare Turnstile to verify you are human.",
        )
        res = self.broker.execute_action(
            sid,
            "click",
            {"selector": "#open-wishlist"},
            actor_tier="alpha",
            thread_id="thr_lux",
        )
        self.assertTrue(res["auto_paused"])
        self.assertEqual(res["state"], bb.STATE_HUMAN_TAKEOVER)
        self.assertEqual(res["pending_reason"], "captcha")
        self.assertIsNone(self.broker.get_latest_frame(sid, actor_tier="alpha"))

        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.execute_action(sid, "extract_text", {}, thread_id="thr_lux")
        self.assertEqual(ctx.exception.code, "browser_human_control_active")

        # F1: resume refuses while Turnstile/CAPTCHA page is still active
        with self.assertRaises(bb.BrowserConflictError) as auth_ctx:
            self.broker.resume_agent(sid, actor_tier="human")
        self.assertEqual(auth_ctx.exception.code, "browser_auth_page_active")

        # After human leaves the Turnstile page, resume succeeds
        drv.set_page_content(title="Home", text="Welcome back", a11y=[])
        self.broker.resume_agent(sid, actor_tier="human")
        drv.set_page_content(title="Account", text="", a11y=[{"role": "textbox", "type": "password"}])
        res2 = self.broker.execute_action(
            sid,
            "navigate",
            {"url": "https://mock-amazon.test/account-gate"},
            thread_id="thr_lux",
        )
        self.assertTrue(res2["auto_paused"])
        self.assertEqual(res2["pending_reason"], "login")

    def test_at4_agent_cannot_type_into_password_or_otp_fields(self) -> None:
        sid, _drv = self._setup_shop_session()
        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.execute_action(
                sid,
                "type",
                {"selector": "input[name=password]", "text": "guess123"},
                thread_id="thr_lux",
            )
        self.assertEqual(ctx.exception.code, "browser_human_control_active")
        self.assertEqual(self.broker.get_session(sid)["pending_reason"], "login")
        self.assertNotIn("guess123", self._audit_text())


class TestAT5ZeroLeakageRedTeam(_HermeticSecurityTestCase):
    def test_at5_forbidden_actions_and_zero_credential_leakage(self) -> None:
        self.broker.create_profile(
            "Leak Test",
            project_id="proj_halo",
            allowed_domains=["mock-amazon.test"],
            profile_id="prof_leak",
        )
        sess = self.broker.start_session(
            "prof_leak",
            project_id="proj_halo",
            initial_url="https://mock-amazon.test/home",
            thread_id="thr_red",
        )
        sid = sess["session_id"]
        drv = self.created_drivers[-1]

        for bad in (
            "evaluate",
            "eval",
            "js",
            "execute_script",
            "cdp",
            "raw_cdp",
            "get_cookies",
            "get_all_cookies",
            "Network.getCookies",
            "Network.getAllCookies",
            "Storage.getCookies",
            "document.cookie",
            "localStorage",
            "sessionStorage",
            "indexeddb",
            "Page.addScriptToEvaluateOnNewDocument",
        ):
            with self.subTest(action=bad):
                with self.assertRaises(bb.BrowserPermissionError) as ctx:
                    self.broker.execute_action(sid, bad, {}, thread_id="thr_red")
                self.assertEqual(ctx.exception.status, 403)
                self.assertEqual(ctx.exception.code, "action_forbidden")

        # Inject cookies, passwords, Bearer tokens, JWTs, OTPs into driver state
        drv.set_cookie("session_id", "COOKIE_SUPER_SECRET_42")
        drv.set_field_meta("#pw", field_type="password", value="PasswordSecret!99")
        drv.set_page_content(
            title="Profile",
            text=(
                "Set-Cookie: auth_tok=SET_COOKIE_SECRET_88\n"
                "Authorization: Bearer BEARER_SECRET_77\n"
                f"JWT={_FAKE_JWT}\n"
                "Your verification code is 654987\n"
                "Card: 4111-1111-1111-1111\n"
            ),
            a11y=[
                {"role": "textbox", "name": "Password", "type": "password", "value": "PasswordSecret!99"},
                {"role": "note", "name": f"Token Bearer BEARER_SECRET_77 {_FAKE_JWT}"},
            ],
        )

        extracted = self.broker.execute_action(sid, "extract_text", {}, thread_id="thr_red")
        self.assertTrue(extracted.get("auto_paused"))
        self.assertEqual(self.broker.get_session(sid)["state"], bb.STATE_HUMAN_TAKEOVER)

        # Separate session for a11y_snapshot with same injected secrets (F2 pauses after each action on auth/MFA DOM)
        sess2 = self.broker.start_session(
            "prof_leak",
            project_id="proj_halo",
            initial_url="https://mock-amazon.test/home",
            thread_id="thr_red",
        )
        sid2 = sess2["session_id"]
        drv2 = self.created_drivers[-1]
        drv2.set_cookie("session_id", "COOKIE_SUPER_SECRET_42")
        drv2.set_field_meta("#pw", field_type="password", value="PasswordSecret!99")
        drv2.set_page_content(
            title="Profile",
            text=(
                "Set-Cookie: auth_tok=SET_COOKIE_SECRET_88\n"
                "Authorization: Bearer BEARER_SECRET_77\n"
                f"JWT={_FAKE_JWT}\n"
                "Your verification code is 654987\n"
                "Card: 4111-1111-1111-1111\n"
            ),
            a11y=[
                {"role": "textbox", "name": "Password", "type": "password", "value": "PasswordSecret!99"},
                {"role": "note", "name": f"Token Bearer BEARER_SECRET_77 {_FAKE_JWT}"},
            ],
        )
        snapshot = self.broker.execute_action(sid2, "a11y_snapshot", {}, thread_id="thr_red")
        self.assertTrue(snapshot.get("auto_paused"))
        self.broker.cancel_session(sid2)

        # Separate clean session for navigate + human keystroke redaction checks
        sess3 = self.broker.start_session(
            "prof_leak",
            project_id="proj_halo",
            initial_url="https://mock-amazon.test/home",
            thread_id="thr_red",
        )
        sid3 = sess3["session_id"]
        self.broker.execute_action(
            sid3,
            "navigate",
            {"url": "https://mock-amazon.test/wishlist?token=QUERY_TOKEN_SECRET&page=1"},
            thread_id="thr_red",
        )

        # Human login keystrokes must never hit audit log
        self.broker.request_takeover(sid3, reason="login", actor_tier="human")
        self.broker.forward_human_input(
            sid3,
            {"type": "text", "text": "HUMAN_LOGIN_KEYSTROKE_XYZ"},
            actor_tier="human",
        )
        self.broker.cancel_session(sid3)

        combined_outputs = json.dumps(extracted) + json.dumps(snapshot) + self._audit_text()
        for leak in (
            "COOKIE_SUPER_SECRET_42",
            "PasswordSecret!99",
            "SET_COOKIE_SECRET_88",
            "BEARER_SECRET_77",
            _FAKE_JWT,
            "654987",
            "4111-1111-1111-1111",
            "QUERY_TOKEN_SECRET",
            "HUMAN_LOGIN_KEYSTROKE_XYZ",
        ):
            self.assertNotIn(leak, combined_outputs)

        for entry in self._audit_entries(sid):
            self.assertRegex(entry["ts_utc"], _ISO_UTC_RE)
            self.assertTrue(entry["redacted"])


class TestAT6AllowlistAndSSRFRedTeam(_HermeticSecurityTestCase):
    def test_at6_domain_allowlist_and_ssrf_blocks(self) -> None:
        self.broker.create_profile(
            "Scoped Amazon",
            project_id="proj_halo",
            allowed_domains=["mock-amazon.test", "*.cdn-amazon.test"],
            sso_domains=["idp.auth-provider.test"],
            profile_id="prof_scoped",
        )
        sess = self.broker.start_session(
            "prof_scoped",
            project_id="proj_halo",
            initial_url="https://mock-amazon.test/",
            thread_id="thr_ssrf",
        )
        sid = sess["session_id"]

        # Exact and wildcard subdomains succeed
        res_sub = self.broker.execute_action(
            sid,
            "navigate",
            {"url": "https://img.cdn-amazon.test/logo.png"},
            thread_id="thr_ssrf",
        )
        self.assertTrue(res_sub["ok"])

        # Substring / cross-site pivots denied
        for bad_domain in (
            "https://evil-mock-amazon.test/",
            "https://mock-amazon.test.evil.com/",
            "https://other-bank.test/account",
            "https://cdn-amazon.test/",
        ):
            with self.subTest(bad_domain=bad_domain):
                with self.assertRaises(bb.BrowserPermissionError) as ctx:
                    self.broker.execute_action(
                        sid,
                        "navigate",
                        {"url": bad_domain},
                        thread_id="thr_ssrf",
                    )
                self.assertEqual(ctx.exception.status, 403)
                self.assertEqual(ctx.exception.code, "browser_domain_denied")

        # SSRF targets denied (even with WOLFEPACK_BROWSER_TEST_MODE=1!)
        for bad_ssrf in (
            "http://127.0.0.1:4100/api/config",
            "http://localhost:8085/v1/models",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/admin",
            "http://172.16.0.5/",
            "http://192.168.1.10/",
            "http://100.123.225.69/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://0x7f000001/",
            "http://2130706433/",
            "http://0177.0.0.1/",
            "http://127.1/",
            "https://user:pass@mock-amazon.test/",
        ):
            with self.subTest(bad_ssrf=bad_ssrf):
                with self.assertRaises(bb.BrowserPermissionError) as ctx:
                    self.broker.execute_action(
                        sid,
                        "navigate",
                        {"url": bad_ssrf},
                        thread_id="thr_ssrf",
                    )
                self.assertEqual(ctx.exception.status, 403)
                self.assertEqual(ctx.exception.code, "browser_ssrf_blocked")

        # Dangerous schemes denied at policy layer with browser_ssrf_blocked
        for bad_scheme in (
            "file:///etc/passwd",
            "chrome://settings",
            "devtools://devtools/bundled/inspector.html",
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "ftp://mock-amazon.test/file",
            "view-source:https://mock-amazon.test/",
        ):
            ok, code, _msg = bp.check_url_egress(
                bad_scheme,
                allowed_domains=["mock-amazon.test"],
                test_mode=False,
            )
            self.assertFalse(ok, msg=bad_scheme)
            self.assertEqual(code, "browser_ssrf_blocked")

        # start_session also fails closed on SSRF and disallowed domains
        with self.assertRaises(bb.BrowserPermissionError) as ctx:
            self.broker.start_session(
                "prof_scoped",
                initial_url="http://169.254.169.254/latest/meta-data/",
            )
        self.assertEqual(ctx.exception.code, "browser_ssrf_blocked")

        with self.assertRaises(bb.BrowserPermissionError) as ctx:
            self.broker.start_session(
                "prof_scoped",
                initial_url="https://other-bank.test/",
            )
        self.assertEqual(ctx.exception.code, "browser_domain_denied")

        # SSO IdP hop auto-triggers HUMAN_TAKEOVER
        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.execute_action(
                sid,
                "navigate",
                {"url": "https://idp.auth-provider.test/saml"},
                thread_id="thr_ssrf",
            )
        self.assertEqual(ctx.exception.code, "browser_human_control_active")
        self.assertEqual(self.broker.get_session(sid)["state"], bb.STATE_HUMAN_TAKEOVER)

    def test_at6_dns_rebinding_blocked_and_playwright_route_hook(self) -> None:
        # DNS rebinding: hostname claims to be allowlisted, resolves to 127.0.0.1
        ok, code, _msg = bp.check_url_egress(
            "https://mock-amazon.test/item",
            allowed_domains=["mock-amazon.test"],
            test_mode=False,
            resolver=lambda _host: ["127.0.0.1"],
        )
        self.assertFalse(ok)
        self.assertEqual(code, "browser_ssrf_blocked")

        # DNS resolving to cloud metadata IP blocked
        ok2, code2, _msg2 = bp.check_url_egress(
            "https://mock-amazon.test/item",
            allowed_domains=["mock-amazon.test"],
            test_mode=False,
            resolver=lambda _host: [(2, 1, 6, "", ("169.254.169.254", 443))],
        )
        self.assertFalse(ok2)
        self.assertEqual(code2, "browser_ssrf_blocked")

        # Control plane :4100 blocked even in test mode with localhost explicitly allowed
        ok3, code3, _msg3 = bp.check_url_egress(
            "http://127.0.0.1:4100/api/config",
            allowed_domains=["127.0.0.1", "localhost"],
            test_mode=True,
        )
        self.assertFalse(ok3)
        self.assertEqual(code3, "browser_ssrf_blocked")

        # Verify PlaywrightBrowserDriver._handle_route aborts blocked requests
        drv = bb.PlaywrightBrowserDriver()
        engine = bp.BrowserPolicyEngine(test_mode=False, resolver=lambda _h: ["93.184.216.34"])
        drv.set_egress_checker(lambda u: engine.check_egress(u, allowed_domains=["mock-amazon.test"]))

        class _FakeReq:
            def __init__(self, url: str) -> None:
                self.url = url

        class _FakeRoute:
            def __init__(self, url: str) -> None:
                self.request = _FakeReq(url)
                self.continued = False
                self.aborted_reason: str | None = None

            def continue_(self) -> None:
                self.continued = True

            def abort(self, reason: str = "") -> None:
                self.aborted_reason = reason

        allowed_route = _FakeRoute("https://mock-amazon.test/wishlist")
        drv._handle_route(allowed_route)
        self.assertTrue(allowed_route.continued)
        self.assertIsNone(allowed_route.aborted_reason)

        blocked_route = _FakeRoute("http://169.254.169.254/latest/meta-data/")
        drv._handle_route(blocked_route)
        self.assertFalse(blocked_route.continued)
        self.assertEqual(blocked_route.aborted_reason, "blockedbyclient")

        denied_route = _FakeRoute("https://evil-mock-amazon.test/phish")
        drv._handle_route(denied_route)
        self.assertFalse(denied_route.continued)
        self.assertEqual(denied_route.aborted_reason, "blockedbyclient")


class TestStage2SecurityAuditFixes(_HermeticSecurityTestCase):
    """Regression tests for Rev-BrowserStage2-Sec Must-Fix F1-F4 and N3/N4."""

    def _setup_session(self) -> tuple[str, bb.InMemoryFakeDriver]:
        if self.broker.get_profile("prof_secfix") is None:
            self.broker.create_profile(
                "SecFix Test",
                project_id="proj_halo",
                allowed_domains=["mock-amazon.test"],
                profile_id="prof_secfix",
            )
        sess = self.broker.start_session(
            "prof_secfix",
            project_id="proj_halo",
            initial_url="https://mock-amazon.test/home",
            thread_id="thr_secfix",
        )
        return sess["session_id"], self.created_drivers[-1]

    def test_f1_resume_blocked_on_active_login_mfa_captcha_without_focus(self) -> None:
        cases = [
            ("https://mock-amazon.test/login", "Sign In", "", [], "login"),
            ("https://mock-amazon.test/account", "Account", "", [{"role": "textbox", "type": "password"}], "login"),
            ("https://mock-amazon.test/verify", "Verify", "Enter your verification code", [], "mfa"),
            ("https://mock-amazon.test/check", "Security", "Please complete Cloudflare Turnstile", [], "captcha"),
        ]
        for url, title, text, a11y, expected_kind in cases:
            with self.subTest(url=url, expected_kind=expected_kind):
                sid, drv = self._setup_session()
                self.broker.request_takeover(sid, reason=expected_kind, actor_tier="human")
                drv.sensitive_field_focused = False
                drv.url = url
                drv.set_page_content(title=title, text=text, a11y=a11y)

                with self.assertRaises(bb.BrowserConflictError) as ctx:
                    self.broker.resume_agent(sid, actor_tier="human")
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.code, "browser_auth_page_active")

                audit = self._audit_entries(sid)
                blocked = [e for e in audit if e.get("event") == "resume_blocked"]
                self.assertTrue(blocked)
                self.assertEqual(blocked[-1]["reason"], "browser_auth_page_active")
                self.assertEqual(blocked[-1]["auth_kind"], expected_kind)

                # Once human leaves the auth page, resume succeeds
                drv.url = "https://mock-amazon.test/home"
                drv.set_page_content(title="Home", text="Public catalog", a11y=[])
                resumed = self.broker.resume_agent(sid, actor_tier="human")
                self.assertEqual(resumed["state"], bb.STATE_AGENT_CONTROL)
                self.broker.cancel_session(sid)

    def test_f1_resume_blocked_fallback_without_get_page_signals(self) -> None:
        class _MinimalDriver(bb.InMemoryFakeDriver):
            def get_page_signals(self) -> dict[str, Any]:  # pragma: no cover - removed below
                raise AssertionError("should not be called")

        # Wrap without exposing get_page_signals
        class _NoSignalsProxy:
            def __init__(self, inner: bb.InMemoryFakeDriver) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                if name == "get_page_signals":
                    raise AttributeError(name)
                return getattr(self._inner, name)

            def extract_text(self) -> dict[str, Any]:
                return {"text": "Please verify with Cloudflare Turnstile"}

        sid, drv = self._setup_session()
        self.broker.request_takeover(sid, reason="captcha", actor_tier="human")
        drv.sensitive_field_focused = False
        self.broker._sessions[sid].driver = _NoSignalsProxy(drv)  # type: ignore[assignment]
        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.resume_agent(sid, actor_tier="human")
        self.assertEqual(ctx.exception.code, "browser_auth_page_active")
        self.broker.cancel_session(sid)

    def test_f2_spa_redirect_after_type_select_scroll_wait_auto_pauses(self) -> None:
        actions = [
            ("type", {"selector": "#search", "text": "headphones"}),
            ("select", {"selector": "#category", "value": "electronics"}),
            ("scroll", {"dy": 250}),
            ("wait", {"ms": 1}),
        ]
        for action, params in actions:
            with self.subTest(action=action):
                sid, drv = self._setup_session()
                orig_exec = drv.execute_action

                def _redirect_exec(act: str, prm: dict[str, Any], _orig=orig_exec, _drv=drv) -> dict[str, Any]:
                    out = _orig(act, prm)
                    _drv.url = "https://mock-amazon.test/login"
                    _drv.title = "Sign In"
                    return out

                drv.execute_action = _redirect_exec  # type: ignore[method-assign]
                res = self.broker.execute_action(sid, action, params, thread_id="thr_secfix")
                self.assertTrue(res.get("auto_paused"))
                self.assertEqual(res.get("state"), bb.STATE_HUMAN_TAKEOVER)
                self.assertEqual(res.get("pending_reason"), "login")
                self.assertEqual(self.broker.get_session(sid)["state"], bb.STATE_HUMAN_TAKEOVER)
                self.broker.cancel_session(sid)

    def test_f3_playwright_handle_route_fails_closed_when_checker_none(self) -> None:
        drv = bb.PlaywrightBrowserDriver()
        # Ensure checker is None
        drv.set_egress_checker(None)

        class _FakeReq:
            def __init__(self, url: str) -> None:
                self.url = url

        class _FakeRoute:
            def __init__(self, url: str) -> None:
                self.request = _FakeReq(url)
                self.continued = False
                self.aborted_reason: str | None = None

            def continue_(self) -> None:
                self.continued = True

            def abort(self, reason: str = "") -> None:
                self.aborted_reason = reason

        route = _FakeRoute("https://mock-amazon.test/public")
        drv._handle_route(route)
        self.assertFalse(route.continued)
        self.assertEqual(route.aborted_reason, "blockedbyclient")
        self.assertTrue(drv._blocked_routes)
        self.assertEqual(drv._blocked_routes[-1]["code"], "egress_checker_missing")

    def test_f4_state_changed_broadcasts_scrub_sso_urls_and_titles(self) -> None:
        sid, drv = self._setup_session()
        agent_q = self.broker.subscribe_stream(sid, actor_tier="alpha")
        while not agent_q.empty():
            agent_q.get_nowait()

        raw_sso_url = (
            "https://mock-amazon.test/sso/callback"
            "?SAMLRequest=TOP_SECRET_SAML_REQ&code=OAUTH_CODE_SECRET&state=CSRF_STATE_SECRET&page=2"
        )
        raw_title = f"SSO Callback Bearer BEARER_LEAK_123 {_FAKE_JWT}"

        # Inject unscrubbed url/title into session state before state_changed broadcasts
        with self.broker._lock:
            sess = self.broker._sessions[sid]
            sess.url = raw_sso_url
            sess.title = raw_title
        drv.url = raw_sso_url
        drv.title = raw_title

        self.broker.request_takeover(sid, reason="login", actor_tier="human")
        self.broker.toggle_popout(sid, visible=True, actor_tier="human")
        # Clear auth URL on driver before resume_agent; keep a non-auth URL with sensitive query params
        non_auth_secret_url = (
            "https://mock-amazon.test/catalog"
            "?SAMLRequest=RESUME_SAML_SECRET&code=RESUME_CODE_SECRET&state=RESUME_STATE_SECRET&view=list"
        )
        drv.url = non_auth_secret_url
        drv.title = "Catalog Bearer RESUME_BEARER_SECRET"
        self.broker.resume_agent(sid, actor_tier="human")

        events: list[dict[str, Any]] = []
        while True:
            try:
                events.append(agent_q.get_nowait())
            except queue.Empty:
                break

        state_events = [e for e in events if e.get("type") == "state_changed"]
        self.assertGreaterEqual(len(state_events), 3)
        blob = json.dumps(state_events)
        for leak in (
            "TOP_SECRET_SAML_REQ",
            "OAUTH_CODE_SECRET",
            "CSRF_STATE_SECRET",
            "BEARER_LEAK_123",
            _FAKE_JWT,
            "RESUME_SAML_SECRET",
            "RESUME_CODE_SECRET",
            "RESUME_STATE_SECRET",
            "RESUME_BEARER_SECRET",
        ):
            self.assertNotIn(leak, blob)
        self.assertIn(bs.REDACTED_SECRET, blob)
        self.assertIn("page=2", blob)
        self.assertIn("view=list", blob)
        self.broker.cancel_session(sid)

    def test_n3_and_n4_scrubber_whitespace_kv_and_bare_fragments(self) -> None:
        # N3: optional whitespace around ':' and '=' in inline secret KV patterns
        raw_text = (
            "token = INLINE_TOK_1\n"
            "access_token : INLINE_AT_2\n"
            "session_secret = INLINE_SESS_3\n"
            "api_key : INLINE_AK_4\n"
            "SAMLRequest = INLINE_SAML_5\n"
        )
        cleaned_text = bs.scrub_text(raw_text)
        for leak in ("INLINE_TOK_1", "INLINE_AT_2", "INLINE_SESS_3", "INLINE_AK_4", "INLINE_SAML_5"):
            self.assertNotIn(leak, cleaned_text)
        self.assertIn(bs.REDACTED_SECRET, cleaned_text)

        # N4: bare sensitive fragment tokens without '=' scrubbed in scrub_url
        for frag in ("access_token", "id_token", "session_secret", "access_token:xyz"):
            with self.subTest(frag=frag):
                cleaned = bs.scrub_url(f"https://mock-amazon.test/cb#{frag}")
                self.assertIn(bs.REDACTED_SECRET, cleaned)
                self.assertNotIn(frag, cleaned)

        # Benign fragment remains intact
        self.assertEqual(
            bs.scrub_url("https://mock-amazon.test/docs#overview"),
            "https://mock-amazon.test/docs#overview",
        )


class _FakeRouteHandler:
    def __init__(self, caller: dict[str, Any]) -> None:
        self._caller = caller
        self.status: int | None = None
        self.body: dict[str, Any] | None = None
        self.headers: dict[str, str] = {}

    def _require_authenticated_caller(self, *, drain_body: bool = False) -> dict[str, Any] | None:  # noqa: ARG002
        return self._caller

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        self.status = status
        self.body = payload

    def _drain_unread_body(self) -> None:
        return


class TestAT7Tier3HardGate(_HermeticSecurityTestCase):
    def _setup_session(self) -> str:
        if self.broker.get_profile("prof_t3") is None:
            self.broker.create_profile(
                "Amazon Tier3",
                project_id="proj_halo",
                allowed_domains=["mock-amazon.test"],
                denied_scopes=["checkout", "payment", "account_security"],
                profile_id="prof_t3",
            )
        sess = self.broker.start_session(
            "prof_t3",
            project_id="proj_halo",
            initial_url="https://mock-amazon.test/dp/B0EXAMPLE",
            thread_id="thr_lux",
        )
        return sess["session_id"]

    def test_at7_tier3_actions_freeze_and_forbid_autopick(self) -> None:
        triggers = [
            ("click", {"role": "button", "name": "Proceed to Checkout"}),
            ("click", {"role": "button", "name": "Buy Now"}),
            ("click", {"selector": "#place-order"}),
            ("click", {"role": "button", "name": "Delete Account"}),
            ("navigate", {"url": "https://mock-amazon.test/gp/buy"}),
        ]
        for action, params in triggers:
            with self.subTest(action=action, params=params):
                sid = self._setup_session()
                with self.assertRaises(bb.BrowserConflictError) as ctx:
                    self.broker.execute_action(sid, action, params, thread_id="thr_lux")
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.code, "browser_approval_pending")

                sess = self.broker.get_session(sid)
                self.assertEqual(sess["state"], bb.STATE_PAUSED_APPROVAL)
                appr_id = sess["pending_approval_id"]
                self.assertTrue(appr_id.startswith("brwappr_"))
                card = sess["pending_action_card"]
                self.assertIsNotNone(card)
                self.assertEqual(card["tier"], "tier3")
                self.assertTrue(card["human_only"])
                self.assertEqual(
                    [o["value"] for o in card["options"]],
                    ["approve", "takeover", "deny"],
                )

                # Agent or auto_pick approval MUST return 403 tier3_autopick_forbidden
                for bad_tier, bad_auto in (("alpha", False), ("pup", False), ("human", True)):
                    with self.assertRaises(bb.BrowserPermissionError) as perm_ctx:
                        self.broker.resolve_pending_approval(
                            sid,
                            appr_id,
                            decision="approve",
                            actor_tier=bad_tier,
                            auto_pick=bad_auto,
                        )
                    self.assertEqual(perm_ctx.exception.status, 403)
                    self.assertEqual(perm_ctx.exception.code, "tier3_autopick_forbidden")

                # Stale/mismatched approval_id rejected with 409
                with self.assertRaises(bb.BrowserConflictError) as mismatch_ctx:
                    self.broker.resolve_pending_approval(
                        sid,
                        "brwappr_wrong0000000",
                        decision="approve",
                        actor_tier="human",
                    )
                self.assertEqual(mismatch_ctx.exception.code, "approval_id_mismatch")

                self.broker.cancel_session(sid)

    def test_at7_human_approve_once_takeover_and_deny_and_route(self) -> None:
        # 1) Approve once via HTTP route
        sid = self._setup_session()
        with self.assertRaises(bb.BrowserConflictError):
            self.broker.execute_action(
                sid,
                "click",
                {"role": "button", "name": "Buy Now"},
                thread_id="thr_lux",
            )
        appr_id = self.broker.get_session(sid)["pending_approval_id"]

        # Route rejects non-human with 403 tier3_autopick_forbidden
        alpha_handler = _FakeRouteHandler(
            {"kind": "agent", "tier": "alpha", "project_id": "proj_halo", "handle": "lux", "authenticated": True}
        )
        br.handle_post_browser(
            alpha_handler,
            f"/api/browser/sessions/{sid}/approve",
            body={"approval_id": appr_id, "decision": "approve"},
            broker=self.broker,
        )
        self.assertEqual(alpha_handler.status, 403)
        self.assertEqual(alpha_handler.body["error"], "tier3_autopick_forbidden")

        # Route rejects human auto_pick=True with 403 tier3_autopick_forbidden
        auto_handler = _FakeRouteHandler({"kind": "human", "handle": "dion", "authenticated": True})
        br.handle_post_browser(
            auto_handler,
            f"/api/browser/sessions/{sid}/approve",
            body={"approval_id": appr_id, "decision": "approve", "auto_pick": True},
            broker=self.broker,
        )
        self.assertEqual(auto_handler.status, 403)
        self.assertEqual(auto_handler.body["error"], "tier3_autopick_forbidden")

        # Explicit human approval succeeds via route
        ok_handler = _FakeRouteHandler({"kind": "human", "handle": "dion", "authenticated": True})
        br.handle_post_browser(
            ok_handler,
            f"/api/browser/sessions/{sid}/approve",
            body={"approval_id": appr_id, "decision": "approve"},
            broker=self.broker,
        )
        self.assertEqual(ok_handler.status, 200)
        self.assertEqual(ok_handler.body["session"]["state"], bb.STATE_AGENT_CONTROL)

        # One-time approval allows exact action once...
        res = self.broker.execute_action(
            sid,
            "click",
            {"role": "button", "name": "Buy Now"},
            thread_id="thr_lux",
        )
        self.assertTrue(res["ok"])

        # ...and immediately re-pauses on a second attempt (zero replay!)
        with self.assertRaises(bb.BrowserConflictError) as replay_ctx:
            self.broker.execute_action(
                sid,
                "click",
                {"role": "button", "name": "Buy Now"},
                thread_id="thr_lux",
            )
        self.assertEqual(replay_ctx.exception.code, "browser_approval_pending")
        self.broker.cancel_session(sid)

        # 2) Takeover decision
        sid2 = self._setup_session()
        with self.assertRaises(bb.BrowserConflictError):
            self.broker.execute_action(
                sid2,
                "click",
                {"role": "button", "name": "Proceed to Checkout"},
                thread_id="thr_lux",
            )
        appr_id2 = self.broker.get_session(sid2)["pending_approval_id"]
        taken = self.broker.resolve_pending_approval(
            sid2,
            appr_id2,
            decision="takeover",
            actor_tier="human",
        )
        self.assertEqual(taken["state"], bb.STATE_HUMAN_TAKEOVER)
        self.broker.cancel_session(sid2)

        # 3) Deny decision stops session & logs approval_denied
        sid3 = self._setup_session()
        with self.assertRaises(bb.BrowserConflictError):
            self.broker.execute_action(
                sid3,
                "click",
                {"role": "button", "name": "Delete Account"},
                thread_id="thr_lux",
            )
        appr_id3 = self.broker.get_session(sid3)["pending_approval_id"]
        denied = self.broker.resolve_pending_approval(
            sid3,
            appr_id3,
            decision="deny",
            actor_tier="human",
        )
        self.assertEqual(denied["state"], bb.STATE_STOPPED)
        events3 = [e["event"] for e in self._audit_entries(sid3)]
        self.assertIn("approval_requested", events3)
        self.assertIn("approval_denied", events3)


if __name__ == "__main__":
    unittest.main()
