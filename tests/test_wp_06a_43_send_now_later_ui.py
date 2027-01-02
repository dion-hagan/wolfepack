#!/usr/bin/env python3
"""Hermetic tests for wp-06a.43 Slice 2: Composer Send Now / Send Later UI.

Covers:
1. Asset hygiene (LF, no BOM, two-line index.html wiring, +2 max net lines of
   surface area, zero deletion of mounted composer DOM IDs, node --check,
   explicit attributeFilter on every MutationObserver, zero innerHTML/outerHTML
   document.write paths, token-only CSS with 44px phone touch targets).
2. Pure JS helper tests for window.WolfeDenSendMode in Node (delivery-mode
   normalization, delivery-state derivation, plain-English badges, busy cue,
   inline-edit validation, URL building, composer-item filtering, XSS-safe
   buildRow via an injected fake document).
3. Playwright E2E across Desktop (1440x900), iPad (1024x768) and iOS (390x844)
   in Dark and Light modes against a stub queue API: Send Now / Send Later
   toggle (PATCH), inline edit (PATCH prompt), Remove (DELETE), the busy cue,
   delivering-row lock, the Send-Later hold hook through the host mirror, XSS
   literal rendering, zero horizontal overflow and zero page errors.
"""
from __future__ import annotations

import copy
import glob
import http.server
import json
import os
import pathlib
import re
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
CSS_FILE = WOLFEDEN_DIR / "css" / "composer-send-mode.css"
JS_FILE = WOLFEDEN_DIR / "js" / "composer-send-mode.js"

# Composer DOM the module must never remove or re-parent (verified mounted in
# index.html; the module only injects new siblings).
PROTECTED_DOM_IDS = (
    "approvalBanner",
    "replyError",
    "composerMobileBar",
    "composerOptsToggle",
    "attachImgInput",
    "mentionChipsRow",
    "attachmentBar",
    "queuedMessagesBar",
    "composerAutocomplete",
    "composerBridgeStrip",
    "replyInput",
    "composerControls",
    "composerSseBadge",
    "composerActionMorph",
    "composerStopBtn",
    "replySend",
)

XSS_PAYLOAD = "<img src=x onerror=window.__wdXss=1>Hold this XSS payload"


# ---------------------------------------------------------------------------
# Stub queue API state (mirrors packages/wolfeden/queue_triage.py semantics)
# ---------------------------------------------------------------------------

_SEED_ITEMS = [
    {"id": "q_000000000001", "text": "Check the deploy logs and summarize failures",
     "status": "queued", "delivery_mode": "send_now", "sender": "human", "priority": "normal"},
    {"id": "q_000000000002", "text": XSS_PAYLOAD,
     "status": "deferred", "delivery_mode": "send_later", "sender": "human", "priority": "normal"},
    {"id": "q_000000000003", "text": "Ship the release notes",
     "status": "claimed", "delivery_mode": "send_now", "sender": "human", "priority": "normal"},
]
_SEED_CALLBACKS = [
    {"id": "cb_000000000001", "text": "callback noise must not render",
     "status": "queued", "delivery_mode": "send_now", "sender": "system", "priority": "normal"},
]

_API_STATE = {"calls": [], "items": copy.deepcopy(_SEED_ITEMS)}


def _reset_api_state() -> None:
    _API_STATE["calls"] = []
    _API_STATE["items"] = copy.deepcopy(_SEED_ITEMS)


def _wait_for_call(method: str, item_id: str | None = None, timeout: float = 8.0) -> dict:
    """Poll the stub's recorded calls for one issued by the page under test."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for c in list(_API_STATE["calls"]):
            if c.get("method") == method and (item_id is None or c.get("id") == item_id):
                return c
        time.sleep(0.1)
    raise AssertionError(
        f"no {method} call" + (f" for {item_id}" if item_id else "")
        + f" recorded within {timeout}s; calls={json.dumps(_API_STATE['calls'])}"
    )


_DELIVERY_LABELS = {
    "queued_next_turn": "Sending on next turn",
    "held_send_later": "Held (Send Later)",
    "delivering": "Sending now...",
    "delivered": "Delivered",
    "cancelled": "Cancelled",
}


def _delivery_state(raw: dict) -> str:
    st = str(raw.get("status", "")).lower()
    if st == "cancelled":
        return "cancelled"
    if st == "delivered":
        return "delivered"
    if st == "claimed":
        return "delivering"
    if st == "deferred" or raw.get("delivery_mode") == "send_later":
        return "held_send_later"
    return "queued_next_turn"


def _display_item(raw: dict, source: str = "composer") -> dict:
    state = _delivery_state(raw)
    out = dict(raw)
    out["delivery_mode"] = raw.get("delivery_mode") or "send_now"
    out["delivery_state"] = state
    out["delivery_label"] = _DELIVERY_LABELS.get(state, "Queued")
    out["can_defer"] = state in ("queued_next_turn", "held_send_later")
    out["can_dismiss"] = True
    out["source"] = source
    return out


# ---------------------------------------------------------------------------
# 1. Asset hygiene, monolith wiring & observer discipline
# ---------------------------------------------------------------------------


class TestSendModeAssetHygiene(unittest.TestCase):
    def test_assets_lf_no_bom_and_wired(self) -> None:
        for path in (CSS_FILE, JS_FILE, INDEX_HTML):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} has CRLF")

        html = INDEX_HTML.read_text(encoding="utf-8")
        css_reply = '<link rel="stylesheet" href="/css/reply-indicators.css">'
        css_send = '<link rel="stylesheet" href="/css/composer-send-mode.css">'
        css_wave1 = '<link rel="stylesheet" href="/css/ui-polish-wave1.css">'
        self.assertIn(css_reply, html)
        self.assertIn(css_send, html)
        self.assertIn(css_wave1, html)
        self.assertLess(html.index(css_reply), html.index(css_send))
        self.assertLess(html.index(css_send), html.index(css_wave1))
        self.assertIn(
            '<script src="/js/reply-indicators.js"></script>\n'
            '<script src="/js/composer-send-mode.js"></script>\n'
            '<script src="/js/ui-polish-wave1.js"></script>',
            html,
        )
        # Exactly two wiring lines: one <link> + one <script src>.
        self.assertEqual(html.count("composer-send-mode"), 2)

    def test_composer_dom_ids_stay_mounted(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        for dom_id in PROTECTED_DOM_IDS:
            self.assertIn(f'id="{dom_id}"', html, f"DOM ID #{dom_id} must stay mounted")

    def test_js_syntax_passes_node_check(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        proc = subprocess.run([node, "--check", str(JS_FILE)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

    def test_observer_and_render_discipline(self) -> None:
        src = JS_FILE.read_text(encoding="utf-8")
        observe_calls = re.findall(r"\.observe\([^;]+\);", src)
        self.assertGreater(len(observe_calls), 0, "Expected guarded MutationObserver calls")
        for call in observe_calls:
            if re.search(r"attributes\s*:\s*true", call):
                self.assertIn("attributeFilter", call, f"Bare attributes:true observer: {call}")
        # The Stop-button observer must filter to style only.
        self.assertIn('attributeFilter: ["style"]', src)
        self.assertIn("requestAnimationFrame", src)
        self.assertIn("let _syncing = false", src)

    def test_no_unsafe_html_rendering_paths(self) -> None:
        src = JS_FILE.read_text(encoding="utf-8")
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(forbidden, src, f"{forbidden} must never appear in the module")
        self.assertIn("textContent", src)
        self.assertIn("encodeURIComponent", src)

    def test_css_is_token_only_with_touch_targets(self) -> None:
        css = CSS_FILE.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css), "CSS must not contain hex color literals")
        self.assertNotIn("rgba(", css)
        self.assertNotIn("hsla(", css)
        self.assertGreaterEqual(css.count("var(--"), 30)
        self.assertIn("color-mix(in srgb, var(--", css)
        self.assertIn("@media (max-width: 1024px)", css)
        self.assertIn("@media (max-width: 600px)", css)
        self.assertIn("min-height: 44px", css)


# ---------------------------------------------------------------------------
# 2. Pure JS helper tests in Node
# ---------------------------------------------------------------------------


class TestSendModePureHelpers(unittest.TestCase):
    def _run_node(self, body: str) -> dict:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            sp = pathlib.Path(td) / "run.js"
            sp.write_text(body, encoding="utf-8", newline="\n")
            # Explicit UTF-8: node always emits UTF-8 and the locale default
            # (cp1252 on Windows) would mojibake non-ASCII helper output.
            proc = subprocess.run([node, str(sp)], capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            return json.loads(proc.stdout.strip())

    def test_pure_helpers(self) -> None:
        res = self._run_node(
            f"""
            const sm = require({json.dumps(JS_FILE.as_posix())});
            const out = {{}};
            out.norm = [sm.normalizeDeliveryMode(null), sm.normalizeDeliveryMode('SEND_LATER'),
                        sm.normalizeDeliveryMode('bogus'), sm.normalizeDeliveryMode(' send_later ')];
            out.toggle = [sm.toggleDeliveryMode('send_now'), sm.toggleDeliveryMode('send_later'),
                          sm.toggleDeliveryMode(null)];
            out.state = {{
              declaredWins: sm.deriveDeliveryState({{status: 'claimed', delivery_state: 'held_send_later'}}),
              cancelled: sm.deriveDeliveryState({{status: 'cancelled'}}),
              delivered: sm.deriveDeliveryState({{status: 'delivered'}}),
              claimed: sm.deriveDeliveryState({{status: 'claimed'}}),
              deferred: sm.deriveDeliveryState({{status: 'deferred'}}),
              laterMode: sm.deriveDeliveryState({{status: 'queued', delivery_mode: 'send_later'}}),
              default: sm.deriveDeliveryState({{status: 'queued', delivery_mode: 'send_now'}}),
              empty: sm.deriveDeliveryState(null),
            }};
            out.badge = {{
              serverLabel: sm.formatDeliveryBadge({{delivery_state: 'held_send_later', delivery_label: 'Custom Held Label'}}),
              fallback: sm.formatDeliveryBadge({{status: 'claimed'}}),
              next: sm.formatDeliveryBadge({{status: 'queued'}}),
              tones: [sm.formatDeliveryBadge({{delivery_state: 'queued_next_turn'}}).tone,
                      sm.formatDeliveryBadge({{delivery_state: 'held_send_later'}}).tone,
                      sm.formatDeliveryBadge({{delivery_state: 'delivering'}}).tone,
                      sm.formatDeliveryBadge({{delivery_state: 'delivered'}}).tone],
            }};
            out.edit = {{
              empty: sm.validateEditDraft('   '),
              longOk: sm.validateEditDraft('a'.repeat(32001)).ok,
              exactOk: sm.validateEditDraft('a'.repeat(32000)).ok,
              okTrim: sm.validateEditDraft('  hello world  '),
            }};
            out.cue = [sm.describeBusyCue(false, 'send_now'), sm.describeBusyCue(true, 'send_now'),
                       sm.describeBusyCue(true, 'send_later'), sm.describeBusyCue(true, null)];
            out.urls = {{q: sm.buildQueueUrl('sess e/1'), i: sm.buildItemUrl('t1', 'q_1')}};
            out.composer = [sm.isComposerItem({{id: 'q_abc'}}), sm.isComposerItem({{id: 'cb_abc'}}),
                            sm.isComposerItem({{id: 'ob_abc'}}), sm.isComposerItem({{id: 'q_1', source: 'callback'}})];
            out.oneLine = {{collapse: sm.oneLine('a\\n  b   c'), trunc: sm.oneLine('x'.repeat(200), 10), short: sm.oneLine('ok')}};
            out.thread = {{sess: sm.threadOfKey('session:sess_e2e'), council: sm.threadOfKey('council:abc'),
                          none: sm.threadOfKey(null), blank: sm.threadOfKey('session:  ')}};
            out.counts = {{
              mix: sm.buildCountsText([{{delivery_state: 'queued_next_turn'}}, {{delivery_state: 'queued_next_turn'}},
                                       {{delivery_state: 'held_send_later'}}, {{delivery_state: 'delivering'}}]),
              empty: sm.buildCountsText([]),
            }};

            // XSS-safe row builder through an injected fake document.
            function fakeEl(tag) {{
              const el = {{
                tagName: String(tag).toUpperCase(), className: '', textContent: '', title: '',
                type: '', value: '', disabled: false, children: [], attrs: {{}},
                appendChild(c) {{ el.children.push(c); return c; }},
                setAttribute(k, v) {{ el.attrs[k] = String(v); }},
                getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(el.attrs, k) ? el.attrs[k] : null; }},
              }};
              return el;
            }}
            const fakeDoc = {{createElement: fakeEl}};
            function walk(el, acc) {{ acc.push(el); (el.children || []).forEach(c => walk(c, acc)); return acc; }}
            function attrOf(nodes, action) {{
              for (const n of nodes) {{
                if (n.attrs && n.attrs['data-wd-sm-action'] === action) return n;
              }}
              return null;
            }}
            function classedOf(nodes, cls) {{
              for (const n of nodes) {{
                if (String(n.className).indexOf(cls) >= 0) return n;
              }}
              return null;
            }}
            const payload = '<img src=x onerror=window.__wdXss=1>Hold this XSS payload';
            const row = sm.buildRow(fakeDoc, {{id: 'q_1', text: payload, delivery_mode: 'send_now', status: 'queued'}});
            const claimedRow = sm.buildRow(fakeDoc, {{id: 'q_2', text: 'Ship notes', delivery_mode: 'send_now', status: 'claimed'}});
            const heldRow = sm.buildRow(fakeDoc, {{id: 'q_3', text: 'Held one', delivery_mode: 'send_later', status: 'deferred'}});
            const rowNodes = walk(row, []);
            out.row = {{
              tags: rowNodes.map(n => n.tagName),
              hasImgScript: rowNodes.some(n => n.tagName === 'IMG' || n.tagName === 'SCRIPT'),
              literal: rowNodes.some(n => String(n.textContent).indexOf(payload) >= 0),
              idAttr: row.attrs['data-wd-sm-id'],
              actions: rowNodes.filter(n => n.attrs && n.attrs['data-wd-sm-action']).map(n => n.attrs['data-wd-sm-action']),
              toggleLabel: attrOf(rowNodes, 'toggle') ? attrOf(rowNodes, 'toggle').textContent : '',
              badgeLabel: classedOf(rowNodes, 'wd-sm-badge') ? classedOf(rowNodes, 'wd-sm-badge').textContent : '',
            }};
            const claimedNodes = walk(claimedRow, []);
            out.claimedRow = {{
              editDisabled: attrOf(claimedNodes, 'edit') ? attrOf(claimedNodes, 'edit').disabled : null,
              toggleDisabled: attrOf(claimedNodes, 'toggle') ? attrOf(claimedNodes, 'toggle').disabled : null,
              removeDisabled: attrOf(claimedNodes, 'remove') ? attrOf(claimedNodes, 'remove').disabled : null,
            }};
            const heldNodes = walk(heldRow, []);
            out.heldRow = {{
              toggleLabel: attrOf(heldNodes, 'toggle') ? attrOf(heldNodes, 'toggle').textContent : '',
              badgeLabel: classedOf(heldNodes, 'wd-sm-badge') ? classedOf(heldNodes, 'wd-sm-badge').textContent : '',
            }};
            console.log(JSON.stringify(out));
            """
        )

        self.assertEqual(res["norm"], ["send_now", "send_later", "send_now", "send_later"])
        self.assertEqual(res["toggle"], ["send_later", "send_now", "send_later"])
        self.assertEqual(res["state"], {
            "declaredWins": "held_send_later",
            "cancelled": "cancelled",
            "delivered": "delivered",
            "claimed": "delivering",
            "deferred": "held_send_later",
            "laterMode": "held_send_later",
            "default": "queued_next_turn",
            "empty": "queued_next_turn",
        })
        self.assertEqual(res["badge"]["serverLabel"], {"state": "held_send_later", "label": "Custom Held Label", "tone": "held"})
        self.assertEqual(res["badge"]["fallback"], {"state": "delivering", "label": "Sending now...", "tone": "busy"})
        self.assertEqual(res["badge"]["next"]["label"], "Sending on next turn")
        self.assertEqual(res["badge"]["tones"], ["next", "held", "busy", "muted"])
        self.assertFalse(res["edit"]["empty"]["ok"])
        self.assertTrue(res["edit"]["empty"]["error"])
        self.assertFalse(res["edit"]["longOk"])
        self.assertTrue(res["edit"]["exactOk"])
        self.assertTrue(res["edit"]["okTrim"]["ok"])
        self.assertEqual(res["edit"]["okTrim"]["value"], "hello world")
        self.assertEqual([c["label"] for c in res["cue"]],
                         ["Sends immediately", "Sending on next turn", "Held (Send Later)", "Sending on next turn"])
        self.assertEqual([c["tone"] for c in res["cue"]], ["idle", "next", "held", "next"])
        self.assertEqual(res["urls"]["q"], "/api/sessions/sess%20e%2F1/queue")
        self.assertEqual(res["urls"]["i"], "/api/sessions/t1/queue/q_1")
        self.assertEqual(res["composer"], [True, False, False, False])
        self.assertEqual(res["oneLine"]["collapse"], "a b c")
        self.assertEqual(res["oneLine"]["trunc"], "x" * 10 + "…")
        self.assertEqual(res["oneLine"]["short"], "ok")
        self.assertEqual(res["thread"], {"sess": "sess_e2e", "council": "", "none": "", "blank": ""})
        self.assertEqual(res["counts"]["mix"], "2 sending on next turn · 1 held · 1 sending now")
        self.assertEqual(res["counts"]["empty"], "")
        # XSS-safe buildRow: no IMG/SCRIPT ever materializes; payload stays literal text.
        self.assertFalse(res["row"]["hasImgScript"])
        self.assertTrue(res["row"]["literal"])
        self.assertEqual(res["row"]["idAttr"], "q_1")
        self.assertEqual(res["row"]["actions"], ["edit", "toggle", "remove", "overflow"])
        self.assertEqual(res["row"]["toggleLabel"], "Hold")
        self.assertEqual(res["row"]["badgeLabel"], "Sending on next turn")
        self.assertTrue(res["claimedRow"]["editDisabled"])
        self.assertTrue(res["claimedRow"]["toggleDisabled"])
        self.assertFalse(res["claimedRow"]["removeDisabled"])
        # wp-ef7.3: Held rows show "Resume" as their contextual primary CTA.
        self.assertEqual(res["heldRow"]["toggleLabel"], "Resume")
        self.assertEqual(res["heldRow"]["badgeLabel"], "Held (Send Later)")


# ---------------------------------------------------------------------------
# 3. Playwright E2E (stub queue API) across viewports x themes
# ---------------------------------------------------------------------------


def _find_playwright():
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        candidates = [pathlib.Path.home() / "AppData" / "Local" / "ms-playwright"]
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            candidates.append(pathlib.Path(local_appdata) / "ms-playwright")
        user_profile = os.environ.get("USERPROFILE")
        if user_profile:
            candidates.append(pathlib.Path(user_profile) / "AppData" / "Local" / "ms-playwright")
        # Sandboxed agents can have HOME/LOCALAPPDATA redirected to a temp dir;
        # scan the real user profiles for an installed browser (first hit with
        # a chromium* directory wins) so E2E still runs there.
        for match in sorted(glob.glob("C:/Users/*/AppData/Local/ms-playwright")):
            candidates.append(pathlib.Path(match))
        for cand in candidates:
            try:
                if cand.is_dir() and any(p.name.startswith("chromium") for p in cand.iterdir()):
                    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cand)
                    break
            except OSError:
                continue
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except Exception:
        return None


class TestSendModePlaywrightE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        sync_pw = _find_playwright()
        if sync_pw is None:
            raise unittest.SkipTest("Playwright not installed")
        cls._sync_pw = staticmethod(sync_pw)

        class _QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(WOLFEDEN_DIR), **kwargs)

            def _send_json(self, code: int, payload: dict) -> None:
                data = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _queue_parts(self):
                p = self.path.split("?")[0]
                parts = [seg for seg in p.split("/") if seg != ""]
                if len(parts) >= 4 and parts[0] == "api" and parts[1] == "sessions" and parts[3] == "queue":
                    return parts[2], parts[4:]
                return None, None

            def _read_body(self) -> dict:
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    length = 0
                if length <= 0:
                    return {}
                try:
                    parsed = json.loads(self.rfile.read(length).decode("utf-8"))
                    return parsed if isinstance(parsed, dict) else {}
                except Exception:
                    return {}

            def do_GET(self):  # noqa: N802
                tid, rest = self._queue_parts()
                if tid is not None and not rest:
                    query = self.path.split("?")[1] if "?" in self.path else ""
                    include_claimed = "include_claimed=1" in query
                    composer = []
                    for it in _API_STATE["items"]:
                        if str(it.get("status", "")).lower() == "claimed" and not include_claimed:
                            continue
                        composer.append(_display_item(it))
                    callbacks = [_display_item(it, source="callback") for it in _SEED_CALLBACKS]
                    items_all = composer + callbacks
                    _API_STATE["calls"].append({"method": "GET", "tid": tid})
                    self._send_json(200, {
                        "ok": True, "thread_id": tid,
                        "composer": composer, "callbacks": callbacks, "items": items_all,
                        "counts": {
                            "total": len(items_all),
                            "queued": len(composer),
                            "deferred": sum(1 for i in composer if i.get("status") == "deferred"),
                            "composer": len(composer),
                            "callbacks": len(callbacks),
                        },
                        "preamble": "",
                    })
                    return
                if self.path.split("?")[0] == "/api/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    return
                if self.path.split("?")[0] == "/api/alphas/avatar-config":
                    self._send_json(200, {"ok": True, "config": {
                        "alpha_auto_pfp_enabled": True, "style_words": [],
                        "stale_style_handles": [], "stale_style_count": 0,
                        "available_handles": [],
                    }})
                    return
                if self.path.startswith("/api/"):
                    self._send_json(200, {"ok": True, "sessions": [], "projects": [], "alphas": [],
                                          "councils": [], "beads": [], "items": [], "schedules": [],
                                          "proposals": [], "nodes": []})
                    return
                if self.path == "/":
                    self.path = "/index.html"
                super().do_GET()

            def do_POST(self):  # noqa: N802
                tid, rest = self._queue_parts()
                if tid is not None and not rest:
                    body = self._read_body()
                    _API_STATE["calls"].append({"method": "POST", "tid": tid, "body": body})
                    item = {
                        "id": "q_000000000099",
                        "text": str(body.get("text") or ""),
                        "status": "queued",
                        "delivery_mode": "send_later" if body.get("delivery_mode") == "send_later" else "send_now",
                        "sender": body.get("sender") or "human",
                        "priority": body.get("priority") or "normal",
                    }
                    _API_STATE["items"].append(item)
                    self._send_json(200, {"ok": True, "thread_id": tid, "item": _display_item(item)})
                    return
                self._send_json(200, {"ok": True})

            def do_PATCH(self):  # noqa: N802
                tid, rest = self._queue_parts()
                if tid is not None and len(rest) == 1:
                    item_id = rest[0]
                    body = self._read_body()
                    _API_STATE["calls"].append({"method": "PATCH", "tid": tid, "id": item_id, "body": body})
                    target = next((it for it in _API_STATE["items"] if it["id"] == item_id), None)
                    if target is None:
                        self._send_json(404, {"ok": False, "error": "not found", "code": "not_found"})
                        return
                    if str(target.get("status", "")).lower() == "claimed":
                        self._send_json(409, {"ok": False, "error": "item already claimed", "code": "conflict"})
                        return
                    prompt = body.get("prompt") if body.get("prompt") is not None else body.get("text")
                    if prompt is not None:
                        v = str(prompt).strip()
                        if not v:
                            self._send_json(400, {"ok": False, "error": "empty prompt", "code": "invalid_request"})
                            return
                        if len(v) > 32000:
                            self._send_json(400, {"ok": False, "error": "too long", "code": "invalid_request"})
                            return
                        target["text"] = v
                    mode = body.get("delivery_mode")
                    if mode == "send_now":
                        target["delivery_mode"] = "send_now"
                        target["status"] = "queued"
                    elif mode == "send_later":
                        target["delivery_mode"] = "send_later"
                        target["status"] = "deferred"
                    self._send_json(200, {"ok": True, "thread_id": tid, "item": _display_item(target)})
                    return
                self._send_json(200, {"ok": True})

            def do_DELETE(self):  # noqa: N802
                tid, rest = self._queue_parts()
                if tid is not None and len(rest) == 1:
                    item_id = rest[0]
                    _API_STATE["calls"].append({"method": "DELETE", "tid": tid, "id": item_id})
                    _API_STATE["items"] = [it for it in _API_STATE["items"] if it["id"] != item_id]
                    self._send_json(200, {"ok": True, "thread_id": tid, "cancelled": True, "source": "composer"})
                    return
                self._send_json(200, {"ok": True})

            def log_message(self, format, *args):  # noqa: A002
                return

        class _ThreadedServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        cls._httpd = _ThreadedServer(("127.0.0.1", 0), _QuietHandler)
        cls._port = cls._httpd.server_address[1]
        cls._base_url = f"http://127.0.0.1:{cls._port}"
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_httpd"):
            cls._httpd.shutdown()
            cls._httpd.server_close()

    def test_send_now_later_ui_dark_and_light(self) -> None:
        viewports = [
            ("desktop", 1440, 900),
            ("ipad", 1024, 768),
            ("ios", 390, 844),
        ]
        themes = ("dark", "light")

        with self._sync_pw() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, width, height in viewports:
                    for theme in themes:
                        with self.subTest(viewport=vp_name, theme=theme):
                            _reset_api_state()
                            ctx = browser.new_context(viewport={"width": width, "height": height})
                            ctx.add_init_script(
                                f"try {{ localStorage.setItem('wolfeden_theme', '{theme}'); "
                                f"localStorage.setItem('wolfeden_ui_mode', 'standard'); "
                                f"localStorage.removeItem('wolfeden_color_theme'); "
                                f"localStorage.removeItem('wolfeden_composer_send_mode'); }} catch (e) {{}}"
                            )
                            page = ctx.new_page()
                            page_errors = []
                            page.on("pageerror", lambda e: page_errors.append(str(e)))

                            page.goto(f"{self._base_url}/", wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_timeout(400)

                            # 1. Module loaded; seg injected inside #composerActionMorph;
                            #    tray injected directly above .composer-box; no composer ID lost.
                            setup = page.evaluate("""() => {
                              const sm = window.WolfeDenSendMode;
                              const seg = document.getElementById('composerSendModeSeg');
                              const morph = document.getElementById('composerActionMorph');
                              const tray = document.getElementById('composerSendModeTray');
                              const input = document.getElementById('replyInput');
                              const box = input ? input.closest('.composer-box') : null;
                              return {
                                api: Boolean(sm),
                                seg: Boolean(seg),
                                segInMorph: Boolean(seg && morph && seg.parentElement === morph),
                                tray: Boolean(tray),
                                trayAboveBox: Boolean(tray && box && tray.nextElementSibling === box),
                                ids: ['replyInput', 'replySend', 'composerStopBtn', 'queuedMessagesBar',
                                      'composerControls', 'composerBridgeStrip', 'composerSseBadge',
                                      'approvalBanner', 'replyError'].map(i => Boolean(document.getElementById(i))),
                              };
                            }""")
                            self.assertTrue(setup["api"], f"{vp_name}/{theme}: WolfeDenSendMode missing")
                            self.assertTrue(setup["seg"], f"{vp_name}/{theme}: seg control missing")
                            self.assertTrue(setup["segInMorph"], f"{vp_name}/{theme}: seg not inside #composerActionMorph")
                            self.assertTrue(setup["tray"], f"{vp_name}/{theme}: tray missing")
                            self.assertTrue(setup["trayAboveBox"], f"{vp_name}/{theme}: tray not above .composer-box")
                            self.assertTrue(all(setup["ids"]), f"{vp_name}/{theme}: composer DOM ID lost: {setup['ids']}")

                            # 2. wp-ef7.3: Hydrate the seeded thread -> 4 unified rows (3 composer + 1 callback),
                            #    with ready items first and Held item below the divider.
                            page.evaluate("window.WolfeDenSendMode.onThreadSwitch('sess_e2e')")
                            page.wait_for_function(
                                "document.querySelectorAll('#composerSendModeTray .wd-sm-row').length === 4",
                                timeout=10000,
                            )
                            rows = page.evaluate("""() => Array.from(
                              document.querySelectorAll('#composerSendModeTray .wd-sm-row')).map(r => ({
                                id: r.getAttribute('data-wd-sm-id'),
                                badge: (r.querySelector('.wd-sm-badge') || {}).textContent || '',
                                text: (r.querySelector('.wd-sm-text') || {}).textContent || '',
                              }))""")
                            self.assertEqual([r["id"] for r in rows],
                                             ["q_000000000001", "q_000000000003", "cb_000000000001", "q_000000000002"],
                                             f"{vp_name}/{theme}: unified row order/ids")
                            self.assertEqual([r["badge"] for r in rows],
                                             ["Sending on next turn", "Sending now...", "Sending on next turn", "Held (Send Later)"],
                                             f"{vp_name}/{theme}: plain-English badges")
                            self.assertEqual(rows[0]["text"], "Check the deploy logs and summarize failures")
                            self.assertTrue(
                                page.evaluate("Boolean(document.querySelector('#composerSendModeTray .wd-uq-divider'))"),
                                f"{vp_name}/{theme}: Held divider missing",
                            )

                            # 3. XSS payload renders as literal text; nothing executed, no img/script node.
                            xss = page.evaluate("""() => ({
                              fired: Boolean(window.__wdXss),
                              media: document.querySelectorAll('#composerSendModeTray img, #composerSendModeTray script').length,
                              literal: (document.querySelector('#composerSendModeTray .wd-sm-row[data-wd-sm-id="q_000000000002"] .wd-sm-text') || {}).textContent || '',
                            })""")
                            self.assertFalse(xss["fired"], f"{vp_name}/{theme}: XSS payload executed")
                            self.assertEqual(xss["media"], 0, f"{vp_name}/{theme}: media node injected")
                            self.assertIn("<img src=x onerror=window.__wdXss=1>", xss["literal"],
                                          f"{vp_name}/{theme}: payload not literal text")

                            # 4. Zero horizontal overflow.
                            overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                            self.assertLessEqual(overflow, 1, f"{vp_name}/{theme} overflow: {overflow}px")

                            # 5. Busy cue: stop button visible -> next-turn label; Send Later -> held label;
                            #    idle -> "Sends immediately".
                            page.evaluate("document.getElementById('composerStopBtn').style.display = 'inline-flex'")
                            page.wait_for_function(
                                "document.getElementById('composerSendModeCue').textContent === 'Sending on next turn'",
                                timeout=5000,
                            )
                            page.evaluate("""() => document.querySelector('#composerSendModeSeg [data-wd-sm-mode="send_later"]').click()""")
                            page.wait_for_function(
                                "document.getElementById('composerSendModeCue').textContent === 'Held (Send Later)'",
                                timeout=5000,
                            )
                            page.evaluate("document.getElementById('composerStopBtn').style.display = 'none'")
                            page.wait_for_function(
                                "document.getElementById('composerSendModeCue').textContent === 'Sends immediately'",
                                timeout=5000,
                            )
                            page.evaluate("""() => document.querySelector('#composerSendModeSeg [data-wd-sm-mode="send_now"]').click()""")
                            page.wait_for_timeout(150)
                            cue = page.evaluate("document.getElementById('composerSendModeCue').textContent")
                            self.assertEqual(cue, "Sends immediately", f"{vp_name}/{theme}: cue did not reset")

                            # 6. Delivering row is locked for edit/toggle but removable.
                            locked = page.evaluate("""() => {
                              const row = document.querySelector('#composerSendModeTray .wd-sm-row[data-wd-sm-id="q_000000000003"]');
                              if (!row) return null;
                              const m = {};
                              row.querySelectorAll('button[data-wd-sm-action]').forEach(b => { m[b.getAttribute('data-wd-sm-action')] = b.disabled; });
                              return m;
                            }""")
                            self.assertIsNotNone(locked, f"{vp_name}/{theme}: delivering row missing")
                            self.assertTrue(locked["edit"], f"{vp_name}/{theme}: Edit should lock while delivering")
                            self.assertTrue(locked["toggle"], f"{vp_name}/{theme}: toggle should lock while delivering")
                            self.assertFalse(locked["remove"], f"{vp_name}/{theme}: Remove should stay available")

                            # 7. Quick Hold toggle on a queued row -> PATCH delivery_mode -> badge flips.
                            page.evaluate("""() => document.querySelector('#composerSendModeTray .wd-sm-row[data-wd-sm-id="q_000000000001"] [data-wd-sm-action="toggle"]').click()""")
                            call = _wait_for_call("PATCH", "q_000000000001")
                            self.assertEqual(call["body"].get("delivery_mode"), "send_later",
                                             f"{vp_name}/{theme}: toggle PATCH body")
                            page.wait_for_function(
                                """() => { const b = document.querySelector('#composerSendModeTray .wd-sm-row[data-wd-sm-id="q_000000000001"] .wd-sm-badge');
                                     return b && b.textContent === 'Held (Send Later)'; }""",
                                timeout=8000,
                            )

                            # 8. Inline edit: empty draft is rejected client-side; a valid save PATCHes prompt.
                            page.evaluate("""() => document.querySelector('#composerSendModeTray .wd-sm-row[data-wd-sm-id="q_000000000002"] [data-wd-sm-action="edit"]').click()""")
                            page.wait_for_function(
                                "() => Boolean(document.querySelector('#composerSendModeTray textarea.wd-sm-edit-input'))",
                                timeout=5000,
                            )
                            draft = page.evaluate(
                                "() => document.querySelector('#composerSendModeTray textarea.wd-sm-edit-input').value")
                            self.assertEqual(draft, XSS_PAYLOAD, f"{vp_name}/{theme}: edit draft prefilled with item text")
                            page.evaluate("""() => {
                              const ta = document.querySelector('#composerSendModeTray textarea.wd-sm-edit-input');
                              ta.value = '   ';
                              ta.dispatchEvent(new Event('input', {bubbles: true}));
                              document.querySelector('#composerSendModeTray [data-wd-sm-action="save"]').click();
                            }""")
                            page.wait_for_timeout(250)
                            err = page.evaluate(
                                "() => (document.querySelector('#composerSendModeTray .wd-sm-edit-error') || {}).textContent || ''")
                            self.assertTrue(err.strip(), f"{vp_name}/{theme}: empty draft not rejected")
                            patch_ids = [c.get("id") for c in _API_STATE["calls"] if c.get("method") == "PATCH"]
                            self.assertNotIn("q_000000000002", patch_ids,
                                             f"{vp_name}/{theme}: empty draft must not PATCH")
                            page.evaluate("""() => {
                              const ta = document.querySelector('#composerSendModeTray textarea.wd-sm-edit-input');
                              ta.value = 'Resend the weekly digest';
                              ta.dispatchEvent(new Event('input', {bubbles: true}));
                              document.querySelector('#composerSendModeTray [data-wd-sm-action="save"]').click();
                            }""")
                            call = _wait_for_call("PATCH", "q_000000000002")
                            self.assertEqual(call["body"].get("prompt"), "Resend the weekly digest",
                                             f"{vp_name}/{theme}: save PATCH body")
                            page.wait_for_function(
                                """() => { const t = document.querySelector('#composerSendModeTray .wd-sm-row[data-wd-sm-id="q_000000000002"] .wd-sm-text');
                                     return t && t.textContent === 'Resend the weekly digest'; }""",
                                timeout=8000,
                            )

                            # 9. Cancel closes the editor without any further PATCH.
                            before = len([c for c in _API_STATE["calls"] if c.get("method") == "PATCH"])
                            page.evaluate("""() => document.querySelector('#composerSendModeTray .wd-sm-row[data-wd-sm-id="q_000000000001"] [data-wd-sm-action="edit"]').click()""")
                            page.wait_for_function(
                                "() => Boolean(document.querySelector('#composerSendModeTray textarea.wd-sm-edit-input'))",
                                timeout=5000,
                            )
                            page.evaluate("""() => document.querySelector('#composerSendModeTray [data-wd-sm-action="cancel"]').click()""")
                            page.wait_for_function(
                                "() => !document.querySelector('#composerSendModeTray textarea.wd-sm-edit-input')",
                                timeout=5000,
                            )
                            after = len([c for c in _API_STATE["calls"] if c.get("method") == "PATCH"])
                            self.assertEqual(after, before, f"{vp_name}/{theme}: cancel must not PATCH")

                            # 10. Remove the delivering row -> DELETE -> tray drops to 3 unified rows.
                            page.evaluate("""() => document.querySelector('#composerSendModeTray .wd-sm-row[data-wd-sm-id="q_000000000003"] [data-wd-sm-action="remove"]').click()""")
                            _wait_for_call("DELETE", "q_000000000003")
                            page.wait_for_function(
                                "document.querySelectorAll('#composerSendModeTray .wd-sm-row').length === 3",
                                timeout=8000,
                            )

                            # 11. Hold hook: with Send Later selected, a host-mirrored local enqueue is
                            #     PATCHed to send_later on its server mirror id.
                            page.evaluate("window.WolfeDenSendMode.setMode('send_later')")
                            page.evaluate("""() => window.WolfeDenComposerQueue.onLocalEnqueue(
                              'session:sess_e2e', {id: 'q_local_e2e_1', message: 'hold me via composer mirror'})""")
                            _wait_for_call("POST")
                            hold_call = _wait_for_call("PATCH", "q_000000000099", timeout=10.0)
                            self.assertEqual(hold_call["body"].get("delivery_mode"), "send_later",
                                             f"{vp_name}/{theme}: hold hook PATCH body")

                            # 12. iOS touch targets: seg buttons and row pills are >= 44px tall.
                            if width == 390:
                                touch = page.evaluate("""() => {
                                  const segBtn = document.querySelector('#composerSendModeSeg .wd-sm-seg-btn');
                                  const rowBtn = document.querySelector('#composerSendModeTray .wd-sm-btn');
                                  return {
                                    seg: segBtn ? getComputedStyle(segBtn).minHeight : null,
                                    btn: rowBtn ? getComputedStyle(rowBtn).minHeight : null,
                                  };
                                }""")
                                self.assertEqual(touch["seg"], "44px", f"{vp_name}/{theme}: seg touch target")
                                self.assertEqual(touch["btn"], "44px", f"{vp_name}/{theme}: row button touch target")

                            # 13. Composer DOM still intact after all interactions.
                            still = page.evaluate("""() => ['replyInput', 'replySend', 'composerStopBtn',
                              'queuedMessagesBar', 'composerActionMorph'].map(i => Boolean(document.getElementById(i)))""")
                            self.assertTrue(all(still), f"{vp_name}/{theme}: composer DOM ID lost late: {still}")

                            self.assertEqual(page_errors, [], f"{vp_name}/{theme} page errors: {page_errors}")
                            ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()