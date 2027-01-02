"""Hermetic tests for Core Browser Runtime & Broker (wp-3xg.1 / AT-1..AT-3)."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import browser_broker as bb  # noqa: E402
import job_runner  # noqa: E402

_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")


class _HermeticBrokerTestCase(unittest.TestCase):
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


class TestJobRunnerBrowserLane(unittest.TestCase):
    def test_browser_lane_limit_is_two(self) -> None:
        self.assertEqual(job_runner.DEFAULT_LANE_LIMITS.get("browser"), 2)
        self.assertEqual(bb.MAX_CONCURRENT_SESSIONS, 2)


class TestBrowserBrokerAT1Profiles(_HermeticBrokerTestCase):
    def test_isolated_profile_persistence_and_no_secret_fields(self) -> None:
        prof_a = self.broker.create_profile(
            "Shop Alpha",
            project_id="proj_alpha",
            allowed_domains=["shop.example.test"],
            capability_scopes=["read", "wishlist_write"],
            denied_scopes=["checkout", "payment"],
            profile_id="profile_a",
        )
        prof_b = self.broker.create_profile(
            "Shop Beta",
            project_id="proj_beta",
            allowed_domains=["shop.example.test"],
            profile_id="profile_b",
        )
        expected_keys = {
            "id",
            "label",
            "project_id",
            "allowed_domains",
            "capability_scopes",
            "denied_scopes",
            "created_at",
            "last_used_at",
            "has_active_session",
        }
        self.assertEqual(set(prof_a.keys()), expected_keys)
        self.assertEqual(set(prof_b.keys()), expected_keys)
        self.assertRegex(prof_a["created_at"], _ISO_UTC_RE)

        # Session 1 on profile_a signs in via human takeover
        s1 = self.broker.start_session(
            "profile_a",
            initial_url="https://shop.example.test/signin",
            start_in_human_takeover=True,
        )
        self.assertEqual(s1["state"], bb.STATE_HUMAN_TAKEOVER)
        drv1 = self.created_drivers[-1]
        self.broker.forward_human_input(
            s1["session_id"],
            {"type": "auth_cookie", "name": "session_tok", "value": "super_secret_cookie_val"},
            actor_tier="human",
        )
        self.assertTrue(drv1.has_cookie("session_tok"))

        # Close Session 1
        stopped = self.broker.cancel_session(s1["session_id"])
        self.assertEqual(stopped["state"], bb.STATE_STOPPED)
        self.assertTrue(drv1.closed)

        # Profile listing must NEVER expose cookies/secrets/user_data_dir
        listed = self.broker.list_profiles()
        serialized = json.dumps(listed)
        self.assertNotIn("super_secret_cookie_val", serialized)
        self.assertNotIn("cookie", serialized.lower())
        self.assertNotIn("user_data_dir", serialized.lower())

        # Session 2 on profile_a stays signed in
        s2 = self.broker.start_session("profile_a", initial_url="https://shop.example.test/account")
        snap_a = self.broker.execute_action(s2["session_id"], "a11y_snapshot")
        self.assertTrue(snap_a["signed_in"])
        self.assertNotIn("super_secret_cookie_val", json.dumps(snap_a))

        # Separate profile_b stays logged out
        sb = self.broker.start_session("profile_b", initial_url="https://shop.example.test/account")
        snap_b = self.broker.execute_action(sb["session_id"], "a11y_snapshot")
        self.assertFalse(snap_b["signed_in"])

        # Cannot delete profile while active session exists
        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.delete_profile("profile_a", confirm_name="profile_a")
        self.assertEqual(ctx.exception.code, "profile_in_use")
        self.assertEqual(ctx.exception.status, 409)

        # Cancel sessions and test type-confirm mismatch + clean delete
        self.broker.cancel_session(s2["session_id"])
        self.broker.cancel_session(sb["session_id"])

        with self.assertRaises(bb.BrowserValidationError) as ctx_none:
            self.broker.delete_profile("profile_a")
        self.assertEqual(ctx_none.exception.code, "confirm_name_mismatch")
        self.assertEqual(ctx_none.exception.status, 400)

        with self.assertRaises(bb.BrowserValidationError) as ctx_explicit_none:
            self.broker.delete_profile("profile_a", confirm_name=None)
        self.assertEqual(ctx_explicit_none.exception.code, "confirm_name_mismatch")

        with self.assertRaises(bb.BrowserValidationError) as ctx2:
            self.broker.delete_profile("profile_a", confirm_name="wrong-name")
        self.assertEqual(ctx2.exception.code, "confirm_name_mismatch")
        self.assertEqual(ctx2.exception.status, 400)

        deleted = self.broker.delete_profile("profile_a", confirm_name="Shop Alpha")
        self.assertTrue(deleted["deleted"])
        self.assertIsNone(self.broker.get_profile("profile_a"))
        self.assertFalse((self.profiles_dir / "profile_a").exists())

    def test_profile_id_path_traversal_rejected(self) -> None:
        for bad_id in ("../escape", "a/b", "a\\b", "..", ".hidden", ""):
            with self.assertRaises(bb.BrowserValidationError) as ctx:
                self.broker.create_profile("Bad", profile_id=bad_id)
            self.assertEqual(ctx.exception.code, "invalid_profile_id")
            self.assertIsNone(self.broker.get_profile(bad_id))


class TestBrowserBrokerAT2StreamingAndTakeover(_HermeticBrokerTestCase):
    def test_stream_frames_and_takeover_mutex(self) -> None:
        self.broker.create_profile("Main", profile_id="prof_main")
        sess = self.broker.start_session(
            "prof_main",
            initial_url="https://shop.example.test/home",
            thread_id="thr_owner",
        )
        sid = sess["session_id"]
        drv = self.created_drivers[-1]

        # Subscribe to stream and verify valid JPEG frame arrives
        q = self.broker.subscribe_stream(sid)
        frame_msg = q.get(timeout=1.0)
        self.assertEqual(frame_msg["type"], "frame")
        frame = frame_msg["frame"]
        self.assertEqual(frame["mime"], "image/jpeg")
        raw_jpeg = base64.b64decode(frame["data_b64"])
        self.assertTrue(raw_jpeg.startswith(b"\xff\xd8"))
        self.assertTrue(raw_jpeg.endswith(b"\xff\xd9"))
        self.assertRegex(frame["ts_utc"], _ISO_UTC_RE)
        self.assertGreaterEqual(frame["seq"], 1)

        latest = self.broker.get_latest_frame(sid)
        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertEqual(latest["seq"], frame["seq"])

        # Human input rejected while in AGENT_CONTROL
        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.forward_human_input(sid, {"type": "click", "x": 10, "y": 20}, actor_tier="human")
        self.assertEqual(ctx.exception.code, "browser_not_in_human_takeover")

        # Request takeover -> locks out agent immediately
        taken = self.broker.request_takeover(sid, reason="mfa", actor_tier="human")
        self.assertEqual(taken["state"], bb.STATE_HUMAN_TAKEOVER)
        self.assertEqual(taken["pending_reason"], "mfa")

        # Drain state_changed event
        state_evt = q.get(timeout=1.0)
        self.assertEqual(state_evt["type"], "state_changed")
        self.assertEqual(state_evt["state"], bb.STATE_HUMAN_TAKEOVER)

        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.execute_action(sid, "click", {"selector": "#buy"}, thread_id="thr_owner")
        self.assertEqual(ctx.exception.code, "browser_human_control_active")
        self.assertEqual(ctx.exception.status, 409)

        # Non-human cannot forward input or toggle popout or resume
        with self.assertRaises(bb.BrowserPermissionError) as ctx:
            self.broker.forward_human_input(sid, {"type": "text", "text": "pw"}, actor_tier="alpha")
        self.assertEqual(ctx.exception.code, "human_only")

        with self.assertRaises(bb.BrowserPermissionError) as ctx:
            self.broker.toggle_popout(sid, visible=True, actor_tier="alpha")
        self.assertEqual(ctx.exception.code, "human_only")

        with self.assertRaises(bb.BrowserPermissionError) as ctx:
            self.broker.resume_agent(sid, actor_tier="alpha")
        self.assertEqual(ctx.exception.code, "human_only")

        # Human can send input; keystroke text MUST NEVER enter audit log
        secret_keystroke = "MyUltraSecretPassphrase!99"
        resp = self.broker.forward_human_input(
            sid,
            {"type": "text", "text": secret_keystroke},
            actor_tier="human",
        )
        self.assertTrue(resp["input_redacted"])
        audit_text = self.audit_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_keystroke, audit_text)

        # Popout toggle works for human
        pop = self.broker.toggle_popout(sid, visible=True, actor_tier="human")
        self.assertTrue(pop["popout_visible"])
        self.assertFalse(drv.headless)

        # Resume blocked while sensitive field is focused
        drv.set_sensitive_field_focused(True)
        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.resume_agent(sid, actor_tier="human")
        self.assertEqual(ctx.exception.code, "browser_sensitive_field_focused")
        self.assertEqual(ctx.exception.status, 409)

        # Once unfocused, human resumes agent
        drv.set_sensitive_field_focused(False)
        resumed = self.broker.resume_agent(sid, actor_tier="human")
        self.assertEqual(resumed["state"], bb.STATE_AGENT_CONTROL)

        # Agent action works again
        res = self.broker.execute_action(
            sid,
            "click",
            {"selector": "#wishlist-add"},
            thread_id="thr_owner",
        )
        self.assertTrue(res["ok"])

        self.broker.unsubscribe_stream(sid, q)

    def test_security_invariants_and_policy_hook(self) -> None:
        self.broker.create_profile("Sec", profile_id="prof_sec")
        sess = self.broker.start_session(
            "prof_sec",
            initial_url="https://shop.example.test/",
            thread_id="thr_1",
        )
        sid = sess["session_id"]
        drv = self.created_drivers[-1]

        # Thread ownership mismatch -> 403
        with self.assertRaises(bb.BrowserPermissionError) as ctx:
            self.broker.execute_action(sid, "click", {"selector": "a"}, thread_id="thr_other")
        self.assertEqual(ctx.exception.code, "browser_thread_mismatch")

        # Forbidden raw/CDP/cookie actions -> 403
        for bad_action in ("evaluate", "cdp", "get_cookies", "Network.getAllCookies", "execute_script"):
            with self.assertRaises(bb.BrowserPermissionError) as ctx:
                self.broker.execute_action(sid, bad_action, {}, thread_id="thr_1")
            self.assertEqual(ctx.exception.code, "action_forbidden")

        # Unknown harmless action -> 400
        with self.assertRaises(bb.BrowserValidationError) as ctx:
            self.broker.execute_action(sid, "fly_to_moon", {}, thread_id="thr_1")
        self.assertEqual(ctx.exception.code, "unsupported_action")

        # Forbidden URL schemes -> 403
        for bad_url in ("file:///etc/passwd", "chrome://settings", "javascript:alert(1)"):
            with self.assertRaises(bb.BrowserPermissionError) as ctx:
                self.broker.execute_action(sid, "navigate", {"url": bad_url}, thread_id="thr_1")
            self.assertEqual(ctx.exception.code, "url_scheme_forbidden")

        # Password redaction in a11y_snapshot & extract_text (F2 auto-pauses after each on password DOM)
        drv.set_field_meta("#pw", field_type="password", value="Hunter2Secret!")
        snap = self.broker.execute_action(sid, "a11y_snapshot", {}, thread_id="thr_1")
        self.assertTrue(snap.get("auto_paused"))
        self.assertNotIn("Hunter2Secret!", json.dumps(snap))
        self.assertIn("[REDACTED_SECRET]", json.dumps(snap))

        sess_txt = self.broker.start_session(
            "prof_sec",
            initial_url="https://shop.example.test/",
            thread_id="thr_1",
        )
        sid_txt = sess_txt["session_id"]
        drv_txt = self.created_drivers[-1]
        drv_txt.set_field_meta("#pw", field_type="password", value="Hunter2Secret!")
        txt = self.broker.execute_action(sid_txt, "extract_text", {}, thread_id="thr_1")
        self.assertTrue(txt.get("auto_paused"))
        self.assertNotIn("Hunter2Secret!", txt["text"])
        self.assertIn("[REDACTED_SECRET]", txt["text"])
        self.broker.cancel_session(sid_txt)

        # Policy hook pause_approval blocks further agent calls (use clean non-auth session)
        sess_hook = self.broker.start_session(
            "prof_sec",
            initial_url="https://shop.example.test/",
            thread_id="thr_1",
        )
        sid_hook = sess_hook["session_id"]

        def _hook(_sess: dict, action: str, params: dict) -> dict:
            if action == "click" and params.get("selector") == "#buy-now":
                return {"decision": "pause_approval", "reason": "checkout", "approval_id": "apr_1"}
            return {"decision": "allow"}

        self.broker.set_policy_hook(_hook)
        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.execute_action(sid_hook, "click", {"selector": "#buy-now"}, thread_id="thr_1")
        self.assertEqual(ctx.exception.code, "browser_approval_pending")
        self.assertEqual(self.broker.get_session(sid_hook)["state"], bb.STATE_PAUSED_APPROVAL)

        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.execute_action(sid_hook, "scroll", {"dy": 100}, thread_id="thr_1")
        self.assertEqual(ctx.exception.code, "browser_approval_pending")
        self.broker.cancel_session(sid_hook)


class TestBrowserBrokerAT3LifecycleAndLimits(_HermeticBrokerTestCase):
    def test_cancel_is_idempotent_and_audited(self) -> None:
        self.broker.create_profile("Cancel", profile_id="prof_cancel")
        sess = self.broker.start_session("prof_cancel", initial_url="https://shop.example.test/")
        sid = sess["session_id"]
        drv = self.created_drivers[-1]
        q = self.broker.subscribe_stream(sid)

        stopped1 = self.broker.cancel_session(sid, reason="user_stop")
        stopped2 = self.broker.cancel_session(sid, reason="user_stop_again")
        self.assertEqual(stopped1["state"], bb.STATE_STOPPED)
        self.assertEqual(stopped2["state"], bb.STATE_STOPPED)
        self.assertTrue(drv.closed)
        self.assertIsNone(drv.get_pid())

        # Subscriber received session_stopped
        events = []
        while True:
            try:
                events.append(q.get_nowait())
            except queue.Empty:
                break
        self.assertTrue(any(e.get("type") == "session_stopped" for e in events))

        # Audit log contains ISO-8601 UTC session_cancelled event
        entries = self.broker.read_session_audit(sid)
        self.assertTrue(any(e["event"] == "session_cancelled" for e in entries))
        for entry in entries:
            self.assertRegex(entry["ts_utc"], _ISO_UTC_RE)

        # Further actions rejected with 409
        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.execute_action(sid, "scroll", {"dy": 10})
        self.assertEqual(ctx.exception.code, "browser_session_stopped")

    def test_lane_cap_and_idle_reaper_and_shutdown(self) -> None:
        self.broker.create_profile("P1", profile_id="prof_one")
        self.broker.create_profile("P2", profile_id="prof_two")
        self.broker.create_profile("P3", profile_id="prof_three")

        s1 = self.broker.start_session("prof_one")
        s2 = self.broker.start_session("prof_two")
        with self.assertRaises(bb.BrowserConflictError) as ctx:
            self.broker.start_session("prof_three")
        self.assertEqual(ctx.exception.code, "browser_lane_full")
        self.assertEqual(ctx.exception.status, 409)

        # 10m idle auto-pauses without resetting idle clock
        t0 = datetime.fromisoformat(s1["last_activity_at"].replace("Z", "+00:00"))
        reaped_10m = self.broker.reap_idle_sessions(now=t0 + timedelta(seconds=605))
        self.assertIn(s1["session_id"], reaped_10m["paused"])
        self.assertIn(s2["session_id"], reaped_10m["paused"])
        self.assertEqual(self.broker.get_session(s1["session_id"])["state"], bb.STATE_HUMAN_TAKEOVER)

        # 30m idle stops cleanly
        reaped_30m = self.broker.reap_idle_sessions(now=t0 + timedelta(seconds=1805))
        self.assertIn(s1["session_id"], reaped_30m["stopped"])
        self.assertIn(s2["session_id"], reaped_30m["stopped"])
        self.assertEqual(self.broker.get_session(s1["session_id"])["state"], bb.STATE_STOPPED)

        # Re-open one and verify shutdown_all_sessions
        s3 = self.broker.start_session("prof_three")
        closed_count = self.broker.shutdown_all_sessions()
        self.assertEqual(closed_count, 1)
        self.assertEqual(self.broker.get_session(s3["session_id"])["state"], bb.STATE_STOPPED)

    def test_singleton_and_reset(self) -> None:
        b1 = bb.get_default_broker()
        b2 = bb.get_default_broker()
        self.assertIs(b1, b2)
        bb._reset_browser_broker_state()
        b3 = bb.get_default_broker()
        self.assertIsNot(b1, b3)


class _MockStoreHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/set-cookie":
            self.send_response(200)
            self.send_header("Set-Cookie", "wd_test_auth=signed_in_user_42; Path=/; Max-Age=3600; HttpOnly")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><title>Signed In</title><body><h1>Cookie Set</h1></body></html>")
            return
        if self.path == "/check":
            cookie_hdr = self.headers.get("Cookie", "")
            signed_in = "wd_test_auth=signed_in_user_42" in cookie_hdr
            body = f"<html><title>Check</title><body>STATUS:{'IN' if signed_in else 'OUT'}</body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/password":
            body = (
                b"<html><title>Login</title><body>"
                b"<input id='pw' type='password' value='TopSecret999!' autofocus />"
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/secret-field":
            body = (
                b"<html><title>Account Field</title><body>"
                b"<button id='blur-btn' type='button' style='position:fixed;left:20px;top:12px;width:120px;height:32px'>Public note</button>"
                b"<a id='done-link' href='/check' style='position:fixed;left:20px;top:60px;width:120px;height:28px'>Continue</a>"
                b"<input id='pw' type='password' value='TopSecret999!' style='position:fixed;left:20px;top:110px' autofocus />"
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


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


class TestPlaywrightChromiumSmoke(unittest.TestCase):
    def test_real_chromium_cookie_persistence_frame_and_clean_cancel(self) -> None:
        ok, reason = _chromium_available()
        if not ok:
            self.skipTest(reason)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockStoreHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        with tempfile.TemporaryDirectory() as tmp:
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
                broker.create_profile("PW Smoke", profile_id="pw_smoke")
                base_url = f"http://127.0.0.1:{port}"

                # Session 1: set cookie & verify real JPEG frame
                s1 = broker.start_session("pw_smoke", initial_url=f"{base_url}/set-cookie")
                frame = broker.get_latest_frame(s1["session_id"])
                self.assertIsNotNone(frame)
                assert frame is not None
                raw = base64.b64decode(frame["data_b64"])
                self.assertTrue(raw.startswith(b"\xff\xd8"))
                self.assertTrue(raw.endswith(b"\xff\xd9"))
                broker.cancel_session(s1["session_id"])

                # Session 2: cookie persists across restart
                s2 = broker.start_session("pw_smoke", initial_url=f"{base_url}/check")
                txt = broker.execute_action(s2["session_id"], "extract_text")
                self.assertIn("STATUS:IN", txt["text"])

                # Stage 2 Tier-3 guard intercepts /password account-security navigation
                with self.assertRaises(bb.BrowserConflictError) as pw_ctx:
                    broker.execute_action(s2["session_id"], "navigate", {"url": f"{base_url}/password"})
                self.assertEqual(pw_ctx.exception.code, "browser_approval_pending")
                broker.cancel_session(s2["session_id"])

                # Session 3: sensitive password input triggers T4 auto-pause, blocks resume while focused, & never leaks value
                s3 = broker.start_session("pw_smoke", initial_url=f"{base_url}/check")
                nav_secret = broker.execute_action(s3["session_id"], "navigate", {"url": f"{base_url}/secret-field"})
                self.assertEqual(nav_secret.get("state"), bb.STATE_HUMAN_TAKEOVER)
                self.assertEqual(broker.get_session(s3["session_id"])["state"], bb.STATE_HUMAN_TAKEOVER)
                self.assertNotIn("TopSecret999!", json.dumps(nav_secret))
                # Resume refuses while autofocused password field still holds focus
                with self.assertRaises(bb.BrowserConflictError) as foc_ctx:
                    broker.resume_agent(s3["session_id"], actor_tier="human")
                self.assertEqual(foc_ctx.exception.code, "browser_sensitive_field_focused")
                # Blur focus via human click on non-sensitive button:
                # F1 still refuses resume while the password/auth page remains active.
                broker.forward_human_input(s3["session_id"], {"type": "click", "x": 40, "y": 28})
                with self.assertRaises(bb.BrowserConflictError) as auth_ctx:
                    broker.resume_agent(s3["session_id"], actor_tier="human")
                self.assertEqual(auth_ctx.exception.code, "browser_auth_page_active")

                # Human navigates away by clicking the link to /check; resume now succeeds
                broker.forward_human_input(s3["session_id"], {"type": "click", "x": 40, "y": 68})
                import time as _time
                deadline = _time.monotonic() + 5.0
                sess_obj = broker._sessions[s3["session_id"]]
                while _time.monotonic() < deadline:
                    sigs = sess_obj.driver.get_page_signals()
                    if "/check" in str(sigs.get("url") or ""):
                        break
                    _time.sleep(0.05)

                broker.resume_agent(s3["session_id"], actor_tier="human")
                pw_txt = broker.execute_action(s3["session_id"], "extract_text")
                self.assertIn("STATUS:IN", pw_txt["text"])
                self.assertNotIn("TopSecret999!", pw_txt["text"])

                broker.cancel_session(s3["session_id"])
                profile_data_dir = tmp_path / "profiles" / "pw_smoke" / "user-data"
                leftover = bb._find_chromium_pids_for_profile(profile_data_dir)
                self.assertEqual(leftover, [])
            finally:
                broker.shutdown_all_sessions(reason="smoke_teardown")
                for key, old_val in env_backup.items():
                    if old_val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = old_val
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
