"""Unit tests for shift continuity (wp-06a.47).

Covers the three surfaces of the Bead:

1. ``packages/wolfeden/shift_prompt_visibility.py`` — pure classification of
   internal session prompts (bootstrap contracts, Pulse checkpoints,
   rotation/compaction handoff envelopes) for chat-bubble display, with the
   stored ``text`` never mutated and legitimate inter-agent traffic never
   hidden.
2. ``server.py`` wiring — ``_normalize_harness_event`` / ``_normalize_claude_line``
   annotate parsed user items, and ``_load_recent_chat_turns_tail`` skips
   hidden system prompts. The LLM-bound prompt paths stay untouched.
3. ``packages/wolfeden/js/shift-continuity.js`` + ``css/shift-continuity.css``
   — the minimal shift divider, prior-shift preview hydration (idempotent,
   stale-response-guarded, read-only) and the index.html wiring. JS tests run
   the real module under ``node`` with a tiny DOM stub; they skip when node
   is unavailable.

Hermetic: runs inside the shared test sandbox (tests/_isolation.py).
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import server as _server  # noqa: E402
import shift_prompt_visibility as _spv  # noqa: E402
import thread_rotation as _tr  # noqa: E402

JS_PATH = WOLFEDEN_DIR / "js" / "shift-continuity.js"
CSS_PATH = WOLFEDEN_DIR / "css" / "shift-continuity.css"
INDEX_PATH = WOLFEDEN_DIR / "index.html"

TS = "2026-12-28T10:00:00Z"

BOOTSTRAP = (
    "[Session Bootstrap]\n"
    "Bootstrap contract v1 | role: pup | project: wp-06a\n"
    "[Session Init Reminder]\n"
    "- Read the beads board before starting.\n"
    "- Report blockers to the Alpha.\n"
    "Durable manifest: beads=3\n"
    "[/Session Bootstrap]"
)

# ---------------------------------------------------------------------------
# Node harness scaffolding
# ---------------------------------------------------------------------------

DOM_STUB = r"""
function makeEl(tag) {
  var el = {
    tagName: String(tag || 'div').toUpperCase(),
    className: '', textContent: '', innerHTML: '', type: '', disabled: false,
    children: [], parentNode: null, attrs: {}, _listeners: {},
    offsetHeight: 48, scrollTop: 0, scrollHeight: 300, clientHeight: 200
  };
  el.setAttribute = function (k, v) { el.attrs[k] = String(v); };
  el.getAttribute = function (k) {
    return Object.prototype.hasOwnProperty.call(el.attrs, k) ? el.attrs[k] : null;
  };
  el.appendChild = function (c) { c.parentNode = el; el.children.push(c); return c; };
  el.insertBefore = function (c, ref) {
    c.parentNode = el;
    var i = ref ? el.children.indexOf(ref) : -1;
    if (i < 0) el.children.push(c); else el.children.splice(i, 0, c);
    return c;
  };
  el.removeChild = function (c) {
    var i = el.children.indexOf(c);
    if (i >= 0) el.children.splice(i, 1);
    c.parentNode = null;
    return c;
  };
  el.addEventListener = function (ev, fn) {
    (el._listeners[ev] = el._listeners[ev] || []).push(fn);
  };
  el.dispatch = function (ev) {
    var fns = el._listeners[ev] || [];
    for (var i = 0; i < fns.length; i++) fns[i]({});
  };
  el.querySelectorAll = function (sel) { return _queryAll(el, sel); };
  el.querySelector = function (sel) { var r = _queryAll(el, sel); return r.length ? r[0] : null; };
  return el;
}
function _matches(el, sel) {
  sel = String(sel || '').trim();
  if (!sel) return false;
  var m;
  if ((m = sel.match(/^\.([A-Za-z0-9_-]+)$/))) {
    return String(el.className || '').split(/\s+/).indexOf(m[1]) >= 0;
  }
  if ((m = sel.match(/^\[([A-Za-z-]+)="([^"]*)"\]$/))) {
    return String(el.getAttribute(m[1]) || '') === m[2];
  }
  if (/^[A-Za-z][A-Za-z0-9]*$/.test(sel)) return el.tagName === sel.toUpperCase();
  return false;
}
function _queryAll(rootEl, sel) {
  var out = [];
  (function walk(el) {
    for (var i = 0; i < el.children.length; i++) {
      var c = el.children[i];
      if (_matches(c, sel)) out.push(c);
      walk(c);
    }
  })(rootEl);
  return out;
}
function serialize(el) {
  var s = '';
  (function walk(n) {
    s += ' ' + (n.className || '') + ' ' + (n.textContent || '');
    for (var k in n.attrs) s += ' ' + k + '=' + n.attrs[k];
    var kids = n.children || [];
    for (var i = 0; i < kids.length; i++) walk(kids[i]);
  })(el);
  return s;
}
/* The module guards DOM access with typeof document — install a minimal
   global so renderShiftDivider / hydrate work under node. */
globalThis.document = { createElement: function (tag) { return makeEl(tag); } };
"""

HARNESS_PRELUDE = (
    "'use strict';\n"
    "var SC = require(__JS_PATH__);\n"
    "var failures = [];\n"
    "function assert(cond, label) { if (!cond) failures.push(label); }\n"
    "function assertEq(actual, want, label) {\n"
    "  var a = JSON.stringify(actual), w = JSON.stringify(want);\n"
    "  if (a !== w) failures.push(label + ': got ' + a + ' want ' + w);\n"
    "}\n"
    "function report() {\n"
    "  if (failures.length) { console.error(failures.join(' | ')); process.exit(1); }\n"
    "  console.log('ok');\n"
    "}\n"
    "process.on('unhandledRejection', function (e) {\n"
    "  console.error(String((e && e.stack) || e)); process.exit(1);\n"
    "});\n"
) + DOM_STUB


class NodeHarnessTestCase(unittest.TestCase):
    """Base for tests that execute the JS module under node."""

    def _node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        return node

    def _run_js(self, body):
        node = self._node()
        script = HARNESS_PRELUDE.replace(
            "__JS_PATH__", json.dumps(JS_PATH.as_posix())
        ) + "\n" + body
        fd, js_path = tempfile.mkstemp(suffix=".js", prefix="wp06a47_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(script)
            proc = subprocess.run(
                [node, js_path], capture_output=True, text=True, timeout=120
            )
            self.assertEqual(
                proc.returncode, 0,
                "node harness failed:\nSTDOUT:\n" + proc.stdout[-3000:]
                + "\nSTDERR:\n" + proc.stderr[-3000:],
            )
            self.assertIn("ok", proc.stdout)
        finally:
            try:
                os.unlink(js_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Python: pure classification
# ---------------------------------------------------------------------------


class ClassifyPromptVisibilityTests(unittest.TestCase):

    def test_pure_bootstrap_hidden(self):
        info = _spv.classify_user_prompt_for_display(BOOTSTRAP)
        self.assertTrue(info["hidden_in_ui"])
        self.assertTrue(info["is_system_prompt"])
        self.assertEqual(info["system_prompt_kind"], "bootstrap")
        self.assertEqual(info["display_text"], "")

    def test_unclosed_bootstrap_hidden_to_end(self):
        info = _spv.classify_user_prompt_for_display(
            "[Session Bootstrap]\nBootstrap contract v1 | role: pup\n- leftover line"
        )
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "bootstrap")

    def test_init_reminder_block_hidden(self):
        info = _spv.classify_user_prompt_for_display(
            "[Session Init Reminder]\n- Read the board.\n- Report blockers."
        )
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "bootstrap")

    def test_session_context_closed_block_hidden(self):
        info = _spv.classify_user_prompt_for_display(
            "[Session Context]\nProject: wp-06a\nThread: t1\n[/Session Context]"
        )
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "bootstrap")

    def test_pulse_auto_resume_hidden(self):
        info = _spv.classify_user_prompt_for_display(
            "[Pulse Auto-Resume | window: 2026-12-28 | drift: 3]\n"
            "WolfeDen completed a scheduled check.\nProject: wp-06a."
        )
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "pulse_resume")

    def test_pulse_auto_resume_after_bootstrap_hidden(self):
        info = _spv.classify_user_prompt_for_display(
            "[Session Bootstrap]\nblock\n[/Session Bootstrap]\n\n"
            "[Pulse Auto-Resume | window: w]\nDetail"
        )
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "pulse_resume")

    def test_leading_pulse_banner_hidden(self):
        info = _spv.classify_user_prompt_for_display("[Pulse: wind_down | tick 42]\n")
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "pulse_resume")

    def test_compacted_context_heading_hidden(self):
        info = _spv.classify_user_prompt_for_display(
            "# Compacted Context\nLong brief that was never a user message."
        )
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "compaction_handoff")

    def test_rotation_frame_without_message_hidden(self):
        envelope = _tr._ROTATED_FRAME % ("# Compacted Context\nHandoff brief.", "")
        info = _spv.classify_user_prompt_for_display(envelope)
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "rotation_handoff")

    def test_envelope_without_marker_hidden(self):
        info = _spv.classify_user_prompt_for_display(
            "This is a fresh shift automatically rotated from your previous session.\n"
            "Brief only, no user message."
        )
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "rotation_handoff")

    def test_clear_handoff_only_hidden(self):
        info = _spv.classify_user_prompt_for_display(
            "[Clear Handoff]\nOne honest operational line.\nAnother note line."
        )
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "rotation_handoff")

    def test_mixed_bootstrap_pulse_real_message_kept(self):
        mixed = BOOTSTRAP + "\n\n[Pulse: wind_down | tick]\n\nReal human message"
        info = _spv.classify_user_prompt_for_display(mixed)
        self.assertFalse(info["hidden_in_ui"])
        self.assertFalse(info["is_system_prompt"])
        self.assertEqual(info["system_prompt_kind"], "")
        self.assertEqual(info["display_text"], "Real human message")

    def test_clear_handoff_with_real_message_kept(self):
        text = "[Clear Handoff]\nOne honest operational line.\n\nActually do this."
        info = _spv.classify_user_prompt_for_display(text)
        self.assertFalse(info["hidden_in_ui"])
        self.assertEqual(info["display_text"], "Actually do this.")

    def test_all_rotation_frames_extract_user_message(self):
        brief = "# Compacted Context\nHandoff brief line."
        cases = (
            (_tr._ROTATED_FRAME % (brief, "Ship it"), "Ship it"),
            (_tr._COMPACTED_FRAME % (brief, "Keep going"), "Keep going"),
            (_tr._CLEAR_FRAME % ("[Clear Handoff]\nOne line.", "Onward"), "Onward"),
            (_tr._CLEAR_FRAME_NO_HANDOFF % "Onward", "Onward"),
        )
        for framed, expected in cases:
            info = _spv.classify_user_prompt_for_display(framed)
            self.assertFalse(info["hidden_in_ui"], framed[:60])
            self.assertEqual(info["display_text"], expected)

    def test_compaction_intro_frame_extracts(self):
        text = (
            "Context was just compacted/rotated. Summary of the work so far:\n"
            "# Compacted Context\nBig brief.\n\n"
            "Continue from here with the message below.\n\n"
            "Keep going with the divider."
        )
        info = _spv.classify_user_prompt_for_display(text)
        self.assertFalse(info["hidden_in_ui"])
        self.assertEqual(info["display_text"], "Keep going with the divider.")

    def test_protected_prefixes_never_hidden(self):
        for text in (
            "[Cross-Project Bridge brg_e921477436] Alpha to Pup: fix the divider.",
            "[Beta Completed] wp-1.2 passed all checks.",
            "[Session Idle] 15 minutes idle.",
            "[Ready Queue Auto-Wake] queue has 2 items.",
        ):
            info = _spv.classify_user_prompt_for_display(text)
            self.assertFalse(info["hidden_in_ui"], text)
            self.assertFalse(info["is_system_prompt"], text)
            self.assertEqual(info["display_text"], text)

    def test_plain_message_untouched(self):
        info = _spv.classify_user_prompt_for_display("Plain human message")
        self.assertFalse(info["hidden_in_ui"])
        self.assertFalse(info["is_system_prompt"])
        self.assertEqual(info["system_prompt_kind"], "")
        self.assertEqual(info["display_text"], "Plain human message")

    def test_empty_text_hidden_as_bootstrap(self):
        info = _spv.classify_user_prompt_for_display("   ")
        self.assertTrue(info["hidden_in_ui"])
        self.assertEqual(info["system_prompt_kind"], "bootstrap")


class AnnotateUserItemTests(unittest.TestCase):

    def test_annotate_adds_keys_without_touching_existing(self):
        item = {"kind": "user", "sender": "You", "sender_type": "user",
                "text": BOOTSTRAP, "timestamp": TS}
        before = dict(item)
        out = _spv.annotate_user_item(item)
        self.assertIs(out, item)
        for key, val in before.items():
            self.assertEqual(item[key], val)
        self.assertEqual(
            set(item.keys()) - set(before.keys()),
            {"hidden_in_ui", "is_system_prompt", "system_prompt_kind"},
        )
        self.assertTrue(item["hidden_in_ui"])
        self.assertTrue(item["is_system_prompt"])
        self.assertEqual(item["system_prompt_kind"], "bootstrap")

    def test_annotate_display_text_only_when_different(self):
        plain = {"kind": "user", "text": "Plain message"}
        _spv.annotate_user_item(plain)
        self.assertNotIn("display_text", plain)
        self.assertNotIn("hidden_in_ui", plain)
        mixed_text = BOOTSTRAP + "\n\nReal human message"
        mixed = {"kind": "user", "text": mixed_text}
        _spv.annotate_user_item(mixed)
        self.assertNotIn("hidden_in_ui", mixed)
        self.assertEqual(mixed["display_text"], "Real human message")
        self.assertEqual(mixed["text"], mixed_text)

    def test_protected_sender_rotation_envelope_stays_visible(self):
        envelope = "This session was cleared in place.\nOperational notes.\n"
        item = {"kind": "user", "sender": "Bridge", "sender_type": "bridge_reply",
                "text": envelope}
        _spv.annotate_user_item(item)
        self.assertNotIn("hidden_in_ui", item)
        self.assertEqual(item["text"], envelope)

    def test_protected_sender_pure_bootstrap_still_hidden(self):
        item = {"kind": "user", "sender": "Beta", "sender_type": "beta_callback",
                "text": BOOTSTRAP}
        _spv.annotate_user_item(item)
        self.assertTrue(item.get("hidden_in_ui"))
        self.assertEqual(item.get("system_prompt_kind"), "bootstrap")

    def test_decision_meta_sender_envelope_stays_visible(self):
        item = {"kind": "user", "sender_type": "user",
                "text": "This session was cleared in place.\nNotes.",
                "decision_meta": {"question": "q"}}
        _spv.annotate_user_item(item)
        self.assertNotIn("hidden_in_ui", item)

    def test_non_user_kind_untouched(self):
        item = {"kind": "assistant", "text": BOOTSTRAP}
        out = _spv.annotate_user_item(item)
        self.assertNotIn("hidden_in_ui", out)
        self.assertEqual(out["text"], BOOTSTRAP)


class FilterTailItemsTests(unittest.TestCase):

    def test_skips_hidden_and_prefers_display_text(self):
        items = [
            {"kind": "user", "text": "[Pulse Auto-Resume | w]\nDetail"},
            {"kind": "user", "text": BOOTSTRAP},
            {"kind": "user", "text": "[Session Bootstrap]\nx\n[/Session Bootstrap]\n\nShip it"},
            {"kind": "user", "text": "[Cross-Project Bridge brg_1] dispatch"},
            {"kind": "assistant", "text": "ok"},
        ]
        snapshot = [dict(it) for it in items]
        out = _spv.filter_tail_items(items)
        texts = [it.get("text") for it in out]
        self.assertNotIn("[Pulse Auto-Resume | w]\nDetail", texts)
        self.assertNotIn(BOOTSTRAP, texts)
        self.assertIn("Ship it", texts)
        self.assertIn("[Cross-Project Bridge brg_1] dispatch", texts)
        self.assertIn("ok", texts)
        # Source items are never mutated.
        self.assertEqual(items, snapshot)

    def test_respects_server_annotations(self):
        items = [
            {"kind": "user", "text": "raw prompt", "hidden_in_ui": True,
             "is_system_prompt": True},
            {"kind": "user", "text": "raw prompt", "display_text": "cleaned"},
            {"kind": "rotation", "direction": "started"},
        ]
        out = _spv.filter_tail_items(items)
        self.assertEqual([it.get("text") for it in out], ["cleaned"])


# ---------------------------------------------------------------------------
# Python: server.py wiring
# ---------------------------------------------------------------------------


class ServerWiringTests(unittest.TestCase):

    def test_harness_user_bootstrap_annotated_text_intact(self):
        items = _server._normalize_harness_event({
            "type": "harness_user", "sender": "user", "text": BOOTSTRAP,
            "timestamp": TS,
        })
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["kind"], "user")
        self.assertEqual(item["text"], BOOTSTRAP)  # raw prompt intact
        self.assertTrue(item.get("hidden_in_ui"))
        self.assertTrue(item.get("is_system_prompt"))
        self.assertEqual(item.get("system_prompt_kind"), "bootstrap")

    def test_harness_user_mixed_gets_display_text(self):
        mixed = BOOTSTRAP + "\n\n[Pulse: wind_down]\n\nReal human message"
        items = _server._normalize_harness_event({
            "type": "harness_user", "sender": "user", "text": mixed,
            "timestamp": TS,
        })
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertNotIn("hidden_in_ui", item)
        self.assertEqual(item["display_text"], "Real human message")
        self.assertEqual(item["text"], mixed)

    def test_harness_beta_callback_visible(self):
        items = _server._normalize_harness_event({
            "type": "harness_user", "sender": "beta_callback",
            "text": "[Beta Completed] wp-1 done", "timestamp": TS,
        })
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["sender_type"], "beta_callback")
        self.assertFalse(item.get("hidden_in_ui", False))
        self.assertEqual(item["text"], "[Beta Completed] wp-1 done")

    def test_claude_user_bootstrap_hidden(self):
        pulse = "[Pulse Auto-Resume | window: w | drift: 0]\nDetail"
        items = _server._normalize_claude_line({
            "type": "user", "timestamp": TS,
            "message": {"content": [{"type": "text", "text": pulse}]},
        })
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["kind"], "user")
        self.assertEqual(item["text"], pulse)
        self.assertTrue(item.get("hidden_in_ui"))
        self.assertEqual(item.get("system_prompt_kind"), "pulse_resume")

    def test_claude_user_plain_untouched(self):
        items = _server._normalize_claude_line({
            "type": "user", "timestamp": TS,
            "message": {"content": "Plain question"},
        })
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["text"], "Plain question")
        self.assertNotIn("hidden_in_ui", item)
        self.assertNotIn("display_text", item)

    def test_tail_skips_hidden_and_cleans(self):
        items = [
            {"kind": "user", "text": "[Pulse Auto-Resume | w]\nDetail"},
            {"kind": "user", "text": "[Session Bootstrap]\nx\n[/Session Bootstrap]\n\nShip it"},
            {"kind": "user", "text": "[Cross-Project Bridge brg_1] dispatch"},
            {"kind": "assistant", "text": "ok"},
        ]
        snapshot = [dict(it) for it in items]

        def fake_session_items(source, key, after):
            return {"meta": {}}, items

        with mock.patch.object(_server, "_session_items", fake_session_items):
            recent = _server._load_recent_chat_turns_tail(
                "harness", "run-x", max_turns=8)
        texts = [it.get("text") for it in recent]
        self.assertNotIn("[Pulse Auto-Resume | w]\nDetail", texts)
        self.assertIn("Ship it", texts)
        self.assertIn("[Cross-Project Bridge brg_1] dispatch", texts)
        self.assertIn("ok", texts)
        self.assertEqual(items, snapshot)  # source items never mutated


class LlmPromptUntouchedTests(unittest.TestCase):
    """The LLM-bound prompt paths stay byte-for-byte intact (wp-06a.47 rule)."""

    def test_server_llm_paths_present(self):
        server_src = (WOLFEDEN_DIR / "server.py").read_text(encoding="utf-8")
        self.assertIn("send_text = message_text", server_src)
        self.assertIn("display_to_record = message_text", server_src)
        self.assertIn(
            "prompt_to_send = _thread_rotation.compose_pending_turn_prompt(",
            server_src)
        self.assertIn("Continue from here with the message below.", server_src)

    def test_frames_still_carry_llm_markers(self):
        for frame in (_tr._ROTATED_FRAME, _tr._COMPACTED_FRAME,
                      _tr._CLEAR_FRAME, _tr._CLEAR_FRAME_NO_HANDOFF):
            self.assertIn("User message:", frame)

    def test_visibility_module_never_assigns_item_text(self):
        src = (WOLFEDEN_DIR / "shift_prompt_visibility.py").read_text(
            encoding="utf-8")
        # annotate_user_item must never rewrite the raw prompt; the only
        # assignment to a "text" key happens on a copied dict in tail filtering.
        self.assertNotIn('item["text"] =', src)
        self.assertIn("new_it[\"text\"] = display", src)


# ---------------------------------------------------------------------------
# JS: shift-continuity module under node
# ---------------------------------------------------------------------------


class ShiftContinuityJsTests(NodeHarnessTestCase):

    def test_js_module_syntax(self):
        node = self._node()
        proc = subprocess.run([node, "--check", str(JS_PATH)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_js_classify_parity(self):
        self._run_js(r"""
var boot = "[Session Bootstrap]\nBootstrap contract v1 | role: pup | project: p\n"
  + "[Session Init Reminder]\n- keep beads tidy\n- report blockers\n"
  + "Durable manifest: beads=1\n[/Session Bootstrap]";
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: boot }).hidden, true, "pure bootstrap hidden");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "[Pulse Auto-Resume | window: w | drift: 0]\nDetail\nProject: x." }).hidden, true, "pulse resume hidden");
var mixed = boot + "\n\n[Pulse: wind_down | tick]\n\nReal human message";
var mc = SC.classifyUserItemForDisplay({ kind: "user", text: mixed });
assertEq(mc.hidden, false, "mixed visible");
assertEq(mc.text, "Real human message", "mixed cleaned");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", sender_type: "bridge_dispatch", text: "[Cross-Project Bridge brg_x] dispatch" }).hidden, false, "bridge visible");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "[Beta Completed] wp-1 done" }).hidden, false, "beta completed visible");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "[Session Idle] idle" }).hidden, false, "session idle visible");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "[Ready Queue Auto-Wake] 2 items" }).hidden, false, "ready queue visible");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", hidden_in_ui: true, system_prompt_kind: "bootstrap" }).hidden, true, "annotated hidden honoured");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: boot, display_text: "Cleaned msg" }).text, "Cleaned msg", "display_text preferred");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "This is a fresh shift automatically rotated.\nBrief only, no user message." }).hidden, true, "envelope without message hidden");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "This is a fresh shift automatically rotated.\nBrief.\n\nUser message:\nShip it" }).text, "Ship it", "envelope extracts message");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "Context was just compacted/rotated. Summary of the work so far:\nbrief\n\nContinue from here with the message below.\n\nKeep going" }).text, "Keep going", "compaction intro extracts");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "# Compacted Context\nstuff" }).hidden, true, "compacted context hidden");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", sender_type: "beta_callback", text: "[Session Bootstrap]\nx\n[/Session Bootstrap]" }).hidden, true, "protected sender pure bootstrap hidden");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", sender_type: "bridge_reply", text: "This session was cleared in place.\nNo message." }).hidden, false, "protected sender rotation envelope stays visible");
assertEq(SC.classifyUserItemForDisplay({ kind: "assistant", text: boot }).hidden, false, "non-user kinds untouched");
report();
""")

    def test_js_extract_last_exchange(self):
        self._run_js(r"""
var items = [];
items.push({ kind: "user", text: "[Session Bootstrap]\nx\n[/Session Bootstrap]" });
items.push({ kind: "tool_use", name: "Bash" });
items.push({ kind: "thinking", text: "hmm" });
for (var i = 0; i < 6; i++) {
  items.push({ kind: "user", text: "Q" + i });
  items.push({ kind: "assistant", text: "A" + i });
}
items.push({ kind: "system_result", text: "done" });
items.push({ kind: "rotation", direction: "started" });
var ex = SC.extractLastExchange(items, { maxTurns: 3 });
assertEq(ex.totalVisible, 12, "only real messages counted");
assertEq(ex.messages.length, 2, "orphan leading assistant trimmed");
assertEq(ex.messages[0].kind, "user", "starts on a user turn");
assertEq(ex.messages[0].text, "Q5", "last user turn kept");
var ex2 = SC.extractLastExchange(items, {});
assertEq(ex2.messages.length, 8, "default cap is 8");
assert(ex2.priorThreadItems === items, "priorThreadItems is the full item list");
var ex3 = SC.extractLastExchange([
  { kind: "user", text: "[Pulse Auto-Resume | w]\ny" },
  { kind: "assistant", text: "" },
  { kind: "user", text: "Hello" },
  { kind: "assistant", text: "Hi" }
], {});
assertEq(ex3.totalVisible, 2, "hidden and empty items skipped");
assertEq(ex3.messages.length, 2, "everything visible kept");
report();
""")

    def test_js_render_shift_divider_minimal(self):
        self._run_js(r"""
var opened = [];
var div = SC.renderShiftDivider({
  direction: "started", shift_number: 3, from_id: "old-1", to_id: "new-3",
  reason_text: "12 child threads accumulated", timestamp: "2026-12-28T10:00:00Z"
}, { onOpenShift: function (id) { opened.push(id); }, fmtClock: function () { return "10:00"; } });
assertEq(div.getAttribute("data-shift-divider"), "1", "data-shift-divider");
assertEq(div.getAttribute("data-direction"), "started", "data-direction");
assertEq(div.getAttribute("data-shift-number"), "3", "data-shift-number");
var pill = div.querySelector(".shift-divider-pill");
assertEq(pill.textContent, "Shift #3 · Fresh context", "started pill text");
var btn = div.querySelector(".shift-divider-btn");
assertEq(btn.textContent, "View Shift #2 →", "started button text");
assertEq(btn.getAttribute("aria-label"), "View archived shift", "started aria-label");
btn.dispatch("click");
assertEq(opened, ["old-1"], "started button opens archived shift");
var clock = div.querySelector(".shift-divider-clock");
assert(clock && clock.textContent === "10:00", "clock span rendered");
var opened2 = [];
var div2 = SC.renderShiftDivider({ direction: "retired", shift_number: 3, from_id: "old-1", to_id: "new-3" }, { onOpenShift: function (id) { opened2.push(id); } });
var pill2 = div2.querySelector(".shift-divider-pill");
assertEq(pill2.textContent, "Shift #2 archived · Continued in Shift #3", "retired pill text");
var btn2 = div2.querySelector(".shift-divider-btn");
assertEq(btn2.textContent, "Open Shift #3 →", "retired button text");
assertEq(btn2.getAttribute("aria-label"), "Open active shift", "retired aria-label");
btn2.dispatch("click");
assertEq(opened2, ["new-3"], "retired button opens active shift");
var html = serialize(div) + serialize(div2);
assert(html.indexOf("rotation-handoff-details") === -1, "no details dump class");
assert(html.indexOf("View carried-over handoff brief") === -1, "no brief dump label");
var div3 = SC.renderShiftDivider({ direction: "started", shift_number: 2, from_id: "o", summary: "# Compacted Context\nBig brief" }, {});
assert(serialize(div3).indexOf("Compacted Context") === -1, "handoff summary never rendered");
var div4 = SC.renderShiftDivider({ direction: "started", shift_number: 2, from_id: "o" }, {});
assertEq(div4.querySelectorAll("button").length, 0, "no button without onOpenShift");
var div5 = SC.renderShiftDivider({ direction: "started", shift_number: 2 }, { onOpenShift: function () {} });
assertEq(div5.querySelectorAll("button").length, 0, "no button without from_id");
report();
""")

    def test_js_hydrate_dom_flow(self):
        self._run_js(r"""
var inner = makeEl("div");
inner.appendChild(makeEl("div"));
var dividerEl = SC.renderShiftDivider({ direction: "started", shift_number: 2, from_id: "P1" }, {});
inner.appendChild(dividerEl);
var scroll = { scrollTop: 50, scrollHeight: 500, clientHeight: 200 };
var opened = [];
var payload = { items: [
  { kind: "user", text: "[Session Bootstrap]\nboot\n[/Session Bootstrap]" },
  { kind: "user", text: "Fix the bug" },
  { kind: "assistant", text: "On it." },
  { kind: "tool_use", name: "Bash" }
] };
var fetchStub = function () {
  return Promise.resolve({ ok: true, json: function () { return Promise.resolve(payload); } });
};
var reconciled = [];
var opts = {
  activeId: "A2", activeMeta: { id: "A2", shift_number: 2, rotated_from: "P1" },
  priorId: "P1", priorShiftNum: 1, currentShiftNum: 2,
  threadInner: inner, threadScroll: scroll, fetchSession: fetchStub,
  renderMarkdown: function (t) { return "<p>" + t + "</p>"; },
  fmtLocalMessageTime: function () { return "10:00"; },
  esc: function (s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;"); },
  onOpenShift: function (id) { opened.push(id); },
  reconcileCards: function (container, items) { reconciled.push([container, items]); },
  isStillActive: function () { return true; }
};
SC.hydratePriorShiftPreview(opts).then(function (rendered) {
  assertEq(rendered, true, "rendered true");
  var blocks = inner.querySelectorAll('[data-prior-preview="1"]');
  assertEq(blocks.length, 1, "one prior block");
  assertEq(blocks[0].getAttribute("data-prior-for"), "A2", "data-prior-for");
  assertEq(blocks[0].getAttribute("data-prior-shift-id"), "P1", "data-prior-shift-id");
  assert(inner.children.indexOf(blocks[0]) < inner.children.indexOf(dividerEl), "inserted before divider");
  var bubbles = blocks[0].querySelectorAll(".msg-prior-item");
  assertEq(bubbles.length, 2, "hidden bootstrap and tool_use skipped");
  var headText = blocks[0].querySelector(".shift-prior-head-text");
  assert(headText && headText.textContent.indexOf("Previous shift (Shift #1)") === 0, "head text prefix");
  assert(headText.textContent.indexOf("Last 2 messages") > -1, "head message count");
  var viewBtn = blocks[0].querySelector(".shift-prior-view-btn");
  assert(viewBtn, "view-full button rendered");
  viewBtn.dispatch("click");
  assertEq(opened, ["P1"], "view-full button opens prior shift");
  assertEq(reconciled.length, 1, "reconcileCards called once");
  assertEq(reconciled[0][1], payload.items, "reconciled with the full prior item list");
  assertEq(scroll.scrollTop, 50 + blocks[0].offsetHeight, "scroll shifted when not near bottom");
  return SC.hydratePriorShiftPreview(opts).then(function (again) {
    assertEq(again, false, "second call is a strict no-op");
    assertEq(inner.querySelectorAll('[data-prior-preview="1"]').length, 1, "still exactly one block");
    report();
  });
}).catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
""")

    def test_js_hydrate_stale_response_guard(self):
        self._run_js(r"""
var payload = { items: [ { kind: "user", text: "Q" }, { kind: "assistant", text: "A" } ] };
var fetchStub = function () {
  return Promise.resolve({ ok: true, json: function () { return Promise.resolve(payload); } });
};
var innerC = makeEl("div");
innerC.appendChild(makeEl("div"));
var innerB = makeEl("div");
innerB.appendChild(makeEl("div"));
var slowResolve = null;
var slowFetch = function () {
  return new Promise(function (res) {
    slowResolve = function () {
      res({ ok: true, json: function () { return Promise.resolve(payload); } });
    };
  });
};
SC.resetForSession("B");
var p1 = SC.hydratePriorShiftPreview({
  activeId: "C1", priorId: "P9", threadInner: innerC,
  fetchSession: slowFetch, isStillActive: function () { return true; }
});
SC.resetForSession("B");
var p2 = SC.hydratePriorShiftPreview({
  activeId: "B", priorId: "PB", threadInner: innerB,
  fetchSession: fetchStub, isStillActive: function () { return true; }
});
p2.then(function () {
  slowResolve();
  return p1;
}).then(function () {
  assertEq(innerC.querySelectorAll('[data-prior-preview="1"]').length, 0, "stale A response never stamped");
  assertEq(innerB.querySelectorAll('[data-prior-preview="1"]').length, 1, "B response rendered");
  report();
}).catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
""")

    def test_js_hydrate_fallback_divider_and_scroll(self):
        self._run_js(r"""
var payload = { items: [ { kind: "user", text: "Q" }, { kind: "assistant", text: "A" } ] };
var fetchStub = function () {
  return Promise.resolve({ ok: true, json: function () { return Promise.resolve(payload); } });
};
var inner = makeEl("div");
inner.appendChild(makeEl("div"));
var scroll = { scrollTop: 400, scrollHeight: 500, clientHeight: 200 };
SC.hydratePriorShiftPreview({
  activeId: "A3", activeMeta: { rotated_from: "P3", shift_number: 3 },
  priorId: "P3", currentShiftNum: 3,
  threadInner: inner, threadScroll: scroll, fetchSession: fetchStub,
  isStillActive: function () { return true; }
}).then(function () {
  var kids = inner.children;
  assertEq(kids.length, 3, "message + block + fallback divider");
  assertEq(kids[0].getAttribute("data-prior-preview"), "1", "block inserted at top");
  var d = kids[1];
  assert(String(d.className || "").indexOf("shift-divider") === 0, "fallback divider class");
  assertEq(d.getAttribute("data-direction"), "started", "fallback divider direction");
  assertEq(d.getAttribute("data-shift-number"), "3", "fallback divider shift number");
  assertEq(scroll.scrollTop, 500, "pinned to bottom when already near bottom");
  report();
}).catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
""")

    def test_js_hydrate_read_only_bubbles(self):
        self._run_js(r"""
var payload = { items: [
  { kind: "user", text: "Decision: option B", sender_type: "auto_decide",
    decision_meta: { question: "q", options: ["A", "B"] } },
  { kind: "assistant", text: "Recorded." }
] };
var fetchStub = function () {
  return Promise.resolve({ ok: true, json: function () { return Promise.resolve(payload); } });
};
var inner = makeEl("div");
SC.hydratePriorShiftPreview({
  activeId: "A4", priorId: "P4", threadInner: inner, fetchSession: fetchStub,
  onOpenShift: function () {}, isStillActive: function () { return true; }
}).then(function () {
  var block = inner.querySelectorAll('[data-prior-preview="1"]')[0];
  assert(block, "block rendered");
  assertEq(block.querySelectorAll(".action-card").length, 0, "no interactive action cards");
  var bubbles = block.querySelectorAll(".msg-prior-item");
  assertEq(bubbles.length, 2, "both bubbles rendered");
  for (var i = 0; i < bubbles.length; i++) {
    assertEq(bubbles[i].querySelectorAll("button").length, 0, "no buttons inside prior bubble " + i);
  }
  assertEq(block.querySelectorAll(".shift-prior-view-btn").length, 1, "header jump button is the only control");
  report();
}).catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
""")


# ---------------------------------------------------------------------------
# Static: index.html wiring + CSS safety
# ---------------------------------------------------------------------------


class ShiftContinuityStaticTests(unittest.TestCase):

    def test_index_html_wires_shift_continuity_module(self):
        txt = INDEX_PATH.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/shift-continuity.css">', txt)
        self.assertIn('<script src="/js/shift-continuity.js"></script>', txt)
        self.assertIn("classifyUserItemForDisplay", txt)
        self.assertIn("renderShiftDivider", txt)
        self.assertIn("hydratePriorShiftPreview", txt)
        self.assertIn("resetForSession", txt)

    def test_bulky_rotation_notice_removed(self):
        txt = INDEX_PATH.read_text(encoding="utf-8")
        js = JS_PATH.read_text(encoding="utf-8")
        self.assertNotIn("rotation-notice", txt)
        self.assertNotIn("rotation-handoff-details", txt)
        self.assertNotIn("View carried-over handoff brief", txt)
        self.assertNotIn("rotation-handoff-details", js)

    def test_css_theme_vars_only(self):
        css = CSS_PATH.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3}\b", css), "hex colour found")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{6}\b", css), "hex colour found")
        self.assertNotIn("rgb(", css)
        self.assertNotIn("rgba(", css)
        self.assertNotIn("hsl(", css)
        for var in ("--surface", "--surface-2", "--border", "--text",
                    "--muted", "--dim", "--accent"):
            self.assertIn("var(" + var + ")", css)

    def test_css_responsive_and_read_only(self):
        css = CSS_PATH.read_text(encoding="utf-8")
        self.assertIn("@media (max-width: 1024px)", css)
        self.assertIn("@media (max-width: 640px)", css)
        self.assertIn("min-height: 32px", css)
        self.assertIn("overflow-wrap: anywhere", css)
        self.assertIn("pointer-events: none", css)
        self.assertIn(".msg-prior-item button", css)


if __name__ == "__main__":
    unittest.main()