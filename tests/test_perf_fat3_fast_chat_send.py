"""Hermetic backend, Node unit, and Playwright Dark/Light tests for P0 wp-fat.3.

Verifies:
1. Server-side ``(session_id, client_msg_id)`` 120s idempotency cache on
   ``POST /api/sessions/<id>/reply``:
   - Sequential duplicate retry returns cached ``202`` with ``deduplicated: True``
     without re-dispatching.
   - Concurrent in-flight duplicate coalesces on the in-flight waiter and returns
     ``202`` with ``deduplicated: True`` with a single dispatch.
   - 4xx/5xx outcomes are never cached (subsequent retries with the same
     ``client_msg_id`` execute fresh).
   - TTL expiry (>120s) expires cached entries cleanly.
2. Fast ``< 150 ms`` p95 enqueue path & off-HTTP-thread heavy work:
   - Multi-MB ``.events.jsonl`` transcript is NOT parsed on reply preflight
     (``_load_session_meta_light`` reads ``.meta.json`` + bounded tail only).
   - Slow Git checkpoint (500ms) runs off the HTTP thread after ``202`` and emits
     ``reply_stage: checkpoint_done``.
   - Slow ``@mention`` consult (500ms) runs off the HTTP thread after ``202``
     (``mentions_pending: True``) and emits ``reply_stage: mentions_done``.
   - Slow dispatch/cold spawn (500ms) returns optimistic ``202`` with
     ``dispatch_pending: True`` within the inline budget and emits SSE stage events.
   - Stale/cached-only spend-guard, execution route, Claude CLI auth, and Pulse
     banner preflight are used on the hot reply path.
3. Frontend ``node --check`` + pure ``computeComposerActionState`` unit checks.
4. Headless Chromium Playwright E2E (Dark + Light themes):
   - Instant (<100ms, synchronous before await) optimistic "Sending…" bubble with
     spinner, immediate composer clear, locked ``Sending…`` button (``aria-busy``),
     and zero double-POST / zero double-queue on rapid double-Enter and double-click.
   - Error -> Retry reuses the exact same ``client_msg_id`` and recovers cleanly.
   - Error -> Restore to input restores the draft text and clears the failed bubble.
   - Zero ``pageerror`` / console errors in Dark and Light themes.
"""

import json
import pathlib
import re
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

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

INDEX_HTML = WOLFEDEN_DIR / "index.html"


def _write_harness_run(runs_dir: pathlib.Path, run_id: str, cwd: str, *, extra_meta=None, transcript_bytes: int = 0):
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": run_id,
        "label": "Rowan · Perf Test",
        "role": "beta",
        "model": "claude-opus",
        "cwd": cwd,
        "status": "done",
        "compaction_count": 0,
        "session_id": "sid-" + run_id,
    }
    if extra_meta:
        meta.update(extra_meta)
    (runs_dir / f"{run_id}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    ev_path = runs_dir / f"{run_id}.events.jsonl"
    if transcript_bytes > 0:
        line = json.dumps({
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "x" * 1024}]},
        }) + "\n"
        reps = max(1, transcript_bytes // len(line))
        ev_path.write_text(line * reps, encoding="utf-8")
    else:
        ev_path.write_text("", encoding="utf-8")


class _FakeReplyHandler:
    """Minimal stand-in binding WolfeDenHandler._post_reply without sockets."""

    def __init__(self, caller=None):
        self.responses = []
        self._caller = caller or {"kind": "human", "tier": "human", "project_id": "", "thread_id": ""}
        self.headers = {}

    def _require_valid_caller(self):
        return self._caller

    def _require_authenticated_caller(self, drain_body=False):
        return self._caller

    def _json(self, status, body):
        self.responses.append((status, body))

    def _trigger_alpha_mentions_detailed(self, *args, **kwargs):
        return {"consulted": [], "council_ids": [], "live_threads": []}

    _post_reply = _server.WolfeDenHandler._post_reply


class _FakeWarmPool:
    def __init__(self, *, send_delay_s=0.0):
        self.sends = []
        self.send_delay_s = send_delay_s
        self._busy = set()
        self._lock = threading.Lock()

    def is_warm(self, sid):
        return True

    def is_busy(self, sid):
        with self._lock:
            return sid in self._busy

    def info(self, sid):
        return {"warm": True, "busy": self.is_busy(sid), "turns": len(self.sends)}

    def stop(self, sid):
        with self._lock:
            self._busy.discard(sid)

    def send_message(self, **kwargs):
        if self.send_delay_s > 0:
            time.sleep(self.send_delay_s)
        with self._lock:
            self.sends.append(kwargs)


class TestFat3ReplyBackendIdempotencyAndLatency(unittest.TestCase):
    """Hermetic backend tests for wp-fat.3 idempotency, <150ms latency, and bg offload."""

    def setUp(self):
        _server._reset_reply_idempotency_cache()
        with _server._DISPATCHING_LOCK:
            _server._DISPATCHING_SESSIONS.clear()

    def tearDown(self):
        _server._reset_reply_idempotency_cache()
        with _server._DISPATCHING_LOCK:
            _server._DISPATCHING_SESSIONS.clear()

    def _common_patches(self, runs_dir, cfg_path, warm_pool, *, checkpoint_fn=None):
        cfg_path.write_text(json.dumps({"warm_sessions_enabled": True, "auto_rotate_enabled": False}), encoding="utf-8")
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
        patches = [
            mock.patch.object(_server, "RUNS_DIR", runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", ()),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path),
            mock.patch.object(_server, "_WARM_POOL", warm_pool),
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_server, "_compute_spend_guard", return_value={"effective_low_spend": False, "failover_policy": {}}),
            mock.patch.object(_providers, "resolve_execution_route", return_value=route_ok),
            mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True, "authenticated": True}),
            mock.patch.object(_server, "_get_pulse_status_for_banner", return_value=None),
            mock.patch.object(_server, "_invalidate_sessions_cache", lambda **kw: None),
        ]
        if checkpoint_fn is not None:
            patches.append(mock.patch.object(_server, "_capture_turn_checkpoint_safe", side_effect=checkpoint_fn))
        else:
            patches.append(mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None))
        return patches

    def test_idempotency_sequential_concurrent_error_and_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            _write_harness_run(runs_dir, "idem-1", tmp)
            warm_pool = _FakeWarmPool(send_delay_s=0.04)

            patches = self._common_patches(runs_dir, cfg_path, warm_pool)
            for p in patches:
                p.start()
            try:
                # 1. Concurrent in-flight duplicate coalesces -> single dispatch
                h1 = _FakeReplyHandler()
                h2 = _FakeReplyHandler()
                t1 = threading.Thread(target=h1._post_reply, args=("harness:idem-1", {"message": "Hi", "client_msg_id": "dup-conc"}))
                t2 = threading.Thread(target=h2._post_reply, args=("harness:idem-1", {"message": "Hi", "client_msg_id": "dup-conc"}))
                t1.start()
                time.sleep(0.01)
                t2.start()
                t1.join(timeout=5)
                t2.join(timeout=5)

                self.assertEqual(len(warm_pool.sends), 1, "Concurrent duplicate client_msg_id must dispatch exactly once")
                self.assertEqual(h1.responses[-1][0], 202)
                self.assertEqual(h2.responses[-1][0], 202)
                dedup_flags = [bool(h1.responses[-1][1].get("deduplicated")), bool(h2.responses[-1][1].get("deduplicated"))]
                self.assertEqual(dedup_flags.count(True), 1, f"Exactly one concurrent caller should see deduplicated=True, got {dedup_flags}")

                # 2. Sequential duplicate replay -> cached 202 with deduplicated=True, still 1 dispatch
                h3 = _FakeReplyHandler()
                h3._post_reply("harness:idem-1", {"message": "Hi", "client_msg_id": "dup-conc"})
                self.assertEqual(h3.responses[-1][0], 202)
                self.assertTrue(h3.responses[-1][1].get("deduplicated"))
                self.assertEqual(h3.responses[-1][1].get("client_msg_id"), "dup-conc")
                self.assertEqual(len(warm_pool.sends), 1)

                # 3. Different client_msg_id executes fresh -> 2nd dispatch
                h4 = _FakeReplyHandler()
                h4._post_reply("harness:idem-1", {"message": "Second", "client_msg_id": "fresh-2"})
                self.assertEqual(h4.responses[-1][0], 202)
                self.assertFalse(bool(h4.responses[-1][1].get("deduplicated")))
                self.assertEqual(len(warm_pool.sends), 2)

                # 4. 4xx error is NEVER cached -> subsequent retry with same client_msg_id succeeds
                warm_pool._busy.add("harness:idem-1")
                h_err = _FakeReplyHandler()
                h_err._post_reply("harness:idem-1", {"message": "Retry me", "client_msg_id": "err-then-ok"})
                # warm_pool.send_message doesn't check _busy, so simulate 409 via RuntimeError
                warm_pool._busy.discard("harness:idem-1")
                with mock.patch.object(warm_pool, "send_message", side_effect=RuntimeError("Session busy")):
                    h_409 = _FakeReplyHandler()
                    h_409._post_reply("harness:idem-1", {"message": "Retry me", "client_msg_id": "err-409"})
                    self.assertEqual(h_409.responses[-1][0], 409)
                h_retry = _FakeReplyHandler()
                h_retry._post_reply("harness:idem-1", {"message": "Retry me", "client_msg_id": "err-409"})
                self.assertEqual(h_retry.responses[-1][0], 202)
                self.assertFalse(bool(h_retry.responses[-1][1].get("deduplicated")))

                # 5. TTL expiry (>120s) expires cached entry so retry dispatches again
                with _server._REPLY_IDEMPOTENCY_LOCK:
                    entry = _server._REPLY_IDEMPOTENCY_CACHE[("harness:idem-1", "dup-conc")]
                    entry["ts"] -= (_server._REPLY_IDEMPOTENCY_TTL_S + 5.0)
                before_sends = len(warm_pool.sends)
                h_exp = _FakeReplyHandler()
                h_exp._post_reply("harness:idem-1", {"message": "Hi", "client_msg_id": "dup-conc"})
                self.assertEqual(h_exp.responses[-1][0], 202)
                self.assertFalse(bool(h_exp.responses[-1][1].get("deduplicated")))
                self.assertEqual(len(warm_pool.sends), before_sends + 1)
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_fast_reply_under_150ms_with_large_transcript_and_slow_bg_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            # Write a 4 MB events transcript to prove _post_reply never parses full JSONL
            _write_harness_run(runs_dir, "fast-1", tmp, transcript_bytes=4 * 1024 * 1024)
            warm_pool = _FakeWarmPool()

            ckpt_started = threading.Event()
            ckpt_done = threading.Event()

            def slow_checkpoint(sid, cwd, prompt_preview=""):
                ckpt_started.set()
                time.sleep(0.35)
                ckpt_done.set()
                return None

            sse_events = []
            orig_publish = _server._SIDEBAR_SSE_HUB.publish

            def capture_publish(event_type, data=None):
                sse_events.append((event_type, data))
                return orig_publish(event_type, data)

            patches = self._common_patches(runs_dir, cfg_path, warm_pool, checkpoint_fn=slow_checkpoint) + [
                mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", side_effect=capture_publish),
            ]
            for p in patches:
                p.start()
            try:
                latencies_ms = []
                for i in range(10):
                    h = _FakeReplyHandler()
                    t0 = time.perf_counter()
                    h._post_reply("harness:fast-1", {"message": f"Ping {i}", "client_msg_id": f"fast-msg-{i}"})
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    latencies_ms.append(elapsed_ms)
                    self.assertEqual(h.responses[-1][0], 202)

                latencies_ms.sort()
                p95_ms = latencies_ms[int(len(latencies_ms) * 0.95) - 1]
                self.assertLess(
                    p95_ms,
                    150.0,
                    f"POST /reply p95 must be <150ms even with 4MB JSONL & 350ms checkpoint, got {p95_ms:.1f}ms ({latencies_ms})",
                )
                self.assertTrue(ckpt_started.wait(timeout=1.5), "Background checkpoint must start off the HTTP thread")
                self.assertTrue(ckpt_done.wait(timeout=2.0), "Background checkpoint must complete cleanly")
                stages = [d.get("stage") for ev, d in sse_events if ev == "reply_stage" and isinstance(d, dict)]
                self.assertIn("accepted", stages)
                self.assertIn("dispatched", stages)
                self.assertIn("checkpoint_done", stages)
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_slow_dispatch_and_slow_mentions_return_fast_optimistic_202(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            _write_harness_run(runs_dir, "slow-1", tmp)
            # Simulate slow 450ms dispatch (e.g. cold CLI spawn)
            warm_pool = _FakeWarmPool(send_delay_s=0.45)

            sse_events = []
            orig_publish = _server._SIDEBAR_SSE_HUB.publish

            def capture_publish(event_type, data=None):
                sse_events.append((event_type, data))
                return orig_publish(event_type, data)

            patches = self._common_patches(runs_dir, cfg_path, warm_pool) + [
                mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", side_effect=capture_publish),
            ]
            for p in patches:
                p.start()
            try:
                h = _FakeReplyHandler()
                t0 = time.perf_counter()
                h._post_reply("harness:slow-1", {"message": "Slow cold spawn", "client_msg_id": "slow-spawn-1"})
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                status, body = h.responses[-1]
                self.assertEqual(status, 202)
                self.assertTrue(body.get("dispatch_pending"), f"Expected dispatch_pending=True, got {body}")
                self.assertEqual(body.get("run_id"), "slow-1")
                self.assertEqual(body.get("id"), "harness:slow-1")
                self.assertLess(elapsed_ms, 260.0, f"Optimistic 202 must not block on 450ms spawn, took {elapsed_ms:.1f}ms")

                # Wait for background dispatch to finish AND release _DISPATCHING_SESSIONS
                deadline = time.time() + 2.0
                while time.time() < deadline:
                    with _server._DISPATCHING_LOCK:
                        still_disp = "harness:slow-1" in _server._DISPATCHING_SESSIONS
                    if len(warm_pool.sends) >= 1 and not still_disp:
                        break
                    time.sleep(0.02)
                self.assertEqual(len(warm_pool.sends), 1)

                # Confirm durable meta was marked running during optimistic dispatch_pending
                meta_after = json.loads((runs_dir / "slow-1.meta.json").read_text(encoding="utf-8"))
                self.assertEqual(meta_after.get("status"), "running")

                # Slow @mention consult off HTTP thread when dispatch itself is fast
                _write_harness_run(runs_dir, "slow-2", tmp)
                warm_pool.send_delay_s = 0.0
                mention_done = threading.Event()

                class _SlowMentionHandler(_FakeReplyHandler):
                    def _trigger_alpha_mentions_detailed(self, *args, **kwargs):
                        time.sleep(0.35)
                        mention_done.set()
                        return {"consulted": ["torin"], "council_ids": ["c-1"], "live_threads": []}

                with mock.patch.object(_server._council, "extract_alpha_mentions", return_value=["torin"]):
                    hm = _SlowMentionHandler()
                    t1 = time.perf_counter()
                    hm._post_reply("harness:slow-2", {"message": "Hey @torin check this", "client_msg_id": "slow-mention-1"})
                    m_ms = (time.perf_counter() - t1) * 1000.0
                    m_status, m_body = hm.responses[-1]
                    self.assertEqual(m_status, 202)
                    self.assertTrue(m_body.get("mentions_pending"), f"Expected mentions_pending=True, got {m_body}")
                    self.assertLess(m_ms, 260.0, f"Slow mention consult must not block 202, took {m_ms:.1f}ms")
                    self.assertTrue(mention_done.wait(timeout=2.0), "Background mention consult must finish")
                stages = [d.get("stage") for ev, d in sse_events if ev == "reply_stage" and isinstance(d, dict)]
                self.assertIn("mentions_done", stages)
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_preflight_calls_use_stale_cached_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            _write_harness_run(runs_dir, "flags-1", tmp)
            warm_pool = _FakeWarmPool()
            warm_pool.is_warm = lambda sid: False  # force Claude auth preflight path

            seen = {"spend_stale": None, "route_stale": None, "auth_stale": None, "pulse_cached": None}

            def fake_spend(*, cfg=None, allow_stale=False):
                seen["spend_stale"] = allow_stale
                return {"effective_low_spend": False, "failover_policy": {}}

            def fake_route(model, routing_policy=None, allow_stale=False):
                seen["route_stale"] = allow_stale
                return {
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

            def fake_auth(*, force=False, allow_stale=False, srv=None):
                seen["auth_stale"] = allow_stale
                return {"ok": True, "authenticated": True}

            def fake_pulse(*, cached_only=False):
                seen["pulse_cached"] = cached_only
                return None

            patches = self._common_patches(runs_dir, cfg_path, warm_pool) + [
                mock.patch.object(_server, "_compute_spend_guard", side_effect=fake_spend),
                mock.patch.object(_providers, "resolve_execution_route", side_effect=fake_route),
                mock.patch.object(_session_ops, "check_claude_cli_auth", side_effect=fake_auth),
                mock.patch.object(_server, "_get_pulse_status_for_banner", side_effect=fake_pulse),
            ]
            for p in patches:
                p.start()
            try:
                h = _FakeReplyHandler()
                h._post_reply("harness:flags-1", {"message": "Check stale flags", "client_msg_id": "flags-1"})
                self.assertEqual(h.responses[-1][0], 202)
                self.assertTrue(seen["spend_stale"], "spend_guard must use allow_stale=True on /reply")
                self.assertTrue(seen["route_stale"], "resolve_execution_route must use allow_stale=True on /reply")
                self.assertTrue(seen["auth_stale"], "check_claude_cli_auth must use allow_stale=True on /reply")
                self.assertTrue(seen["pulse_cached"], "_get_pulse_status_for_banner must use cached_only=True on /reply")
            finally:
                for p in reversed(patches):
                    p.stop()


class TestFat3FrontendStaticAndUnit(unittest.TestCase):
    """Verify inline script syntax and computeComposerActionState in-flight state."""

    def test_index_html_inline_scripts_pass_node_check_and_composer_state_machine(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")
        html = INDEX_HTML.read_text(encoding="utf-8")

        # 1. Every inline <script> passes node --check
        scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", html, flags=re.IGNORECASE)
        self.assertGreater(len(scripts), 0)
        for idx, body in enumerate(scripts):
            if not body.strip():
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
                tf.write(body)
                tmp_path = pathlib.Path(tf.name)
            try:
                proc = subprocess.run([node_bin, "--check", str(tmp_path)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"node --check failed on script[{idx}]: {proc.stderr}")
            finally:
                tmp_path.unlink(missing_ok=True)

        # 2. Extract computeComposerActionState and assert sending/queue transitions
        start = html.find("function computeComposerActionState(opts)")
        self.assertNotEqual(start, -1)
        brace = html.find("{", start)
        depth = 0
        end = -1
        for pos in range(brace, len(html)):
            if html[pos] == "{":
                depth += 1
            elif html[pos] == "}":
                depth -= 1
                if depth == 0:
                    end = pos + 1
                    break
        self.assertNotEqual(end, -1)
        fn_src = html[start:end]

        test_js = f"""
const assert = require("assert");
{fn_src}

const idle = computeComposerActionState({{ isStreaming: false, isSending: false, canStop: false, canReply: true, hasDraft: true }});
assert.strictEqual(idle.mode, "send");
assert.strictEqual(idle.isSending, false);

const sendingNoDraft = computeComposerActionState({{ isStreaming: false, isSending: true, canStop: false, canReply: true, hasDraft: false }});
assert.strictEqual(sendingNoDraft.mode, "sending");
assert.strictEqual(sendingNoDraft.isSending, true);
assert.strictEqual(sendingNoDraft.isQueueMode, false);
assert.ok(sendingNoDraft.sendLabel.includes("Sending"));

const sendingWithNewDraft = computeComposerActionState({{ isStreaming: false, isSending: true, canStop: false, canReply: true, hasDraft: true }});
assert.strictEqual(sendingWithNewDraft.mode, "queue");
assert.strictEqual(sendingWithNewDraft.isSending, false);
assert.strictEqual(sendingWithNewDraft.isQueueMode, true);
assert.strictEqual(sendingWithNewDraft.sendLabel, "Queue");
console.log("OK");
"""
        proc = subprocess.run([node_bin, "-e", test_js], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Node unit check failed: {proc.stderr}")


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestFat3PlaywrightOptimisticComposer(_HermeticE2EServerMixin, unittest.TestCase):
    """End-to-end Chromium tests for optimistic bubbles, zero double-queue, Retry & Restore."""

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

    def _run_theme(self, theme: str):
        page_errors = []
        console_errors = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            if theme == "light":
                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )

            page.route(
                "**/api/events",
                lambda route: route.fulfill(
                    status=200,
                    headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
                    body=": connected\n\n",
                ),
            )

            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function(
                "() => { const inp = document.getElementById('replyInput'); return Boolean(inp && !inp.disabled); }",
                timeout=15000,
            )

            # ---------------------------------------------------------------
            # 1. Rapid double-Enter & double-click -> instant optimistic bubble,
            #    locked Sending… spinner, EXACTLY 1 POST, ZERO queued duplicates
            # ---------------------------------------------------------------
            received_bodies = []

            def handle_reply_slow_ok(route):
                body = route.request.post_data_json or {}
                received_bodies.append(body)
                page.wait_for_timeout(300)
                route.fulfill(
                    status=202,
                    content_type="application/json",
                    body=json.dumps({
                        "ok": True,
                        "warm": True,
                        "client_msg_id": body.get("client_msg_id"),
                    }),
                )

            page.route("**/api/sessions/*/reply", handle_reply_slow_ok)
            page.fill("#replyInput", "Ship fast chat send")

            # Press Enter twice rapidly + click Send immediately
            immediate = page.evaluate(
                """() => {
                  const inp = document.getElementById('replyInput');
                  const btn = document.getElementById('replySend');
                  const t0 = performance.now();
                  inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
                  const dt = performance.now() - t0;
                  const optBubble = document.querySelector('.msg-user.msg-optimistic[data-optimistic-status="sending"]');
                  const hasSpinner = Boolean(optBubble && optBubble.querySelector('.wd-spinner'));
                  const inputCleared = inp.value === '';
                  const btnBusy = btn.getAttribute('aria-busy') === 'true' && btn.disabled === true && btn.classList.contains('is-sending');
                  // Rapid duplicate Enter & click right after submit
                  inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
                  btn.click();
                  const queuedCount = document.querySelectorAll('#queuedMessagesBar .queued-item').length;
                  return { dt, hasBubble: Boolean(optBubble), hasSpinner, inputCleared, btnBusy, queuedCount };
                }"""
            )
            self.assertTrue(immediate["hasBubble"], f"[{theme}] Optimistic 'sending' bubble must render immediately")
            self.assertTrue(immediate["hasSpinner"], f"[{theme}] Optimistic bubble must include spinner")
            self.assertTrue(immediate["inputCleared"], f"[{theme}] Composer input must clear before await")
            self.assertTrue(immediate["btnBusy"], f"[{theme}] Send button must lock into Sending… aria-busy state")
            self.assertEqual(immediate["queuedCount"], 0, f"[{theme}] Rapid double-Enter/click must NOT double-queue")
            self.assertLess(immediate["dt"], 100.0, f"[{theme}] Optimistic render took too long: {immediate['dt']}ms")

            page.wait_for_function(
                "() => document.getElementById('replySend').getAttribute('aria-busy') !== 'true'",
                timeout=5000,
            )
            self.assertEqual(len(received_bodies), 1, f"[{theme}] Rapid double-Enter/click must send exactly 1 POST")
            self.assertTrue(received_bodies[0].get("client_msg_id"), f"[{theme}] POST payload must include client_msg_id")
            self.assertEqual(page.locator("#queuedMessagesBar .queued-item").count(), 0)
            page.unroute("**/api/sessions/*/reply")

            # ---------------------------------------------------------------
            # 2. Failed POST -> failed bubble + Retry reuses EXACT client_msg_id
            # ---------------------------------------------------------------
            retry_bodies = []

            def handle_fail_then_succeed(route):
                body = route.request.post_data_json or {}
                retry_bodies.append(body)
                if len(retry_bodies) == 1:
                    route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({"ok": False, "error": "Temporary worker error"}),
                    )
                else:
                    route.fulfill(
                        status=202,
                        content_type="application/json",
                        body=json.dumps({"ok": True, "warm": True, "client_msg_id": body.get("client_msg_id")}),
                    )

            page.route("**/api/sessions/*/reply", handle_fail_then_succeed)
            page.fill("#replyInput", "Retry idempotently please")
            page.press("#replyInput", "Enter")
            page.wait_for_selector('.msg-user.msg-optimistic[data-optimistic-status="failed"] [data-opt-retry]', timeout=5000)

            # Click Retry and verify identical client_msg_id
            page.click('.msg-user.msg-optimistic[data-optimistic-status="failed"] [data-opt-retry]')
            page.wait_for_function(
                "() => !document.querySelector('.msg-user.msg-optimistic[data-optimistic-status=\"failed\"]')",
                timeout=5000,
            )
            self.assertEqual(len(retry_bodies), 2, f"[{theme}] Retry must issue second POST")
            self.assertEqual(
                retry_bodies[0].get("client_msg_id"),
                retry_bodies[1].get("client_msg_id"),
                f"[{theme}] Retry MUST reuse exact same client_msg_id for server idempotency",
            )
            page.unroute("**/api/sessions/*/reply")

            # ---------------------------------------------------------------
            # 3. Failed POST -> Restore to input restores exact draft text
            # ---------------------------------------------------------------
            page.route(
                "**/api/sessions/*/reply",
                lambda route: route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"ok": False, "error": "Simulated outage"}),
                ),
            )
            draft_text = "Restore this draft safely!"
            page.fill("#replyInput", draft_text)
            page.press("#replyInput", "Enter")
            page.wait_for_selector('.msg-user.msg-optimistic[data-optimistic-status="failed"] [data-opt-restore]', timeout=5000)
            page.click('.msg-user.msg-optimistic[data-optimistic-status="failed"] [data-opt-restore]')
            restored_val = page.input_value("#replyInput")
            self.assertEqual(restored_val, draft_text, f"[{theme}] Restore to input must put original text back")
            self.assertEqual(
                page.locator('.msg-user.msg-optimistic[data-optimistic-status="failed"]').count(),
                0,
                f"[{theme}] Restore to input must remove the failed optimistic bubble",
            )
            page.unroute("**/api/sessions/*/reply")

            browser.close()

        self.assertEqual(page_errors, [], f"[{theme}] Unexpected pageerror(s): {page_errors}")
        self.assertEqual(console_errors, [], f"[{theme}] Unexpected console error(s): {console_errors}")

    def test_optimistic_composer_dark_theme(self):
        self._run_theme("dark")

    def test_optimistic_composer_light_theme(self):
        self._run_theme("light")

    def test_live_http_reply_202_and_idempotent_dedup(self):
        """Real HTTP POST /api/sessions/<id>/reply over ephemeral localhost socket."""
        import urllib.request

        _server._reset_reply_idempotency_cache()
        warm_pool = _FakeWarmPool()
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
        patches = [
            mock.patch.object(_server, "_WARM_POOL", warm_pool),
            mock.patch.object(_providers, "resolve_execution_route", return_value=route_ok),
            mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True, "authenticated": True}),
            mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None),
        ]
        for p in patches:
            p.start()
        try:
            url = f"{self.base_url}/api/sessions/harness%3Asmoke-beta-1/reply"
            payload = json.dumps({"message": "Hello over real HTTP", "client_msg_id": "http-idem-1"}).encode("utf-8")
            hdrs = {
                "Content-Type": "application/json",
                _server.HUMAN_SESSION_HEADER: _server.get_human_session_token(),
            }

            t0 = time.perf_counter()
            req1 = urllib.request.Request(url, data=payload, headers=hdrs, method="POST")
            with urllib.request.urlopen(req1, timeout=5) as resp1:
                dt1_ms = (time.perf_counter() - t0) * 1000.0
                body1 = json.loads(resp1.read().decode("utf-8"))
                self.assertEqual(resp1.status, 202)
            self.assertFalse(bool(body1.get("deduplicated")))
            self.assertEqual(body1.get("client_msg_id"), "http-idem-1")
            self.assertLess(dt1_ms, 150.0, f"Live HTTP POST /reply took {dt1_ms:.1f}ms (>150ms)")

            req2 = urllib.request.Request(url, data=payload, headers=hdrs, method="POST")
            with urllib.request.urlopen(req2, timeout=5) as resp2:
                body2 = json.loads(resp2.read().decode("utf-8"))
                self.assertEqual(resp2.status, 202)
            self.assertTrue(body2.get("deduplicated"))
            self.assertEqual(len(warm_pool.sends), 1)
        finally:
            for p in reversed(patches):
                p.stop()
            _server._reset_reply_idempotency_cache()


if __name__ == "__main__":
    unittest.main()
