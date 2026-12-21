#!/usr/bin/env python3
"""Hermetic static, Node.js, and Playwright Dark/Light tests for Auto Decision-Card Mode (wp-e3l.29).

Covers:
1. Static invariants & hygiene: LF line endings, no BOM, guide/glossary docs,
   wp-muq marker preservation, zero hardcoded timezones, dark + light CSS
   overrides across :root[data-theme="light"] / body.theme-light / body.light,
   and ``node --check`` over every inline <script> block.
2. Node.js unit execution over verbatim helpers extracted from index.html:
   formatActionCardCountdown, getActionCardAutoChipState,
   formatActionCardConfirmedLabel, buildActionCardHtml,
   applyActionCardConfirmedDom, handleActionCardAction (dismiss sync),
   and detectActionCardOutcomesFromItems.
3. Playwright headless Chromium tests in BOTH Dark and Light themes using an
   ephemeral 127.0.0.1:0 static server and mocked /api/* + EventSource:
   toggle persistence across reload, live countdown / Auto paused flips,
   SSE config & action_card_auto_decided handling, transcript reload
   reconciliation, Dismiss notification, and WCAG AA (>= 4.5:1) contrast checks.
"""
from __future__ import annotations

import functools
import http.server
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment guard
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

_MARKER_HELPERS = "// --- Interactive Action / Decision Cards (wp-muq) ---"
_MARKER_HELPERS_END = "// --- End Interactive Action / Decision Cards helpers (wp-muq) ---"
_MARKER_WIRING = "// --- Browser wiring for Interactive Action / Decision Cards (wp-muq) ---"
_MARKER_REPORT_WIRING = "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---"
_CSS_COMMENT = "/* Interactive Action / Decision Cards (wp-muq) */"


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _start_static_server() -> tuple[http.server.ThreadingHTTPServer, int]:
    handler = functools.partial(_QuietHandler, directory=str(WOLFEDEN_DIR))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, port


class TestAutoDecisionCardsStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index_bytes = INDEX_HTML.read_bytes()
        cls.guide_bytes = GUIDE_HTML.read_bytes()
        cls.glossary_bytes = GLOSSARY_MD.read_bytes()
        cls.index_html = cls.index_bytes.decode("utf-8")
        cls.guide_html = cls.guide_bytes.decode("utf-8")
        cls.glossary_md = cls.glossary_bytes.decode("utf-8")

    def test_file_hygiene_lf_and_no_bom(self) -> None:
        for label, raw in (
            ("packages/wolfeden/index.html", self.index_bytes),
            ("packages/wolfeden/guide.html", self.guide_bytes),
            ("docs/glossary.md", self.glossary_bytes),
        ):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{label} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{label} must use LF line endings only")

    def test_toggle_markup_markers_and_no_hardcoded_tz(self) -> None:
        for needle in (
            'id="composerAutoDecideToggle"',
            'id="composerMobileAutoToggle"',
            'role="switch"',
            _MARKER_HELPERS,
            _MARKER_HELPERS_END,
            _MARKER_WIRING,
            _CSS_COMMENT,
            "/api/commitments/dismiss-card",
            'addEventListener("config"',
            'addEventListener("action_card_auto_decided"',
            "updateComposerOptsSummary",
            "Auto off",
        ):
            self.assertIn(needle, self.index_html, f"index.html missing {needle!r}")

        helpers_start = self.index_html.index(_MARKER_HELPERS)
        helpers_end = self.index_html.index(_MARKER_HELPERS_END, helpers_start)
        helpers_block = self.index_html[helpers_start:helpers_end]
        for forbidden_tz in ("America/Los_Angeles", '"PST"', '"PDT"', "'PST'", "'PDT'", '"EST"'):
            self.assertNotIn(forbidden_tz, helpers_block, f"hardcoded timezone {forbidden_tz!r} found")

    def test_css_light_theme_parity(self) -> None:
        for prefix in (':root[data-theme="light"]', "body.theme-light", "body.light"):
            for sel in (
                ".composer-auto-toggle",
                ".composer-auto-toggle.is-on",
                ".composer-mobile-auto-toggle",
                ".composer-mobile-auto-toggle.is-on",
                ".action-card-auto-chip",
                ".action-card-auto-chip.is-paused",
                ".action-card.is-decided.is-auto-selected",
            ):
                self.assertIn(f"{prefix} {sel}", self.index_html, f"missing light override: {prefix} {sel}")

    def test_guide_and_glossary_coverage(self) -> None:
        for needle in ("Auto Decision-Card Mode", "auto_decide_cards", "Auto paused", "Auto-selected", "Tier-3"):
            self.assertIn(needle, self.guide_html, f"guide.html missing {needle!r}")
            self.assertIn(needle, self.glossary_md, f"docs/glossary.md missing {needle!r}")

    def test_inline_scripts_pass_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        js = _extract_inline_js(self.index_html)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            p = pathlib.Path(tmpdir) / "index_inline.js"
            p.write_text(js, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")


_JS_AUTO_UNIT_TEST = r'''
const assert = require("assert");

// Memory localStorage
const lsMap = new Map();
global.localStorage = {
  getItem: (k) => (lsMap.has(k) ? lsMap.get(k) : null),
  setItem: (k, v) => lsMap.set(k, String(v)),
  removeItem: (k) => lsMap.delete(k),
  clear: () => lsMap.clear(),
};

function unescapeHtml(s) {
  return String(s)
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, "&");
}

// 1. formatActionCardCountdown
assert.strictEqual(formatActionCardCountdown((9 * 60 + 12) * 1000), "Auto in 9m 12s");
assert.strictEqual(formatActionCardCountdown(60 * 1000), "Auto in 1m 00s");
assert.strictEqual(formatActionCardCountdown(45 * 1000), "Auto in 45s");
assert.strictEqual(formatActionCardCountdown(0), "Auto soon…");
assert.strictEqual(formatActionCardCountdown(-5000), "Auto soon…");

// 2. getActionCardAutoChipState (both signatures)
const recCard = { title: "Ship release?", recommended_option_id: "ship", options: [{ id: "ship", label: "Ship it" }] };
const plainCard = { title: "Pick color", options: [{ id: "a", label: "Amber" }] };
const nowMs = Date.UTC(2026, 11, 21, 14, 0, 0);

const onChip = getActionCardAutoChipState(recCard, {
  stateObj: null,
  autoEnabled: true,
  timeoutSec: 600,
  createdAtMs: nowMs - 48000,
  nowMs,
  cancelled: false,
});
assert.deepStrictEqual(onChip, { visible: true, text: "Auto in 9m 12s", paused: false });

const pausedChip = getActionCardAutoChipState({
  card: recCard,
  stateObj: null,
  autoEnabled: false,
  timeoutSec: 600,
  createdAtMs: nowMs,
  nowMs,
  cancelled: false,
});
assert.deepStrictEqual(pausedChip, { visible: true, text: "Auto paused", paused: true });

assert.strictEqual(getActionCardAutoChipState(plainCard, { autoEnabled: true, timeoutSec: 600, createdAtMs: nowMs, nowMs }).visible, false);
assert.strictEqual(getActionCardAutoChipState(recCard, { autoEnabled: true, timeoutSec: 600, createdAtMs: nowMs, nowMs, cancelled: true }).visible, false);
assert.strictEqual(getActionCardAutoChipState(recCard, { stateObj: { status: "decided" }, autoEnabled: true, timeoutSec: 600, createdAtMs: nowMs, nowMs }).visible, false);
assert.strictEqual(getActionCardAutoChipState(recCard, { stateObj: { status: "dismissed" }, autoEnabled: true, timeoutSec: 600, createdAtMs: nowMs, nowMs }).visible, false);

// 3. formatActionCardConfirmedLabel uses browser-local Intl time
const autoLabel = formatActionCardConfirmedLabel({
  status: "decided",
  autoSelected: true,
  mode: "auto_decided",
  optionLabels: ["Ship it"],
  updatedAt: nowMs,
});
assert.ok(autoLabel.startsWith("Auto-selected: Ship it · "), "expected Auto-selected prefix, got: " + autoLabel);

// 4. buildActionCardHtml chip rendering & metadata
clearActionCardStates();
const recHtml = buildActionCardHtml({
  rawCode: JSON.stringify(recCard),
  isClosed: true,
  threadId: "t-1",
  createdAtMs: nowMs,
  nowMs: nowMs + 10000,
  autoEnabled: true,
  timeoutSec: 600,
});
assert.ok(recHtml.includes('<div class="action-card-title">Ship release?</div>'));
assert.ok(recHtml.includes('data-action-card-recommended-id="ship"'));
assert.ok(recHtml.includes(`data-action-card-created-at="${nowMs}"`));
assert.ok(recHtml.includes('class="action-card-auto-chip" data-action-auto-chip="1">Auto in 9m 50s</span>'));

const pausedHtml = buildActionCardHtml({
  rawCode: JSON.stringify(recCard),
  isClosed: true,
  threadId: "t-1",
  createdAtMs: nowMs,
  nowMs,
  autoEnabled: false,
  timeoutSec: 600,
});
assert.ok(pausedHtml.includes('action-card-auto-chip is-paused'));
assert.ok(pausedHtml.includes('>Auto paused</span>'));

const plainHtml = buildActionCardHtml({
  rawCode: JSON.stringify(plainCard),
  isClosed: true,
  threadId: "t-1",
  createdAtMs: nowMs,
  nowMs,
  autoEnabled: true,
  timeoutSec: 600,
});
assert.strictEqual(plainHtml.includes("action-card-auto-chip"), false);
assert.strictEqual(plainHtml.includes("data-action-card-recommended-id"), false);

// 5. applyActionCardConfirmedDom removes chip, sets .is-auto-selected, disables controls
let chipRemoved = false;
const fakeChip = { remove: () => { chipRemoved = true; } };
const ctrlBtn = { disabled: false };
const banner = { textContent: "" };
const statusEl = { textContent: "" };
const errorEl = { textContent: "" };
const statePill = { textContent: "" };
const cls = new Set(["action-card"]);
const attrs = { "data-action-card-key": "ac_test_auto", "data-action-thread-id": "t-1", "data-action-card-title": "Ship release?" };
const fakeCardEl = {
  classList: {
    toggle: (name, on) => { if (on) cls.add(name); else cls.delete(name); },
    contains: (name) => cls.has(name),
  },
  getAttribute: (n) => (Object.prototype.hasOwnProperty.call(attrs, n) ? attrs[n] : null),
  setAttribute: (n, v) => { attrs[n] = String(v); },
  removeAttribute: (n) => { delete attrs[n]; },
  querySelectorAll: (sel) => {
    if (sel === ".action-card-auto-chip") return [fakeChip];
    if (sel.includes(".action-card-opt")) return [ctrlBtn];
    return [];
  },
  querySelector: (sel) => {
    if (sel === ".action-card-decided-banner") return banner;
    if (sel === ".action-card-status") return statusEl;
    if (sel === ".action-card-error") return errorEl;
    if (sel === ".action-card-head-right") return {
      querySelector: (s) => (s === ".action-card-state-pill" ? statePill : null),
      appendChild: () => {},
    };
    return null;
  },
};
applyActionCardConfirmedDom(fakeCardEl, {
  status: "decided",
  autoSelected: true,
  mode: "auto_decided",
  optionLabels: ["Ship it"],
  updatedAt: nowMs,
});
assert.strictEqual(chipRemoved, true, "auto chip should be removed when decided");
assert.strictEqual(cls.has("is-decided"), true);
assert.strictEqual(cls.has("is-auto-selected"), true);
assert.strictEqual(ctrlBtn.disabled, true);
assert.ok(banner.textContent.startsWith("Auto-selected: Ship it · "));

// 6. handleActionCardAction dismiss sends best-effort sync POST when syncDismiss:true
const dismissCalls = [];
const mockKey = unescapeHtml(recHtml.match(/data-action-card-key="([^"]*)"/)[1]);
const dismissEl = Object.assign({}, fakeCardEl, {
  getAttribute: (n) => ({
    "data-action-card-key": mockKey,
    "data-action-thread-id": "t-1",
    "data-action-card-title": "Ship release?",
  }[n] || null),
});
handleActionCardAction(dismissEl, "dismiss", "", {
  syncDismiss: true,
  fetchImpl: async (url, init) => {
    dismissCalls.push({ url, init });
    return { ok: true, status: 200, text: async () => "{}" };
  },
}).then((res) => {
  assert.strictEqual(res.ok, true);
  assert.strictEqual(res.status, "dismissed");
  assert.strictEqual(dismissCalls.length, 1);
  assert.strictEqual(dismissCalls[0].url, "/api/commitments/dismiss-card");
  const body = JSON.parse(dismissCalls[0].init.body);
  assert.strictEqual(body.thread_id, "t-1");
  assert.strictEqual(body.title, "Ship release?");
  assert.strictEqual(body.card_key, mockKey);

  // 7. detectActionCardOutcomesFromItems (M6: automated senders + optimistic items ignored)
  const outcomes = detectActionCardOutcomesFromItems([
    { msgIndex: 0, kind: "assistant", text: "Card here", timestamp: "2026-12-21T14:00:00Z" },
    { msgIndex: 1, kind: "user", sender: "Wolfe", sender_type: "agent", text: "[Beta Completed] done", timestamp: "2026-12-21T14:01:00Z" },
    { msgIndex: 2, kind: "user", sender: "You", sender_meta: { kind: "beta_callback" }, text: "Callback text without bracket", timestamp: "2026-12-21T14:02:00Z" },
    { msgIndex: 3, kind: "user", sender: "bridge_dispatch", text: "Cross-project handoff", timestamp: "2026-12-21T14:03:00Z" },
    { msgIndex: 4, kind: "user", text: "[Pulse Auto-Resume] back online", timestamp: "2026-12-21T14:04:00Z" },
    { msgIndex: 5, kind: "user", optimistic: true, text: "Unsent optimistic echo", timestamp: "2026-12-21T14:05:00Z" },
    { msgIndex: 6, kind: "user", text: "Decision (Ship release?): Ship it [Auto-selected after 10m — api_action not auto-executed; run manually if needed]", timestamp: "2026-12-21T14:10:00Z" },
    { msgIndex: 7, kind: "user", text: "Hold on, let's check docs first", timestamp: "2026-12-21T14:11:00Z" },
  ]);
  assert.strictEqual(outcomes.autoSelectedEvents.length, 1);
  assert.strictEqual(outcomes.autoSelectedEvents[0].titleLower, "ship release?");
  assert.strictEqual(outcomes.autoSelectedEvents[0].replyText, "Ship it");
  assert.deepStrictEqual(outcomes.manualUserIndices, [7]);

  // 8. M4: api_action-only click (no reply_text) calls POST /api/commitments/cancel-auto-decide
  const apiOnlyCard = {
    id: "card_api_only",
    title: "Clean Cache",
    options: [
      { id: "run", label: "Run Cleanup", api_action: { method: "POST", path: "/api/janitor/run", body: { dry_run: true } } },
      { id: "skip", label: "Skip for Now", reply_text: "Skip cleanup for now" },
    ],
  };
  const apiOnlyHtml = buildActionCardHtml({
    rawCode: JSON.stringify(apiOnlyCard),
    isClosed: true,
    threadId: "t-api-1",
    createdAtMs: nowMs,
    nowMs,
    autoEnabled: true,
    timeoutSec: 600,
  });
  const apiOnlyKey = unescapeHtml(apiOnlyHtml.match(/data-action-card-key="([^"]*)"/)[1]);
  const apiOnlyCls = new Set(["action-card"]);
  const apiOnlyAttrs = {
    "data-action-card-key": apiOnlyKey,
    "data-action-thread-id": "t-api-1",
    "data-action-card-title": "Clean Cache",
  };
  const apiOnlyEl = Object.assign({}, fakeCardEl, {
    classList: {
      toggle: (name, on) => { if (on) apiOnlyCls.add(name); else apiOnlyCls.delete(name); },
      contains: (name) => apiOnlyCls.has(name),
    },
    getAttribute: (n) => (Object.prototype.hasOwnProperty.call(apiOnlyAttrs, n) ? apiOnlyAttrs[n] : null),
    setAttribute: (n, v) => { apiOnlyAttrs[n] = String(v); },
    removeAttribute: (n) => { delete apiOnlyAttrs[n]; },
  });
  const apiOnlyCalls = [];
  return handleActionCardAction(apiOnlyEl, "select", "run", {
    syncCancelAuto: true,
    fetchImpl: async (url, init) => {
      apiOnlyCalls.push({ url, init });
      return { ok: true, status: 200, json: async () => ({ ok: true }), text: async () => '{"ok":true}' };
    },
  }).then((apiRes) => {
    assert.strictEqual(apiRes.ok, true, JSON.stringify(apiRes));
    assert.strictEqual(apiRes.status, "decided");
    const cancelCall = apiOnlyCalls.find((c) => c.url === "/api/commitments/cancel-auto-decide");
    assert.ok(cancelCall, "api_action-only click must POST /api/commitments/cancel-auto-decide");
    const cancelBody = JSON.parse(cancelCall.init.body);
    assert.strictEqual(cancelBody.thread_id, "t-api-1");
    assert.strictEqual(cancelBody.resolve_card, true);
    assert.strictEqual(cancelBody.reason, "card_action");
    console.log("AUTO_DECISION_CARDS_NODE_OK");
  });
}).catch((err) => {
  console.error(err);
  process.exit(1);
});
'''


class TestAutoDecisionCardsNode(unittest.TestCase):
    def test_pure_helpers_via_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        html = INDEX_HTML.read_text(encoding="utf-8")
        copy_start = html.index("const COPY_ICON_SVG =")
        copy_src = html[copy_start : html.index("\n", copy_start)]
        esc_src = html[html.index("function esc(str) {") : html.index("const ANSI_ESCAPE_RE")]
        hl_src = html[html.index("const _HL_KEYWORDS = new Set([") : html.index("window._onChatImgError = function")]
        card_src = html[html.index("function splitTableRow(") : html.index(_MARKER_REPORT_WIRING)]
        harness = "\n".join((copy_src, esc_src, hl_src, card_src, _JS_AUTO_UNIT_TEST))

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / "run_auto_cards.js"
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, str(runner)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, f"Node unit test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("AUTO_DECISION_CARDS_NODE_OK", proc.stdout)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestAutoDecisionCardsPlaywright(unittest.TestCase):
    def _run_theme_flow(self, theme: str) -> None:
        httpd, port = _start_static_server()
        try:
            config_state = {"auto_decide_cards": True, "auto_decide_timeout_sec": 600}
            patch_calls: list[dict] = []
            dismiss_calls: list[dict] = []
            now_iso = "2026-12-21T14:00:00Z"

            rec_card = {
                "id": "ship-v2",
                "title": "Deploy v2 now?",
                "summary": "All unit tests passed.",
                "category": "decision",
                "recommended_option_id": "deploy",
                "options": [
                    {"id": "deploy", "label": "Deploy Now", "style": "primary", "reply_text": "Deploy v2 now"},
                    {"id": "wait", "label": "Wait", "style": "secondary", "reply_text": "Hold deployment"},
                ],
            }
            no_rec_card = {
                "id": "pick-theme",
                "title": "Pick banner accent",
                "category": "choice",
                "options": [
                    {"id": "amber", "label": "Amber", "style": "secondary"},
                    {"id": "slate", "label": "Slate", "style": "secondary"},
                ],
            }
            import datetime

            recent_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
            session_meta = {
                "id": "harness:sess-auto-1",
                "source": "harness",
                "run_id": "sess-auto-1",
                "label": "Auto Decision Test",
                "title": "Auto Decision Test",
                "display_title": "Auto Decision Test",
                "status": "done",
                "tier": "alpha",
                "role": "alpha",
                "provider": "claude",
                "model": "claude-opus-4-6",
                "cwd": str(ROOT),
                "updated_at": recent_ts,
                "mtime": datetime.datetime.now(datetime.timezone.utc).timestamp(),
                "archived": False,
                "pinned": True,
                "can_reply": True,
                "can_stop": False,
                "permission_mode": "acceptEdits",
            }
            # Recent timestamp so countdown is live (~9m+)
            items_live = [
                {
                    "kind": "assistant",
                    "model": "claude-opus-4-6",
                    "timestamp": recent_ts,
                    "text": (
                        "```action-card\n" + json.dumps(rec_card) + "\n```\n\n"
                        "```decision-card\n" + json.dumps(no_rec_card) + "\n```"
                    ),
                }
            ]
            items_reconciled = [
                {
                    "kind": "assistant",
                    "model": "claude-opus-4-6",
                    "timestamp": recent_ts,
                    "text": "```action-card\n" + json.dumps(rec_card) + "\n```",
                },
                {
                    "kind": "user",
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
                    "text": "Decision (Deploy v2 now?): Deploy v2 now [Auto-selected after 10m]",
                },
            ]
            active_items_holder = {"items": items_live}

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.add_init_script(f"""
                    try {{
                      localStorage.setItem('wolfeden.theme', {json.dumps(theme)});
                    }} catch (_) {{}}
                    window.__mockSources = [];
                    class MockEventSource {{
                      constructor(url) {{
                        this.url = url;
                        this.listeners = {{}};
                        this.readyState = 1;
                        window.__mockSources.push(this);
                        setTimeout(() => {{ if (this.onopen) this.onopen({{}}); }}, 5);
                      }}
                      addEventListener(type, fn) {{
                        if (!this.listeners[type]) this.listeners[type] = [];
                        this.listeners[type].push(fn);
                      }}
                      removeEventListener(type, fn) {{
                        if (!this.listeners[type]) return;
                        this.listeners[type] = this.listeners[type].filter(f => f !== fn);
                      }}
                      close() {{ this.readyState = 2; }}
                      __emit(type, payload) {{
                        const list = this.listeners[type] || [];
                        const ev = {{ type, data: JSON.stringify(payload) }};
                        for (const fn of list) fn(ev);
                      }}
                    }}
                    window.EventSource = MockEventSource;
                    window.__emitSse = (type, payload) => {{
                      for (const s of window.__mockSources) {{
                        if (s.url === '/api/events') s.__emit(type, payload);
                      }}
                    }};
                """)
                page = context.new_page()

                def _route_api(route) -> None:
                    req = route.request
                    url = req.url
                    path = re.sub(r"^https?://[^/]+", "", url).split("?")[0]
                    method = req.method.upper()

                    if path == "/api/config":
                        if method in ("PATCH", "POST"):
                            body = json.loads(req.post_data or "{}")
                            if "auto_decide_cards" in body:
                                config_state["auto_decide_cards"] = bool(body["auto_decide_cards"])
                            if "auto_decide_timeout_sec" in body:
                                config_state["auto_decide_timeout_sec"] = int(body["auto_decide_timeout_sec"])
                            patch_calls.append(body)
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "default_cwd": str(ROOT),
                                "recent_cwds": [str(ROOT)],
                                "app_version": "0.0.0-test",
                                "auto_decide_cards": config_state["auto_decide_cards"],
                                "auto_decide_timeout_sec": config_state["auto_decide_timeout_sec"],
                            }),
                        )
                        return
                    if path == "/api/sessions":
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"sessions": [session_meta]}),
                        )
                        return
                    if path == "/api/sessions/archive":
                        route.fulfill(status=200, content_type="application/json", body='{"ok":true,"archived":[]}')
                        return
                    if path in ("/api/sessions/sess-auto-1", "/api/sessions/harness%3Asess-auto-1", "/api/sessions/harness:sess-auto-1"):
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "meta": session_meta,
                                "items": active_items_holder["items"],
                                "total": len(active_items_holder["items"]),
                            }),
                        )
                        return
                    if path == "/api/commitments/dismiss-card":
                        dismiss_calls.append(json.loads(req.post_data or "{}"))
                        route.fulfill(status=200, content_type="application/json", body='{"ok":true}')
                        return
                    route.fulfill(status=200, content_type="application/json", body="{}")

                page.route("**/api/**", _route_api)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.evaluate(f"() => {{ document.documentElement.setAttribute('data-theme', {json.dumps(theme)}); }}")

                # Wait for session to load & toggle to be ready
                toggle = page.locator("#composerAutoDecideToggle")
                toggle.wait_for(state="visible", timeout=10000)
                self.assertEqual(toggle.get_attribute("role"), "switch")
                self.assertEqual(toggle.get_attribute("aria-checked"), "true")
                self.assertEqual(page.locator("#replyPermMode").evaluate("el => el.tagName"), "SELECT")
                self.assertNotEqual(
                    toggle.evaluate("el => el.id"),
                    page.locator("#replyPermMode").evaluate("el => el.id"),
                )

                # Wait for auto-selected thread to render decision cards
                rec_el = page.locator('.action-card[data-action-card-title="Deploy v2 now?"]')
                rec_el.wait_for(state="visible", timeout=10000)
                chip = rec_el.locator(".action-card-auto-chip")
                chip.wait_for(state="visible", timeout=5000)
                self.assertRegex(chip.text_content() or "", r"^Auto in \d+")

                # Card without recommended_option_id has NO auto chip
                no_rec_el = page.locator('.action-card[data-action-card-title="Pick banner accent"]')
                self.assertEqual(no_rec_el.locator(".action-card-auto-chip").count(), 0)

                # WCAG AA contrast helper
                contrast_js = """
                (selector) => {
                  const el = document.querySelector(selector);
                  if (!el) return { ok: false, reason: 'missing ' + selector };
                  function parseRgb(str) {
                    const m = String(str || '').match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
                    if (!m) return null;
                    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
                  }
                  function composite(fg, bg) {
                    const a = fg[3];
                    return [
                      fg[0] * a + bg[0] * (1 - a),
                      fg[1] * a + bg[1] * (1 - a),
                      fg[2] * a + bg[2] * (1 - a),
                      1,
                    ];
                  }
                  function effectiveBg(node) {
                    const layers = [];
                    let cur = node;
                    while (cur && cur.nodeType === 1) {
                      const c = parseRgb(getComputedStyle(cur).backgroundColor);
                      if (c && c[3] > 0) layers.push(c);
                      cur = cur.parentElement;
                    }
                    let base = [255, 255, 255, 1];
                    const themeAttr = document.documentElement.getAttribute('data-theme');
                    if (themeAttr === 'dark' || !themeAttr) base = [20, 17, 15, 1];
                    for (let i = layers.length - 1; i >= 0; i--) base = composite(layers[i], base);
                    return base;
                  }
                  function lum(rgb) {
                    const c = rgb.slice(0, 3).map(v => {
                      const s = v / 255;
                      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                    });
                    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
                  }
                  const fgRaw = parseRgb(getComputedStyle(el).color);
                  const bg = effectiveBg(el);
                  const fg = composite(fgRaw, bg);
                  const l1 = Math.max(lum(fg), lum(bg));
                  const l2 = Math.min(lum(fg), lum(bg));
                  const ratio = (l1 + 0.05) / (l2 + 0.05);
                  return { ok: true, ratio, color: getComputedStyle(el).color, bg };
                }
                """

                # Wait for CSS transition to settle before sampling computed contrast
                page.wait_for_timeout(250)
                c_on = page.evaluate(contrast_js, "#composerAutoDecideToggle")
                self.assertTrue(c_on["ok"], str(c_on))
                self.assertGreaterEqual(c_on["ratio"], 4.5, f"[{theme}] Auto toggle ON contrast too low: {c_on}")
                c_chip = page.evaluate(contrast_js, ".action-card-auto-chip")
                self.assertTrue(c_chip["ok"], str(c_chip))
                self.assertGreaterEqual(c_chip["ratio"], 4.5, f"[{theme}] Auto chip contrast too low: {c_chip}")

                # Toggle OFF -> chip flips to Auto paused & persists via PATCH /api/config
                toggle.click()
                page.wait_for_function("() => document.getElementById('composerAutoDecideToggle').getAttribute('aria-checked') === 'false'")
                page.wait_for_timeout(250)
                self.assertEqual(chip.text_content(), "Auto paused")
                self.assertTrue(any(c.get("auto_decide_cards") is False for c in patch_calls))
                c_off = page.evaluate(contrast_js, "#composerAutoDecideToggle")
                self.assertGreaterEqual(c_off["ratio"], 4.5, f"[{theme}] Auto toggle OFF contrast too low: {c_off}")
                c_paused = page.evaluate(contrast_js, ".action-card-auto-chip.is-paused")
                self.assertGreaterEqual(c_paused["ratio"], 4.5, f"[{theme}] Auto paused chip contrast too low: {c_paused}")

                # Reload -> persists OFF from GET /api/config
                page.reload(wait_until="domcontentloaded")
                page.evaluate(f"() => {{ document.documentElement.setAttribute('data-theme', {json.dumps(theme)}); }}")
                toggle = page.locator("#composerAutoDecideToggle")
                toggle.wait_for(state="visible", timeout=10000)
                page.wait_for_function("() => document.getElementById('composerAutoDecideToggle').getAttribute('aria-checked') === 'false'")
                rec_el = page.locator('.action-card[data-action-card-title="Deploy v2 now?"]')
                rec_el.wait_for(state="visible", timeout=10000)
                self.assertEqual(rec_el.locator(".action-card-auto-chip").text_content(), "Auto paused")

                # Wait for SSE listener to attach after reload, then turn Auto back ON
                page.wait_for_function("() => window.__mockSources.some(s => s.url === '/api/events')")
                page.evaluate("() => window.__emitSse('config', { auto_decide_cards: true, auto_decide_timeout_sec: 600 })")
                page.wait_for_function("() => document.getElementById('composerAutoDecideToggle').getAttribute('aria-checked') === 'true'")
                self.assertRegex(rec_el.locator(".action-card-auto-chip").text_content() or "", r"^Auto in \d+")

                # Click Dismiss on plain card -> notifies server
                page.locator('.action-card[data-action-card-title="Pick banner accent"] [data-action-card-dismiss]').click()
                page.wait_for_timeout(150)
                self.assertTrue(any(d.get("title") == "Pick banner accent" for d in dismiss_calls))

                # M5: clone a same-titled card stamped with a different thread_id and verify SSE only marks the matching thread
                page.evaluate("""() => {
                    const orig = document.querySelector('.action-card[data-action-card-title="Deploy v2 now?"]');
                    const clone = orig.cloneNode(true);
                    clone.setAttribute('data-action-card-key', 'ac_other_thread_same_title');
                    clone.setAttribute('data-action-thread-id', 'harness:other-thread-99');
                    clone.id = 'm5OtherThreadCard';
                    orig.parentNode.appendChild(clone);
                }""")

                # SSE action_card_auto_decided transitions ONLY the matching thread's card
                page.evaluate("""() => window.__emitSse('action_card_auto_decided', {
                    thread_id: 'harness:sess-auto-1',
                    title: 'Deploy v2 now?',
                    recommended_option_id: 'deploy',
                    recommended_label: 'Deploy Now',
                    decided_at: new Date().toISOString()
                })""")
                page.wait_for_function("() => { const el = document.querySelector('.action-card[data-action-thread-id=\"harness:sess-auto-1\"][data-action-card-title=\"Deploy v2 now?\"]'); return Boolean(el && el.classList.contains('is-auto-selected')); }", timeout=10000)
                other_decided = page.evaluate("() => document.getElementById('m5OtherThreadCard').classList.contains('is-auto-selected')")
                self.assertFalse(other_decided, "M5: SSE event for sess-auto-1 must NOT mark same-titled card in another thread")
                page.evaluate("() => { const n = document.getElementById('m5OtherThreadCard'); if (n) n.remove(); }")
                self.assertEqual(rec_el.locator(".action-card-auto-chip").count(), 0)
                self.assertIn("Auto-selected: Deploy Now", rec_el.locator(".action-card-decided-banner").text_content() or "")
                disabled_states = rec_el.locator(".action-card-opt, .action-card-btn-dismiss").evaluate_all("els => els.map(e => e.disabled)")
                self.assertTrue(disabled_states and all(disabled_states))
                c_auto_banner = page.evaluate(contrast_js, ".action-card.is-decided.is-auto-selected .action-card-decided-banner")
                self.assertGreaterEqual(c_auto_banner["ratio"], 4.5, f"[{theme}] Auto-selected banner contrast too low: {c_auto_banner}")

                # Transcript reload reconciliation (clean localStorage!)
                active_items_holder["items"] = items_reconciled
                page.evaluate("() => localStorage.clear()")
                page.reload(wait_until="domcontentloaded")
                page.evaluate(f"() => {{ document.documentElement.setAttribute('data-theme', {json.dumps(theme)}); }}")
                page.locator("#composerAutoDecideToggle").wait_for(state="visible", timeout=10000)
                rec_el2 = page.locator('.action-card[data-action-card-title="Deploy v2 now?"]')
                rec_el2.wait_for(state="visible", timeout=10000)
                rec_el2.wait_for(state="visible", timeout=10000)
                self.assertIn("is-auto-selected", rec_el2.get_attribute("class") or "")
                self.assertEqual(rec_el2.locator(".action-card-auto-chip").count(), 0)
                self.assertIn("Auto-selected: Deploy Now", rec_el2.locator(".action-card-decided-banner").text_content() or "")
                disabled_states2 = rec_el2.locator(".action-card-opt, .action-card-btn-dismiss").evaluate_all("els => els.map(e => e.disabled)")
                self.assertTrue(disabled_states2 and all(disabled_states2))

                browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_dark_theme_e2e(self) -> None:
        self._run_theme_flow("dark")

    def test_light_theme_e2e(self) -> None:
        self._run_theme_flow("light")


if __name__ == "__main__":
    unittest.main()
