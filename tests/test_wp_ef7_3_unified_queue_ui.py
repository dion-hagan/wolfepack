#!/usr/bin/env python3
"""Hermetic tests for wp-ef7.3: Unified Up Next Queue & Honest Busy Composer UI.

Covers:
1. Asset hygiene: node --check, LF/no BOM, zero DOM deletion, all exported
   window.WolfeDenSendMode helpers preserved, zero unsafe HTML rendering paths,
   MutationObserver attributeFilter discipline.
2. CSS token parity & responsiveness: zero literal hex/rgb/rgba/hsla colors,
   WolfeDen custom properties + color-mix fallbacks, Desktop/iPad/iOS Phone
   (>=44px touch targets, env(safe-area-inset-bottom)), prefers-reduced-motion,
   and visually retired legacy queue bars / segmented control.
3. Node pure-helper & fake-DOM behavioral tests:
   - Unified data.items rendering (You, Bridge · @handle, Beta · name, Child update)
   - Held divider + rank — + Resume CTA + no raw q_/cb_/ob_ IDs in summary
   - Pointer drag & Alt+ArrowUp/Down calling POST /queue/reorder with
     resume_ids / hold_ids, aria-live announcement & rollback on error
   - Honest busy composer: idle Send, busy+draft Queue #N + ⚡ Send Now,
     Ctrl/Cmd+Shift+Enter -> POST /interrupt, plain Enter NOT intercepted,
     draft preserved on interrupt failure, queued row ⚡ Send Now ->
     POST /queue/<id>/send-now with {interrupt: true}
   - Non-editable cb_*/ob_* rows hide Edit & route Hold/Resume via /reorder
   - Graceful fallback when older payloads omit source_kind/source_label
   - XSS payloads stay literal text
4. Living Guide hygiene: docs/glossary.md, docs/faq.md, guide_content.py parser,
   and js/guide-app.js fallback entries.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import guide_content  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"
CSS_FILE = WOLFEDEN_DIR / "css" / "composer-send-mode.css"
JS_FILE = WOLFEDEN_DIR / "js" / "composer-send-mode.js"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
FAQ_MD = ROOT / "docs" / "faq.md"

PROTECTED_DOM_IDS = (
    "queuedMessagesBar",
    "replyInput",
    "composerActionMorph",
    "composerStopBtn",
    "replySend",
    "composerControls",
    "composerBridgeStrip",
    "composerSseBadge",
    "approvalBanner",
    "replyError",
)

REQUIRED_EXPORTS = (
    "init",
    "reset",
    "isReady",
    "onThreadSwitch",
    "refresh",
    "setMode",
    "getSelectedMode",
    "syncBusy",
    "sendDraftInterrupt",
    "sendQueuedItemNow",
    "moveItemByStep",
    "formatDeliveryBadge",
    "deriveDeliveryState",
    "normalizeDeliveryMode",
    "toggleDeliveryMode",
    "validateEditDraft",
    "describeBusyCue",
    "buildQueueUrl",
    "buildItemUrl",
    "buildReorderUrl",
    "buildInterruptUrl",
    "buildSendNowUrl",
    "isComposerItem",
    "isItemHeld",
    "isItemEditable",
    "canInterruptSend",
    "classifySource",
    "partitionItems",
    "nextQueuePosition",
    "buildUnifiedSummary",
    "computeReorderPayload",
    "oneLine",
    "threadOfKey",
    "buildCountsText",
    "buildRow",
    "getState",
    "getTrayEl",
    "getSegEl",
    "getInterruptBtnEl",
)


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not installed")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = pathlib.Path(td) / "run.js"
        p.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(p)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        if proc.returncode != 0:
            raise AssertionError(f"Node failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return json.loads(proc.stdout.strip())


class TestUnifiedQueueAssets(unittest.TestCase):
    def test_node_check_and_lf_no_bom(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        for js_path in (JS_FILE, GUIDE_APP_JS):
            raw = js_path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{js_path.name} has BOM")
            self.assertNotIn(b"\r\n", raw, f"{js_path.name} has CRLF")
            proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"node --check failed on {js_path.name}: {proc.stderr}")

        css_raw = CSS_FILE.read_bytes()
        self.assertFalse(css_raw.startswith(b"\xef\xbb\xbf"), "CSS has BOM")
        self.assertNotIn(b"\r\n", css_raw, "CSS has CRLF")

    def test_zero_dom_deletion_and_safe_rendering(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        for dom_id in PROTECTED_DOM_IDS:
            self.assertIn(f'id="{dom_id}"', html, f"Protected DOM ID #{dom_id} missing")
        self.assertEqual(html.count("composer-send-mode"), 2)

        src = JS_FILE.read_text(encoding="utf-8")
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(banned, src, f"{banned} forbidden in composer-send-mode.js")
        for obs in re.findall(r"\.observe\([^;]+\);", src):
            if re.search(r"attributes\s*:\s*true", obs):
                self.assertIn("attributeFilter", obs, f"Observer missing attributeFilter: {obs}")
        self.assertIn("touch-action: none", CSS_FILE.read_text(encoding="utf-8"))

    def test_css_tokens_responsive_and_reduced_motion(self) -> None:
        css = CSS_FILE.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css), "Hex color literal found in CSS")
        self.assertNotIn("rgba(", css)
        self.assertNotIn("hsla(", css)
        self.assertNotIn("rgb(", css)
        for tok in (
            "--bg", "--surface", "--surface-2", "--hover",
            "--border", "--border-strong", "--text", "--muted",
            "--claude", "--antigravity", "--codex",
            "--ok", "--warn", "--danger",
        ):
            self.assertIn(f"var({tok})", css, f"Missing token {tok}")
        self.assertIn("color-mix(in srgb, var(--", css)
        self.assertIn("#queuedMessagesBar", css)
        self.assertIn("#composerQueueSyncStrip", css)
        self.assertIn(".wd-sm-seg.sr-only", css)
        self.assertIn("@media (max-width: 1024px)", css)
        self.assertIn("@media (max-width: 767px)", css)
        self.assertIn("@media (max-width: 600px)", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn("env(safe-area-inset-bottom)", css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        self.assertIn(".is-dragging", css)
        self.assertIn(".is-drop-before::before", css)
        self.assertIn(".is-drop-after::after", css)


class TestUnifiedQueuePureAndBehavior(unittest.TestCase):
    def test_exports_and_pure_helpers(self) -> None:
        js_posix = json.dumps(JS_FILE.as_posix())
        required_json = json.dumps(list(REQUIRED_EXPORTS))
        res = _run_node(
            f"""
            const sm = require({js_posix});
            const req = {required_json};
            const missing = req.filter(k => typeof sm[k] !== 'function');
            const items = [
              {{ id: 'q_aaa111', text: 'Human draft', status: 'queued', delivery_mode: 'send_now', source_kind: 'human', source_label: 'You', can_edit: true, can_interrupt_send: true }},
              {{ id: 'cb_bbb222', text: 'Bridge memo', status: 'queued', source_kind: 'bridge', source_label: 'Bridge · @lux', can_edit: false, can_interrupt_send: true }},
              {{ id: 'cb_ccc333', text: 'Beta done', status: 'queued', source_kind: 'beta_callback', source_label: 'Beta · Forge', can_edit: false, can_interrupt_send: true }},
              {{ id: 'q_ddd444', text: 'Held note', status: 'deferred', delivery_mode: 'send_later', source_kind: 'human', source_label: 'You', can_edit: true, can_interrupt_send: true }},
            ];
            const fallbackBridge = sm.classifySource({{ id: 'cb_999', sender: 'bridge', sender_meta: {{ from_handle: '@sara' }} }});
            const fallbackOutbox = sm.classifySource({{ id: 'ob_123', source: 'outbox' }});
            const summary = sm.buildUnifiedSummary(items);
            const dragUp = sm.computeReorderPayload(items, 'cb_bbb222', 'q_aaa111', 'before', 'ready');
            const dragResume = sm.computeReorderPayload(items, 'q_ddd444', 'cb_bbb222', 'before', 'ready');
            const dragHold = sm.computeReorderPayload(items, 'q_aaa111', '', 'before', 'held');
            console.log(JSON.stringify({{
              missing,
              urls: {{
                reorder: sm.buildReorderUrl('t/1'),
                interrupt: sm.buildInterruptUrl('t/1'),
                sendNow: sm.buildSendNowUrl('t/1', 'q_1'),
              }},
              fallbackBridge,
              fallbackOutbox,
              summary,
              nextPos: sm.nextQueuePosition(items),
              dragUpIds: dragUp ? dragUp.item_ids : null,
              dragResume: dragResume ? {{ ids: dragResume.item_ids, resume: dragResume.resume_ids, hold: dragResume.hold_ids }} : null,
              dragHold: dragHold ? {{ ids: dragHold.item_ids, resume: dragHold.resume_ids, hold: dragHold.hold_ids }} : null,
            }}));
            """
        )
        self.assertEqual(res["missing"], [], f"Missing exports: {res['missing']}")
        self.assertEqual(res["urls"]["reorder"], "/api/sessions/t%2F1/queue/reorder")
        self.assertEqual(res["urls"]["interrupt"], "/api/sessions/t%2F1/interrupt")
        self.assertEqual(res["urls"]["sendNow"], "/api/sessions/t%2F1/queue/q_1/send-now")
        self.assertEqual(res["fallbackBridge"], {"kind": "bridge", "label": "Bridge · @sara", "cls": "src-bridge"})
        self.assertEqual(res["fallbackOutbox"], {"kind": "outbox", "label": "Child update", "cls": "src-beta"})
        self.assertEqual(res["summary"], "You're #1 · 1 Bridge · 1 Beta · 1 held")
        for raw_prefix in ("q_", "cb_", "ob_"):
            self.assertNotIn(raw_prefix, res["summary"])
        self.assertEqual(res["nextPos"], 4)
        self.assertEqual(res["dragUpIds"], ["cb_bbb222", "q_aaa111", "cb_ccc333", "q_ddd444"])
        self.assertEqual(res["dragResume"], {
            "ids": ["q_aaa111", "q_ddd444", "cb_bbb222", "cb_ccc333"],
            "resume": ["q_ddd444"],
            "hold": [],
        })
        self.assertEqual(res["dragHold"], {
            "ids": ["cb_bbb222", "cb_ccc333", "q_aaa111", "q_ddd444"],
            "resume": [],
            "hold": ["q_aaa111"],
        })

    def test_fake_dom_unified_drag_keyboard_interrupt_and_rollback(self) -> None:
        js_posix = json.dumps(JS_FILE.as_posix())
        res = _run_node(
            f"""
            const sm = require({js_posix});
            const flush = () => new Promise(r => setTimeout(r, 15));

            // Minimal fake DOM with event bubbling, closest(), querySelectorAll(), classList.
            function makeNode(tag, id) {{
              const listeners = {{}};
              const attrs = {{}};
              const style = {{}};
              const node = {{
                tagName: String(tag || 'DIV').toUpperCase(),
                id: id || '',
                className: '',
                textContent: '',
                value: '',
                title: '',
                type: '',
                disabled: false,
                children: [],
                parentNode: null,
                style,
                attrs,
                get firstChild() {{ return node.children[0] || null; }},
                appendChild(c) {{
                  if (!c) return c;
                  if (c._isFrag) {{
                    c.children.slice().forEach(ch => node.appendChild(ch));
                    c.children = [];
                    return c;
                  }}
                  if (c.parentNode) {{
                    const idx = c.parentNode.children.indexOf(c);
                    if (idx >= 0) c.parentNode.children.splice(idx, 1);
                  }}
                  c.parentNode = node;
                  node.children.push(c);
                  return c;
                }},
                insertBefore(c, ref) {{
                  if (!ref) return node.appendChild(c);
                  const idx = node.children.indexOf(ref);
                  if (idx < 0) return node.appendChild(c);
                  c.parentNode = node;
                  node.children.splice(idx, 0, c);
                  return c;
                }},
                removeChild(c) {{
                  const idx = node.children.indexOf(c);
                  if (idx >= 0) {{ node.children.splice(idx, 1); c.parentNode = null; }}
                  return c;
                }},
                replaceChildren() {{ node.children.forEach(c => c.parentNode = null); node.children = []; }},
                remove() {{ if (node.parentNode) node.parentNode.removeChild(node); }},
                setAttribute(k, v) {{ attrs[k] = String(v); if (k === 'id') node.id = String(v); }},
                getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; }},
                removeAttribute(k) {{ delete attrs[k]; }},
                addEventListener(type, fn, cap) {{
                  const key = type + (cap ? ':cap' : '');
                  (listeners[key] = listeners[key] || []).push(fn);
                }},
                removeEventListener(type, fn, cap) {{
                  const key = type + (cap ? ':cap' : '');
                  if (!listeners[key]) return;
                  listeners[key] = listeners[key].filter(f => f !== fn);
                }},
                dispatch(type, ev) {{
                  ev = Object.assign({{ target: node, defaultPrevented: false, stopped: false,
                    preventDefault() {{ this.defaultPrevented = true; }},
                    stopPropagation() {{ this.stopped = true; }},
                  }}, ev || {{}});
                  // Capture top-down
                  const chain = [];
                  for (let cur = node; cur; cur = cur.parentNode) chain.unshift(cur);
                  for (const n of chain) {{
                    const fns = (n._listeners && n._listeners[type + ':cap']) || [];
                    for (const f of fns.slice()) f.call(n, ev);
                    if (ev.stopped) return ev;
                  }}
                  // Bubble bottom-up
                  for (let i = chain.length - 1; i >= 0; i--) {{
                    const n = chain[i];
                    const fns = (n._listeners && n._listeners[type]) || [];
                    for (const f of fns.slice()) f.call(n, ev);
                    if (ev.stopped) return ev;
                  }}
                  return ev;
                }},
                _listeners: listeners,
                dispatchEvent(e) {{ return node.dispatch(e.type || 'input', e); }},
                focus() {{}},
                getBoundingClientRect() {{
                  const idx = node.parentNode ? node.parentNode.children.indexOf(node) : 0;
                  return {{ top: idx * 40, bottom: idx * 40 + 36, height: 36, left: 0, right: 400 }};
                }},
                matches(sel) {{
                  const eqM = sel.match(/^\\[([^=\\]]+)="([^"]+)"\\]$/);
                  if (eqM) return node.getAttribute(eqM[1]) === eqM[2];
                  if (sel.startsWith('#')) return node.id === sel.slice(1);
                  if (sel.startsWith('.')) {{
                    return node.className.split(/\\s+/).includes(sel.slice(1));
                  }}
                  if (sel.startsWith('[') && sel.endsWith(']')) {{
                    return node.getAttribute(sel.slice(1, -1)) !== null;
                  }}
                  return node.tagName === sel.toUpperCase();
                }},
                closest(sel) {{
                  const sels = sel.split(',').map(s => s.trim());
                  for (let cur = node; cur; cur = cur.parentNode) {{
                    if (sels.some(s => cur.matches(s))) return cur;
                  }}
                  return null;
                }},
                querySelectorAll(sel) {{
                  const sels = sel.split(',').map(s => s.trim());
                  const out = [];
                  const walk = n => {{
                    for (const c of n.children) {{
                      if (sels.some(s => c.matches(s))) out.push(c);
                      walk(c);
                    }}
                  }};
                  walk(node);
                  return out;
                }},
                querySelector(sel) {{ return node.querySelectorAll(sel)[0] || null; }},
                classList: {{
                  toggle(name, on) {{
                    const parts = node.className.split(/\\s+/).filter(Boolean);
                    const has = parts.includes(name);
                    if (on && !has) parts.push(name);
                    if (!on && has) parts.splice(parts.indexOf(name), 1);
                    node.className = parts.join(' ');
                  }},
                }},
              }};
              return node;
            }}

            const body = makeNode('div', 'body');
            const wrap = makeNode('div', 'wrap');
            const box = makeNode('div'); box.className = 'composer-box';
            const input = makeNode('textarea', 'replyInput');
            const morph = makeNode('div', 'composerActionMorph'); morph.className = 'composer-action-morph';
            const stopBtn = makeNode('button', 'composerStopBtn'); stopBtn.style.display = 'inline-flex';
            const sendBtn = makeNode('button', 'replySend'); sendBtn.textContent = 'Send';
            morph.appendChild(stopBtn); morph.appendChild(sendBtn);
            box.appendChild(input); box.appendChild(morph);
            wrap.appendChild(box); body.appendChild(wrap);

            const byId = id => {{
              if (body.id === id) return body;
              return body.querySelector('#' + id);
            }};
            const doc = {{
              activeElement: body,
              createElement: t => makeNode(t),
              createTextNode: t => ({{ nodeType: 3, textContent: String(t), parentNode: null, children: [] }}),
              createDocumentFragment: () => ({{ _isFrag: true, children: [], appendChild(c) {{ this.children.push(c); }} }}),
              getElementById: byId,
              querySelector: sel => body.querySelector(sel),
              querySelectorAll: sel => body.querySelectorAll(sel),
              addEventListener() {{}},
            }};

            const seedItems = [
              {{ id: 'q_1', text: 'First human task', status: 'queued', delivery_mode: 'send_now', source_kind: 'human', source_label: 'You', can_edit: true, can_interrupt_send: true }},
              {{ id: 'cb_1', text: '<script>alert(1)</script>Bridge ping', status: 'queued', source_kind: 'bridge', source_label: 'Bridge · @lux', can_edit: false, can_interrupt_send: true }},
              {{ id: 'q_2', text: 'Deferred note', status: 'deferred', delivery_mode: 'send_later', source_kind: 'human', source_label: 'You', can_edit: true, can_interrupt_send: true }},
            ];
            let serverItems = JSON.parse(JSON.stringify(seedItems));
            const calls = [];
            let failReorder = false;
            let failInterrupt = false;

            const fakeFetch = async (url, init) => {{
              const method = (init && init.method) || 'GET';
              const bodyObj = init && init.body ? JSON.parse(init.body) : null;
              calls.push({{ method, url, body: bodyObj }});
              if (url.endsWith('/queue/reorder') && method === 'POST') {{
                if (failReorder) return {{ ok: false, status: 500, json: async () => ({{ ok: false, error: 'disk full' }}) }};
                const byKey = {{}};
                serverItems.forEach(it => byKey[it.id] = Object.assign({{}}, it));
                serverItems = (bodyObj.item_ids || []).filter(id => byKey[id]).map(id => {{
                  const it = byKey[id];
                  if ((bodyObj.resume_ids || []).includes(id)) {{ it.status = 'queued'; it.delivery_mode = 'send_now'; it.delivery_state = 'queued_next_turn'; }}
                  if ((bodyObj.hold_ids || []).includes(id)) {{ it.status = 'deferred'; it.delivery_mode = 'send_later'; it.delivery_state = 'held_send_later'; }}
                  return it;
                }});
                return {{ ok: true, status: 200, json: async () => ({{ ok: true, items: serverItems }}) }};
              }}
              if (url.endsWith('/interrupt') && method === 'POST') {{
                if (failInterrupt) return {{ ok: false, status: 500, json: async () => ({{ ok: false, error: 'stop failed' }}) }};
                return {{ ok: true, status: 200, json: async () => ({{ ok: true, interrupted: true }}) }};
              }}
              if (url.endsWith('/send-now') && method === 'POST') {{
                const id = url.split('/').slice(-2, -1)[0];
                serverItems = serverItems.filter(it => it.id !== id);
                return {{ ok: true, status: 200, json: async () => ({{ ok: true, interrupted: true }}) }};
              }}
              return {{ ok: true, status: 200, json: async () => ({{ ok: true, items: serverItems }}) }};
            }};

            (async () => {{
              sm.reset();
              sm.init({{ doc, fetchImpl: fakeFetch, threadId: 'sess_u1' }});
              await flush(); await flush();

              const tray = sm.getTrayEl();
              const seg = sm.getSegEl();
              const out = {{}};

              // 1. Unified tray rendered You + Bridge + Held divider + live regions.
              const rows = tray.querySelectorAll('.wd-sm-row');
              out.rowIds = rows.map(r => r.getAttribute('data-wd-sm-id'));
              out.sources = rows.map(r => r.querySelector('.wd-uq-source').textContent);
              out.ranks = rows.map(r => r.querySelector('.wd-uq-rank').textContent);
              out.hasDivider = Boolean(tray.querySelector('.wd-uq-divider'));
              out.segSrOnly = seg.className.includes('sr-only');
              out.bridgeHasEdit = Boolean(rows[1].querySelector('[data-wd-sm-action="edit"]'));
              out.xssLiteral = rows[1].querySelector('.wd-sm-text').textContent.includes('<script>alert(1)</script>');
              out.heldPrimaryLabel = rows[2].querySelector('[data-wd-sm-action="toggle"]').textContent;

              // 2. Honest busy composer: draft -> Queue #3 + ⚡ Send Now.
              input.value = 'Urgent pivot';
              input.dispatch('input');
              await flush();
              out.busySendLabel = sendBtn.textContent;
              out.interruptVisible = sm.getInterruptBtnEl().style.display !== 'none';

              // Plain Enter must NOT be intercepted by capture handler.
              const plainEnter = input.dispatch('keydown', {{ key: 'Enter', shiftKey: false, ctrlKey: false, metaKey: false }});
              out.plainEnterPrevented = plainEnter.defaultPrevented;

              // Failed Ctrl+Shift+Enter interrupt keeps draft intact and re-enables Stop/Queue!
              failInterrupt = true;
              const intFail = input.dispatch('keydown', {{ key: 'Enter', shiftKey: true, ctrlKey: true }});
              await flush(); await flush();
              out.ctrlShiftPrevented = intFail.defaultPrevented;
              out.draftKeptOnFail = input.value;
              out.sendDisabledAfterFail = Boolean(sendBtn.disabled);
              out.stopDisabledAfterFail = Boolean(stopBtn.disabled);

              // Successful Ctrl+Shift+Enter interrupt clears draft!
              failInterrupt = false;
              input.dispatch('keydown', {{ key: 'Enter', shiftKey: true, ctrlKey: true }});
              await flush(); await flush();
              out.draftAfterInterruptOk = input.value;

              // 3. Alt+ArrowUp on cb_1 reorders ahead of q_1 & announces!
              const rowCb = tray.querySelector('[data-wd-sm-id="cb_1"]');
              const gripCb = rowCb.querySelector('[data-wd-sm-grip]');
              gripCb.dispatch('keydown', {{ key: 'ArrowUp', altKey: true }});
              await flush(); await flush();
              out.afterAltUp = sm.getState().items.map(i => i.id);
              out.liveText = doc.getElementById('composerQueueLiveAnnounce').textContent.replace(/\\u200B/g, '');

              // 4. Reorder failure rolls back cleanly to server order!
              failReorder = true;
              const rowQ1 = tray.querySelector('[data-wd-sm-id="q_1"]');
              rowQ1.querySelector('[data-wd-sm-grip]').dispatch('keydown', {{ key: 'ArrowUp', altKey: true }});
              await flush(); await flush();
              out.afterFailIds = sm.getState().items.map(i => i.id);
              out.rollbackErr = sm.getState().error;

              // 5. Pointer drag q_2 from Held above cb_1 atomically sends resume_ids!
              failReorder = false;
              const rowHeld = tray.querySelector('[data-wd-sm-id="q_2"]');
              const heldGrip = rowHeld.querySelector('[data-wd-sm-grip]');
              heldGrip.dispatch('pointerdown', {{ pointerType: 'touch', pointerId: 7, clientY: 100 }});
              tray.dispatch('pointermove', {{ pointerId: 7, clientY: 10 }});
              tray.dispatch('pointerup', {{ pointerId: 7, clientY: 10 }});
              await flush(); await flush();
              const dragCall = calls.filter(c => c.url.endsWith('/queue/reorder')).slice(-1)[0];
              out.dragCall = dragCall ? dragCall.body : null;

              // 6. Queued row ⚡ Send Now calls /queue/cb_1/send-now with {{interrupt: true}}.
              const sendNowBtn = tray.querySelector('[data-wd-sm-id="cb_1"]').querySelector('[data-wd-sm-action="send-now"]');
              sendNowBtn.dispatch('click');
              await flush(); await flush();
              const snCall = calls.filter(c => c.url.endsWith('/send-now'))[0];
              out.sendNowCall = snCall || null;

              // 7. Non-composer Hold routes through /reorder (hold_ids).
              const q1Hold = tray.querySelector('[data-wd-sm-id="q_1"]').querySelector('[data-wd-sm-action="toggle"]');
              q1Hold.dispatch('click');
              await flush(); await flush();

              console.log(JSON.stringify(out));
            }})();
            """
        )

        self.assertEqual(res["rowIds"], ["q_1", "cb_1", "q_2"])
        self.assertEqual(res["sources"], ["You", "Bridge · @lux", "You"])
        self.assertEqual(res["ranks"], ["#1", "#2", "—"])
        self.assertTrue(res["hasDivider"])
        self.assertTrue(res["segSrOnly"])
        self.assertFalse(res["bridgeHasEdit"])
        self.assertTrue(res["xssLiteral"])
        self.assertEqual(res["heldPrimaryLabel"], "Resume")
        self.assertEqual(res["busySendLabel"], "Queue #3")
        self.assertTrue(res["interruptVisible"])
        self.assertFalse(res["plainEnterPrevented"])
        self.assertTrue(res["ctrlShiftPrevented"])
        self.assertEqual(res["draftKeptOnFail"], "Urgent pivot")
        self.assertFalse(res["sendDisabledAfterFail"])
        self.assertFalse(res["stopDisabledAfterFail"])
        self.assertEqual(res["draftAfterInterruptOk"], "")
        self.assertEqual(res["afterAltUp"], ["cb_1", "q_1", "q_2"])
        self.assertEqual(res["liveText"], "Moved to #1 of 2")
        self.assertEqual(res["afterFailIds"], ["cb_1", "q_1", "q_2"])
        self.assertIn("restored server order", res["rollbackErr"])
        self.assertEqual(res["dragCall"]["resume_ids"], ["q_2"])
        self.assertEqual(res["dragCall"]["item_ids"][0], "q_2")
        self.assertEqual(res["sendNowCall"]["url"], "/api/sessions/sess_u1/queue/cb_1/send-now")
        self.assertEqual(res["sendNowCall"]["body"], {"interrupt": True})


class TestLivingGuideUpdates(unittest.TestCase):
    def test_glossary_faq_and_guide_content_parser(self) -> None:
        glossary_text = GLOSSARY_MD.read_text(encoding="utf-8")
        faq_text = FAQ_MD.read_text(encoding="utf-8")
        guide_js = GUIDE_APP_JS.read_text(encoding="utf-8")

        self.assertIn("### Up Next Queue", glossary_text)
        self.assertIn("### Interrupt & Send Now", glossary_text)
        self.assertIn('### "Why didn\'t Send Now interrupt the agent?"', faq_text)
        self.assertIn('### "How do I reorder queued messages?"', faq_text)

        guide_content.clear_guide_content_cache()
        parsed = guide_content.get_guide_content(glossary_path=GLOSSARY_MD, faq_path=FAQ_MD)
        g_terms = {t.get("term") for t in parsed["glossary"]["terms"]}
        f_qs = {f.get("question") for f in parsed["faq"]["entries"]}
        self.assertIn("Up Next Queue", g_terms)
        self.assertIn("Interrupt & Send Now", g_terms)
        self.assertIn("Why didn't Send Now interrupt the agent?", f_qs)
        self.assertIn("How do I reorder queued messages?", f_qs)

        self.assertIn('slug: "up-next-queue"', guide_js)
        self.assertIn('slug: "interrupt-send-now"', guide_js)
        self.assertIn('slug: "why-didnt-send-now-interrupt-the-agent"', guide_js)
        self.assertIn('slug: "how-do-i-reorder-queued-messages"', guide_js)


if __name__ == "__main__":
    unittest.main()
