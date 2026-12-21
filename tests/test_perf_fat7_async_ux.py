"""Hermetic unit + Playwright Dark/Light regression tests for wp-fat.7 Async UX & Polling.

Covers:
1. Unit tests of ``packages/wolfeden/js/async-ux.js`` primitives via Node.js
   (``apiFetchJson``, ``withButtonBusy``, ``createMonotonicLoader``,
   ``createSingleFlightPoller``).
2. Static contracts & ``node --check`` syntax checks across ``async-ux.js``,
   ``memory-skills.js``, ``recall-modal.js``, ``visual-inbox.js``, and inline
   ``<script>`` blocks of ``packages/wolfeden/index.html``.
3. Headless Chromium Playwright tests (Dark + Light themes) verifying:
   - Rapid double-clicking Archive, Global Approvals, and Pulse Skip fires
     exactly 1 POST with ``aria-busy="true"`` and clean restore (plus visible
     error toast on failure).
   - Rapid Bead Show A -> B -> A and Usage window switches never clobber
     fresher data with a slower stale response.
   - Slow/hung endpoints trigger a visible Timeout + Retry banner while keeping
     stale data intact, and clicking Retry recovers cleanly.
   - Staged progress banner transitions cleanly (Accepted -> Running -> Complete).
   - ``state.pollTimer`` pauses under ``document.hidden``, does not double-call
     ``fetchProjects``, does not poll ``_fetchCockpitHealth`` off the Tasks
     view, and passes ``?include_archived=0`` when archived threads are hidden.
   - Zero ``pageerror`` and zero console errors in both Dark and Light themes.
"""

import json
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox

install_test_sandbox()

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)


INDEX_HTML = WOLFEDEN_DIR / "index.html"
JS_DIR = WOLFEDEN_DIR / "js"

LIGHT_THEME_INIT_SCRIPT = (
    "document.addEventListener('DOMContentLoaded', () => {"
    " document.documentElement.setAttribute('data-theme', 'light');"
    " document.documentElement.classList.add('theme-light');"
    " if (document.body) document.body.classList.add('theme-light', 'light');"
    "});"
)

SYNTHETIC_BEADS = [
    {
        "id": "fat7-epic-1",
        "title": "Initiative: Async UX Test",
        "issue_type": "epic",
        "status": "in_progress",
        "priority": 1,
    },
    {
        "id": "fat7-bead-a",
        "title": "Bead Alpha",
        "issue_type": "task",
        "status": "in_progress",
        "priority": 1,
        "parent": "fat7-epic-1",
    },
    {
        "id": "fat7-bead-b",
        "title": "Bead Beta",
        "issue_type": "task",
        "status": "open",
        "priority": 2,
        "parent": "fat7-epic-1",
    },
]


class TestAsyncUxUnitPrimitives(unittest.TestCase):
    """Run deterministic Node.js unit tests against packages/wolfeden/js/async-ux.js."""

    def test_async_ux_node_primitives(self):
        script = r"""
const assert = require("assert");
const ux = require(process.argv[2]);

(async () => {
  // 1. apiFetchJson: 200 JSON, 204 empty, 500 JSON, invalid JSON, timeout, caller abort
  const okRes = await ux.apiFetchJson("/api/ok", {
    fetchImpl: async () => ({ ok: true, status: 200, text: async () => JSON.stringify({ hello: "world" }) }),
  });
  assert.strictEqual(okRes.ok, true);
  assert.strictEqual(okRes.data.hello, "world");

  const empty204 = await ux.apiFetchJson("/api/empty", {
    fetchImpl: async () => ({ ok: true, status: 204, text: async () => "" }),
  });
  assert.strictEqual(empty204.ok, true);
  assert.deepStrictEqual(empty204.data, {});

  const err500 = await ux.apiFetchJson("/api/fail", {
    fetchImpl: async () => ({ ok: false, status: 500, text: async () => JSON.stringify({ error: "boom" }) }),
  });
  assert.strictEqual(err500.ok, false);
  assert.strictEqual(err500.status, 500);
  assert.strictEqual(err500.errorKind, "http");
  assert.strictEqual(err500.error, "boom");

  const badJson = await ux.apiFetchJson("/api/bad", {
    fetchImpl: async () => ({ ok: true, status: 200, text: async () => "{not-json" }),
  });
  assert.strictEqual(badJson.ok, false);
  assert.strictEqual(badJson.errorKind, "parse");

  const timedOut = await ux.apiFetchJson("/api/slow", {
    fetchImpl: (_u, init) => new Promise((_res, rej) => {
      init.signal.addEventListener("abort", () => {
        const e = new Error("Aborted");
        e.name = "AbortError";
        rej(e);
      });
    }),
  }, 40);
  assert.strictEqual(timedOut.ok, false);
  assert.strictEqual(timedOut.timedOut, true);
  assert.strictEqual(timedOut.errorKind, "timeout");

  const extAc = new AbortController();
  const abortedP = ux.apiFetchJson("/api/cancel", {
    signal: extAc.signal,
    fetchImpl: (_u, init) => new Promise((_res, rej) => {
      init.signal.addEventListener("abort", () => {
        const e = new Error("Aborted");
        e.name = "AbortError";
        rej(e);
      });
    }),
  }, 5000);
  setTimeout(() => extAc.abort(), 15);
  const abortedRes = await abortedP;
  assert.strictEqual(abortedRes.ok, false);
  assert.strictEqual(abortedRes.aborted, true);
  assert.strictEqual(abortedRes.timedOut, false);
  assert.strictEqual(abortedRes.errorKind, "aborted");

  // 2. withButtonBusy: double-click dedupe, lockContainer, aria-busy & finally restore
  function makeBtn(label) {
    const attrs = {};
    const classes = new Set();
    return {
      disabled: false,
      innerHTML: label,
      textContent: label,
      dataset: {},
      classList: {
        add: (c) => classes.add(c),
        remove: (c) => classes.delete(c),
        contains: (c) => classes.has(c),
      },
      getAttribute: (k) => (k in attrs ? attrs[k] : null),
      setAttribute: (k, v) => { attrs[k] = String(v); },
      removeAttribute: (k) => { delete attrs[k]; },
    };
  }
  const btn = makeBtn("Archive");
  const sibling = makeBtn("Cancel");
  const container = { querySelectorAll: () => [btn, sibling] };
  let calls = 0;
  let release;
  const p1 = ux.withButtonBusy(btn, () => {
    calls += 1;
    assert.strictEqual(btn.disabled, true);
    assert.strictEqual(sibling.disabled, true);
    assert.strictEqual(btn.getAttribute("aria-busy"), "true");
    return new Promise((r) => { release = r; });
  }, { lockContainer: container, busyLabel: "Archiving...", toastOnError: false });

  // Second click while in-flight must be skipped synchronously
  const p2 = ux.withButtonBusy(btn, () => {
    calls += 1;
    return Promise.resolve({ ok: true });
  }, { lockContainer: container, toastOnError: false });
  const r2 = await p2;
  assert.strictEqual(r2.skipped, true);
  assert.strictEqual(calls, 1);

  release({ ok: true });
  await p1;
  assert.strictEqual(btn.disabled, false);
  assert.strictEqual(sibling.disabled, false);
  assert.strictEqual(btn.getAttribute("aria-busy"), null);
  assert.strictEqual(btn.innerHTML, "Archive");

  // 2b. withButtonBusy hard-timeout liveness: hung fn ignoring signal still unlocks & reports error
  const hungBtn = makeBtn("Deploy");
  const hungSibling = makeBtn("Cancel");
  const hungContainer = { querySelectorAll: () => [hungBtn, hungSibling] };
  let timeoutErrSeen = "";
  const hungRes = await ux.withButtonBusy(hungBtn, () => new Promise(() => {}), {
    lockContainer: hungContainer,
    timeoutMs: 35,
    toastOnError: false,
    onError: (msg) => { timeoutErrSeen = msg; },
  });
  assert.strictEqual(hungRes.ok, false);
  assert.strictEqual(hungRes.timedOut, true);
  assert.strictEqual(hungBtn.disabled, false);
  assert.strictEqual(hungSibling.disabled, false);
  assert.strictEqual(hungBtn.getAttribute("aria-busy"), null);
  assert.ok(timeoutErrSeen.toLowerCase().includes("timed out"));

  // 2c. withButtonBusy surfaces unexpected aborted result via onError (no silent swallow)
  const abortBtn = makeBtn("Submit");
  let abortErrSeen = "";
  const abortOut = await ux.withButtonBusy(abortBtn, async () => ({
    ok: false,
    aborted: true,
    errorKind: "aborted",
    error: "Upstream aborted",
  }), {
    toastOnError: false,
    onError: (msg) => { abortErrSeen = msg; },
  });
  assert.strictEqual(abortOut.ok, false);
  assert.strictEqual(abortErrSeen, "Upstream aborted");

  // 3. createMonotonicLoader: A -> B -> A invalidates earlier token and aborts signal
  const loader = ux.createMonotonicLoader("beadShow");
  const tA1 = loader.next();
  assert.strictEqual(tA1.isCurrent(), true);
  const tB = loader.next();
  assert.strictEqual(tA1.signal.aborted, true);
  assert.strictEqual(tA1.isCurrent(), false);
  assert.strictEqual(tB.isCurrent(), true);
  const tA2 = loader.next();
  assert.strictEqual(tB.signal.aborted, true);
  assert.strictEqual(tA1.isCurrent(), false);
  assert.strictEqual(tB.isCurrent(), false);
  assert.strictEqual(tA2.isCurrent(), true);
  tA2.finish();

  // 4. createSingleFlightPoller: skips overlapping ticks and pauses when document.hidden
  let pollRuns = 0;
  let releasePoll;
  global.document = { hidden: false };
  const poller = ux.createSingleFlightPoller(() => {
    pollRuns += 1;
    return new Promise((r) => { releasePoll = r; });
  });
  const tick1 = poller.tick();
  await poller.tick(); // skipped while in-flight
  assert.strictEqual(pollRuns, 1);
  assert.strictEqual(poller.stats().skippedInFlight, 1);
  releasePoll();
  await tick1;

  global.document.hidden = true;
  await poller.tick(); // skipped while hidden
  assert.strictEqual(pollRuns, 1);
  assert.strictEqual(poller.stats().skippedHidden, 1);
  assert.strictEqual(poller.stats().dirtyWhileHidden, true);

  global.document.hidden = false;
  const resumeP = poller.resumeIfHidden();
  await Promise.resolve();
  assert.strictEqual(pollRuns, 2);
  releasePoll();
  await resumeP;

  console.log("ASYNC_UX_UNIT_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
            tf.write(script)
            script_path = pathlib.Path(tf.name)
        try:
            res = subprocess.run(
                ["node", str(script_path), str(JS_DIR / "async-ux.js")],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(res.returncode, 0, f"Node unit test failed:\n{res.stdout}\n{res.stderr}")
            self.assertIn("ASYNC_UX_UNIT_OK", res.stdout)
        finally:
            script_path.unlink(missing_ok=True)


class TestAsyncUxStaticContracts(unittest.TestCase):
    """Verify JS syntax and polling-storm elimination contracts in index.html & js/."""

    def test_all_touched_js_and_inline_scripts_pass_node_check(self):
        for name in ("async-ux.js", "memory-skills.js", "recall-modal.js", "visual-inbox.js"):
            p = JS_DIR / name
            self.assertTrue(p.exists(), f"Missing {p}")
            r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 0, f"node --check failed for {name}: {r.stderr}")

        html = INDEX_HTML.read_text(encoding="utf-8")
        scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", html)
        self.assertGreaterEqual(len(scripts), 1)
        for idx, body in enumerate(scripts):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
                tf.write(body)
                tpath = pathlib.Path(tf.name)
            try:
                r = subprocess.run(["node", "--check", str(tpath)], capture_output=True, text=True, timeout=20)
                self.assertEqual(r.returncode, 0, f"Inline script block {idx} failed node --check: {r.stderr}")
            finally:
                tpath.unlink(missing_ok=True)

    def test_poll_timer_storm_fixes_in_index_html(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        pos_async = html.find('<script src="/js/async-ux.js"></script>')
        pos_recall = html.find('<script src="/js/recall-modal.js"></script>')
        self.assertGreater(pos_async, 0)
        self.assertLess(pos_async, pos_recall, "async-ux.js must load before sibling js modules")

        m = re.search(r"state\.pollTimer\s*=\s*setInterval\(function\s*\(\)\s*\{([\s\S]*?)\},\s*1200\);", html)
        self.assertIsNotNone(m, "Could not locate state.pollTimer block")
        poll_body = m.group(1)
        self.assertIn("document.hidden", poll_body)
        self.assertIn("15000", poll_body)
        self.assertEqual(poll_body.count("fetchProjects()"), 1, "Duplicate fetchProjects() must be removed")
        self.assertNotIn("if (window._fetchCockpitHealth) window._fetchCockpitHealth();", poll_body)
        self.assertIn('state.view === "tasks" && window._fetchCockpitHealth', poll_body)
        # fetchConfig() must only run when !state.configLoaded (not unconditionally on slow tick)
        slow_idx = poll_body.find("state.usagePollTick === 0")
        self.assertGreater(slow_idx, 0)
        self.assertNotIn("fetchConfig();", poll_body[slow_idx:])

        # fetchSessions passes include_archived=0 when showArchived is false
        self.assertIn("/api/sessions?include_archived=0", html)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestAsyncUxPlaywrightDarkAndLight(_HermeticE2EServerMixin, unittest.TestCase):
    """End-to-end Chromium verification of wp-fat.7 across Dark and Light themes."""

    def setUp(self):
        super().setUp()
        self.session_key = "packrun:smoke-beta-1"

    def _run_theme_suite(self, theme: str):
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

            # Intercept SSE /api/events cleanly so Chromium never holds hanging streams open on shutdown
            page.route(
                "**/api/events",
                lambda route: route.fulfill(
                    status=200,
                    headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
                    body=": connected\n\n",
                ),
            )

            page.goto(self.base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.WolfeDenAsyncUX && window._wolfedenPollDiag)", timeout=15000)
            # Wait for initial thread to select so #hdrArchiveBtn is live (display !== 'none')
            page.wait_for_function(
                "() => { const b = document.getElementById('hdrArchiveBtn'); return Boolean(b && b.style.display && b.style.display !== 'none'); }",
                timeout=15000,
            )

            # ---------------------------------------------------------------
            # 1. Rapid double-click on Archive -> exactly 1 POST + aria-busy
            # ---------------------------------------------------------------
            archive_posts = []

            def handle_archive(route):
                archive_posts.append(route.request.url)
                page.wait_for_timeout(250)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True, "archived_ids": [self.session_key], "pinned_ids": []}),
                )

            page.route("**/api/sessions/*/archive", handle_archive)
            # Open header more menu if hdrArchiveBtn is inside it, or invoke click directly on visible/attached button
            saw_busy = page.evaluate(
                """() => {
                  const btn = document.getElementById('hdrArchiveBtn');
                  if (!btn) return false;
                  btn.click();
                  const busyImmediately = btn.getAttribute('aria-busy') === 'true' && btn.disabled === true;
                  btn.click();
                  btn.click();
                  return busyImmediately;
                }"""
            )
            self.assertTrue(saw_busy, f"[{theme}] Archive button must set aria-busy='true' and disabled immediately")
            page.wait_for_function(
                "() => document.getElementById('hdrArchiveBtn').getAttribute('aria-busy') !== 'true'",
                timeout=5000,
            )
            self.assertEqual(len(archive_posts), 1, f"[{theme}] Rapid double-click on Archive must fire exactly 1 POST")
            page.unroute("**/api/sessions/*/archive")

            # ---------------------------------------------------------------
            # 2. Rapid double-click on Global Approvals Drawer -> 1 POST + full row lock
            # ---------------------------------------------------------------
            approval_posts = []
            page.route(
                "**/api/approvals",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "ok": True,
                            "approvals": [
                                {
                                    "session_key": self.session_key,
                                    "request_id": "req-fat7-1",
                                    "tool_name": "Bash",
                                    "target_summary": "echo hello",
                                    "project_name": "Async UX Test Project",
                                    "created_at": "2026-12-21T08:05:00Z",
                                }
                            ],
                        }
                    ),
                ),
            )

            def handle_approval_post(route):
                approval_posts.append(route.request.url)
                page.wait_for_timeout(250)
                route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))

            page.route("**/api/sessions/*/approvals/*", handle_approval_post)
            page.evaluate("() => window._fetchGlobalApprovals().then(() => window._openGlobalApprovalsDrawer())")
            page.wait_for_selector("#globalApprovalsBody [data-ga-req='req-fat7-1'] [data-ga-action]", timeout=5000)

            row_lock_result = page.evaluate(
                """() => {
                  const row = document.querySelector("#globalApprovalsBody [data-ga-req='req-fat7-1']");
                  const btns = Array.from(row.querySelectorAll("button[data-ga-action]"));
                  const target = btns.find(b => b.dataset.gaAction !== 'jump');
                  target.click();
                  const allLocked = btns.every(b => b.disabled === true);
                  const busy = target.getAttribute('aria-busy') === 'true';
                  target.click();
                  target.click();
                  return { allLocked, busy, count: btns.length };
                }"""
            )
            self.assertTrue(row_lock_result["busy"], f"[{theme}] Approvals button must set aria-busy='true'")
            self.assertTrue(row_lock_result["allLocked"], f"[{theme}] Approvals decision must lock entire row")
            page.wait_for_timeout(450)
            self.assertEqual(len(approval_posts), 1, f"[{theme}] Rapid clicks on Approvals must fire exactly 1 POST")
            page.evaluate("() => { const b = document.getElementById('closeGlobalApprovalsBtn'); if (b) b.click(); }")
            page.unroute("**/api/sessions/*/approvals/*")
            page.unroute("**/api/approvals")

            # ---------------------------------------------------------------
            # 3. Rapid double-click on Pulse Skip -> 1 POST + error toast on 500
            # ---------------------------------------------------------------
            pulse_posts = []

            def handle_pulse_skip(route):
                pulse_posts.append(route.request.url)
                page.wait_for_timeout(220)
                if len(pulse_posts) == 1:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"ok": True, "enabled": True, "phase": "sprint", "skipped_window_at": "2026-12-21T09:00:00Z"}),
                    )
                else:
                    route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({"ok": False, "error": "Pulse skip unavailable"}),
                    )

            page.route("**/api/pulse/skip", handle_pulse_skip)
            pulse_busy = page.evaluate(
                """() => {
                  const btn = document.getElementById('pulseSkipBtn');
                  btn.disabled = false;
                  btn.click();
                  const busy = btn.getAttribute('aria-busy') === 'true' && btn.disabled === true;
                  btn.click();
                  return busy;
                }"""
            )
            self.assertTrue(pulse_busy, f"[{theme}] Pulse Skip button must set aria-busy='true'")
            page.wait_for_function(
                "() => document.getElementById('pulseSkipBtn').getAttribute('aria-busy') !== 'true'",
                timeout=5000,
            )
            self.assertEqual(len(pulse_posts), 1, f"[{theme}] Rapid double-click on Pulse Skip must fire exactly 1 POST")

            # Now click again to trigger HTTP 500 and verify real error toast (no silent catch!)
            page.evaluate("() => { const btn = document.getElementById('pulseSkipBtn'); btn.disabled = false; btn.click(); }")
            page.wait_for_selector("#rotationToastHost .async-toast-error", timeout=5000)
            toast_text = page.locator("#rotationToastHost .async-toast-error").last.inner_text()
            self.assertIn("Pulse skip unavailable", toast_text)
            page.unroute("**/api/pulse/skip")

            # ---------------------------------------------------------------
            # 4. Bead Show A -> B -> A monotonic race (zero stale clobbering)
            # ---------------------------------------------------------------
            bead_a_calls = {"n": 0}

            def handle_bead_show(route):
                url = route.request.url
                if "fat7-bead-a" in url:
                    bead_a_calls["n"] += 1
                    n = bead_a_calls["n"]
                    if n == 1:
                        page.wait_for_timeout(450)
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(
                                {
                                    "ok": True,
                                    "bead": {
                                        "id": "fat7-bead-a",
                                        "title": "STALE_A_RESPONSE",
                                        "status": "open",
                                        "priority": 2,
                                        "description": "Stale payload",
                                    },
                                }
                            ),
                        )
                    else:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(
                                {
                                    "ok": True,
                                    "bead": {
                                        "id": "fat7-bead-a",
                                        "title": "FRESH_A_RESPONSE",
                                        "status": "in_progress",
                                        "priority": 1,
                                        "description": "Fresh payload",
                                    },
                                }
                            ),
                        )
                else:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "ok": True,
                                "bead": {
                                    "id": "fat7-bead-b",
                                    "title": "BEAD_B_TITLE",
                                    "status": "open",
                                    "priority": 2,
                                    "description": "Bead B",
                                },
                            }
                        ),
                    )

            page.route("**/api/beads/fat7-bead-*", handle_bead_show)
            page.evaluate(
                """() => {
                  window.location.hash = '#bead=fat7-bead-a';
                  window.dispatchEvent(new HashChangeEvent('hashchange'));
                }"""
            )
            page.wait_for_timeout(40)
            page.evaluate(
                """() => {
                  window.location.hash = '#bead=fat7-bead-b';
                  window.dispatchEvent(new HashChangeEvent('hashchange'));
                }"""
            )
            page.wait_for_timeout(40)
            page.evaluate(
                """() => {
                  window.location.hash = '#bead=fat7-bead-a';
                  window.dispatchEvent(new HashChangeEvent('hashchange'));
                }"""
            )
            page.wait_for_timeout(650)
            show_text = page.locator("#beadShowView").inner_text()
            self.assertIn("FRESH_A_RESPONSE", show_text, f"[{theme}] Bead Show must display fresh response")
            self.assertNotIn("STALE_A_RESPONSE", show_text, f"[{theme}] Stale A->B->A response clobbered fresh Bead Show")
            self.assertFalse(
                page.evaluate("() => Boolean(document.querySelector('#beadShowView .async-header-spinner'))"),
                f"[{theme}] Bead Show loading spinner must clear after A->B->A settles",
            )
            page.unroute("**/api/beads/fat7-bead-*")

            # ---------------------------------------------------------------
            # 5. Usage window switch race + Timeout/Retry banner with stale data intact
            # ---------------------------------------------------------------
            usage_timeout_mode = {"hang_30d": True}

            def handle_usage(route):
                url = route.request.url
                if "window=24h" in url:
                    page.wait_for_timeout(420)
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"summary": {"api_cost_usd": 999.99, "cache_hit_pct": 11, "active_threads": 1, "total_threads": 1}, "by_model": []}),
                    )
                elif "window=7d" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"summary": {"api_cost_usd": 12.34, "cache_hit_pct": 77, "active_threads": 2, "total_threads": 3}, "by_model": []}),
                    )
                elif "window=30d" in url:
                    if usage_timeout_mode["hang_30d"]:
                        page.wait_for_timeout(700)
                        try:
                            route.fulfill(
                                status=200,
                                content_type="application/json",
                                body=json.dumps({"summary": {"api_cost_usd": 55.55}, "by_model": []}),
                            )
                        except Exception:
                            pass
                    else:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"summary": {"api_cost_usd": 45.67, "cache_hit_pct": 88, "active_threads": 4, "total_threads": 5}, "by_model": []}),
                        )
                else:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"summary": {"api_cost_usd": 1.0}, "by_model": []}),
                    )

            page.route("**/api/usage?*", handle_usage)
            page.evaluate("() => { window.location.hash = '#usage'; window.dispatchEvent(new HashChangeEvent('hashchange')); }")
            page.wait_for_selector("#usageView.open", timeout=5000)

            # Rapid switch 24h (slow $999.99) -> 7d (fast $12.34)
            page.locator("#winPills .win-btn[data-win='24h']").click()
            page.wait_for_timeout(30)
            page.locator("#winPills .win-btn[data-win='7d']").click()
            page.wait_for_timeout(600)
            kpi_text = page.locator("#kpiTotalCost").inner_text()
            self.assertIn("12.34", kpi_text, f"[{theme}] Usage 7d ($12.34) was clobbered by slow 24h: got {kpi_text}")
            self.assertNotIn("999.99", kpi_text)

            # Trigger real timeout on 30d window (using test timeout override 220ms)
            page.evaluate("() => window.WolfeDenAsyncUX.setDefaultTimeouts({ readMs: 220, writeMs: 300 })")
            page.locator("#winPills .win-btn[data-win='30d']").click()
            page.wait_for_selector("#usageView .async-timeout-banner[role='alert']", timeout=5000)
            # Stale $12.34 KPI must remain visible underneath the timeout banner
            self.assertIn("12.34", page.locator("#kpiTotalCost").inner_text())

            # Click Retry after server recovers -> banner clears and $45.67 loads
            usage_timeout_mode["hang_30d"] = False
            page.evaluate("() => window.WolfeDenAsyncUX.setDefaultTimeouts({ readMs: 5000, writeMs: 10000 })")
            page.locator("#usageView .async-timeout-banner [data-async-retry='1']").click()
            page.wait_for_function(
                "() => !document.querySelector('#usageView .async-timeout-banner') && document.getElementById('kpiTotalCost').textContent.includes('45.67')",
                timeout=5000,
            )
            page.unroute("**/api/usage?*")

            # ---------------------------------------------------------------
            # 6. Staged progress banner (Accepted -> Running -> Complete)
            # ---------------------------------------------------------------
            staged_ok = page.evaluate(
                """() => {
                  const host = document.querySelector('#usageView .usage-inner');
                  window.WolfeDenAsyncUX.renderStagedProgressBanner(host, {
                    jobId: 'test-job-1',
                    visible: true,
                    title: 'Safe Janitor',
                    stage: 'accepted',
                    detail: 'Queued',
                  });
                  const b1 = host.querySelector('.async-staged-banner');
                  const s1 = b1 && b1.getAttribute('data-stage');
                  window.WolfeDenAsyncUX.updateStagedJob('test-job-1', { stage: 'running', detail: 'Scanning' });
                  const s2 = host.querySelector('.async-staged-banner')?.getAttribute('data-stage');
                  window.WolfeDenAsyncUX.updateStagedJob('test-job-1', { stage: 'complete', detail: 'Finished' });
                  const s3 = host.querySelector('.async-staged-banner')?.getAttribute('data-stage');
                  window.WolfeDenAsyncUX.renderStagedProgressBanner(host, { jobId: 'test-job-1', visible: false });
                  return { s1, s2, s3 };
                }"""
            )
            self.assertEqual(staged_ok, {"s1": "accepted", "s2": "running", "s3": "complete"})

            # ---------------------------------------------------------------
            # 7. state.pollTimer pauses under document.hidden + no cockpit poll off Tasks
            # ---------------------------------------------------------------
            page.evaluate("() => { window.location.hash = '#threads'; window.dispatchEvent(new HashChangeEvent('hashchange')); }")
            page.wait_for_timeout(150)

            sessions_urls_seen = []
            page.route(
                "**/api/sessions*",
                lambda route: (
                    sessions_urls_seen.append(route.request.url),
                    route.continue_(),
                ),
            )

            before_hidden = page.evaluate(
                """() => {
                  Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
                  return Object.assign({}, window._wolfedenPollDiag);
                }"""
            )
            count_before_hidden = len(sessions_urls_seen)
            page.wait_for_timeout(1500)
            after_hidden = page.evaluate("() => Object.assign({}, window._wolfedenPollDiag)")
            self.assertGreater(
                after_hidden["skippedHidden"],
                before_hidden["skippedHidden"],
                f"[{theme}] pollTimer must skip ticks while document.hidden is true",
            )
            self.assertEqual(
                len(sessions_urls_seen),
                count_before_hidden,
                f"[{theme}] Zero /api/sessions polls should fire while document.hidden is true",
            )
            self.assertEqual(
                after_hidden["cockpitPolls"],
                before_hidden["cockpitPolls"],
                f"[{theme}] _fetchCockpitHealth must not poll off Tasks view",
            )

            # Unhide and trigger visibilitychange -> clean resume with include_archived=0
            page.evaluate(
                """() => {
                  Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
                  document.dispatchEvent(new Event('visibilitychange'));
                }"""
            )
            page.wait_for_timeout(400)
            self.assertGreater(len(sessions_urls_seen), count_before_hidden, f"[{theme}] visibilitychange must resume refresh")
            self.assertTrue(
                any("include_archived=0" in u for u in sessions_urls_seen[count_before_hidden:]),
                f"[{theme}] fetchSessions must pass ?include_archived=0 when archived toggle is OFF: {sessions_urls_seen}",
            )
            page.unroute("**/api/sessions*")

            browser.close()

        self.assertEqual(page_errors, [], f"[{theme}] Unexpected pageerror(s): {page_errors}")
        self.assertEqual(console_errors, [], f"[{theme}] Unexpected console error(s): {console_errors}")

    def test_dark_theme_async_ux_and_polling(self):
        self._run_theme_suite("dark")

    def test_light_theme_async_ux_and_polling(self):
        self._run_theme_suite("light")


if __name__ == "__main__":
    unittest.main()
