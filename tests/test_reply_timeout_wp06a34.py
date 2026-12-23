"""Hermetic backend, Node unit, and Playwright E2E regression tests for wp-06a.34.

Verifies:
1. Backend lock-inversion fix in ``_post_reply_impl``:
   - When ``_dispatch_worker`` holds ``_meta_lock_for(key)`` for 2.0s (e.g.
     compaction/rotation/IO), ``POST /api/sessions/<id>/reply`` still returns
     HTTP 202 with ``dispatch_pending: True`` in ``< 0.35s`` (never blocking on
     ``_update_harness_meta_atomic``).
   - ``_dispatch_worker`` still finishes cleanly and delivers the message once
     the slow operation completes.
2. Pre-deadline blocking side-effect offload:
   - Slow ``reconcile_card_decision`` or ``passive_digest_header`` (0.8s) no
     longer blocks the HTTP thread past ``_REPLY_INLINE_BUDGET_S``; HTTP 202
     returns with ``dispatch_pending: True`` in ``< 0.35s`` while the side
     effects still execute inside ``_dispatch_worker``.
3. Node unit tests for ``packages/wolfeden/js/async-ux.js``:
   - ``stripOptimisticTurnPrefixes`` and ``matchOptimisticReplyItem`` handle
     ``client_msg_id``, exact matches, ``[Pulse: ...]``, ``[Project Inbox: ...]``,
     ``[Channels: ...]``, ``[WolfeDen Maintenance Mode...]``, continuity
     preambles, and reject unrelated messages.
4. Playwright E2E tests (Dark + Light themes):
   - A client-side ``"timeout"`` optimistic bubble and ``#replyError`` banner
     auto-clear as soon as the echoed user message arrives via poll, including
     when the server prepends ``[Pulse: ...]`` and ``[Project Inbox: ...]``
     banners.
   - When ``POST /reply`` times out client-side after the server already echoed
     the message, the immediate non-destructive poll self-heals cleanly with no
     stuck ``"Timed out"`` bubble or ``#replyError``.
"""

import contextlib
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox

install_test_sandbox()

import server as _server  # noqa: E402
import providers as _providers  # noqa: E402
import session_ops as _session_ops  # noqa: E402

from tests.test_perf_fat3_fast_chat_send import (  # noqa: E402
    _FakeReplyHandler,
    _FakeWarmPool,
    _write_harness_run,
)
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

ASYNC_UX_JS = WOLFEDEN_DIR / "js" / "async-ux.js"
NODE_BIN = shutil.which("node")


class TestReplyLockInversionAndOffload(unittest.TestCase):
    """Backend regression tests for wp-06a.34 lock inversion and pre-deadline offload."""

    def setUp(self):
        _server._reset_reply_idempotency_cache()
        with _server._DISPATCHING_LOCK:
            _server._DISPATCHING_SESSIONS.clear()

    def tearDown(self):
        _server._reset_reply_idempotency_cache()
        with _server._DISPATCHING_LOCK:
            _server._DISPATCHING_SESSIONS.clear()

    def _base_patches(self, runs_dir, cfg_path, warm_pool):
        cfg_path.write_text(
            json.dumps({"warm_sessions_enabled": True, "auto_rotate_enabled": False}),
            encoding="utf-8",
        )
        route_ok = {
            "transport": "claude_cli",
            "effective_model": "claude-opus",
            "resolved_route": "claude-opus",
            "billing_source": "claude_sub",
            "billing_label": "Claude Pro/Max",
            "fallback_level": 0,
            "warning": "",
            "blocked": False,
            "requires_confirmation": False,
        }
        return [
            mock.patch.object(_server, "RUNS_DIR", runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", ()),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path),
            mock.patch.object(_server, "_WARM_POOL", warm_pool),
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(
                _server,
                "_compute_spend_guard",
                return_value={"effective_low_spend": False, "failover_policy": {}},
            ),
            mock.patch.object(_providers, "resolve_execution_route", return_value=route_ok),
            mock.patch.object(
                _session_ops,
                "check_claude_cli_auth",
                return_value={"ok": True, "authenticated": True},
            ),
            mock.patch.object(_server, "_get_pulse_status_for_banner", return_value=None),
            mock.patch.object(_server, "_invalidate_sessions_cache", lambda **kw: None),
            mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None),
        ]

    def test_nonblocking_meta_update_returns_none_when_locked_by_other_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            mp = pathlib.Path(tmp) / "lock-probe.meta.json"
            mp.write_text(json.dumps({"status": "done"}), encoding="utf-8")
            held = threading.Event()
            release = threading.Event()

            def _holder():
                with _server._meta_lock_for("lock-probe"):
                    held.set()
                    release.wait(timeout=5.0)

            t = threading.Thread(target=_holder, daemon=True)
            t.start()
            self.assertTrue(held.wait(timeout=2.0))
            try:
                t0 = time.monotonic()
                res = _server._update_harness_meta_atomic(
                    mp, {"status": "running"}, run_id="lock-probe", blocking=False
                )
                elapsed = time.monotonic() - t0
                self.assertIsNone(res)
                self.assertLess(elapsed, 0.1)
            finally:
                release.set()
                t.join(timeout=2.0)

    def test_optimistic_202_does_not_block_when_dispatch_worker_holds_meta_lock_2s(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            run_id = "lock-inv-2s"
            _write_harness_run(runs_dir, run_id, tmp)
            warm_pool = _FakeWarmPool(send_delay_s=0.0)
            worker_entered_lock = threading.Event()
            worker_finished = threading.Event()

            def _slow_ac_config(_cfg):
                # Runs inside ``with _meta_lock_for(key):`` in _dispatch_body.
                worker_entered_lock.set()
                time.sleep(2.0)
                worker_finished.set()
                return (False, 85)

            patches = self._base_patches(runs_dir, cfg_path, warm_pool)
            patches.append(mock.patch.object(_server, "_auto_compact_config", side_effect=_slow_ac_config))

            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                handler = _FakeReplyHandler()
                t0 = time.monotonic()
                handler._post_reply(
                    f"harness:{run_id}",
                    {"message": "Hello while lock held", "client_msg_id": "cmsg-lock-inv-1"},
                )
                elapsed = time.monotonic() - t0

                self.assertEqual(len(handler.responses), 1)
                status, body = handler.responses[0]
                self.assertEqual(status, 202)
                self.assertTrue(body.get("ok"))
                self.assertTrue(body.get("dispatch_pending"))
                self.assertTrue(
                    worker_entered_lock.is_set(),
                    "Expected _dispatch_worker to have entered _meta_lock_for(key) before optimistic 202",
                )
                self.assertLess(
                    elapsed,
                    0.35,
                    f"Optimistic 202 blocked for {elapsed:.3f}s instead of returning <0.35s",
                )

                # Wait for background dispatch worker to finish delivering the message.
                self.assertTrue(worker_finished.wait(timeout=4.0))
                deadline = time.monotonic() + 2.0
                while (not warm_pool.sends or f"harness:{run_id}" in _server._DISPATCHING_SESSIONS) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(len(warm_pool.sends), 1)
                self.assertIn("Hello while lock held", warm_pool.sends[0].get("prompt_text", ""))

    def test_slow_pre_deadline_side_effects_do_not_block_http_202(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            run_id = "slow-ledger-1"
            _write_harness_run(runs_dir, run_id, tmp)
            warm_pool = _FakeWarmPool(send_delay_s=0.0)
            reconcile_done = threading.Event()

            def _slow_reconcile(*args, **kwargs):
                time.sleep(0.8)
                reconcile_done.set()

            patches = self._base_patches(runs_dir, cfg_path, warm_pool)
            patches.append(
                mock.patch.object(
                    _server._task_ledger, "reconcile_card_decision", side_effect=_slow_reconcile
                )
            )

            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                handler = _FakeReplyHandler()
                t0 = time.monotonic()
                handler._post_reply(
                    f"harness:{run_id}",
                    {"message": "Fast despite slow ledger", "client_msg_id": "cmsg-slow-ledger"},
                )
                elapsed = time.monotonic() - t0

                self.assertEqual(len(handler.responses), 1)
                status, body = handler.responses[0]
                self.assertEqual(status, 202)
                self.assertTrue(body.get("ok"))
                self.assertTrue(body.get("dispatch_pending"))
                self.assertLess(
                    elapsed,
                    0.35,
                    f"Slow reconcile_card_decision blocked HTTP thread for {elapsed:.3f}s",
                )
                self.assertTrue(reconcile_done.wait(timeout=3.0))
                deadline = time.monotonic() + 2.0
                while (not warm_pool.sends or f"harness:{run_id}" in _server._DISPATCHING_SESSIONS) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(len(warm_pool.sends), 1)


@unittest.skipUnless(NODE_BIN, "node binary required for JS unit tests")
class TestOptimisticMatchNodeUnit(unittest.TestCase):
    """Node unit tests for stripOptimisticTurnPrefixes and matchOptimisticReplyItem."""

    def test_async_ux_optimistic_matching_rules(self):
        script = f"""
const assert = require("assert");
const ux = require({json.dumps(str(ASYNC_UX_JS))});

assert.strictEqual(typeof ux.stripOptimisticTurnPrefixes, "function");
assert.strictEqual(typeof ux.matchOptimisticReplyItem, "function");

// 1. Strip Pulse + Project Inbox + Channels + Maintenance Mode banners.
const combined = "[Pulse: 12m to lock | drift: 3 commits]\\n\\n[Project Inbox: 2 unread memos]\\n\\n[Channels: #ops 1 unread]\\n\\nShip it now";
assert.strictEqual(ux.stripOptimisticTurnPrefixes(combined), "Ship it now");

// 2. Match by client_msg_id even if text differs.
assert.strictEqual(
  ux.matchOptimisticReplyItem(
    {{ clientMsgId: "cmsg-1", message: "alpha" }},
    {{ kind: "user", client_msg_id: "cmsg-1", text: "transformed text" }}
  ),
  true
);

// 3. Match with [Project Inbox:] and [Pulse:] server prefixes.
assert.strictEqual(
  ux.matchOptimisticReplyItem(
    {{ clientMsgId: "cmsg-2", message: "Ship it now" }},
    {{ kind: "user", text: combined }}
  ),
  true
);

// 4. Match continuity wrapper suffix.
assert.strictEqual(
  ux.matchOptimisticReplyItem(
    {{ clientMsgId: "cmsg-3", message: "Fix the bug" }},
    {{ kind: "user", text: "Previous turns for continuity:\\nUSER: old\\n\\nNew message:\\nFix the bug" }}
  ),
  true
);

// 5. Reject non-user items and unrelated user text.
assert.strictEqual(
  ux.matchOptimisticReplyItem(
    {{ clientMsgId: "cmsg-4", message: "Ship it now" }},
    {{ kind: "assistant", text: "Ship it now" }}
  ),
  false
);
assert.strictEqual(
  ux.matchOptimisticReplyItem(
    {{ clientMsgId: "cmsg-5", message: "Ship it now" }},
    {{ kind: "user", text: "[Pulse: 10m to lock]\\n\\nDifferent prompt altogether" }}
  ),
  false
);
console.log("OK");
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        self.assertIn("OK", proc.stdout)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright required for browser E2E tests")
class TestReplyTimeoutReconcileUI(_HermeticE2EServerMixin, unittest.TestCase):
    """Playwright Dark + Light E2E tests for timed-out optimistic bubble reconciliation."""

    def setUp(self):
        super().setUp()
        # Promote the seeded thread to role="alpha" so the Direct Message Guard
        # (read-only Beta/Pup lock) does not keep #replyInput disabled.
        meta_path = pathlib.Path(self.runs_dir) / "smoke-beta-1.meta.json"
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["role"] = "alpha"
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            _server._invalidate_sessions_cache()

    def _run_timeout_reconcile_flow(self, *, light_theme: bool):
        page_errors = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(viewport={"width": 1366, "height": 900})
                if light_theme:
                    context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                page = context.new_page()
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.route(
                    "**/api/events",
                    lambda r: r.fulfill(
                        status=200,
                        headers={"Content-Type": "text/event-stream"},
                        body=": connected\n\n",
                    ),
                )
                page.route(
                    "**/api/sessions/*/stream*",
                    lambda r: r.fulfill(
                        status=200,
                        headers={"Content-Type": "text/event-stream"},
                        body=": connected\n\n",
                    ),
                )
                page.goto(self.base_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_function(
                    "() => { const inp = document.getElementById('replyInput'); return Boolean(inp && !inp.disabled); }",
                    timeout=15000,
                )

                # Tighten write timeout so we don't wait 15 real seconds.
                page.evaluate("window.WolfeDenAsyncUX.setDefaultTimeouts({ writeMs: 300 });")

                echo_ready = {"ready": False}
                bannered_text = "[Pulse: 24m to lock | drift: 2 commits]\n\n[Project Inbox: 1 unread memo]\n\nVerify timeout auto-clear"

                def _route_reply(route):
                    # Delay longer than the 300ms write timeout so client hits timedOut=true.
                    try:
                        page.wait_for_timeout(600)
                        route.fulfill(
                            status=202,
                            content_type="application/json",
                            body=json.dumps({"ok": True, "dispatch_pending": True}),
                        )
                    except Exception:
                        pass

                def _route_session_detail(route):
                    resp = route.fetch()
                    data = resp.json()
                    if echo_ready["ready"]:
                        base_total = int(data.get("total") or 0)
                        items = list(data.get("items") or [])
                        items.append({"kind": "user", "text": bannered_text, "ts": "2026-12-23T02:20:00Z"})
                        items.append({"kind": "assistant", "text": "Got it!", "ts": "2026-12-23T02:20:01Z"})
                        data["items"] = items
                        data["total"] = base_total + 2
                    route.fulfill(
                        status=resp.status,
                        content_type="application/json",
                        body=json.dumps(data),
                    )

                page.route("**/api/sessions/*/reply", _route_reply)
                page.route("**/api/sessions/*", lambda r: (
                    _route_session_detail(r) if r.request.method == "GET" and "/reply" not in r.request.url and "/events" not in r.request.url and "/stream" not in r.request.url and "/artifacts" not in r.request.url and "/checkpoints" not in r.request.url else r.continue_()
                ))

                page.fill("#replyInput", "Verify timeout auto-clear")
                page.click("#replySend")

                # 1) Confirm red Timed out optimistic bubble + #replyError appear while echo not yet present.
                opt_bubble = page.locator('.msg-optimistic[data-optimistic-status="timeout"]')
                opt_bubble.wait_for(state="visible", timeout=5000)
                page.wait_for_selector("#replyError.show", timeout=3000)

                # 2) Server now echoes the banner-prefixed user message + assistant reply on the next periodic poll.
                echo_ready["ready"] = True

                # 3) Timed-out optimistic bubble MUST disappear and #replyError MUST clear!
                opt_bubble.wait_for(state="detached", timeout=8000)
                self.assertEqual(page.locator(".msg-optimistic").count(), 0)
                is_err_shown = page.evaluate(
                    "document.getElementById('replyError').classList.contains('show')"
                )
                self.assertFalse(is_err_shown, "#replyError stayed visible after timeout bubble reconciled")

                # 4) Self-heal test: if server ALREADY echoes the message before timeout completes,
                #    the immediate pollActive(false) self-heals with NO timeout bubble or error banner.
                bannered_text_2 = "[Pulse: 23m to lock]\n\nSelf-heal slow send"

                def _route_session_detail_2(route):
                    resp = route.fetch()
                    data = resp.json()
                    base_total = int(data.get("total") or 0)
                    items = list(data.get("items") or [])
                    items.append({"kind": "user", "text": bannered_text, "ts": "2026-12-23T02:20:00Z"})
                    items.append({"kind": "assistant", "text": "Got it!", "ts": "2026-12-23T02:20:01Z"})
                    items.append({"kind": "user", "text": bannered_text_2, "ts": "2026-12-23T02:20:05Z"})
                    data["items"] = items
                    data["total"] = base_total + 3
                    route.fulfill(
                        status=resp.status,
                        content_type="application/json",
                        body=json.dumps(data),
                    )

                page.unroute("**/api/sessions/*")
                page.route("**/api/sessions/*", lambda r: (
                    _route_session_detail_2(r) if r.request.method == "GET" and "/reply" not in r.request.url and "/events" not in r.request.url and "/stream" not in r.request.url and "/artifacts" not in r.request.url and "/checkpoints" not in r.request.url else r.continue_()
                ))

                page.fill("#replyInput", "Self-heal slow send")
                page.click("#replySend")
                # Wait for sendReply to finish (replySend aria-busy clears).
                page.wait_for_function(
                    "() => document.getElementById('replySend').getAttribute('aria-busy') !== 'true'",
                    timeout=5000,
                )
                self.assertEqual(page.locator('.msg-optimistic[data-optimistic-status="timeout"]').count(), 0)
                self.assertFalse(
                    page.evaluate("document.getElementById('replyError').classList.contains('show')"),
                    "#replyError should not show when immediate timeout poll self-heals",
                )
            finally:
                try:
                    page.unroute_all(behavior="ignoreErrors")
                except Exception:
                    pass
                browser.close()
        self.assertEqual(page_errors, [], f"Unexpected pageerror(s): {page_errors}")

    def test_timeout_bubble_reconciles_and_self_heals_dark(self):
        self._run_timeout_reconcile_flow(light_theme=False)

    def test_timeout_bubble_reconciles_and_self_heals_light(self):
        self._run_timeout_reconcile_flow(light_theme=True)


if __name__ == "__main__":
    unittest.main()
