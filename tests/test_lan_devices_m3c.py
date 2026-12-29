"""Hermetic, real-HTTP, static, and Playwright tests for Mobile Companion M3-C (wp-kzl.8).

Covers:
- ``MobileEventRing`` replay, monotonic ``event_id``, and ``resync_required`` gap detection.
- ``IdempotentOutboxGuard`` deduplication within 24h TTL and Tier-3 structural refusal.
- Default-off ``NotificationPrefsStore`` with strict ``bool`` validation and atomic save.
- Real-HTTP routes: ``/mobile``, ``/api/mobile/contract``, ``/api/mobile/events/replay``,
  ``GET/POST /api/mobile/notifications/prefs`` (DEMO_MODE 403, read-only mobile 403,
  Operator mobile 200, Human 200).
- Static contract gates: CSS custom properties only (no hardcoded hex/rgb/hsl, no CDN),
  JS ``node --check`` + zero ``innerHTML`` sinks, HTML zero CDN URLs.
- Live Playwright responsive E2E: iPhone 390x844 (5-tab bar, zero horizontal overflow),
  iPad 1024x768 (split-view, shortcut ``2``), Dark/Light toggle, offline stale-age banner,
  Tier-3 synchronous rejection from outbox, notification toggles default OFF.
"""

from __future__ import annotations

import base64
import http.client
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import lan_devices  # noqa: E402
import mobile_companion  # noqa: E402
import server as _server  # noqa: E402

MOBILE_HTML = WOLFEDEN_DIR / "mobile.html"
MOBILE_CSS = WOLFEDEN_DIR / "css" / "mobile-companion-shell.css"
MOBILE_JS = WOLFEDEN_DIR / "js" / "mobile-companion-shell.js"

_PW_BROWSER_MISSING = None


def _playwright_browser_missing() -> bool:
    """True only when headless chromium executable itself is not installed."""
    global _PW_BROWSER_MISSING
    if _PW_BROWSER_MISSING is None:
        if sync_playwright is None:
            _PW_BROWSER_MISSING = True
        else:
            try:
                with sync_playwright() as pw:
                    _isolation.launch_chromium_hermetic(pw, headless=True).close()
                _PW_BROWSER_MISSING = False
            except Exception as exc:
                _PW_BROWSER_MISSING = "Executable doesn't exist" in str(exc)
    return _PW_BROWSER_MISSING


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _new_keypair() -> tuple[Ed25519PrivateKey, bytes, str]:
    priv = Ed25519PrivateKey.generate()
    pub_bytes = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return priv, pub_bytes, _b64u(pub_bytes)


def _sign_pair(priv: Ed25519PrivateKey, challenge_id: str, secret: str, pub_bytes: bytes) -> str:
    msg = lan_devices.build_pair_proof_message(challenge_id, secret, pub_bytes)
    return _b64u(priv.sign(msg))


class TestMobileCompanionUnit(unittest.TestCase):
    def test_contract_payload_version_pinning(self) -> None:
        payload = mobile_companion.contract_payload()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["contract_version"], mobile_companion.COMPANION_CONTRACT_VERSION)
        self.assertEqual(payload["min_client_version"], mobile_companion.MIN_CLIENT_CONTRACT_VERSION)
        self.assertTrue(payload["features"]["sse_last_event_id"])
        self.assertTrue(payload["features"]["offline_cache"])
        self.assertTrue(payload["features"]["tier2_outbox"])
        self.assertFalse(payload["features"]["tier3_grantable"])

    def test_event_ring_replay_and_gap_resync(self) -> None:
        ring = mobile_companion.MobileEventRing(max_events=4)
        for i in range(1, 4):
            ev = ring.append("bead_update", {"i": i})
            self.assertEqual(ev["event_id"], i)

        replayed, resync = ring.since(1)
        self.assertFalse(resync)
        self.assertEqual([e["event_id"] for e in replayed], [2, 3])

        empty, resync_head = ring.since(3)
        self.assertFalse(resync_head)
        self.assertEqual(empty, [])

        # Push beyond ring capacity (evicts event 1 & 2).
        ring.append("bead_update", {"i": 4})
        ring.append("bead_update", {"i": 5})
        ring.append("bead_update", {"i": 6})
        # Asking after 1 misses event 2 -> resync_required!
        gap_events, gap_resync = ring.since(1)
        self.assertTrue(gap_resync)
        self.assertEqual(gap_events, [])

        # Asking after 2 can still replay 3, 4, 5, 6 cleanly.
        ok_events, ok_resync = ring.since(2)
        self.assertFalse(ok_resync)
        self.assertEqual([e["event_id"] for e in ok_events], [3, 4, 5, 6])

        # Asking ahead of head (server restart) -> resync_required!
        ahead_events, ahead_resync = ring.since(99)
        self.assertTrue(ahead_resync)
        self.assertEqual(ahead_events, [])

    def test_outbox_guard_dedup_and_tier3_refusal(self) -> None:
        guard = mobile_companion.IdempotentOutboxGuard(ttl_sec=60.0)

        # Tier-3 actions are structurally refused and never recorded.
        ok, body, status = guard.check_or_record(
            "dev_1", "k_tier3", "POST", "/api/fleet/policy"
        )
        self.assertFalse(ok)
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "mobile_tier3_forbidden")

        # DELETE is also structurally refused.
        ok_del, body_del, status_del = guard.check_or_record(
            "dev_1", "k_del", "DELETE", "/api/beads/wp-1"
        )
        self.assertFalse(ok_del)
        self.assertEqual(status_del, 403)
        self.assertEqual(body_del["code"], "mobile_tier3_forbidden")

        # Tier-2 action accepted first time, deduped on replay.
        ok1, b1, st1 = guard.check_or_record(
            "dev_1", "k_1", "POST", "/api/beads", now=1000.0
        )
        self.assertTrue(ok1)
        self.assertEqual(st1, 200)
        self.assertFalse(b1["duplicate"])
        guard.record_response("dev_1", "k_1", {"ok": True, "id": "wp-99"})

        ok2, b2, st2 = guard.check_or_record(
            "dev_1", "k_1", "POST", "/api/beads", now=1010.0
        )
        self.assertFalse(ok2)
        self.assertEqual(st2, 200)
        self.assertTrue(b2["duplicate"])
        self.assertEqual(b2["cached_response"], {"ok": True, "id": "wp-99"})

        # Different device with same key is allowed.
        ok_other, _, st_other = guard.check_or_record(
            "dev_2", "k_1", "POST", "/api/beads", now=1010.0
        )
        self.assertTrue(ok_other)
        self.assertEqual(st_other, 200)

        # After TTL expires, key is accepted again.
        ok3, b3, _ = guard.check_or_record(
            "dev_1", "k_1", "POST", "/api/beads", now=1061.0
        )
        self.assertTrue(ok3)
        self.assertFalse(b3["duplicate"])

    def test_notification_prefs_default_off_and_strict_bool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mobile_companion.NotificationPrefsStore(
                prefs_path=pathlib.Path(tmp) / "prefs.json"
            )
            defaults = store.get("dev_abc")
            self.assertEqual(
                defaults,
                {
                    "enabled": False,
                    "incidents_p0": False,
                    "approvals_tier2": False,
                    "milestone_ships": False,
                    "quiet_hours_respect": True,
                },
            )

            # Reject non-bool value.
            ok_bad, body_bad, st_bad = store.update("dev_abc", {"enabled": "yes"})
            self.assertFalse(ok_bad)
            self.assertEqual(st_bad, 400)
            self.assertEqual(body_bad["code"], "invalid_preference_value")

            # Reject unknown key.
            ok_unk, body_unk, st_unk = store.update("dev_abc", {"bogus": True})
            self.assertFalse(ok_unk)
            self.assertEqual(st_unk, 400)
            self.assertEqual(body_unk["code"], "unknown_preference_key")

            # Accept valid booleans and persist.
            ok_good, body_good, st_good = store.update(
                "dev_abc", {"enabled": True, "approvals_tier2": True}
            )
            self.assertTrue(ok_good)
            self.assertEqual(st_good, 200)
            self.assertTrue(body_good["prefs"]["enabled"])
            self.assertTrue(body_good["prefs"]["approvals_tier2"])
            self.assertFalse(body_good["prefs"]["incidents_p0"])
            self.assertTrue(store.get("dev_abc")["enabled"])
            self.assertFalse(store.get("dev_other")["enabled"])


class TestMobileCompanionHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self._old_devices = lan_devices.DEFAULT_DEVICES_PATH
        self._old_audit = lan_devices.DEFAULT_DEVICES_AUDIT_PATH
        self._old_prefs = mobile_companion.DEFAULT_NOTIFICATION_PREFS_PATH
        lan_devices.DEFAULT_DEVICES_PATH = root / "lan-devices.json"
        lan_devices.DEFAULT_DEVICES_AUDIT_PATH = root / "lan-devices-audit.jsonl"
        mobile_companion.DEFAULT_NOTIFICATION_PREFS_PATH = root / "mobile-notification-prefs.json"
        lan_devices._SINGLETON_REGISTRY = None
        lan_devices._SINGLETON_PATHS = None
        mobile_companion._PREFS_STORE = None
        mobile_companion._PREFS_STORE_PATH = None
        mobile_companion.get_event_ring().clear()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        lan_devices.DEFAULT_DEVICES_PATH = self._old_devices
        lan_devices.DEFAULT_DEVICES_AUDIT_PATH = self._old_audit
        mobile_companion.DEFAULT_NOTIFICATION_PREFS_PATH = self._old_prefs
        lan_devices._SINGLETON_REGISTRY = None
        lan_devices._SINGLETON_PATHS = None
        mobile_companion._PREFS_STORE = None
        mobile_companion._PREFS_STORE_PATH = None
        mobile_companion.get_event_ring().clear()
        self._tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, data, resp_hdrs

    def _pair_device(self, operate: bool = False) -> tuple[str, str]:
        reg = lan_devices.get_registry()
        ch = reg.create_challenge(f"http://127.0.0.1:{self.port}")
        priv, pub_bytes, pub_b64 = _new_keypair()
        sig_b64 = _sign_pair(priv, ch["challenge_id"], ch["secret"], pub_bytes)
        ok, body, status = reg.accept_pairing(
            challenge_id=ch["challenge_id"],
            secret=ch["secret"],
            pubkey_b64=pub_b64,
            proof_sig_b64=sig_b64,
            label="Test iPhone",
            sas_confirmed=True,
        )
        self.assertTrue(ok, body)
        self.assertEqual(status, 201)
        dev_id = body["device"]["device_id"]
        if operate:
            ok_op, body_op, _ = reg.update_device_scope(
                dev_id, mode="operate", ttl_hours=24, confirm=True
            )
            self.assertTrue(ok_op, body_op)
            ok_rf, rf_body, _ = reg.refresh_session(body["refresh_token"])
            self.assertTrue(ok_rf, rf_body)
            return dev_id, rf_body["session_token"]
        return dev_id, body["session_token"]

    def test_mobile_html_and_assets_served(self) -> None:
        st, body, hdrs = self._req("GET", "/mobile")
        self.assertEqual(st, 200)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        self.assertIn("WolfeDen Companion", body)

        st_css, css_body, _ = self._req("GET", "/css/mobile-companion-shell.css")
        self.assertEqual(st_css, 200)
        self.assertIn(".mc-bottom-bar", css_body)

        st_js, js_body, _ = self._req("GET", "/js/mobile-companion-shell.js")
        self.assertEqual(st_js, 200)
        self.assertIn("WolfeDenMobileCompanion", js_body)

    def test_contract_and_replay_routes(self) -> None:
        st, raw, _ = self._req("GET", "/api/mobile/contract")
        self.assertEqual(st, 200)
        data = json.loads(raw)
        self.assertEqual(data["contract_version"], mobile_companion.COMPANION_CONTRACT_VERSION)
        self.assertFalse(data["features"]["tier3_grantable"])

        ring = mobile_companion.get_event_ring()
        ring.append("thread_msg", {"text": "one"})
        ring.append("thread_msg", {"text": "two"})

        st_r, raw_r, _ = self._req("GET", "/api/mobile/events/replay?last_event_id=1")
        self.assertEqual(st_r, 200)
        r = json.loads(raw_r)
        self.assertFalse(r["resync_required"])
        self.assertEqual([e["event_id"] for e in r["events"]], [2])

        st_h, raw_h, _ = self._req(
            "GET", "/api/mobile/events/replay", headers={"Last-Event-ID": "1"}
        )
        self.assertEqual(st_h, 200)
        self.assertEqual([e["event_id"] for e in json.loads(raw_h)["events"]], [2])

    def test_notification_prefs_http_auth_and_demo_mode(self) -> None:
        human_headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        # Human default-off GET
        st_get, raw_get, _ = self._req("GET", "/api/mobile/notifications/prefs")
        self.assertEqual(st_get, 200)
        self.assertFalse(json.loads(raw_get)["prefs"]["enabled"])

        # DEMO_MODE refuses POST with 403 even with human session headers
        with mock.patch.object(_server, "DEMO_MODE", True):
            st_demo, _, _ = self._req(
                "POST",
                "/api/mobile/notifications/prefs",
                body={"enabled": True},
                headers=human_headers,
            )
            self.assertEqual(st_demo, 403)

        # Human caller updates preferences -> 200
        st_hum, raw_hum, _ = self._req(
            "POST",
            "/api/mobile/notifications/prefs",
            body={"enabled": True, "milestone_ships": True},
            headers=human_headers,
        )
        self.assertEqual(st_hum, 200, raw_hum)
        self.assertTrue(json.loads(raw_hum)["prefs"]["milestone_ships"])

        # Non-bool value -> 400 invalid_preference_value
        st_bad, raw_bad, _ = self._req(
            "POST",
            "/api/mobile/notifications/prefs",
            body={"enabled": "true"},
            headers=human_headers,
        )
        self.assertEqual(st_bad, 400)
        self.assertEqual(json.loads(raw_bad)["code"], "invalid_preference_value")

        # Read-only mobile device refused POST with 403
        _ro_id, ro_tok = self._pair_device(operate=False)
        st_ro, raw_ro, _ = self._req(
            "POST",
            "/api/mobile/notifications/prefs",
            body={"enabled": True},
            headers={"Authorization": f"Bearer {ro_tok}"},
        )
        self.assertEqual(st_ro, 403)
        self.assertEqual(json.loads(raw_ro)["code"], "mobile_scope_required")

        # Operator mobile device allowed POST for its own prefs
        op_id, op_tok = self._pair_device(operate=True)
        st_op, raw_op, _ = self._req(
            "POST",
            "/api/mobile/notifications/prefs",
            body={"enabled": True, "incidents_p0": True},
            headers={"Authorization": f"Bearer {op_tok}"},
        )
        self.assertEqual(st_op, 200, raw_op)
        op_data = json.loads(raw_op)
        self.assertEqual(op_data["device_id"], op_id)
        self.assertTrue(op_data["prefs"]["enabled"])
        self.assertTrue(op_data["prefs"]["incidents_p0"])

    def test_notification_prefs_cross_device_isolation(self) -> None:
        device_a_id, device_a_tok = self._pair_device(operate=True)
        device_b_id, device_b_tok = self._pair_device(operate=False)
        headers_a = {"Authorization": f"Bearer {device_a_tok}"}
        headers_b = {"Authorization": f"Bearer {device_b_tok}"}

        # device_a attempting to POST prefs for device_b -> 403 mobile_device_mismatch
        st_post_x, raw_post_x, _ = self._req(
            "POST",
            "/api/mobile/notifications/prefs",
            body={"device_id": device_b_id, "enabled": True},
            headers=headers_a,
        )
        self.assertEqual(st_post_x, 403, raw_post_x)
        self.assertEqual(json.loads(raw_post_x)["code"], "mobile_device_mismatch")

        # device_a attempting to POST non-string device_id -> 403 mobile_device_mismatch
        st_post_ns, raw_post_ns, _ = self._req(
            "POST",
            "/api/mobile/notifications/prefs",
            body={"device_id": 123, "enabled": True},
            headers=headers_a,
        )
        self.assertEqual(st_post_ns, 403, raw_post_ns)
        self.assertEqual(json.loads(raw_post_ns)["code"], "mobile_device_mismatch")

        # device_b's prefs remain strictly default-off
        st_get_b, raw_get_b, _ = self._req(
            "GET",
            "/api/mobile/notifications/prefs",
            headers=headers_b,
        )
        self.assertEqual(st_get_b, 200, raw_get_b)
        b_data = json.loads(raw_get_b)
        self.assertEqual(b_data["device_id"], device_b_id)
        self.assertFalse(b_data["prefs"]["enabled"])

        # device_a attempting to GET device_b's prefs -> 403 mobile_device_mismatch
        st_get_x, raw_get_x, _ = self._req(
            "GET",
            f"/api/mobile/notifications/prefs?device_id={device_b_id}",
            headers=headers_a,
        )
        self.assertEqual(st_get_x, 403, raw_get_x)
        self.assertEqual(json.loads(raw_get_x)["code"], "mobile_device_mismatch")

        # device_a posting its OWN device_id succeeds 200 and updates only device_a
        st_post_ok, raw_post_ok, _ = self._req(
            "POST",
            "/api/mobile/notifications/prefs",
            body={"device_id": device_a_id, "enabled": True},
            headers=headers_a,
        )
        self.assertEqual(st_post_ok, 200, raw_post_ok)
        ok_data = json.loads(raw_post_ok)
        self.assertEqual(ok_data["device_id"], device_a_id)
        self.assertTrue(ok_data["prefs"]["enabled"])

        # Re-check device_b is still default-off
        st_get_b2, raw_get_b2, _ = self._req(
            "GET",
            "/api/mobile/notifications/prefs",
            headers=headers_b,
        )
        self.assertEqual(st_get_b2, 200, raw_get_b2)
        self.assertFalse(json.loads(raw_get_b2)["prefs"]["enabled"])


class TestMobileCompanionStaticContracts(unittest.TestCase):
    def test_css_uses_only_vars_no_hardcoded_colors_no_cdn(self) -> None:
        css = MOBILE_CSS.read_text(encoding="utf-8")
        # Strip comments before scanning literals.
        stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", stripped), "hardcoded hex color found")
        self.assertIsNone(re.search(r"\b(?:rgb|rgba|hsl|hsla)\s*\(", stripped, re.I), "hardcoded rgb/hsl found")
        self.assertNotIn("http://", css)
        self.assertNotIn("https://", css)
        self.assertIn("var(--bg)", css)
        self.assertIn("env(safe-area-inset-bottom)", css)

    def test_js_node_check_and_no_innerhtml(self) -> None:
        js = MOBILE_JS.read_text(encoding="utf-8")
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(sink, js, f"forbidden DOM sink found: {sink}")
        self.assertNotIn("http://", js)
        self.assertNotIn("https://", js)
        node = shutil.which("node")
        if node:
            res = subprocess.run([node, "--check", str(MOBILE_JS)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)

    def test_mobile_html_no_cdn_and_inline_scripts_valid(self) -> None:
        html = MOBILE_HTML.read_text(encoding="utf-8")
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        node = shutil.which("node")
        if node:
            scripts = [b for b in re.findall(r"<script[^>]*>(.*?)</script>", html, re.S) if b.strip()]
            with tempfile.TemporaryDirectory() as tmp:
                for idx, body in enumerate(scripts):
                    p = pathlib.Path(tmp) / f"inline_{idx}.js"
                    p.write_text(body, encoding="utf-8")
                    res = subprocess.run([node, "--check", str(p)], capture_output=True, text=True)
                    self.assertEqual(res.returncode, 0, res.stderr or res.stdout)


class TestMobileCompanionPlaywright(unittest.TestCase):
    def setUp(self) -> None:
        if _playwright_browser_missing():
            self.skipTest("Playwright Chromium browser executable not installed")
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self._old_prefs = mobile_companion.DEFAULT_NOTIFICATION_PREFS_PATH
        mobile_companion.DEFAULT_NOTIFICATION_PREFS_PATH = root / "mobile-notification-prefs.json"
        mobile_companion._PREFS_STORE = None
        mobile_companion._PREFS_STORE_PATH = None
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        if hasattr(self, "httpd"):
            self.httpd.shutdown()
            self.httpd.server_close()
            self.thread.join(timeout=5)
        if hasattr(self, "_old_prefs"):
            mobile_companion.DEFAULT_NOTIFICATION_PREFS_PATH = self._old_prefs
            mobile_companion._PREFS_STORE = None
            mobile_companion._PREFS_STORE_PATH = None
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def test_responsive_iphone_ipad_themes_offline_tier3_prefs(self) -> None:
        url = f"http://127.0.0.1:{self.port}/mobile"
        with sync_playwright() as pw:
            browser = _isolation.launch_chromium_hermetic(pw, headless=True)
            try:
                # 1. iPhone 390x844
                ctx_phone = browser.new_context(viewport={"width": 390, "height": 844})
                page = ctx_phone.new_page()
                page.goto(url, wait_until="networkidle")

                # 5-tab bottom bar visible
                tab_count = page.locator("#mcBottomBar .mc-tab-btn").count()
                self.assertEqual(tab_count, 5)
                self.assertTrue(page.locator("#mcBottomBar").is_visible())

                # Zero horizontal overflow at 390px
                overflow = page.evaluate(
                    "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
                )
                self.assertTrue(overflow, "horizontal overflow detected at 390px")

                # Tier-3 action synchronously rejected from outbox
                rejected = page.evaluate(
                    """() => {
                        try {
                            window.WolfeDenMobileCompanion.queueTier2Action({
                                idempotency_key: "t3_test",
                                method: "POST",
                                path: "/api/fleet/policy",
                                body: {}
                            });
                            return false;
                        } catch (e) {
                            return e && e.message === "mobile_tier3_forbidden";
                        }
                    }"""
                )
                self.assertTrue(rejected, "Tier-3 action was not synchronously rejected")

                # Offline stale-age banner
                page.evaluate(
                    "() => window.WolfeDenMobileCompanion.setOfflineState(true, Date.now() - 180000)"
                )
                self.assertTrue(page.locator("#mcStaleBanner").is_visible())
                self.assertIn("Offline", page.locator("#mcStaleBannerText").inner_text())

                # Dark & Light theme toggle
                page.click("#mcThemeToggle")
                self.assertEqual(
                    page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                    "light",
                )
                page.click("#mcThemeToggle")
                self.assertEqual(
                    page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                    "dark",
                )

                # Settings tab: notification toggles default OFF
                page.click("#mcBottomBar .mc-tab-btn[data-tab='settings']")
                self.assertFalse(page.locator("input[data-pref-key='enabled']").is_checked())
                self.assertFalse(page.locator("input[data-pref-key='incidents_p0']").is_checked())
                self.assertFalse(page.locator("input[data-pref-key='approvals_tier2']").is_checked())
                self.assertFalse(page.locator("input[data-pref-key='milestone_ships']").is_checked())
                self.assertTrue(page.locator("input[data-pref-key='quiet_hours_respect']").is_checked())
                ctx_phone.close()

                # 2. iPad 1024x768 split-view & keyboard shortcut '2'
                ctx_ipad = browser.new_context(viewport={"width": 1024, "height": 768})
                ipad = ctx_ipad.new_page()
                ipad.goto(url, wait_until="networkidle")
                display = ipad.evaluate("() => getComputedStyle(document.getElementById('mcMain')).display")
                self.assertEqual(display, "grid")
                ipad.keyboard.press("2")
                self.assertEqual(
                    ipad.evaluate("() => document.getElementById('mcApp').getAttribute('data-active-tab')"),
                    "inbox",
                )
                ctx_ipad.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
