#!/usr/bin/env python3
"""Hermetic tests for wp-06a.81: Chat Polish & Queue Durability.

Covers:
1. Bottom-anchored single live checklist (no duplicate historical cards across
   multiple update_steps / TodoWrite / update_plan calls, turn completion, or
   duplicate re-hydration).
2. Visual reply-to / nesting indicators (explicit refs, interleaved & queued
   prompts, XSS escaping, jump-to-target scroll + highlight, Dark/Light &
   Desktop/iPad/iOS responsive CSS hygiene, optional Playwright check).
3. Batched agent-callback delivery (single callback unchanged; 2-4 queued or
   burst callbacks coalesce into ONE `[Batched Agent Updates (N)]` envelope;
   deferred callbacks untouched; size capping; busy re-queue preserves all
   items and dedup keys).
4. `claimed`-queue black-hole restart recovery reproducing `q_7fb649c37f54`
   (legacy unconfirmed `claimed`, boot-ID restart mismatch, idle-past-grace
   recovery, durable `confirm_delivered` exemption, same-process live claim
   preserved, and `GET /api/sessions/<id>/queue` visibility).
"""
from __future__ import annotations

import collections
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
LC_JS = WOLFEDEN_DIR / "js" / "live-checklists.js"
LC_CSS = WOLFEDEN_DIR / "css" / "live-checklists.css"
RI_JS = WOLFEDEN_DIR / "js" / "reply-indicators.js"
RI_CSS = WOLFEDEN_DIR / "css" / "reply-indicators.css"

for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import callback_batching as _cb  # noqa: E402
import queue_triage as _qt  # noqa: E402
import server as _server  # noqa: E402


def _run_node_json(script_body: str, test_case: unittest.TestCase) -> dict:
    node = shutil.which("node")
    if node is None:
        test_case.skipTest("node is not installed")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = pathlib.Path(td) / "check.js"
        p.write_text(script_body, encoding="utf-8", newline="\n")
        proc = subprocess.run([node, str(p)], capture_output=True, text=True, timeout=30)
        test_case.assertEqual(
            proc.returncode,
            0,
            f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        return json.loads(proc.stdout.strip())


# ---------------------------------------------------------------------------
# 1. Bottom-anchored single live checklist
# ---------------------------------------------------------------------------


class TestSingleBottomAnchoredChecklist(unittest.TestCase):
    def test_single_card_updated_in_place_and_anchored_at_bottom(self) -> None:
        js_path = LC_JS.as_posix()
        res = _run_node_json(
            f"""
            const lc = require({json.dumps(js_path)});
            function makeEl(tag) {{
              const e = {{
                tagName: tag.toUpperCase(),
                children: [],
                parentNode: null,
                attrs: {{}},
                className: '',
                innerHTML: '',
                textContent: '',
                setAttribute(k, v) {{ this.attrs[k] = String(v); }},
                getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
                appendChild(ch) {{
                  if (ch.parentNode && Array.isArray(ch.parentNode.children)) {{
                    const idx = ch.parentNode.children.indexOf(ch);
                    if (idx >= 0) ch.parentNode.children.splice(idx, 1);
                  }}
                  ch.parentNode = this;
                  this.children.push(ch);
                  return ch;
                }},
                removeChild(ch) {{
                  const idx = this.children.indexOf(ch);
                  if (idx >= 0) this.children.splice(idx, 1);
                  ch.parentNode = null;
                }},
                remove() {{ if (this.parentNode) this.parentNode.removeChild(this); }},
                querySelectorAll(sel) {{
                  if (sel === '.live-steps-card.anchored') {{
                    return this.children.filter(c => c.className.includes('live-steps-card') && c.className.includes('anchored'));
                  }}
                  return [];
                }},
              }};
              return e;
            }}
            const doc = {{ createElement: makeEl }};
            const threadInner = makeEl('div');

            const user1 = makeEl('div'); user1.className = 'msg-user'; user1.setAttribute('data-msg-index', '0');
            const wg1 = makeEl('details'); wg1.className = 'work-group';
            const asst1 = makeEl('div'); asst1.className = 'msg-assistant'; asst1.setAttribute('data-msg-index', '2');
            threadInner.appendChild(user1);
            threadInner.appendChild(wg1);
            threadInner.appendChild(asst1);

            const items1 = [
              {{ kind: 'user', msgIndex: 0, id: 'u1', text: 'Fix checklists' }},
              {{ kind: 'tool_use', msgIndex: 1, name: 'read_file' }},
              {{ kind: 'assistant', msgIndex: 2, text: 'Working on it' }},
            ];
            const turnKey1 = lc.computeTurnKey(items1, threadInner);

            // First anchor (mid-turn update_steps)
            lc.anchorStepsCard({{
              doc, threadInner, threadItems: items1,
              steps: [{{ title: 'Read files', status: 'done' }}, {{ title: 'Edit code', status: 'in_progress' }}],
              finalizeInProgress: false,
            }});
            // Simulate a stray duplicate card from SSE reconnect/re-hydration for same turn
            const dup = makeEl('div');
            dup.className = 'live-steps-card anchored';
            dup.setAttribute('data-live-steps-turn', turnKey1);
            dup.innerHTML = 'OLD DUPLICATE';
            threadInner.appendChild(dup);
            const asst2 = makeEl('div'); asst2.className = 'msg-assistant'; asst2.setAttribute('data-msg-index', '3');
            threadInner.appendChild(asst2);

            // Final anchor on turn completion (update_plan / TodoWrite / system_result)
            lc.anchorStepsCard({{
              doc, threadInner, threadItems: items1,
              steps: [{{ title: 'Read files', status: 'done' }}, {{ title: 'Edit code', status: 'in_progress' }}],
              finalizeInProgress: true,
            }});
            const turn1Cards = threadInner.children.filter(c => c.className.includes('live-steps-card'));
            const lastTagAfterTurn1 = threadInner.children[threadInner.children.length - 1].className;

            // Second turn gets its own single anchored card at the bottom
            const user2 = makeEl('div'); user2.className = 'msg-user'; user2.setAttribute('data-msg-index', '4');
            threadInner.appendChild(user2);
            const asst3 = makeEl('div'); asst3.className = 'msg-assistant'; asst3.setAttribute('data-msg-index', '5');
            threadInner.appendChild(asst3);
            const items2 = items1.concat([
              {{ kind: 'user', msgIndex: 4, id: 'u2', text: 'Next task' }},
              {{ kind: 'assistant', msgIndex: 5, text: 'Done' }},
            ]);
            lc.anchorStepsCard({{
              doc, threadInner, threadItems: items2,
              steps: [{{ title: 'Verify', status: 'done' }}],
              finalizeInProgress: true,
            }});
            const allCards = threadInner.children.filter(c => c.className.includes('live-steps-card'));
            console.log(JSON.stringify({{
              turn1CardCount: turn1Cards.length,
              turn1Html: turn1Cards[0].innerHTML,
              turn1Complete: turn1Cards[0].className.includes('is-complete'),
              lastTagAfterTurn1,
              totalCardsTwoTurns: allCards.length,
              cardTurnKeys: allCards.map(c => c.getAttribute('data-live-steps-turn')),
              lastChildIsCard: threadInner.children[threadInner.children.length - 1] === allCards[allCards.length - 1],
            }}));
            """,
            self,
        )
        self.assertEqual(res["turn1CardCount"], 1, "Must never leave duplicate cards for the same turn")
        self.assertIn("All 2 tasks done", res["turn1Html"])
        self.assertNotIn("OLD DUPLICATE", res["turn1Html"])
        self.assertTrue(res["turn1Complete"])
        self.assertIn("live-steps-card anchored", res["lastTagAfterTurn1"])
        self.assertEqual(res["totalCardsTwoTurns"], 2)
        self.assertEqual(res["cardTurnKeys"], ["turn_u1", "turn_u2"])
        self.assertTrue(res["lastChildIsCard"])

    def test_css_and_index_wiring(self) -> None:
        for path in (LC_JS, LC_CSS, RI_JS, RI_CSS):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")
        lc_css = LC_CSS.read_text(encoding="utf-8")
        self.assertIn(".thread-progress-dock", lc_css)
        self.assertIn("position: sticky", lc_css)
        self.assertIn("max-width: 1024px", lc_css)
        self.assertIn("max-width: 600px", lc_css)
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/reply-indicators.css">', html)
        self.assertIn('<script src="/js/reply-indicators.js"></script>', html)


# ---------------------------------------------------------------------------
# 2. Visual reply-to indicators (XSS-safe, jump-to-target, responsive)
# ---------------------------------------------------------------------------


class TestReplyIndicators(unittest.TestCase):
    def test_extract_xss_escape_and_jump_behavior(self) -> None:
        js_path = RI_JS.as_posix()
        res = _run_node_json(
            f"""
            const ri = require({json.dumps(js_path)});
            function makeEl(tag) {{
              const cls = new Set();
              const listeners = {{}};
              const e = {{
                tagName: tag.toUpperCase(),
                children: [],
                attrs: {{}},
                textContent: '',
                scrolled: null,
                get firstChild() {{ return this.children[0] || null; }},
                classList: {{
                  add(c) {{ cls.add(c); }},
                  remove(c) {{ cls.delete(c); }},
                  contains(c) {{ return cls.has(c); }},
                }},
                setAttribute(k, v) {{ this.attrs[k] = String(v); }},
                getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }},
                appendChild(ch) {{ this.children.push(ch); return ch; }},
                insertBefore(ch, ref) {{
                  const i = this.children.indexOf(ref);
                  if (i >= 0) this.children.splice(i, 0, ch); else this.children.unshift(ch);
                  return ch;
                }},
                addEventListener(ev, fn) {{ listeners[ev] = fn; }},
                click() {{ if (listeners.click) listeners.click({{ preventDefault() {{}} }}); }},
                scrollIntoView(opts) {{ this.scrolled = opts; }},
                querySelectorAll(sel) {{
                  if (sel === '[data-msg-id]') return this.children.filter(c => c.getAttribute('data-msg-id'));
                  return [];
                }},
                querySelector(sel) {{
                  const m = sel.match(/data-msg-index="([^"]+)"/);
                  if (m) return this.children.find(c => c.getAttribute('data-msg-index') === m[1]) || null;
                  return null;
                }},
              }};
              return e;
            }}
            const doc = {{ createElement: makeEl }};
            const threadInner = makeEl('div');

            const u0 = makeEl('div'); u0.setAttribute('data-msg-index', '0'); u0.setAttribute('data-msg-id', 'm_u0');
            threadInner.appendChild(u0);
            const items = [
              {{ kind: 'user', msgIndex: 0, id: 'm_u0', text: '<img src=x onerror=alert(1)> First question' }},
              {{ kind: 'assistant', msgIndex: 1, text: 'Plain adjacent answer' }},
              {{ kind: 'user', msgIndex: 2, sender_type: 'beta_callback', sender_meta: {{ name: 'Beta' }}, text: 'Callback update' }},
              {{ kind: 'assistant', msgIndex: 3, text: 'Interleaved answer' }},
              {{ kind: 'assistant', msgIndex: 4, reply_to_id: 'm_u0', reply_to_text: '<script>evil()</script> Quoted prompt', text: 'Explicit reply' }},
              {{ kind: 'user', msgIndex: 5, id: 'm_q5', from_queue: true, text: 'Queued follow-up' }},
              {{ kind: 'assistant', msgIndex: 6, text: 'Reply to queued' }},
            ];

            // Plain adjacent user->assistant has NO indicator
            const refPlain = ri.extractReplyRef(items[1], 1, items);
            // Interleaved callback between user and assistant shows indicator
            const refInterleaved = ri.extractReplyRef(items[3], 3, items);
            // Explicit reply_to_id + XSS payload
            const asstExplicit = makeEl('div');
            const ind = ri.attachReplyIndicator(asstExplicit, items[4], 4, items, threadInner, doc);
            ind.click();
            // Queued user prompt reply
            const refQueued = ri.extractReplyRef(items[6], 6, items);

            // Collect textContent safely (proving raw HTML tags stay plain text)
            const previewEl = ind.children.find(c => c.className === 'wd-reply-preview');
            console.log(JSON.stringify({{
              refPlain,
              refInterleaved,
              refQueued,
              hasInd: Boolean(ind),
              indFirstChild: asstExplicit.firstChild === ind,
              previewText: previewEl ? previewEl.textContent : '',
              targetScrolled: u0.scrolled,
              targetHighlighted: u0.classList.contains('wd-reply-jump-highlight'),
              hasMsgIdOnExplicit: asstExplicit.classList.contains('has-reply-indicator'),
              truncatedLen: ri.truncatePreview('x'.repeat(250)).length,
            }}));
            """,
            self,
        )
        self.assertIsNone(res["refPlain"])
        self.assertIsNotNone(res["refInterleaved"])
        self.assertEqual(res["refInterleaved"]["targetId"], "m_u0")
        self.assertIsNotNone(res["refQueued"])
        self.assertTrue(res["refQueued"]["isQueued"])
        self.assertEqual(res["refQueued"]["sender"], "Queued message")
        self.assertTrue(res["hasInd"])
        self.assertTrue(res["indFirstChild"])
        self.assertEqual(res["previewText"], "<script>evil()</script> Quoted prompt")
        self.assertEqual(res["targetScrolled"], {"behavior": "smooth", "block": "center"})
        self.assertTrue(res["targetHighlighted"])
        self.assertTrue(res["hasMsgIdOnExplicit"])
        self.assertLessEqual(res["truncatedLen"], 110)

    def test_css_themes_and_responsive_rules(self) -> None:
        css = RI_CSS.read_text(encoding="utf-8")
        self.assertIn(".wd-reply-indicator", css)
        self.assertIn(".wd-reply-jump-highlight", css)
        self.assertIn('[data-theme="light"]', css)
        self.assertIn("max-width: 1024px", css)
        self.assertIn("max-width: 600px", css)
        self.assertIn("prefers-reduced-motion", css)

    def test_node_syntax_check_all_new_js(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        for path in (LC_JS, RI_JS):
            proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"{path.name}: {proc.stderr}")

    def test_playwright_responsive_themes_if_available(self) -> None:
        browsers = pathlib.Path(r"C:\Users\Dion\AppData\Local\ms-playwright")
        if not browsers.exists():
            self.skipTest("Playwright browsers directory not present")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright python package not installed")
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(browsers))
        css_text = RI_CSS.read_text(encoding="utf-8") + "\n" + LC_CSS.read_text(encoding="utf-8")
        js_text = RI_JS.read_text(encoding="utf-8") + "\n" + LC_JS.read_text(encoding="utf-8")
        page_html = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<style>:root{--border:#3a312b;--border-strong:#5a4d44;--surface:#1e1916;"
            "--elevated:#fff;--text:#f5ece2;--muted:#b9aa9c;--dim:#8e8074;"
            "--claude:#d97757;--ok:#6bc48c;--warn:#e8b85c;--danger:#e47470;}"
            "body{margin:0;padding:16px;background:#161311;color:var(--text);font-family:sans-serif;}"
            ":root[data-theme='light'] body{background:#f4eee3;color:#241b15;}"
            f"{css_text}</style></head>"
            "<body><div id='threadInner'><div class='msg-user' data-msg-index='0' data-msg-id='u0'>Hello</div>"
            "<div class='msg-assistant' id='a1' data-msg-index='1'>Reply body</div></div>"
            "<div class='thread-progress-dock' id='dock'></div>"
            f"<script>{js_text}</script>"
            "<script>"
            "const items=[{kind:'user',msgIndex:0,id:'u0',text:'<img src=x onerror=alert(1)> Prompt one'},"
            "{kind:'assistant',msgIndex:1,reply_to_id:'u0',text:'Answer'}];"
            "window.WolfeDenReplyIndicators.attachReplyIndicator(document.getElementById('a1'),items[1],1,items,document.getElementById('threadInner'),document);"
            "window.WolfeDenLiveChecklists.anchorStepsCard({doc:document,threadInner:document.getElementById('threadInner'),threadItems:items,steps:[{title:'Done step',status:'done'}],finalizeInProgress:true});"
            "</script></body></html>"
        )
        with sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                for vp in ({"width": 1440, "height": 900}, {"width": 1024, "height": 768}, {"width": 390, "height": 844}):
                    for theme in ("dark", "light"):
                        page = browser.new_page(viewport=vp)
                        page_errors: list[str] = []
                        page.on("pageerror", lambda err, _e=page_errors: _e.append(str(err)))
                        page.set_content(page_html)
                        page.evaluate(f"document.documentElement.setAttribute('data-theme', '{theme}')")
                        self.assertEqual(page_errors, [], f"JS errors at {vp} ({theme}): {page_errors}")
                        ind = page.locator(".wd-reply-indicator")
                        self.assertEqual(ind.count(), 1, f"Missing indicator at {vp} ({theme})")
                        self.assertIn("<img src=x onerror=alert(1)>", ind.inner_text())
                        self.assertEqual(page.locator(".msg-assistant img").count(), 0)
                        overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1")
                        self.assertFalse(overflow, f"Horizontal overflow at {vp} ({theme})")
                        page.close()
            finally:
                browser.close()


# ---------------------------------------------------------------------------
# 3. Batched agent-callback delivery
# ---------------------------------------------------------------------------


class TestBatchedAgentCallbacks(unittest.TestCase):
    def setUp(self) -> None:
        _server._reset_parent_wake_state()

    def tearDown(self) -> None:
        _server._reset_parent_wake_state()

    def test_single_callback_preserved_unchanged(self) -> None:
        raw = {
            "parent_id": "harness:alpha1",
            "child_id": "harness:beta1",
            "sender": "beta_callback",
            "message": "[Beta Completed]\n- Beta: Beta One (harness:beta1)\n- Status: done\n- Duration: 12s\n- Summary: All green",
        }
        out = _cb.coalesce_callback_batch([raw])
        self.assertIs(out, raw)

    def test_multiple_callbacks_coalesce_and_respect_caps(self) -> None:
        items = [
            {
                "child_id": f"harness:beta{i}",
                "sender": "beta_callback",
                "message": (
                    f"[Beta Completed]\n- Beta: Beta {i} (harness:beta{i})\n"
                    f"- Status: done\n- Duration: {i}0s\n- Summary: Finished task {i} " + ("x" * 900)
                ),
            }
            for i in range(1, 5)
        ]
        out = _cb.coalesce_callback_batch(items, max_item_len=120, max_total_len=650)
        self.assertTrue(out["batched"])
        self.assertEqual(out["batched_count"], 4)
        self.assertIn("[Batched Agent Updates (4)]", out["message"])
        self.assertLessEqual(len(out["message"]), 650)
        self.assertIn("truncated", out["message"])

    def test_burst_window_delay_logic(self) -> None:
        self.assertEqual(_cb.remaining_burst_delay_sec(None, queued_count=1, window_sec=2.5, now_mono=10.0), 0.0)
        rem = _cb.remaining_burst_delay_sec(10.0, queued_count=1, window_sec=2.5, now_mono=10.8)
        self.assertAlmostEqual(rem, 1.7, places=2)
        self.assertEqual(_cb.remaining_burst_delay_sec(10.0, queued_count=1, window_sec=2.5, now_mono=13.0), 0.0)

    def test_server_drain_coalesces_queued_callbacks_and_requeues_on_busy(self) -> None:
        pid = "harness:parent-batch"
        delivered: list[tuple[str, str, str]] = []
        busy_flag = {"busy": True}

        def _fake_deliver(target, text, sender="beta_callback"):
            delivered.append((target, text, sender))
            return True, ""

        with mock.patch.object(_server, "_is_session_busy", side_effect=lambda _s: busy_flag["busy"]), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver):
            for i in range(1, 4):
                res = _server._enqueue_parent_callback(
                    pid,
                    {
                        "parent_id": pid,
                        "child_id": f"harness:b{i}",
                        "turn_seq": 1,
                        "finished_at": f"2026-12-30T10:00:0{i}Z",
                        "sender": "beta_callback",
                        "message": f"[Beta Completed]\n- Beta: B{i}\n- Status: done\n- Duration: {i}s\n- Summary: Done {i}",
                    },
                    attempt_drain=True,
                )
                self.assertEqual(res["reason"], "parent_busy")
            # Keep one deferred callback untouched
            with _server._PARENT_WAKE_LOCK:
                _server._PARENT_WAKE_QUEUES[pid].append({
                    "parent_id": pid,
                    "child_id": "harness:b_def",
                    "turn_seq": 1,
                    "finished_at": "2026-12-30T10:00:09Z",
                    "sender": "beta_callback",
                    "message": "Hold me",
                    "deferred": True,
                })
            # First drain raises RuntimeError -> all 3 ready items must re-queue intact!
            busy_flag["busy"] = False
            with mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=RuntimeError("busy race")):
                r_busy = _server._drain_parent_callback_queue(pid)
            self.assertEqual(r_busy["reason"], "parent_busy")
            self.assertEqual(r_busy["queued"], 4)

            # Second drain delivers ONE coalesced batch of 3, leaving the 1 deferred callback
            r_ok = _server._drain_parent_callback_queue(pid)
            self.assertEqual(r_ok["drained"], 1)
            self.assertEqual(r_ok["batched"], 3)
            self.assertEqual(r_ok["queued"], 1)
            self.assertEqual(len(delivered), 1)
            self.assertIn("[Batched Agent Updates (3)]", delivered[0][1])
            self.assertIn("Done 1", delivered[0][1])
            self.assertIn("Done 2", delivered[0][1])
            self.assertIn("Done 3", delivered[0][1])
            self.assertNotIn("Hold me", delivered[0][1])


# ---------------------------------------------------------------------------
# 4. `claimed`-queue black-hole restart recovery (repro q_7fb649c37f54)
# ---------------------------------------------------------------------------


class TestClaimedQueueRestartRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._qpath = pathlib.Path(self._td.name) / "thread-queues.json"
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                _qt.QUEUE_PATH_ENV: str(self._qpath),
                _qt.BOOT_ID_ENV: "boot-alpha",
                _qt.CLAIM_GRACE_SEC_ENV: "120",
            },
        )
        self._env_patch.start()
        _qt._reset_queue_triage_state()

    def tearDown(self) -> None:
        _qt._reset_queue_triage_state()
        self._env_patch.stop()
        self._td.cleanup()

    def _simulate_restart(self, next_boot_id: str) -> None:
        os.environ[_qt.BOOT_ID_ENV] = next_boot_id
        with _qt._QUEUE_LOCK:
            _qt._thread_queues.clear()
            _qt._outbox_overlay.clear()
            _qt._loaded = False

    def test_repro_q_7fb649c37f54_legacy_claimed_recovered_on_restart(self) -> None:
        tid = "harness:20261230-122606-fbf023"
        legacy_store = {
            "version": 1,
            "threads": {
                tid: [
                    {
                        "id": "q_7fb649c37f54",
                        "thread_id": tid,
                        "source": "composer",
                        "sender": "human",
                        "text": "CEO queued feedback about checklists and reply indicators",
                        "priority": "normal",
                        "status": "claimed",
                        "defer_reason": "",
                        "defer_until": None,
                        "metadata": {},
                        "created_at": "2026-12-30T12:26:10Z",
                        "updated_at": "2026-12-30T12:26:12Z",
                    }
                ]
            },
        }
        self._qpath.write_text(json.dumps(legacy_store, indent=2) + "\n", encoding="utf-8")
        self._simulate_restart("boot-after-restart")

        peeked = _qt.peek_queue(tid, include_claimed=False)
        self.assertEqual(peeked["counts"]["total"], 1)
        self.assertEqual(peeked["counts"]["queued"], 1)
        recovered = peeked["composer"][0]
        self.assertEqual(recovered["id"], "q_7fb649c37f54")
        self.assertEqual(recovered["status"], "queued")
        self.assertEqual(recovered["requeue_count"], 1)
        self.assertEqual(recovered["last_requeue_reason"], "legacy_claimed_on_boot")
        self.assertEqual(recovered["created_at"], "2026-12-30T12:26:10Z")

        # Now it can be claimed again AND durably confirmed as delivered
        claim = _qt.batch_claim(tid, item_ids=["q_7fb649c37f54"])
        self.assertEqual(claim["claimed_count"], 1)
        self.assertTrue(claim["claimed"][0]["claimed_at"])
        self.assertEqual(claim["claimed"][0]["claimed_boot_id"], "boot-after-restart")

        _qt.confirm_delivered(tid, "q_7fb649c37f54", turn_seq=7)
        self._simulate_restart("boot-third")
        peek_after_deliver = _qt.peek_queue(tid, include_claimed=True)
        self.assertEqual(peek_after_deliver["counts"]["total"], 0)

    def test_boot_id_mismatch_requeues_unconfirmed_claim_but_keeps_same_process_live_claim(self) -> None:
        tid = "harness:boot-mismatch"
        item = _qt.enqueue_message(tid, "Survive restart", now="2026-12-30T12:00:00Z")
        _qt.batch_claim(tid, item_ids=[item["id"]], now="2026-12-30T12:00:05Z")

        # Same process, inside grace window: stays claimed & hidden when include_claimed=False
        same_proc = _qt.peek_queue(tid, now="2026-12-30T12:00:20Z")
        self.assertEqual(same_proc["counts"]["total"], 0)
        same_proc_inc = _qt.peek_queue(tid, include_claimed=True, now="2026-12-30T12:00:20Z")
        self.assertEqual(same_proc_inc["composer"][0]["status"], "claimed")

        # Server restarts with a new boot ID -> auto re-queued immediately
        self._simulate_restart("boot-beta")
        after = _qt.peek_queue(tid, now="2026-12-30T12:00:25Z")
        self.assertEqual(after["counts"]["total"], 1)
        self.assertEqual(after["composer"][0]["status"], "queued")
        self.assertEqual(after["composer"][0]["requeue_count"], 1)
        self.assertEqual(after["composer"][0]["last_requeue_reason"], "server_restart")

    def test_idle_stale_claim_requeues_while_busy_thread_holds_claim(self) -> None:
        tid = "harness:grace-test"
        item = _qt.enqueue_message(tid, "Wait for turn", now="2026-12-30T12:00:00Z")
        _qt.batch_claim(tid, item_ids=[item["id"]], now="2026-12-30T12:00:00Z")

        class _BusySrv:
            def _is_session_busy(self, _t):
                return True

        class _IdleSrv:
            def _is_session_busy(self, _t):
                return False

        # Past grace window, but thread is actively busy -> stays claimed
        later = "2026-12-30T12:05:00Z"
        busy_peek = _qt.peek_queue(tid, srv=_BusySrv(), now=later)
        self.assertEqual(busy_peek["counts"]["total"], 0)

        # Thread becomes idle without confirming delivery -> auto re-queued!
        idle_peek = _qt.peek_queue(tid, srv=_IdleSrv(), now=later)
        self.assertEqual(idle_peek["counts"]["total"], 1)
        self.assertEqual(idle_peek["composer"][0]["status"], "queued")
        self.assertEqual(idle_peek["composer"][0]["requeue_count"], 1)
        self.assertEqual(idle_peek["composer"][0]["last_requeue_reason"], "stale_claim_unconfirmed")

    def test_async_dispatch_worker_confirms_delivery_and_prevents_restart_duplicate(self) -> None:
        # Verify server.py calls confirm_delivered inside _dispatch_worker so
        # slow/async dispatch_pending replies also record delivered_at durably.
        src = (pathlib.Path(__file__).resolve().parents[1] / "packages" / "wolfeden" / "server.py").read_text(encoding="utf-8")
        idx_worker = src.index("def _dispatch_worker():")
        idx_emit = src.index('_emit_reply_stage_event(_dispatch_sid, "dispatched")', idx_worker)
        worker_block = src[idx_worker:idx_emit]
        self.assertIn("_queue_triage.confirm_delivered(_dispatch_sid, client_msg_id)", worker_block)

        # Confirming delivery via confirm_delivered keeps item delivered across a restart
        tid = "harness:async-confirm-test"
        item = _qt.enqueue_message(tid, "Slow async reply", now="2026-12-30T12:00:00Z")
        _qt.batch_claim(tid, item_ids=[item["id"]], now="2026-12-30T12:00:00Z")
        _qt.confirm_delivered(tid, item["id"], now="2026-12-30T12:00:02Z")

        # Simulate server restart -> confirmed item must NOT be re-queued as duplicate
        self._simulate_restart("new-boot-after-async-confirm")
        peek = _qt.peek_queue(tid, include_claimed=True, now="2026-12-30T12:05:00Z")
        self.assertEqual(peek["counts"]["total"], 0)


if __name__ == "__main__":
    unittest.main()
