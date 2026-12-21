#!/usr/bin/env python3
"""Hermetic tests for the Interactive Action / Decision Cards (Bead wp-muq).

A fenced ```action-card block (alias ```decision-card) carrying a single JSON
object renders in chat as an interactive dark-obsidian/amber decision card in
packages/wolfeden/index.html: a category badge (decision/confirm/config/
cleanup/policy/choice), context and metric pills, an optional rationale bar,
single-select option buttons or multi-select checkboxes with a Recommended
highlight, an optional follow-up note, a Dismiss button, a strict local API
allowlist for option api_actions, and a chat reply posted back to the thread
with persisted decided/dismissed state, a strict synchronous double-click
guard and error recovery.

Covers:
1. Static invariants in index.html: file hygiene (no BOM, LF) for index.html,
   the cards-and-fleet skill and the Antigravity plugin template; the
   .action-card* dark-obsidian/amber CSS block (all six category badges, all
   four option styles, the recommendation rings, the decided banner, the
   streaming children and the invalid card); the light-theme overrides for
   :root[data-theme="light"], body.theme-light and body.light; the three
   wp-muq marker comments and the delegated browser wiring
   ([data-action-card-option], [data-action-card-submit],
   [data-action-card-dismiss]); the core JS constants, the ten-route API
   allowlist and the synchronous double-click guard; no hardcoded timezone
   inside the wp-muq helper block (browser-local Intl formatting only);
   skill and template parity; and ``node --check`` over every inline
   <script> block.
2. Live Node.js execution of the code extracted verbatim from index.html
   (COPY_ICON_SVG, esc/toText, the highlighter block, the whole report-card +
   dispatch-card + wp-muq helper + renderMarkdown block): both fence aliases
   with case and whitespace tolerance, unclosed streaming fences, the full
   malformed-JSON / wrong-shape rejection table and object-valued field
   degradation; the XSS escaping audit over every card field; categories,
   recommendation highlighting, option styles, pills, multi-select and the
   follow-up note; the strict API allowlist plus blocked-click rejection;
   the chat reply / api_action / multi-select / note flows with reload
   persistence, thread scoping, stable ids and Dismiss; and the synchronous
   double-click guard with error recovery and retry.

All state is sandboxed by tests._isolation.install_test_sandbox(); the Node
runners live in per-test TemporaryDirectories. The live ~/.claude,
~/.wolfepack and ~/.gemini are never read or written and no server is
started: the tests only read index.html and execute throwaway JS files.
"""
from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SKILL_MD = ROOT / "skills" / "wolfeden-cards-and-fleet" / "SKILL.md"
AGENTS_TEMPLATE = ROOT / "templates" / "antigravity-plugin-AGENTS.md"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()


_MARKER_HELPERS = "// --- Interactive Action / Decision Cards (wp-muq) ---"
_MARKER_HELPERS_END = "// --- End Interactive Action / Decision Cards helpers (wp-muq) ---"
_MARKER_WIRING = "// --- Browser wiring for Interactive Action / Decision Cards (wp-muq) ---"
_MARKER_REPORT_WIRING = "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---"
_CSS_COMMENT = "/* Interactive Action / Decision Cards (wp-muq) */"


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


# ---------------------------------------------------------------------------
# Shared Node.js mock helpers (appended after the extracted helpers)
# ---------------------------------------------------------------------------

_JS_MOCKS = r'''
function unescapeHtml(s) {
  return String(s)
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, "&");
}

function actionCardMd(obj, lang) {
  return "```" + (lang || "action-card") + "\n" + JSON.stringify(obj) + "\n```";
}

// An action-card element stand-in exposing exactly the surface
// handleActionCardAction / applyActionCardConfirmedDom use. Controls mirror
// what buildActionCardHtml renders; a card re-rendered from decided or
// dismissed state comes back locked.
function createMockActionCardEl(attrs, classStr, card) {
  const a = Object.assign({}, attrs || {});
  const el = { _attrs: a, _cls: new Set(String(classStr || "").split(/\s+/).filter(Boolean)) };
  el.classList = {
    add: function (c) { el._cls.add(c); },
    remove: function (c) { el._cls.delete(c); },
    contains: function (c) { return el._cls.has(c); },
    toggle: function (c, on) {
      if (on === undefined) { if (el._cls.has(c)) el._cls.delete(c); else el._cls.add(c); return; }
      if (on) el._cls.add(c); else el._cls.delete(c);
    },
  };
  el.getAttribute = function (n) { return Object.prototype.hasOwnProperty.call(a, n) ? a[n] : null; };
  el.setAttribute = function (n, v) { a[n] = String(v); };
  el.removeAttribute = function (n) { delete a[n]; };
  const multi = !!(card && card.multi_select);
  const locked = /(?:^|\s)is-(?:decided|dismissed)(?:\s|$)/.test(String(classStr || ""));
  const opts = (card && Array.isArray(card.options)) ? card.options : [];
  const controls = { all: [], checks: [] };
  opts.forEach(function (o) {
    if (multi) {
      const cb = { type: "checkbox", checked: false, disabled: locked, value: String(o.id) };
      controls.checks.push(cb);
      controls.all.push(cb);
    } else {
      const b = { type: "button", disabled: locked, optionId: String(o.id) };
      controls.all.push(b);
    }
  });
  if (multi) controls.all.push({ type: "button", disabled: locked, submit: true });
  controls.all.push({ type: "button", disabled: locked, dismiss: true });
  const note = (card && card.follow_up_note) ? { type: "input", value: "", disabled: locked } : null;
  if (note) controls.all.push(note);
  el._note = note;
  el._controls = controls;
  el._banner = { textContent: "" };
  el._status = { textContent: "" };
  el._error = { textContent: "" };
  el._pill = { textContent: "" };
  el._headRight = {
    querySelector: function (sel) { return sel === ".action-card-state-pill" ? el._pill : null; },
    appendChild: function () {},
  };
  el.querySelectorAll = function (sel) {
    if (sel === ".action-card-checkbox") return controls.checks;
    if (sel === ".action-card-opt, .action-card-btn, .action-card-checkbox, .action-card-note-input") return controls.all;
    if (sel === ".action-card-note-input") return note ? [note] : [];
    return [];
  };
  el.querySelector = function (sel) {
    if (sel === ".action-card-decided-banner") return el._banner;
    if (sel === ".action-card-status") return el._status;
    if (sel === ".action-card-error") return el._error;
    if (sel === ".action-card-note-input") return note;
    if (sel === ".action-card-head-right") return el._headRight;
    return null;
  };
  return el;
}

// Builds a mock card element straight from the rendered markdown attributes.
function mockActionCardFromMarkdown(md) {
  const html = renderMarkdown(md);
  const key = html.match(/data-action-card-key="([^"]*)"/);
  if (!key) throw new Error("rendered markdown carries no action card: " + html);
  const thread = html.match(/data-action-thread-id="([^"]*)"/);
  const payload = html.match(/data-action-card-payload="([^"]*)"/);
  const classMatch = html.match(/<div class="(action-card[^"]*)"/);
  const cardJson = payload ? JSON.parse(unescapeHtml(payload[1])) : null;
  const el = createMockActionCardEl(
    {
      "data-action-card-key": unescapeHtml(key[1]),
      "data-action-card-ready": "1",
      "data-action-thread-id": thread ? unescapeHtml(thread[1]) : "",
      "data-action-card-payload": payload ? unescapeHtml(payload[1]) : "",
    },
    classMatch ? classMatch[1] : "action-card",
    cardJson
  );
  return { el: el, html: html, key: unescapeHtml(key[1]), card: cardJson };
}

function installMockLocalStorage() {
  const map = new Map();
  global.localStorage = {
    getItem: function (k) { return map.has(k) ? map.get(k) : null; },
    setItem: function (k, v) { map.set(k, String(v)); },
    removeItem: function (k) { map.delete(k); },
    clear: function () { map.clear(); },
  };
  return global.localStorage;
}

function installMockDocument(twins) {
  const list = twins || [];
  global.document = {
    querySelectorAll: function () { return list; },
    createElement: function () { return { className: "", textContent: "", appendChild: function () {} }; },
  };
  return global.document;
}

function jsonRes(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status: status,
    text: async function () { return JSON.stringify(body); },
    json: async function () { return body; },
  };
}

function errRes(status, bodyText, jsonBody) {
  return {
    ok: false,
    status: status,
    text: async function () { return bodyText; },
    json: async function () {
      if (jsonBody === undefined) throw new Error("no json body");
      return jsonBody;
    },
  };
}

// Any real tag carrying an event-handler attribute would be a live breakout.
// Quoted attribute values are blanked first: an escaped payload inside an
// attribute (&quot; onclick=&quot;...) is inert, while a genuine breakout
// (a raw quote closing the attribute, then " onclick=") still leaves a bare
// handler attribute behind in the stripped markup.
const LIVE_HANDLER_RE = /<[a-z][^>]*\son[a-z]+\s*=/i;

function assertNoLiveBreakout(html, label) {
  assert.strictEqual(html.indexOf("<script"), -1, label + ": no raw <script tag");
  assert.strictEqual(html.indexOf("<img"), -1, label + ": no raw <img tag");
  assert.strictEqual(html.indexOf("<iframe"), -1, label + ": no raw <iframe tag");
  const stripped = String(html).replace(/="[^"]*"/g, '=""');
  assert.strictEqual(LIVE_HANDLER_RE.test(stripped), false, label + ": no live event-handler attribute");
  assert.strictEqual(stripped.indexOf('" onclick="'), -1, label + ': no raw quote-breakout onclick');
}
'''


_JS_FENCES_STREAM_MALFORMED_OBJECTS = r'''
const assert = require("assert");
installMockLocalStorage();
clearActionCardStates();

// a. Both fence aliases render a live decision card.
for (const lang of ["action-card", "decision-card"]) {
  const md = actionCardMd({
    title: "Ship it?",
    summary: "One-line context.",
    options: [{ id: "yes", label: "Yes" }, { id: "no", label: "No" }],
  }, lang);
  const html = renderMarkdown(md);
  assert.ok(html.indexOf('<div class="action-card"') !== -1, lang + ": renders the card root");
  assert.ok(html.indexOf('data-action-card-ready="1"') !== -1, lang + ": ready attribute");
  assert.ok(html.indexOf("action-card-cat-decision") !== -1, lang + ": default category badge");
  assert.ok(html.indexOf(">Yes</span>") !== -1, lang + ": option label");
  assert.ok(html.indexOf('data-action-card-option="yes"') !== -1, lang + ": option click hook");
  assert.ok(html.indexOf('data-action-card-dismiss="1"') !== -1, lang + ": dismiss hook");
  const payload = html.match(/data-action-card-payload="([^"]*)"/)[1];
  const card = JSON.parse(unescapeHtml(payload));
  assert.strictEqual(card.title, "Ship it?", lang + ": payload title");
  assert.strictEqual(card.options.length, 2, lang + ": payload options");
  assertNoLiveBreakout(html, lang + " fence");
}

// b. isActionCardFenceLang: exactly the two aliases, case and padding tolerant.
const LANG_CASES = [
  ["action-card", true], ["decision-card", true],
  ["ACTION-CARD", true], ["Decision-Card", true],
  ["  action-card  ", true], ["\tdecision-card\n", true],
  ["code", false], ["json", false], ["dispatch-card", false],
  ["action", false], ["cards", false], ["decisioncard", false],
  ["action_cards", false], ["action card", false], ["html", false],
  ["", false], [null, false], [undefined, false], [42, false],
];
LANG_CASES.forEach(function (c) {
  assert.strictEqual(isActionCardFenceLang(c[0]), c[1],
    "isActionCardFenceLang(" + JSON.stringify(c[0]) + ") should be " + c[1]);
});

// c. Fence grammar: trailing spaces on the opening line, longer fences and
//    tilde fences all render; a space between the fence and the lang makes it
//    an ordinary code block instead.
const CARD_JSON = JSON.stringify({ title: "T", options: [{ id: "a", label: "A" }] });
assert.ok(renderMarkdown("```action-card  \n" + CARD_JSON + "\n```").indexOf('class="action-card"') !== -1,
  "trailing spaces on the open fence still render");
assert.ok(renderMarkdown("````decision-card\n" + CARD_JSON + "\n````").indexOf('class="action-card"') !== -1,
  "4-backtick fences render");
assert.ok(renderMarkdown("~~~decision-card\n" + CARD_JSON + "\n~~~").indexOf('class="action-card"') !== -1,
  "tilde fences render");
const spaceyHtml = renderMarkdown("``` action-card\n" + CARD_JSON + "\n```");
assert.ok(spaceyHtml.indexOf("code-wrap") !== -1, "a space after the fence makes it a plain code block");
assert.ok(spaceyHtml.indexOf("action-card-") === -1, "the plain code block is not an action card");

// d. Streaming (unclosed) fence: a pulse shell with the raw code escaped,
//    never a full card and never an action hook.
const streamHtml = renderMarkdown("```action-card\n" + CARD_JSON + "\n");
assert.ok(streamHtml.indexOf('class="action-card action-card-streaming"') !== -1, "streaming shell class");
assert.ok(streamHtml.indexOf('class="action-card-pulse"') !== -1, "pulse dot");
assert.ok(streamHtml.indexOf("Preparing decision card…") !== -1, "streaming copy");
assert.ok(streamHtml.indexOf("&quot;title&quot;") !== -1, "the partial JSON is escaped in the raw pane");
assert.strictEqual(streamHtml.indexOf("<button"), -1, "streaming renders no buttons");
assert.strictEqual(streamHtml.indexOf("data-action-card-key"), -1, "streaming renders no key");
assert.strictEqual(streamHtml.indexOf("data-action-card-option"), -1, "streaming renders no option hooks");
assertNoLiveBreakout(streamHtml, "streaming fence");

// e. Malformed JSON and wrong-shape tables: every case renders the invalid
//    card carrying the exact parse error, with no action hooks.
const INVALID_CASES = [
  ["not json at all", "Malformed JSON"],
  ["", "Malformed JSON"],
  ["[]", "Action card JSON must be a single object"],
  ["[1,2]", "Action card JSON must be a single object"],
  ["null", "Action card JSON must be a single object"],
  ["42", "Action card JSON must be a single object"],
  ['"just a string"', "Action card JSON must be a single object"],
  ["{}", "Missing title"],
  ['{"title":null}', "Missing title"],
  ['{"options":[]}', "Missing title"],
  ['{"title":42}', "title must be a string"],
  ['{"title":{}}', "title must be a string"],
  ['{"title":[]}', "title must be a string"],
  ['{"title":"x"}', "Missing options (must be a non-empty array)"],
  ['{"title":"x","options":[]}', "Missing options (must be a non-empty array)"],
  ['{"title":"x","options":{}}', "Missing options (must be a non-empty array)"],
  ['{"title":"x","options":"a"}', "Missing options (must be a non-empty array)"],
  ['{"title":"x","id":42}', "id must be a string"],
  ['{"title":"x","key":42}', "key must be a string"],
  ['{"title":"x","options":[{}]}', "Option 0 id must be a string"],
  ['{"title":"x","options":[{"id":42,"label":"L"}]}', "Option 0 id must be a string"],
  ['{"title":"x","options":[{"id":"  ","label":"L"}]}', "Option 0 missing id"],
  ['{"title":"x","options":[null]}', "Option 0 must be an object"],
  ['{"title":"x","options":["a"]}', "Option 0 must be an object"],
  ['{"title":"x","options":[[]]}', "Option 0 must be an object"],
  ['{"title":"x","options":[42]}', "Option 0 must be an object"],
  ['{"title":"x","options":[{"id":"a"}]}', "Option 0 label must be a string"],
  ['{"title":"x","options":[{"id":"a","label":42}]}', "Option 0 label must be a string"],
  ['{"title":"x","options":[{"id":"a","label":"  "}]}', "Option 0 missing label"],
  ['{"title":"x","options":[{"id":" a ","label":"A"},{"id":"a","label":"B"}]}', "Duplicate option id: a"],
  ['{"title":"x","options":[{"id":"a","label":"A","api_action":"POST /api/beads"}]}', "Option 0 api_action must be an object"],
  ['{"title":"x","options":[{"id":"a","label":"A","api_action":42}]}', "Option 0 api_action must be an object"],
  ['{"title":"x","options":[{"id":"a","label":"A","api_action":[]}]}', "Option 0 api_action must be an object"],
  ['{"title":"x","options":[{"id":"a","label":"A","api_action":{}}]}', "Option 0 api_action.method must be a string"],
  ['{"title":"x","options":[{"id":"a","label":"A","api_action":{"method":42,"path":"/api/beads"}}]}', "Option 0 api_action.method must be a string"],
  ['{"title":"x","options":[{"id":"a","label":"A","api_action":{"method":"POST"}}]}', "Option 0 api_action.path must be a string"],
  ['{"title":"x","options":[{"id":"a","label":"A","api_action":{"method":"POST","path":42}}]}', "Option 0 api_action.path must be a string"],
  ['{"title":"x","options":[{"id":"a","label":"A","api_action":{"method":"POST","path":"/api/beads","body":"x"}}]}', "Option 0 api_action.body must be an object"],
  ['{"title":"x","options":[{"id":"a","label":"A","api_action":{"method":"POST","path":"/api/beads","body":[]}}]}', "Option 0 api_action.body must be an object"],
];
INVALID_CASES.forEach(function (c) {
  const html = renderMarkdown("```action-card\n" + c[0] + "\n```");
  const where = "invalid case " + JSON.stringify(c[0]);
  assert.ok(html.indexOf("action-card action-card-invalid") !== -1, where + ": invalid card class");
  assert.ok(html.indexOf("Invalid decision card") !== -1, where + ": invalid badge");
  assert.ok(html.indexOf(c[1]) !== -1, where + ": carries the error " + JSON.stringify(c[1]));
  assert.strictEqual(html.indexOf("<button"), -1, where + ": no action buttons");
  assert.strictEqual(html.indexOf("data-action-card-option"), -1, where + ": no option hooks");
  assert.strictEqual(html.indexOf("data-action-card-key"), -1, where + ": no key (nothing to persist)");
  assertNoLiveBreakout(html, where);
});

// f. Object-valued fields degrade gracefully: no "[object Object]" anywhere,
//    scalars render, and unknown shapes fall back to their defaults.
const OBJ_CARD = {
  title: "Degradation",
  summary: { nested: "x" },
  category: { nope: true },
  recommended_option_id: 42,
  rationale: ["a", "b"],
  context_pills: ["plain pill", { label: "Keyed", value: { deep: 1 } }, { key: "K", v: 7 }, 42, null, []],
  metrics: { disk_gb: 3.2, flag: true, off: false, obj: { deep: 1 }, arr: [1], nil: null, zero: 0 },
  multi_select: "true",
  follow_up_note: 1,
  follow_up_placeholder: { text: "x" },
  options: [
    { id: "a", label: "A", description: { deep: 1 }, style: "PRIMARY", reply_text: {} },
    { id: "b", label: "B", style: "neon", api_action: null },
  ],
};
const objHtml = renderMarkdown(actionCardMd(OBJ_CARD));
assert.ok(objHtml.indexOf("action-card action-card-invalid") === -1, "object fields still render a valid card");
assert.strictEqual(objHtml.indexOf("[object Object]"), -1, "objects never render as [object Object]");
assert.ok(objHtml.indexOf("action-card-cat-decision") !== -1, "an object category falls back to decision");
assert.ok(objHtml.indexOf(">Decision</span>") !== -1, "the category label falls back to Decision");
assert.ok(objHtml.indexOf("action-card-rec") === -1, "an array rationale renders no rec bar");
assert.ok(objHtml.indexOf("action-card-opt-primary") !== -1, "case-insensitive style normalizes to primary");
assert.ok(objHtml.indexOf("action-card-opt-secondary") !== -1, "unknown style falls back to secondary");
assert.strictEqual(objHtml.indexOf("is-recommended"), -1, "a non-string recommendation matches nothing");
assert.ok(objHtml.indexOf("action-card-options-multi") === -1, "string multi_select stays single-select");
assert.ok(objHtml.indexOf("action-card-checkbox") === -1, "no checkboxes without multi_select");
assert.ok(objHtml.indexOf("action-card-note-input") === -1, "numeric follow_up_note renders no note");
assert.ok(objHtml.indexOf("action-card-note-wrap") === -1, "no note wrapper without follow_up_note");
assert.ok(objHtml.indexOf("action-card-opt-desc") === -1, "an object description renders no desc span");
assert.ok(objHtml.indexOf('<span class="action-card-pill-v">plain pill</span>') !== -1, "string pill renders");
assert.ok(objHtml.indexOf('<span class="action-card-pill-k">Keyed</span><span class="action-card-pill-v"></span>') !== -1,
  "object-valued pill keeps its label with an empty value");
assert.ok(objHtml.indexOf('<span class="action-card-pill-k">K</span><span class="action-card-pill-v">7</span>') !== -1,
  "{key,v} pill renders the number");
assert.ok(objHtml.indexOf('<span class="action-card-pill-k">disk_gb</span><span class="action-card-pill-v">3.2</span>') !== -1,
  "numeric metric renders");
assert.ok(objHtml.indexOf('<span class="action-card-pill-k">flag</span><span class="action-card-pill-v">true</span>') !== -1,
  "boolean metric renders as true");
assert.ok(objHtml.indexOf('<span class="action-card-pill-k">off</span><span class="action-card-pill-v">false</span>') !== -1,
  "false metric renders as false");
assert.ok(objHtml.indexOf('<span class="action-card-pill-k">zero</span><span class="action-card-pill-v">0</span>') !== -1,
  "zero metric renders");
assert.strictEqual(objHtml.indexOf('<span class="action-card-pill-k">obj</span>'), -1, "object metric drops");
assert.strictEqual(objHtml.indexOf('<span class="action-card-pill-k">arr</span>'), -1, "array metric drops");
assert.strictEqual(objHtml.indexOf('<span class="action-card-pill-k">nil</span>'), -1, "null metric drops");
assert.strictEqual(objHtml.split('class="action-card-pill"').length - 1, 7, "exactly 7 pills survive");
assert.ok(objHtml.indexOf("action-card-btn-submit") === -1, "no submit button for single-select");
assert.ok(objHtml.indexOf(">Dismiss</button>") !== -1, "the dismiss button still renders");

// g. The action-card fence coexists with dispatch-card and plain code fences
//    in one document: each renders through its own builder.
const MIXED = [
  "Before the card.",
  "```dispatch-card",
  '{"target_project":"alpha-proj","title":"Sync the hooks"}',
  "```",
  "",
  "```action-card",
  CARD_JSON,
  "```",
  "",
  "```python",
  "print('hi')",
  "```",
  "After the card.",
].join("\n");
const mixedHtml = renderMarkdown(MIXED);
assert.ok(mixedHtml.indexOf("dispatch-card") !== -1, "the dispatch-card fence still renders");
assert.ok(mixedHtml.indexOf('class="action-card"') !== -1, "the action-card fence renders beside it");
assert.ok(mixedHtml.indexOf("code-wrap") !== -1, "the python fence renders as a code block");
assert.ok(mixedHtml.indexOf("Before the card.") !== -1, "text before survives");
assert.ok(mixedHtml.indexOf("After the card.") !== -1, "text after survives");
assert.ok(mixedHtml.indexOf('<div class="md">') === 0, "the markdown wrapper");
assertNoLiveBreakout(mixedHtml, "mixed document");

console.log("ACTION_CARD_FENCES_STREAM_MALFORMED_OK");
'''

_JS_XSS_AUDIT = r'''
const assert = require("assert");
installMockLocalStorage();
clearActionCardStates();

// Mirrors esc() from index.html: & < > " ' -> entities, & first.
function escMirror(s) {
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function countOf(hay, needle) { return hay.split(needle).length - 1; }

(async function () {
  // a. A hostile card: every field carries markup that would execute if the
  //    builder interpolated it raw. Nothing may break out of its context.
  const HOSTILE_THREAD = 'th"><img src=x onerror=alert(4)><script>alert(5)</script>';
  global.state = { activeId: HOSTILE_THREAD };
  const HOSTILE = {
    title: 'T"><script>alert(1)</script><img src=x onerror=alert(2)>T',
    summary: 'S\' & " <iframe src="//evil.example"></iframe> &gt; S',
    category: "decision",
    rationale: 'R &lt;b&gt;<script>alert(3)</script>R',
    context_pills: [
      { label: 'PL"><img src=x onerror=alert(6)>', value: 'PV\'"><script>alert(7)</script>' },
      "plain <b>pill</b>",
    ],
    metrics: { 'M"><script>alert(8)</script>': 'MV <img src=y onerror=alert(9)>' },
    recommended_option_id: "a",
    follow_up_note: true,
    follow_up_placeholder: 'PH"><script>alert(10)</script>',
    options: [
      {
        id: 'a" onclick="alert(11)',
        label: 'LA"><img src=x onerror=alert(12)>LA',
        description: 'LD"><script>alert(13)</script>LD',
        reply_text: 'RT"><script>alert(14)</script>RT',
      },
      { id: "b", label: "B", style: "danger" },
    ],
  };
  const html = renderMarkdown(actionCardMd(HOSTILE));

  // The escaping audit: no raw breakout tag or handler anywhere in the
  // document, escaped once.
  assertNoLiveBreakout(html, "hostile action card");
  assert.strictEqual(html.indexOf("<script"), -1, "no raw script tag");
  assert.strictEqual(html.indexOf("<img"), -1, "no raw img tag");
  assert.strictEqual(html.indexOf("<iframe"), -1, "no raw iframe tag");

  // Occurrence counts: fields visible in the markup AND in the payload
  // attribute appear exactly twice (the payload copy is JSON-escaped, so it
  // differs from the visible escaped copy); reply_text is NEVER rendered into
  // the card markup — only inside the escaped payload attribute (once).
  const COUNT_CASES = [
    ["alert(1)", 2],   // title: visible + payload
    ["alert(2)", 2],   // title img: visible + payload
    ["alert(3)", 2],   // rationale: visible + payload
    ["alert(4)", 1],   // thread id attr only
    ["alert(5)", 1],   // thread id script: attr only
    ["alert(6)", 2],   // pill label: visible + payload
    ["alert(7)", 2],   // pill value: visible + payload
    ["alert(8)", 2],   // metric key: visible + payload
    ["alert(9)", 2],   // metric value: visible + payload
    ["alert(10)", 2],  // placeholder attr: visible + payload
    ["alert(11)", 2],  // option id attr: visible + payload
    ["alert(12)", 2],  // option label: visible + payload
    ["alert(13)", 2],  // option description: visible + payload
    ["alert(14)", 1],  // reply_text: payload attribute ONLY, never markup
  ];
  COUNT_CASES.forEach(function (c) {
    assert.strictEqual(countOf(html, c[0]), c[1], "occurrences of " + c[0] + " in the hostile card");
  });

  // Each visible hostile field survives only in its escaped form.
  assert.ok(html.indexOf(escMirror(HOSTILE.title)) !== -1, "the title renders escaped");
  assert.ok(html.indexOf(escMirror(HOSTILE.summary)) !== -1, "the summary renders escaped");
  assert.ok(html.indexOf(escMirror(HOSTILE.rationale)) !== -1, "the rationale renders escaped");
  assert.ok(html.indexOf(escMirror(HOSTILE.options[0].label)) !== -1, "the option label renders escaped");
  assert.ok(html.indexOf(escMirror(HOSTILE.options[0].description)) !== -1, "the description renders escaped");
  assert.ok(html.indexOf(escMirror(HOSTILE.follow_up_placeholder)) !== -1, "the placeholder renders escaped");
  assert.ok(html.indexOf(escMirror(HOSTILE_THREAD)) !== -1, "the thread id renders escaped");
  assert.ok(html.indexOf('data-action-card-option="' + escMirror(HOSTILE.options[0].id) + '"') !== -1,
    "the option id renders escaped inside its click hook");
  // reply_text never renders into the card markup at all.
  assert.strictEqual(html.indexOf(escMirror(HOSTILE.options[0].reply_text)), -1,
    "reply_text never renders into the markup");
  assert.strictEqual(countOf(html, escMirror(HOSTILE.options[0].reply_text)), 0,
    "no escaped copy of reply_text in the markup");

  // b. The payload attribute round-trips: unescaping and parsing restores
  //    every hostile string verbatim (inert because it never reaches innerHTML).
  const payload = html.match(/data-action-card-payload="([^"]*)"/)[1];
  const roundTripped = JSON.parse(unescapeHtml(payload));
  assert.strictEqual(roundTripped.title, HOSTILE.title, "the title survives the escape round-trip");
  assert.strictEqual(roundTripped.options[0].label, HOSTILE.options[0].label, "the label survives");
  assert.strictEqual(roundTripped.options[0].description, HOSTILE.options[0].description, "the description survives");
  assert.strictEqual(roundTripped.options[0].reply_text, HOSTILE.options[0].reply_text, "reply_text survives");
  assert.strictEqual(roundTripped.options[0].id, HOSTILE.options[0].id, "the option id survives");
  assert.strictEqual(roundTripped.follow_up_placeholder, HOSTILE.follow_up_placeholder, "the placeholder survives");
  assert.strictEqual(roundTripped.context_pills[0].label, HOSTILE.context_pills[0].label, "the pill label survives");
  assert.strictEqual(roundTripped.metrics[0].label, 'M"><script>alert(8)</script>', "the metric key survives");
  assert.strictEqual(roundTripped.metrics[0].value, "MV <img src=y onerror=alert(9)>", "the metric value survives");
  const threadAttr = html.match(/data-action-thread-id="([^"]*)"/)[1];
  assert.strictEqual(unescapeHtml(threadAttr), HOSTILE_THREAD, "the thread id survives");
  const keyAttr = html.match(/data-action-card-key="([^"]*)"/)[1];
  assert.ok(/^ac_[a-z0-9]+$/.test(keyAttr), "the card key stays a hash, never the hostile thread id: " + keyAttr);

  // c. An invalid card still escapes: the hostile raw code renders inside the
  //    escaped raw pane and the parse error never interpolates raw.
  const BAD_RAW = '<script>alert("bad")</script><img src=x onerror=alert(15)>';
  const badHtml = renderMarkdown("```action-card\n" + BAD_RAW + "\n```");
  assert.ok(badHtml.indexOf("action-card action-card-invalid") !== -1, "the invalid card renders");
  assert.ok(badHtml.indexOf("Malformed JSON") !== -1, "the parse error renders");
  assert.ok(badHtml.indexOf(escMirror(BAD_RAW)) !== -1, "the hostile raw code renders escaped");
  assert.strictEqual(badHtml.indexOf("<script"), -1, "no raw script in the invalid card");
  assert.strictEqual(badHtml.indexOf("<img"), -1, "no raw img in the invalid card");
  assertNoLiveBreakout(badHtml, "invalid card");

  // d. A hostile multi-select card: checkbox values and labels stay escaped.
  global.state = { activeId: "thread-xss" };
  const MULTI_HOSTILE = actionCardMd({
    title: 'Multi"><script>alert(20)</script>',
    multi_select: true,
    options: [
      { id: 'v" value="pwned', label: 'ML"><img src=x onerror=alert(21)>' },
      { id: "b", label: "B" },
    ],
  });
  const multiHtml = renderMarkdown(MULTI_HOSTILE);
  assertNoLiveBreakout(multiHtml, "hostile multi-select card");
  assert.strictEqual(multiHtml.indexOf("<img"), -1, "no raw img in the multi-select card");
  assert.ok(multiHtml.indexOf('value="v&quot; value=&quot;pwned"') !== -1, "the checkbox value renders escaped");
  assert.ok(multiHtml.indexOf('data-action-card-check="1"') !== -1, "the checkbox hook is present");
  assert.ok(multiHtml.indexOf("data-action-card-submit") !== -1, "the submit hook is present");
  assert.strictEqual(countOf(multiHtml, "alert(20)"), 2, "the multi title appears escaped twice");
  assert.strictEqual(countOf(multiHtml, "alert(21)"), 2, "the multi label appears escaped twice");

  // e. Deciding a hostile card mirrors labels into DOM textContent (inert),
  //    never into innerHTML: the raw label survives as data and the returned
  //    result carries it, while the document markup stays breakout-free.
  const decided = mockActionCardFromMarkdown(MULTI_HOSTILE);
  installMockDocument([decided.el]);
  decided.el._controls.checks[0].checked = true;
  const res = await handleActionCardAction(decided.el, "submit_multi", "", {
    fetchImpl: async function () { return jsonRes(200, { ok: true }); },
  });
  assert.strictEqual(res.ok, true, "the hostile card decides");
  assert.strictEqual(res.optionLabels[0], 'ML"><img src=x onerror=alert(21)>', "the raw label is returned as data");
  const bannerText = decided.el._banner.textContent;
  assert.ok(bannerText.indexOf("Decided: ML\"><img src=x onerror=alert(21)>") === 0,
    "the banner textContent starts with the raw label: " + bannerText);
  assert.strictEqual(decided.el._status.textContent, bannerText, "the status mirrors the banner");
  assert.strictEqual(decided.el._pill.textContent, bannerText, "the state pill mirrors the banner");

  console.log("ACTION_CARD_XSS_AUDIT_OK");
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
'''

_JS_CATEGORIES_RECOMMENDATION = r'''
const assert = require("assert");
installMockLocalStorage();
clearActionCardStates();

// Mirrors esc() from index.html for the placeholder-escaping audit.
function escMirror(s) {
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// a. All six categories render their badge class and label; unknown,
//    missing and mis-typed values fall back to decision.
const CATEGORY_CASES = [
  ["decision", "Decision"], ["confirm", "Confirm"], ["config", "Config"],
  ["cleanup", "Cleanup"], ["policy", "Policy"], ["choice", "Choice"],
];
CATEGORY_CASES.forEach(function (c) {
  const html = renderMarkdown(actionCardMd({
    title: "Cat", category: c[0], options: [{ id: "a", label: "A" }],
  }));
  assert.ok(html.indexOf("action-card-cat-" + c[0]) !== -1, "badge class for " + c[0]);
  assert.ok(html.indexOf(">" + c[1] + "</span>") !== -1, "badge label for " + c[0]);
});
[undefined, "nonsense", "", "  ", 42, {}, ["x"]].forEach(function (bad) {
  const obj = { title: "Fallback", options: [{ id: "a", label: "A" }] };
  if (bad !== undefined) obj.category = bad;
  const html = renderMarkdown(actionCardMd(obj));
  assert.ok(html.indexOf("action-card-cat-decision") !== -1, "category " + JSON.stringify(bad) + " falls back to decision");
  assert.ok(html.indexOf(">Decision</span>") !== -1, "the label falls back for " + JSON.stringify(bad));
});
assert.ok(renderMarkdown(actionCardMd({
  title: "Pad", category: "  CONFIRM  ", options: [{ id: "a", label: "A" }],
})).indexOf("action-card-cat-confirm") !== -1, "category case and padding normalize");

// b. All four option styles render their class; missing, unknown and
//    mis-typed values fall back to secondary.
const STYLE_CASES = ["primary", "secondary", "danger", "ghost"];
STYLE_CASES.forEach(function (style) {
  const html = renderMarkdown(actionCardMd({
    title: "Style", options: [{ id: "a", label: "A", style: style }],
  }));
  assert.ok(html.indexOf('class="action-card-opt action-card-opt-' + style + '"') !== -1,
    "style class for " + style);
});
[undefined, "neon", "  ", 42, {}].forEach(function (bad) {
  const opt = { id: "a", label: "A" };
  if (bad !== undefined) opt.style = bad;
  const html = renderMarkdown(actionCardMd({ title: "Style", options: [opt] }));
  assert.ok(html.indexOf('class="action-card-opt action-card-opt-secondary"') !== -1,
    "style " + JSON.stringify(bad) + " falls back to secondary");
});
assert.ok(renderMarkdown(actionCardMd({
  title: "Pad", options: [{ id: "a", label: "A", style: "DANGER" }],
})).indexOf('action-card-opt-danger"') !== -1, "style case normalizes");

// c. The recommended option gets the amber ring + "Recommended" pill, and
//    the rationale renders the amber bar above the options.
const recHtml = renderMarkdown(actionCardMd({
  title: "Rec",
  recommended_option_id: "b",
  rationale: "Because reasons.",
  options: [{ id: "a", label: "A" }, { id: "b", label: "B" }, { id: "c", label: "C" }],
}));
assert.ok(recHtml.indexOf('<button type="button" class="action-card-opt action-card-opt-secondary is-recommended" data-action-card-option="b"') !== -1,
  "the recommended button carries the ring class");
assert.strictEqual(recHtml.split("is-recommended").length - 1, 1, "exactly one ring in single mode");
assert.strictEqual(recHtml.split('<span class="action-card-opt-rec">Recommended</span>').length - 1, 1,
  "exactly one rec pill");
assert.ok(recHtml.indexOf('<div class="action-card-rec"><span class="action-card-rec-badge">Recommended</span><span class="action-card-rec-text">Because reasons.</span></div>') !== -1,
  "the rationale bar renders");
assert.ok(recHtml.indexOf("action-card-rec-text") < recHtml.indexOf("action-card-options"),
  "the rec bar precedes the options");

// No rationale -> no rec bar; no match -> no ring or pill anywhere.
const noRecHtml = renderMarkdown(actionCardMd({
  title: "NoRec", recommended_option_id: "zzz", options: [{ id: "a", label: "A" }],
}));
assert.strictEqual(noRecHtml.indexOf("is-recommended"), -1, "an unmatched recommendation renders no ring");
assert.strictEqual(noRecHtml.indexOf("action-card-opt-rec"), -1, "no rec pill without a match");
assert.strictEqual(noRecHtml.indexOf("action-card-rec"), -1, "no rec bar without rationale");

// Multi-select recommendation: the label row carries the ring.
const multiRecHtml = renderMarkdown(actionCardMd({
  title: "MultiRec",
  recommended_option_id: "b",
  multi_select: true,
  options: [{ id: "a", label: "A" }, { id: "b", label: "B" }],
}));
assert.ok(multiRecHtml.indexOf('<label class="action-card-check-opt is-recommended"><input type="checkbox" class="action-card-checkbox" data-action-card-check="1" value="b">') !== -1,
  "the recommended checkbox row carries the ring");
assert.strictEqual(multiRecHtml.split("is-recommended").length - 1, 1, "exactly one ring in multi mode");

// d. Context pills and metrics render in card order; only scalars survive.
const pillHtml = renderMarkdown(actionCardMd({
  title: "Pills",
  context_pills: ["alpha", { label: "Beta", value: "B" }, { key: "gamma", v: 3 }],
  metrics: [{ label: "Delta", value: 4 }, { k: "Epsilon", v: true }],
  options: [{ id: "a", label: "A" }],
}));
assert.ok(pillHtml.indexOf('<div class="action-card-pills">') !== -1, "the pill row renders");
assert.ok(pillHtml.indexOf('<span class="action-card-pill"><span class="action-card-pill-v">alpha</span></span>') !== -1,
  "a string pill renders value only");
assert.ok(pillHtml.indexOf('<span class="action-card-pill"><span class="action-card-pill-k">Beta</span><span class="action-card-pill-v">B</span></span>') !== -1,
  "label/value pills render both parts");
assert.ok(pillHtml.indexOf('<span class="action-card-pill-k">gamma</span><span class="action-card-pill-v">3</span>') !== -1,
  "key/v pills render");
assert.ok(pillHtml.indexOf('<span class="action-card-pill-k">Epsilon</span><span class="action-card-pill-v">true</span>') !== -1,
  "k/v metric pills render booleans");
assert.strictEqual(pillHtml.split('class="action-card-pill"').length - 1, 5, "five pills in total");
assert.ok(pillHtml.indexOf("alpha") < pillHtml.indexOf("Delta"), "context pills precede metrics");
const noPillHtml = renderMarkdown(actionCardMd({ title: "Bare", options: [{ id: "a", label: "A" }] }));
assert.strictEqual(noPillHtml.indexOf("action-card-pills"), -1, "no pill row without pills");

// e. Single-select renders buttons and no submit; multi-select renders
//    checkboxes and a Submit Selection button; Dismiss is always present.
const SINGLE = renderMarkdown(actionCardMd({
  title: "S", options: [{ id: "a", label: "A" }, { id: "b", label: "B" }],
}));
assert.ok(SINGLE.indexOf('<div class="action-card-options">') !== -1, "single options container");
assert.strictEqual(SINGLE.indexOf("<label"), -1, "no label rows in single mode");
assert.strictEqual(SINGLE.indexOf('type="checkbox"'), -1, "no checkboxes in single mode");
assert.strictEqual(SINGLE.indexOf("action-card-btn-submit"), -1, "no submit button in single mode");
assert.ok(SINGLE.indexOf('data-action-card-dismiss="1"') !== -1, "dismiss button in single mode");
assert.ok(SINGLE.indexOf(">Dismiss</button>") !== -1, "dismiss copy");

const MULTI = renderMarkdown(actionCardMd({
  title: "M", multi_select: true, options: [{ id: "a", label: "A" }, { id: "b", label: "B" }],
}));
assert.ok(MULTI.indexOf('<div class="action-card-options action-card-options-multi">') !== -1, "multi options container");
assert.strictEqual(MULTI.split('type="checkbox"').length - 1, 2, "one checkbox per option");
assert.ok(MULTI.indexOf('<button type="button" class="action-card-btn action-card-btn-submit" data-action-card-submit="1">Submit Selection</button>') !== -1,
  "the submit button renders");
assert.ok(MULTI.indexOf("data-action-card-option=") === -1, "no single-select hooks in multi mode");
assert.ok(MULTI.indexOf(">Dismiss</button>") !== -1, "dismiss button in multi mode");

// f. The follow-up note input: default placeholder, custom escaped
//    placeholder, and nothing at all without follow_up_note.
const NOTE_CARD = renderMarkdown(actionCardMd({
  title: "N", follow_up_note: true, options: [{ id: "a", label: "A" }],
}));
assert.ok(NOTE_CARD.indexOf('<div class="action-card-note-wrap"><input type="text" class="action-card-note-input" data-action-card-note="1" placeholder="Add an optional note…" aria-label="Optional follow-up note"></div>') !== -1,
  "the note input renders with the default placeholder");
const PLACEHOLDER = 'PH"><script>alert(30)</script>';
const PH_CARD = renderMarkdown(actionCardMd({
  title: "N", follow_up_note: true, follow_up_placeholder: PLACEHOLDER, options: [{ id: "a", label: "A" }],
}));
assert.ok(PH_CARD.indexOf('placeholder="' + escMirror(PLACEHOLDER) + '"') !== -1, "a custom placeholder renders escaped");
assertNoLiveBreakout(PH_CARD, "note placeholder card");
assert.strictEqual(SINGLE.indexOf("action-card-note-wrap"), -1, "no note input without follow_up_note");

// g. Optional fields stay absent when unset; the head and status anatomy is
//    exact while undecided.
assert.strictEqual(SINGLE.indexOf("action-card-summary"), -1, "no summary div without summary");
assert.strictEqual(SINGLE.indexOf("action-card-opt-desc"), -1, "no desc span without description");
const WITH_SUMMARY = renderMarkdown(actionCardMd({
  title: "Bare", summary: "Ctx line.", options: [{ id: "a", label: "A", description: "Sub line." }],
}));
assert.ok(WITH_SUMMARY.indexOf('<div class="action-card-summary">Ctx line.</div>') !== -1, "summary renders");
assert.ok(WITH_SUMMARY.indexOf('<span class="action-card-opt-desc">Sub line.</span>') !== -1, "description renders");
assert.ok(SINGLE.indexOf('<div class="action-card-head"><span class="action-card-head-left"><span class="action-card-cat action-card-cat-decision">Decision</span></span><span class="action-card-head-right"></span></div>') !== -1,
  "the head renders with an empty right side while undecided");
assert.ok(SINGLE.indexOf('<div class="action-card-decided-banner"></div>') !== -1, "the decided banner is empty while undecided");
assert.ok(SINGLE.indexOf('<div class="action-card-status" role="status"></div>') !== -1, "the status line is empty");
assert.ok(SINGLE.indexOf('<div class="action-card-error" role="alert"></div>') !== -1, "the error line is empty");

console.log("ACTION_CARD_CATEGORIES_RECOMMENDATION_OK");
'''

_JS_ALLOWLIST = r'''
const assert = require("assert");
installMockLocalStorage();
clearActionCardStates();

function v(method, path, body) {
  const api = { method: method, path: path };
  if (body !== undefined) api.body = body;
  return validateActionCardApiAction(api);
}

(async function () {
  // a. Every allowlisted (method, path) pair passes with its rule label;
  //    method and path are normalized; the body defaults to {} and is a copy.
  const ALLOWED_CASES = [
    ["POST", "/api/janitor/run", "Run Janitor"],
    ["PATCH", "/api/janitor/config", "Update Janitor Config"],
    ["PATCH", "/api/config", "Update Config"],
    ["POST", "/api/beads", "Create Bead"],
    ["PATCH", "/api/beads/wp-muq", "Update Bead"],
    ["PATCH", "/api/beads/wp-123_a.b-c", "Update Bead"],
    ["POST", "/api/beads/wp-muq/close", "Close Bead"],
    ["POST", "/api/projects/p1/bridge/inbox", "Queue Bridge Memo"],
    ["POST", "/api/projects/p_1.2-x/bridge/dispatch", "Dispatch Bridge"],
    ["POST", "/api/projects/p1/failover", "Project Failover"],
  ];
  ALLOWED_CASES.forEach(function (c) {
    const res = v(c[0], c[1]);
    assert.strictEqual(res.ok, true, c[0] + " " + c[1] + " should be allowed: " + JSON.stringify(res));
    assert.strictEqual(res.label, c[2], "label for " + c[0] + " " + c[1]);
    assert.strictEqual(res.method, c[0], "normalized method for " + c[1]);
    assert.strictEqual(res.path, c[1], "path for " + c[1]);
    assert.deepStrictEqual(res.body, {}, "default empty body");
  });
  const fleet = v("POST", "/api/fleet/apply", { confirm: true });
  assert.strictEqual(fleet.ok, true, "fleet/apply with confirm passes the gate");
  assert.strictEqual(fleet.label, "Apply Fleet Policy", "fleet/apply label");
  const dryRun = v("POST", "/api/fleet/apply", { dry_run: true });
  assert.strictEqual(dryRun.ok, true, "dry_run also satisfies the fleet gate");
  // POST /api/fleet/engine-mode (wp-vvg.3): allowed for switching local GPU engine presets.
  [
    { mode: "performance" },
    { mode: "quality" },
    { mode: "performance", dry_run: true },
  ].forEach(function (body) {
    const em = v("POST", "/api/fleet/engine-mode", body);
    assert.strictEqual(em.ok, true, "engine-mode should be allowed for " + JSON.stringify(body) + ": " + JSON.stringify(em));
    assert.strictEqual(em.label, "Switch Local GPU Engine", "engine-mode label");
    assert.strictEqual(em.method, "POST", "engine-mode normalized method");
    assert.strictEqual(em.path, "/api/fleet/engine-mode", "engine-mode path");
    assert.deepStrictEqual(em.body, body, "engine-mode body forwarded");
  });
  const norm = v("  post  ", "  /api/janitor/run  ", { dry_run: true });
  assert.strictEqual(norm.ok, true, "padded input normalizes");
  assert.strictEqual(norm.method, "POST", "method is trimmed and uppercased");
  assert.strictEqual(norm.path, "/api/janitor/run", "path is trimmed");
  assert.deepStrictEqual(norm.body, { dry_run: true }, "body is copied");
  const srcBody = { dry_run: true };
  const copied = v("POST", "/api/janitor/run", srcBody);
  copied.body.mutated = true;
  assert.strictEqual(srcBody.mutated, undefined, "the validated body is a defensive copy");
  assert.strictEqual(v("POST", "/api/beads", null).ok, true, "a null body defaults to {}");

  // Shape errors, verbatim.
  assert.strictEqual(validateActionCardApiAction(null).error, "api_action must be an object", "null api_action");
  assert.strictEqual(validateActionCardApiAction([]).error, "api_action must be an object", "array api_action");
  assert.strictEqual(validateActionCardApiAction("POST /api/beads").error, "api_action must be an object", "string api_action");
  assert.strictEqual(validateActionCardApiAction(42).error, "api_action must be an object", "number api_action");
  assert.strictEqual(validateActionCardApiAction({}).error, "api_action.method must be a non-empty string", "missing method");
  assert.strictEqual(validateActionCardApiAction({ method: 42, path: "/api/beads" }).error, "api_action.method must be a non-empty string", "numeric method");
  assert.strictEqual(validateActionCardApiAction({ method: "   ", path: "/api/beads" }).error, "api_action.method must be a non-empty string", "blank method");
  assert.strictEqual(validateActionCardApiAction({ method: "POST" }).error, "api_action.path must be a non-empty string", "missing path");
  assert.strictEqual(validateActionCardApiAction({ method: "POST", path: "  " }).error, "api_action.path must be a non-empty string", "blank path");
  assert.strictEqual(validateActionCardApiAction({ method: "POST", path: "/api/beads", body: "x" }).error, "api_action.body must be an object", "string body");
  assert.strictEqual(validateActionCardApiAction({ method: "POST", path: "/api/beads", body: [] }).error, "api_action.body must be an object", "array body");

  // b. The rejection table, verbatim, in check order.
  const REJECTED_CASES = [
    // External URLs, protocol-relative URLs and arbitrary schemes.
    ["POST", "https://evil.example/api/beads", "Blocked external or non-relative URL in api_action.path"],
    ["POST", "http://evil.example/api/beads", "Blocked external or non-relative URL in api_action.path"],
    ["POST", "//evil.example/api/beads", "Blocked external or non-relative URL in api_action.path"],
    ["POST", "javascript:alert(1)", "Blocked external or non-relative URL in api_action.path"],
    ["POST", "data:text/html,x", "Blocked external or non-relative URL in api_action.path"],
    ["POST", "file:///etc/passwd", "Blocked external or non-relative URL in api_action.path"],
    // Paths outside /api/...
    ["POST", "/admin/panel", "api_action.path must be a local /api/... path"],
    ["POST", "api/beads", "api_action.path must be a local /api/... path"],
    ["POST", "/", "api_action.path must be a local /api/... path"],
    ["POST", "/api", "api_action.path must be a local /api/... path"],
    ["POST", "/apix/beads", "api_action.path must be a local /api/... path"],
    // Query, fragment, whitespace, control chars, backslash, double slashes.
    ["POST", "/api/beads?x=1", "Blocked invalid characters in api_action.path"],
    ["POST", "/api/beads#frag", "Blocked invalid characters in api_action.path"],
    ["POST", "/api/bee ds", "Blocked invalid characters in api_action.path"],
    ["POST", "/api/beads\x01x", "Blocked invalid characters in api_action.path"],
    ["POST", "/api/beads\\x", "Blocked invalid characters in api_action.path"],
    ["POST", "/api//beads", "Blocked invalid characters in api_action.path"],
    // Traversal, plain and percent-encoded.
    ["POST", "/api/beads/../config", "Blocked path traversal in api_action.path"],
    ["POST", "/api/../config", "Blocked path traversal in api_action.path"],
    ["POST", "/api/./beads", "Blocked path traversal in api_action.path"],
    ["POST", "/api/beads/%2e%2e/config", "Blocked path traversal in api_action.path"],
    ["POST", "/api/beads/%2fx", "Blocked path traversal in api_action.path"],
    ["POST", "/api/beads/%5cx", "Blocked path traversal in api_action.path"],
    ["POST", "/api/beads/%00x", "Blocked path traversal in api_action.path"],
    // Un-allowlisted local paths and methods.
    ["POST", "/api/evil", "Blocked un-allowlisted API action: POST /api/evil"],
    ["GET", "/api/beads", "Blocked un-allowlisted API action: GET /api/beads"],
    ["PUT", "/api/config", "Blocked un-allowlisted API action: PUT /api/config"],
    ["DELETE", "/api/beads/wp-1", "Blocked un-allowlisted API action: DELETE /api/beads/wp-1"],
    ["POST", "/api/fleet/quote", "Blocked un-allowlisted API action: POST /api/fleet/quote"],
    ["PATCH", "/api/beads/wp-1/close", "Blocked un-allowlisted API action: PATCH /api/beads/wp-1/close"],
    // Engine-mode method, query and traversal variants (wp-vvg.3).
    ["GET", "/api/fleet/engine-mode", "Blocked un-allowlisted API action: GET /api/fleet/engine-mode"],
    ["PATCH", "/api/fleet/engine-mode", "Blocked un-allowlisted API action: PATCH /api/fleet/engine-mode"],
    ["DELETE", "/api/fleet/engine-mode", "Blocked un-allowlisted API action: DELETE /api/fleet/engine-mode"],
    ["POST", "/api/fleet/engine-mode?foo=1", "Blocked invalid characters in api_action.path"],
    ["POST", "/api/fleet/engine-mode/../policy", "Blocked path traversal in api_action.path"],
  ];
  REJECTED_CASES.forEach(function (c) {
    const res = v(c[0], c[1]);
    assert.strictEqual(res.ok, false, c[0] + " " + c[1] + " should be rejected");
    assert.strictEqual(res.error, c[2], "rejection reason for " + c[0] + " " + JSON.stringify(c[1]));
  });
  // The fleet human-confirm gate, verbatim.
  const GATE = "POST /api/fleet/apply requires confirm: true (or dry_run: true) in api_action.body";
  assert.strictEqual(v("POST", "/api/fleet/apply").error, GATE, "fleet gate without a body");
  assert.strictEqual(v("POST", "/api/fleet/apply", {}).error, GATE, "fleet gate without confirm");
  assert.strictEqual(v("POST", "/api/fleet/apply", { confirm: false }).error, GATE, "fleet gate with false confirm");
  assert.strictEqual(v("POST", "/api/fleet/apply", { confirm: "yes" }).error, GATE, "fleet gate with string confirm");

  // Engine-mode body guards (wp-vvg.3): block human-only release_hold, restart/force,
  // timeout overrides, and invalid/missing mode values.
  assert.strictEqual(
    v("POST", "/api/fleet/engine-mode", { target_mode: "quality" }).ok,
    true,
    "target_mode alias should be allowed"
  );
  [
    [{ action: "release_hold" }, "Blocked human-only action in POST /api/fleet/engine-mode api_action.body"],
    [{ mode: "quality", action: "release_hold" }, "Blocked human-only action in POST /api/fleet/engine-mode api_action.body"],
    [{ mode: "quality", restart_active_engine: true }, "Blocked restart_active_engine/force in POST /api/fleet/engine-mode api_action.body"],
    [{ mode: "performance", force: true }, "Blocked restart_active_engine/force in POST /api/fleet/engine-mode api_action.body"],
    [{ mode: "performance", drain_timeout_sec: 1 }, "Blocked timeout override in POST /api/fleet/engine-mode api_action.body"],
    [{}, 'POST /api/fleet/engine-mode requires mode ("quality" or "performance") in api_action.body'],
    [{ mode: "turbo" }, 'POST /api/fleet/engine-mode requires mode ("quality" or "performance") in api_action.body'],
  ].forEach(function (c) {
    const res = v("POST", "/api/fleet/engine-mode", c[0]);
    assert.strictEqual(res.ok, false, "engine-mode body should be rejected: " + JSON.stringify(c[0]));
    assert.strictEqual(res.error, c[1], "engine-mode rejection reason for " + JSON.stringify(c[0]));
  });

  // c. An allowlisted api_action renders its rule label as a dashed tag; an
  //    un-allowlisted one renders no tag but the card still renders cleanly
  //    (the rejection happens at click time).
  const tagHtml = renderMarkdown(actionCardMd({
    title: "Tags",
    options: [
      { id: "run", label: "Run", api_action: { method: "POST", path: "/api/janitor/run", body: { dry_run: true } } },
      { id: "bad", label: "Bad", api_action: { method: "DELETE", path: "/api/evil" } },
      { id: "ext", label: "Ext", api_action: { method: "POST", path: "https://evil.example/api/beads" } },
      { id: "plain", label: "Plain" },
    ],
  }));
  assert.ok(tagHtml.indexOf("action-card action-card-invalid") === -1, "the card with blocked api_actions still renders");
  assert.ok(tagHtml.indexOf('<span class="action-card-opt-api-tag">Run Janitor</span>') !== -1, "the allowlisted tag renders");
  assert.strictEqual(tagHtml.split("action-card-opt-api-tag").length - 1, 1, "exactly one api tag");
  assert.ok(tagHtml.indexOf('data-action-card-option="bad"') !== -1, "blocked options still render clickable");
  assertNoLiveBreakout(tagHtml, "api tag card");

  // d. A blocked click: inline error, zero fetch, and the card stays fully
  //    interactive — the buttons were never claimed or disabled.
  global.state = { activeId: "thread-block" };
  const blocked = mockActionCardFromMarkdown(actionCardMd({
    title: "Blocked",
    options: [
      { id: "bad", label: "Bad", api_action: { method: "DELETE", path: "/api/evil" } },
      { id: "safe", label: "Safe" },
    ],
  }));
  installMockDocument([blocked.el]);
  let calls = 0;
  const countingFetch = async function () { calls += 1; return jsonRes(200, { ok: true }); };
  const BLOCKED_MSG = "Blocked un-allowlisted API action: DELETE /api/evil";

  const r1 = await handleActionCardAction(blocked.el, "select", "bad", { fetchImpl: countingFetch });
  assert.deepStrictEqual(r1, { ok: false, error: BLOCKED_MSG, blocked: true },
    "the blocked click reports its exact reason");
  assert.strictEqual(blocked.el._error.textContent, BLOCKED_MSG, "the inline error renders");
  assert.strictEqual(calls, 0, "zero fetch calls for a blocked action");
  assert.strictEqual(blocked.el._controls.all.every(function (c) { return c.disabled === false; }), true,
    "the buttons stay enabled");
  assert.strictEqual(blocked.el.getAttribute("data-action-inflight"), null, "the card was never claimed");
  assert.strictEqual(actionCardInFlight.size, 0, "the in-flight set stays empty");
  assert.strictEqual(getActionCardState(blocked.key), null, "nothing persisted for a blocked click");
  assert.strictEqual(blocked.el._status.textContent, "", "no status line");

  // An external-URL api_action is blocked at click time the same way.
  const ext = mockActionCardFromMarkdown(actionCardMd({
    title: "External",
    options: [{ id: "ext", label: "Ext", api_action: { method: "POST", path: "https://evil.example/api/beads" } }],
  }));
  installMockDocument([ext.el]);
  const r2 = await handleActionCardAction(ext.el, "select", "ext", { fetchImpl: countingFetch });
  assert.strictEqual(r2.ok, false, "the external click fails");
  assert.strictEqual(r2.error, "Blocked external or non-relative URL in api_action.path", "the external URL reason");
  assert.strictEqual(r2.blocked, true, "the blocked flag");
  assert.strictEqual(calls, 0, "still zero fetches");

  // The fleet human-confirm gate is enforced at click time too.
  const fleetCard = mockActionCardFromMarkdown(actionCardMd({
    title: "Fleet",
    options: [{ id: "apply", label: "Apply", api_action: { method: "POST", path: "/api/fleet/apply" } }],
  }));
  installMockDocument([fleetCard.el]);
  const r3 = await handleActionCardAction(fleetCard.el, "select", "apply", { fetchImpl: countingFetch });
  assert.strictEqual(r3.error, GATE, "the fleet gate reason at click time");
  assert.strictEqual(calls, 0, "the fleet click never fired");

  // A multi-select where ANY selected option is blocked rejects the whole
  // submission before any fetch fires.
  const mb = mockActionCardFromMarkdown(actionCardMd({
    title: "MultiBlocked",
    multi_select: true,
    options: [
      { id: "clean", label: "Clean" },
      { id: "dirty", label: "Dirty", api_action: { method: "POST", path: "/api/beads/../admin" } },
    ],
  }));
  installMockDocument([mb.el]);
  mb.el._controls.checks[0].checked = true;
  mb.el._controls.checks[1].checked = true;
  const r4 = await handleActionCardAction(mb.el, "submit_multi", "", { fetchImpl: countingFetch });
  assert.strictEqual(r4.ok, false, "the mixed submission is rejected");
  assert.strictEqual(r4.error, "Blocked path traversal in api_action.path", "the traversal reason wins");
  assert.strictEqual(calls, 0, "no fetch for the blocked submission");
  assert.strictEqual(getActionCardState(mb.key), null, "nothing persisted");

  // The safe option on the first card decides normally: it was never locked.
  const r5 = await handleActionCardAction(blocked.el, "select", "safe", { fetchImpl: countingFetch });
  assert.strictEqual(r5.ok, true, "the safe option decides");
  assert.strictEqual(calls, 1, "exactly one fetch for the safe option (the chat reply)");
  assert.strictEqual(blocked.el._cls.has("is-decided"), true, "the card locks after the decision");
  assert.strictEqual(getActionCardState(blocked.key).status, "decided", "the decision persisted");

  console.log("ACTION_CARD_ALLOWLIST_OK");
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
'''

_JS_REPLY_API_MULTI_NOTE_RELOAD = r'''
const assert = require("assert");
const store = installMockLocalStorage();
clearActionCardStates();

(async function () {
  // a. A single-select decision with no api_action posts the default reply
  //    to the thread, mirrors the state into the DOM and persists it.
  global.state = { activeId: "thread alpha" };
  const REPLY_MD = actionCardMd({
    title: "Prune now?",
    summary: "Five merged worktrees.",
    options: [{ id: "go", label: "Yes" }, { id: "hold", label: "Not yet" }],
  });
  const mockA = mockActionCardFromMarkdown(REPLY_MD);
  const mockB = mockActionCardFromMarkdown(REPLY_MD);
  assert.strictEqual(mockA.key, mockB.key, "the same card renders to the same key");
  installMockDocument([mockA.el, mockB.el]);

  const replyCalls = [];
  const res = await handleActionCardAction(mockA.el, "select", "go", {
    fetchImpl: async function (url, opts) {
      replyCalls.push({ url: url, opts: opts });
      return jsonRes(200, { ok: true });
    },
  });
  assert.strictEqual(res.ok, true, "the decision succeeds: " + JSON.stringify(res));
  assert.strictEqual(res.status, "decided", "decided status");
  assert.deepStrictEqual(res.optionIds, ["go"], "the selected id");
  assert.deepStrictEqual(res.optionLabels, ["Yes"], "the selected label");
  assert.strictEqual(res.mode, "single", "single mode");
  assert.strictEqual(res.replyText, "Decision (Prune now?): Yes", "the default reply text");
  assert.deepStrictEqual(res.apiResults, [], "no api results without api_action");
  assert.strictEqual(replyCalls.length, 1, "exactly one reply fetch");
  assert.strictEqual(replyCalls[0].url, "/api/sessions/thread%20alpha/reply", "the thread id is URL-encoded");
  assert.strictEqual(replyCalls[0].opts.method, "POST", "the reply is a POST");
  assert.strictEqual(replyCalls[0].opts.headers["Content-Type"], "application/json", "JSON content type");
  const postedBody = JSON.parse(replyCalls[0].opts.body);
  assert.strictEqual(postedBody.message, "Decision (Prune now?): Yes", "the posted message");
  assert.ok(postedBody.decision_meta && typeof postedBody.decision_meta === "object", "decision_meta is included");
  assert.strictEqual(postedBody.decision_meta.card_title, "Prune now?", "decision_meta.card_title");
  assert.strictEqual(postedBody.decision_meta.multi_select, false, "decision_meta.multi_select");
  assert.strictEqual(postedBody.decision_meta.auto_selected, false, "decision_meta.auto_selected");
  assert.ok(Array.isArray(postedBody.decision_meta.options) && postedBody.decision_meta.options.length === 1,
    "decision_meta.options has one entry");
  assert.strictEqual(postedBody.decision_meta.options[0].label, "Yes", "decision_meta.options[0].label");

  // The DOM mirrors the decision: classes, banner, status, pill, disabled
  // controls; the twin re-render syncs to the same decided state.
  assert.strictEqual(mockA.el._cls.has("is-decided"), true, "is-decided class");
  assert.ok(mockA.el._banner.textContent.indexOf("Decided: Yes · ") === 0,
    "the banner reads Decided: " + mockA.el._banner.textContent);
  assert.strictEqual(mockA.el._status.textContent, mockA.el._banner.textContent, "the status mirrors the banner");
  assert.strictEqual(mockA.el._pill.textContent, mockA.el._banner.textContent, "the state pill mirrors the banner");
  assert.strictEqual(mockA.el._controls.all.every(function (c) { return c.disabled === true; }), true,
    "the controls lock");
  assert.strictEqual(mockA.el._error.textContent, "", "the error line stays empty");
  assert.strictEqual(mockA.el.getAttribute("data-action-inflight"), null, "the in-flight marker is removed");
  assert.strictEqual(mockB.el._cls.has("is-decided"), true, "the twin card locks too");
  assert.ok(mockB.el._banner.textContent.indexOf("Decided: Yes · ") === 0, "the twin banner matches");

  // b. The decision persists: the stored entry is exact and a re-render
  //    comes back decided, locked, and immune to further clicks.
  const persisted = JSON.parse(store.getItem(ACTION_CARD_STATE_PREFIX + mockA.key));
  assert.strictEqual(persisted.status, "decided", "persisted status");
  assert.deepStrictEqual(persisted.optionIds, ["go"], "persisted ids");
  assert.deepStrictEqual(persisted.optionLabels, ["Yes"], "persisted labels");
  assert.strictEqual(persisted.note, "", "persisted note");
  assert.strictEqual(persisted.mode, "single", "persisted mode");
  assert.strictEqual(persisted.apiPath, "", "persisted api path");
  assert.ok(typeof persisted.updatedAt === "number" && persisted.updatedAt > 0, "persisted timestamp");

  clearActionCardStates();
  const reloaded = renderMarkdown(REPLY_MD);
  assert.ok(reloaded.indexOf('class="action-card is-decided"') !== -1, "the re-render carries is-decided");
  assert.ok(reloaded.indexOf("Decided: Yes · ") !== -1, "the banner label survives");
  assert.ok(reloaded.indexOf('data-action-card-option="go" disabled') !== -1, "the chosen option reloads disabled");
  assert.ok(reloaded.indexOf('data-action-card-option="hold" disabled') !== -1, "the other option reloads disabled");
  assert.ok(reloaded.indexOf('data-action-card-dismiss="1" disabled') !== -1, "dismiss reloads disabled");
  const reloadedMock = mockActionCardFromMarkdown(REPLY_MD);
  assert.strictEqual(reloadedMock.key, mockA.key, "the reloaded card keeps the key");
  installMockDocument([reloadedMock.el]);
  const beforeRetryCalls = replyCalls.length;
  const retry = await handleActionCardAction(reloadedMock.el, "select", "hold", {
    fetchImpl: async function () { return jsonRes(200, { ok: true }); },
  });
  assert.deepStrictEqual(retry, { ok: false, skipped: true }, "a decided card skips further clicks");
  assert.strictEqual(replyCalls.length, beforeRetryCalls, "no fetch from a skipped click");

  // c. The key is thread-scoped: the same card content in two threads gets
  //    two keys, and deciding in one leaves the other untouched.
  store.clear();
  clearActionCardStates();
  global.state = { activeId: "thread-alpha" };
  const htmlAlpha = renderMarkdown(REPLY_MD);
  global.state = { activeId: "thread-beta" };
  const htmlBeta = renderMarkdown(REPLY_MD);
  const keyAlpha = htmlAlpha.match(/data-action-card-key="([^"]*)"/)[1];
  const keyBeta = htmlBeta.match(/data-action-card-key="([^"]*)"/)[1];
  assert.notStrictEqual(keyAlpha, keyBeta, "the same card gets a different key per thread");
  assert.strictEqual(keyAlpha.indexOf("ac_"), 0, "the key carries the ac_ prefix");
  assert.ok(htmlAlpha.indexOf('data-action-thread-id="thread-alpha"') !== -1, "the thread id renders on alpha");
  assert.ok(htmlBeta.indexOf('data-action-thread-id="thread-beta"') !== -1, "the thread id renders on beta");

  global.state = { activeId: "thread-alpha" };
  const mockAlpha = mockActionCardFromMarkdown(REPLY_MD);
  assert.strictEqual(mockAlpha.key, keyAlpha, "the alpha mock resolves to the alpha key");
  installMockDocument([mockAlpha.el]);
  const alphaCalls = [];
  const alphaRes = await handleActionCardAction(mockAlpha.el, "select", "go", {
    fetchImpl: async function (url) { alphaCalls.push(url); return jsonRes(200, { ok: true }); },
  });
  assert.strictEqual(alphaRes.ok, true, "the alpha decision succeeds");
  assert.deepStrictEqual(alphaCalls, ["/api/sessions/thread-alpha/reply"], "the reply targets thread-alpha");
  assert.strictEqual(getActionCardState(keyBeta), null, "deciding on alpha leaves beta undecided");
  global.state = { activeId: "thread-beta" };
  const betaHtml = renderMarkdown(REPLY_MD);
  assert.strictEqual(betaHtml.indexOf("is-decided"), -1, "the beta re-render is still undecided");

  // d. A stable id keeps the same key across edits, still thread-scoped.
  store.clear();
  clearActionCardStates();
  global.state = { activeId: "thread-alpha" };
  const STABLE_V1 = actionCardMd({ id: "stable-card", title: "Stable", summary: "First summary", options: [{ id: "a", label: "A" }] });
  const STABLE_V2 = actionCardMd({ id: "stable-card", title: "Stable", summary: "Edited summary", options: [{ id: "a", label: "A" }] });
  const k1 = renderMarkdown(STABLE_V1).match(/data-action-card-key="([^"]*)"/)[1];
  const k2 = renderMarkdown(STABLE_V2).match(/data-action-card-key="([^"]*)"/)[1];
  assert.strictEqual(k1, k2, "an explicit id keeps the same key across edits");
  const stableMock = mockActionCardFromMarkdown(STABLE_V1);
  installMockDocument([stableMock.el]);
  const stableRes = await handleActionCardAction(stableMock.el, "select", "a", {
    fetchImpl: async function () { return jsonRes(200, { ok: true }); },
  });
  assert.strictEqual(stableRes.ok, true, "the stable card decides");
  const editedHtml = renderMarkdown(STABLE_V2);
  assert.ok(editedHtml.indexOf('class="action-card is-decided"') !== -1,
    "the edited card re-renders decided under the same id");
  assert.ok(editedHtml.indexOf("Decided: A · ") !== -1, "the decided label follows the edits");
  global.state = { activeId: "thread-beta" };
  const k3 = renderMarkdown(STABLE_V1).match(/data-action-card-key="([^"]*)"/)[1];
  assert.notStrictEqual(k3, k1, "the stable id is still thread-scoped");

  // e. api_action flows: an allowlisted call runs before any reply logic,
  //    and the reply fires only for reply_text, a note, or no api at all.
  store.clear();
  clearActionCardStates();
  global.state = { activeId: "thread-alpha" };
  installMockDocument([]);

  // e1. api_action without reply_text and without a note: the API call runs
  //     alone — no chat reply fires.
  const API_ONLY_MD = actionCardMd({
    title: "Prune merged worktrees?",
    options: [
      { id: "dry", label: "Run dry-run tick", api_action: { method: "POST", path: "/api/janitor/run", body: { dry_run: true } } },
      { id: "skip", label: "Skip for now" },
    ],
  });
  const apiCalls = [];
  const apiFetch = async function (url, opts) {
    apiCalls.push({ url: url, opts: opts });
    return jsonRes(200, { ok: true, ran: true });
  };
  const apiMock = mockActionCardFromMarkdown(API_ONLY_MD);
  assert.ok(apiMock.html.indexOf('<span class="action-card-opt-api-tag">Run Janitor</span>') !== -1,
    "the allowlisted api_action renders its tag");
  const e1 = await handleActionCardAction(apiMock.el, "select", "dry", { fetchImpl: apiFetch });
  assert.strictEqual(e1.ok, true, "the api decision succeeds: " + JSON.stringify(e1));
  assert.strictEqual(apiCalls.length, 1, "only the API call fires (no reply without reply_text or note)");
  assert.strictEqual(apiCalls[0].url, "/api/janitor/run", "the janitor route executes");
  assert.strictEqual(apiCalls[0].opts.method, "POST", "the api call is a POST");
  assert.strictEqual(apiCalls[0].opts.headers["Content-Type"], "application/json", "the api call is JSON");
  assert.deepStrictEqual(JSON.parse(apiCalls[0].opts.body), { dry_run: true }, "the api body is forwarded");
  assert.strictEqual(e1.replyText, "", "no reply text for an api-only decision");
  assert.strictEqual(e1.apiResults.length, 1, "the api result is reported");
  assert.strictEqual(e1.apiResults[0].label, "Run Janitor", "the api result carries the rule label");
  assert.strictEqual(e1.apiResults[0].method, "POST", "the api result carries the method");
  assert.strictEqual(e1.apiResults[0].path, "/api/janitor/run", "the api result carries the path");
  assert.deepStrictEqual(e1.apiResults[0].data, { ok: true, ran: true }, "the api result carries the response");
  assert.strictEqual(getActionCardState(apiMock.key).apiPath, "POST /api/janitor/run", "the api path is persisted");

  // e2. api_action WITH reply_text: the API call runs AND the reply posts
  //     the option's exact reply_text.
  store.clear();
  clearActionCardStates();
  const REPLY_TEXT_MD = actionCardMd({
    title: "Apply the fleet policy?",
    options: [
      { id: "apply", label: "Apply", reply_text: "Yes — apply the fleet policy.", api_action: { method: "POST", path: "/api/fleet/apply", body: { confirm: true } } },
    ],
  });
  const bothCalls = [];
  const bothFetch = async function (url, opts) {
    bothCalls.push({ url: url, opts: opts });
    return jsonRes(200, { ok: true });
  };
  const bothMock = mockActionCardFromMarkdown(REPLY_TEXT_MD);
  const e2 = await handleActionCardAction(bothMock.el, "select", "apply", { fetchImpl: bothFetch });
  assert.strictEqual(e2.ok, true, "the api+reply decision succeeds");
  assert.strictEqual(bothCalls.length, 2, "the API call and the chat reply both fire");
  assert.strictEqual(bothCalls[0].url, "/api/fleet/apply", "the API call runs first");
  assert.deepStrictEqual(JSON.parse(bothCalls[0].opts.body), { confirm: true }, "the confirm flag is forwarded");
  assert.strictEqual(bothCalls[1].url, "/api/sessions/thread-alpha/reply", "the confirmation reply follows");
  assert.strictEqual(JSON.parse(bothCalls[1].opts.body).message, "Yes — apply the fleet policy.", "reply_text is posted verbatim");
  assert.strictEqual(e2.replyText, "Yes — apply the fleet policy.", "the reply text is reported");
  assert.strictEqual(getActionCardState(bothMock.key).apiPath, "POST /api/fleet/apply", "the api path is persisted");

  // e3. follow_up_note with a written note: the API call runs AND the reply
  //     carries the trimmed note.
  store.clear();
  clearActionCardStates();
  const NOTE_MD = actionCardMd({
    title: "Prune now?",
    follow_up_note: true,
    options: [
      { id: "yes", label: "Yes", api_action: { method: "POST", path: "/api/janitor/run", body: { dry_run: true } } },
    ],
  });
  const noteCalls = [];
  const noteFetch = async function (url, opts) {
    noteCalls.push({ url: url, opts: opts });
    return jsonRes(200, { ok: true });
  };
  const noteMock = mockActionCardFromMarkdown(NOTE_MD);
  noteMock.el._note.value = "  after the merge  ";
  const e3 = await handleActionCardAction(noteMock.el, "select", "yes", { fetchImpl: noteFetch });
  assert.strictEqual(e3.ok, true, "the note decision succeeds");
  assert.strictEqual(noteCalls.length, 2, "the API call and the noted reply both fire");
  assert.strictEqual(noteCalls[0].url, "/api/janitor/run", "the API call runs first");
  assert.strictEqual(noteCalls[1].url, "/api/sessions/thread-alpha/reply", "the noted reply targets the thread");
  assert.strictEqual(JSON.parse(noteCalls[1].opts.body).message,
    "Decision (Prune now?): Yes\n\nNote: after the merge", "the trimmed note is appended");
  assert.strictEqual(getActionCardState(noteMock.key).note, "after the merge", "the trimmed note is persisted");

  // f. Multi-select with a note: an empty submission is refused inline, then
  //    two checked options plus a note post one combined reply.
  store.clear();
  clearActionCardStates();
  const MULTI_MD = actionCardMd({
    title: "Pick the cleanup lanes",
    multi_select: true,
    follow_up_note: true,
    options: [
      { id: "wt", label: "Merged worktrees" },
      { id: "beads", label: "Closed beads" },
      { id: "logs", label: "Old logs" },
    ],
  });
  const multiMock = mockActionCardFromMarkdown(MULTI_MD);
  installMockDocument([multiMock.el]);

  // f1. Submitting with zero checked shows the inline error and stays unlocked.
  let multiCalls = 0;
  const multiFetch = async function () { multiCalls += 1; return jsonRes(200, { ok: true }); };
  const EMPTY_MSG = "Select at least one option before submitting.";
  const f1 = await handleActionCardAction(multiMock.el, "submit_multi", "", { fetchImpl: multiFetch });
  assert.deepStrictEqual(f1, { ok: false, error: EMPTY_MSG }, "an empty submission fails");
  assert.strictEqual(multiMock.el._error.textContent, EMPTY_MSG, "the reason renders inline");
  assert.strictEqual(multiCalls, 0, "an empty submission issues no fetch");
  assert.strictEqual(multiMock.el._controls.all.every(function (c) { return c.disabled === false; }), true,
    "the card stays unlocked");
  assert.strictEqual(getActionCardState(multiMock.key), null, "an empty submission persists nothing");

  // f2. Two checked + a note: one combined reply, both labels persisted.
  multiMock.el._controls.checks[0].checked = true;
  multiMock.el._controls.checks[2].checked = true;
  multiMock.el._note.value = "Skip Closed beads.";
  const multiReplyCalls = [];
  const f2 = await handleActionCardAction(multiMock.el, "submit_multi", "", {
    fetchImpl: async function (url, opts) {
      multiReplyCalls.push({ url: url, opts: opts });
      return jsonRes(200, { ok: true });
    },
  });
  assert.strictEqual(f2.ok, true, "the multi submission succeeds: " + JSON.stringify(f2));
  assert.strictEqual(f2.mode, "multi", "multi mode");
  assert.deepStrictEqual(f2.optionIds, ["wt", "logs"], "both ids in card order");
  assert.deepStrictEqual(f2.optionLabels, ["Merged worktrees", "Old logs"], "both labels in card order");
  assert.strictEqual(multiReplyCalls.length, 1, "exactly one reply fetch");
  const multiMessage = JSON.parse(multiReplyCalls[0].opts.body).message;
  assert.ok(multiMessage.indexOf("Decision (Pick the cleanup lanes):") === 0, "the multi reply header: " + multiMessage);
  assert.ok(multiMessage.indexOf("- Merged worktrees") !== -1, "the first checked label is in the reply");
  assert.ok(multiMessage.indexOf("- Old logs") !== -1, "the second checked label is in the reply");
  assert.strictEqual(multiMessage.indexOf("- Closed beads"), -1, "the unchecked label is absent");
  assert.ok(multiMessage.indexOf("Note: Skip Closed beads.") !== -1, "the note is appended: " + multiMessage);
  assert.strictEqual(multiMock.el._controls.all.every(function (c) { return c.disabled === true; }), true,
    "the submitted card locks");
  const multiPersisted = JSON.parse(store.getItem(ACTION_CARD_STATE_PREFIX + multiMock.key));
  assert.deepStrictEqual(multiPersisted.optionLabels, ["Merged worktrees", "Old logs"], "both labels are persisted");
  assert.strictEqual(multiPersisted.note, "Skip Closed beads.", "the note is persisted");
  assert.strictEqual(multiPersisted.mode, "multi", "multi mode is persisted");

  // f3. The chosen labels survive a reload, with every control disabled.
  clearActionCardStates();
  const multiReload = renderMarkdown(MULTI_MD);
  assert.ok(multiReload.indexOf('class="action-card is-decided"') !== -1, "the multi card reloads decided");
  assert.ok(multiReload.indexOf("Decided: Merged worktrees, Old logs") !== -1, "both labels render in the banner");
  assert.ok(multiReload.indexOf('data-action-card-submit="1" disabled') !== -1, "submit reloads disabled");
  assert.ok(multiReload.indexOf('data-action-card-dismiss="1" disabled') !== -1, "dismiss reloads disabled");
  assert.ok(multiReload.indexOf('data-action-card-check="1" value="wt" disabled') !== -1, "checkboxes reload disabled");
  assert.ok(multiReload.indexOf('aria-label="Optional follow-up note" disabled') !== -1, "the note input reloads disabled");

  // g. Dismiss marks is-dismissed, persists to localStorage with zero fetch,
  //    syncs twins, and survives reload.
  store.clear();
  clearActionCardStates();
  global.state = { activeId: "thread-dismiss" };
  let dismissCalls = 0;
  const dismissFetch = async function () { dismissCalls += 1; return jsonRes(200, { ok: true }); };
  const DISMISS_MD = actionCardMd({
    title: "Defer cleanup",
    category: "cleanup",
    options: [
      { id: "run", label: "Run now" },
      { id: "later", label: "Skip" },
    ],
  });
  const d1 = mockActionCardFromMarkdown(DISMISS_MD);
  const dTwin = mockActionCardFromMarkdown(DISMISS_MD);
  installMockDocument([d1.el, dTwin.el]);
  const dRes = await handleActionCardAction(d1.el, "dismiss", "", { fetchImpl: dismissFetch });
  assert.strictEqual(dRes.ok, true, "dismiss succeeds");
  assert.strictEqual(dRes.status, "dismissed", "dismiss returns status=dismissed");
  assert.strictEqual(dismissCalls, 0, "dismiss makes zero fetch calls");
  assert.strictEqual(d1.el.classList.contains("is-dismissed"), true, "card gains is-dismissed");
  assert.strictEqual(dTwin.el.classList.contains("is-dismissed"), true, "twin card gains is-dismissed");
  assert.ok(d1.el._controls.all.every(function (c) { return c.disabled === true; }), "all controls disabled on dismiss");
  assert.ok(d1.el._banner.textContent.indexOf("Dismissed") === 0, "banner shows Dismissed");

  // Reload simulation after dismiss.
  clearActionCardStates();
  const dReload = renderMarkdown(DISMISS_MD);
  assert.ok(dReload.indexOf('class="action-card is-dismissed"') !== -1, "dismissed card reloads with is-dismissed");
  assert.ok(dReload.indexOf('data-action-card-option="run" disabled') !== -1, "option reloads disabled after dismiss");
  const dSecond = await handleActionCardAction(d1.el, "select", "run", { fetchImpl: dismissFetch });
  assert.strictEqual(dSecond.ok, false, "clicking a dismissed card is rejected");
  assert.strictEqual(dSecond.skipped, true, "clicking a dismissed card is skipped");
  assert.strictEqual(dismissCalls, 0, "still zero fetch calls after clicking dismissed card");

  // h. Fallback when actionCardRegistry entry is absent (e.g. cold DOM card):
  //    payload attribute still drives handleActionCardAction cleanly.
  store.clear();
  clearActionCardStates();
  global.state = { activeId: "thread-cold" };
  installMockDocument([]);
  const COLD_MD = actionCardMd({
    title: "Cold card",
    options: [{ id: "go", label: "Go ahead", reply_text: "Proceed now." }],
  });
  const cold = mockActionCardFromMarkdown(COLD_MD);
  actionCardRegistry.delete(cold.key);
  const coldReplies = [];
  const coldRes = await handleActionCardAction(cold.el, "select", "go", {
    sendReplyImpl: async function (txt) { coldReplies.push(txt); },
  });
  assert.strictEqual(coldRes.ok, true, "cold card resolves from data-action-card-payload");
  assert.deepStrictEqual(coldReplies, ["Proceed now."], "sendReplyImpl works without fetchImpl");

  // i. Unknown option id fails cleanly without mutating state or calling fetch.
  const unknownRes = await handleActionCardAction(
    mockActionCardFromMarkdown(actionCardMd({ title: "U", options: [{ id: "a", label: "A" }] })).el,
    "select",
    "nonexistent",
    { fetchImpl: dismissFetch }
  );
  assert.strictEqual(unknownRes.ok, false, "unknown option fails");
  assert.ok(String(unknownRes.error || "").indexOf("Unknown option") !== -1, "error names unknown option");
  assert.strictEqual(dismissCalls, 0, "unknown option makes zero fetch calls");

  console.log("ACTION_CARD_REPLY_API_MULTI_NOTE_RELOAD_OK");
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
'''

_JS_DOUBLE_CLICK_ERROR_RECOVERY = r'''
const assert = require("assert");
const store = installMockLocalStorage();
clearActionCardStates();

(async function () {
  // a. Synchronous double-click guard: two clicks fired before the first
  //    request settles produce exactly ONE fetch call; the second skips.
  store.clear();
  clearActionCardStates();
  global.state = { activeId: "thread-dbl" };
  installMockDocument([]);
  const DBL_MD = actionCardMd({
    title: "Ship release",
    category: "confirm",
    options: [
      { id: "ship", label: "Ship now", style: "primary", reply_text: "Approved to ship." },
      { id: "hold", label: "Hold", style: "secondary" },
    ],
  });
  const dbl = mockActionCardFromMarkdown(DBL_MD);
  let resolveReq = null;
  let fetchCount = 0;
  const pendingFetch = function () {
    fetchCount += 1;
    return new Promise(function (resolve) { resolveReq = resolve; });
  };

  const p1 = handleActionCardAction(dbl.el, "select", "ship", { fetchImpl: pendingFetch });
  assert.strictEqual(dbl.el.getAttribute("data-action-inflight"), "1", "inflight attribute set synchronously");
  assert.ok(dbl.el._controls.all.every(function (c) { return c.disabled === true; }), "controls disabled synchronously");
  const p2 = handleActionCardAction(dbl.el, "select", "ship", { fetchImpl: pendingFetch });
  const r2 = await p2;
  assert.strictEqual(r2.ok, false, "second click during inflight is rejected");
  assert.strictEqual(r2.skipped, true, "second click during inflight is skipped");
  assert.strictEqual(fetchCount, 1, "only one fetch fired for double click");

  resolveReq(jsonRes(200, { ok: true }));
  const r1 = await p1;
  assert.strictEqual(r1.ok, true, "first click resolves cleanly");
  assert.strictEqual(r1.status, "decided", "first click persists decided");
  assert.strictEqual(dbl.el.getAttribute("data-action-inflight"), null, "inflight attribute cleared on settle");

  // A third click after settlement is also skipped (persisted decided).
  const r3 = await handleActionCardAction(dbl.el, "select", "hold", { fetchImpl: pendingFetch });
  assert.strictEqual(r3.ok, false, "post-decided click rejected");
  assert.strictEqual(r3.skipped, true, "post-decided click skipped");
  assert.strictEqual(fetchCount, 1, "zero additional fetches after decided");

  // b. Error recovery across HTTP 500 JSON, HTTP 400 plain text, and network
  //    rejection: surfaces inline error, clears status, re-enables all
  //    controls, does NOT persist decided state, and lets a retry succeed.
  store.clear();
  clearActionCardStates();
  global.state = { activeId: "thread-err" };
  installMockDocument([]);
  const ERR_MD = actionCardMd({
    title: "Run cleanup",
    category: "cleanup",
    follow_up_note: true,
    options: [
      {
        id: "janitor",
        label: "Run dry-run",
        api_action: { method: "POST", path: "/api/janitor/run", body: { dry_run: true } },
      },
    ],
  });
  const card = mockActionCardFromMarkdown(ERR_MD);
  let attempt = 0;
  const flakyFetch = async function () {
    attempt += 1;
    if (attempt === 1) return errRes(500, JSON.stringify({ error: "Janitor locked" }), { error: "Janitor locked" });
    if (attempt === 2) return errRes(400, "Bad request plain text");
    if (attempt === 3) throw new Error("Network down");
    return jsonRes(200, { ok: true, ran: true });
  };

  // Attempt 1: HTTP 500 JSON error.
  const e1 = await handleActionCardAction(card.el, "select", "janitor", { fetchImpl: flakyFetch });
  assert.strictEqual(e1.ok, false, "HTTP 500 fails");
  assert.strictEqual(e1.error, "Janitor locked", "JSON error message extracted");
  assert.strictEqual(card.el._error.textContent, "Janitor locked", "inline error shows JSON message");
  assert.strictEqual(card.el._status.textContent, "", "status cleared on error");
  assert.strictEqual(card.el.getAttribute("data-action-inflight"), null, "inflight cleared on error");
  assert.ok(card.el._controls.all.every(function (c) { return c.disabled === false; }), "controls re-enabled after 500");
  assert.strictEqual(getActionCardState(card.key), null, "failed click does not persist decided state");

  // Attempt 2: HTTP 400 non-JSON plain text error.
  const e2 = await handleActionCardAction(card.el, "select", "janitor", { fetchImpl: flakyFetch });
  assert.strictEqual(e2.ok, false, "HTTP 400 plain text fails");
  assert.strictEqual(e2.error, "Bad request plain text", "plain text error extracted without body-stream error");
  assert.strictEqual(card.el._error.textContent, "Bad request plain text", "inline error shows plain text");
  assert.ok(card.el._controls.all.every(function (c) { return c.disabled === false; }), "controls re-enabled after 400");

  // Attempt 3: network rejection.
  const e3 = await handleActionCardAction(card.el, "select", "janitor", { fetchImpl: flakyFetch });
  assert.strictEqual(e3.ok, false, "network throw fails");
  assert.strictEqual(e3.error, "Network down", "network error surfaced");
  assert.strictEqual(card.el._error.textContent, "Network down", "inline error shows network failure");
  assert.ok(card.el._controls.all.every(function (c) { return c.disabled === false; }), "controls re-enabled after network error");

  // Attempt 4: retry succeeds cleanly!
  const ok = await handleActionCardAction(card.el, "select", "janitor", { fetchImpl: flakyFetch });
  assert.strictEqual(ok.ok, true, "retry after errors succeeds");
  assert.strictEqual(ok.status, "decided", "retry persists decided");
  assert.strictEqual(card.el._error.textContent, "", "inline error cleared on success");
  assert.strictEqual(card.el.classList.contains("is-decided"), true, "card transitions to is-decided");
  assert.ok(card.el._controls.all.every(function (c) { return c.disabled === true; }), "controls locked after retry succeeds");
  assert.strictEqual(getActionCardState(card.key).status, "decided", "persisted state is decided");

  // c. Local timestamp formatting never throws and handles invalid inputs.
  assert.strictEqual(formatActionCardLocalTimestamp(NaN), "", "NaN timestamp returns empty string");
  assert.strictEqual(formatActionCardLocalTimestamp("not-a-date"), "", "invalid string returns empty string");
  const formattedTs = formatActionCardLocalTimestamp(1734700000000);
  assert.ok(typeof formattedTs === "string" && formattedTs.length > 0, "valid epoch formats via local Intl");

  console.log("ACTION_CARD_DOUBLE_CLICK_ERROR_RECOVERY_OK");
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
'''


# ---------------------------------------------------------------------------
# 1. Static invariants, CSS dark/light parity, skill/template parity, node --check
# ---------------------------------------------------------------------------


class TestActionCardStaticInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = INDEX_HTML.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.skill_bytes = SKILL_MD.read_bytes()
        cls.skill = cls.skill_bytes.decode("utf-8")
        cls.tpl_bytes = AGENTS_TEMPLATE.read_bytes()
        cls.tpl = cls.tpl_bytes.decode("utf-8")

    def test_file_hygiene_no_bom_and_lf_only(self) -> None:
        for label, raw in (
            ("packages/wolfeden/index.html", self.html_bytes),
            ("skills/wolfeden-cards-and-fleet/SKILL.md", self.skill_bytes),
            ("templates/antigravity-plugin-AGENTS.md", self.tpl_bytes),
        ):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{label} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{label} must use LF line endings only")

    def test_css_dark_and_light_theme_parity(self) -> None:
        self.assertIn(_CSS_COMMENT, self.html)
        css_start = self.html.index(_CSS_COMMENT)
        css_end = self.html.index(".md-mention {", css_start)
        css_block = self.html[css_start:css_end]

        for selector in (
            ".action-card {",
            ".action-card-cat-decision",
            ".action-card-cat-confirm",
            ".action-card-cat-config",
            ".action-card-cat-cleanup",
            ".action-card-cat-policy",
            ".action-card-cat-choice",
            ".action-card-opt-primary",
            ".action-card-opt-secondary",
            ".action-card-opt-danger",
            ".action-card-opt-ghost",
            ".action-card-opt.is-recommended",
            ".action-card-check-opt.is-recommended",
            ".action-card-decided-banner",
            ".action-card-stream-head",
            ".action-card-pulse",
            "@keyframes actionCardPulse",
            ".action-card-invalid",
        ):
            self.assertIn(selector, css_block, f"missing dark CSS selector: {selector}")

        # Full light-theme parity across all three theme selectors.
        for light_prefix in (':root[data-theme="light"]', "body.theme-light", "body.light"):
            for suffix in (
                ".action-card",
                ".action-card-cat-decision",
                ".action-card-cat-confirm",
                ".action-card-cat-config",
                ".action-card-cat-cleanup",
                ".action-card-cat-policy",
                ".action-card-cat-choice",
                ".action-card-opt-primary",
                ".action-card-opt-danger",
                ".action-card-opt.is-recommended",
                ".action-card-check-opt.is-recommended",
                ".action-card-decided-banner",
                ".action-card-note-input",
                ".action-card-invalid",
            ):
                self.assertIn(
                    f"{light_prefix} {suffix}",
                    css_block,
                    f"missing light-theme override: {light_prefix} {suffix}",
                )

    def test_js_markers_browser_wiring_and_no_hardcoded_timezone(self) -> None:
        for marker in (_MARKER_HELPERS, _MARKER_HELPERS_END, _MARKER_WIRING):
            self.assertIn(marker, self.html, f"missing marker {marker!r}")

        helpers_start = self.html.index(_MARKER_HELPERS)
        helpers_end = self.html.index(_MARKER_HELPERS_END, helpers_start)
        helpers_block = self.html[helpers_start:helpers_end]

        self.assertIn("action-card action-card-streaming", helpers_block)
        self.assertIn("ACTION_CARD_API_ALLOWLIST", helpers_block)
        self.assertIn("validateActionCardApiAction", helpers_block)
        self.assertIn("Intl.DateTimeFormat", helpers_block)
        self.assertIn('timeZoneName: "short"', helpers_block)
        for forbidden_tz in ("America/Los_Angeles", '"PST"', '"PDT"', "'PST'", "'PDT'"):
            self.assertNotIn(
                forbidden_tz,
                helpers_block,
                f"wp-muq helpers must not hardcode timezone {forbidden_tz!r}",
            )

        wiring_start = self.html.index(_MARKER_WIRING)
        wiring_end = self.html.index("function updateHearth()", wiring_start)
        wiring_block = self.html[wiring_start:wiring_end]
        for attr in ("data-action-card-option", "data-action-card-submit", "data-action-card-dismiss"):
            self.assertIn(attr, wiring_block, f"missing delegated click wiring for {attr}")

    def test_skill_and_template_parity(self) -> None:
        for needle in (
            "action-card",
            "decision-card",
            "decision",
            "confirm",
            "config",
            "cleanup",
            "policy",
            "choice",
            "primary",
            "secondary",
            "danger",
            "ghost",
            "recommended_option_id",
            "multi_select",
            "follow_up_note",
            "context_pills",
            "metrics",
            "api_action",
            "/api/janitor/run",
            "/api/janitor/config",
            "/api/config",
            "/api/beads",
            "/api/beads/<id>",
            "/api/beads/<id>/close",
            "/api/projects/<id>/bridge/inbox",
            "/api/projects/<id>/bridge/dispatch",
            "/api/projects/<id>/failover",
            "/api/fleet/apply",
            "/api/fleet/engine-mode",
        ):
            self.assertIn(needle, self.skill, f"SKILL.md missing {needle!r}")

        self.assertIn("action-card", self.tpl)
        self.assertIn("decision-card", self.tpl)
        hardcoded = re.compile(r"c:[/\\]code[/\\]wolfepack", re.IGNORECASE)
        self.assertIsNone(hardcoded.search(self.skill), "SKILL.md must not hardcode local checkout path")
        self.assertIsNone(hardcoded.search(self.tpl), "template must not hardcode local checkout path")

    def test_inline_scripts_pass_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        js = _extract_inline_js(self.html)
        self.assertTrue(js.strip(), "index.html should contain inline <script> JS")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            script_path = pathlib.Path(tmpdir) / "index_inline.js"
            script_path.write_text(js, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(script_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        self.assertEqual(proc.returncode, 0, "node --check failed:\n" + proc.stderr)


# ---------------------------------------------------------------------------
# 2. Node-executed JS units over the extracted action-card code
# ---------------------------------------------------------------------------


class TestActionCardNodeExecution(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        for marker in (
            "const COPY_ICON_SVG =",
            "function esc(str) {",
            "const ANSI_ESCAPE_RE",
            "const _HL_KEYWORDS = new Set([",
            "window._onChatImgError = function",
            "function splitTableRow(",
            _MARKER_HELPERS,
            _MARKER_HELPERS_END,
            _MARKER_REPORT_WIRING,
        ):
            if marker not in cls.html:
                raise AssertionError(f"index.html no longer contains {marker!r}")

        copy_start = cls.html.index("const COPY_ICON_SVG =")
        copy_end = cls.html.index("\n", copy_start)
        cls.copy_icon_src = cls.html[copy_start:copy_end]

        esc_start = cls.html.index("function esc(str) {")
        ansi_start = cls.html.index("const ANSI_ESCAPE_RE", esc_start)
        cls.helper_src = cls.html[esc_start:ansi_start]

        hl_start = cls.html.index("const _HL_KEYWORDS = new Set([")
        hl_end = cls.html.index("window._onChatImgError = function", hl_start)
        cls.highlight_src = cls.html[hl_start:hl_end]

        card_start = cls.html.index("function splitTableRow(")
        card_end = cls.html.index(_MARKER_REPORT_WIRING, card_start)
        cls.card_src = cls.html[card_start:card_end]
        assert "function renderMarkdown(text) {" in cls.card_src
        assert _MARKER_HELPERS_END in cls.card_src

        cls.helper_block = "\n".join(
            (cls.copy_icon_src, cls.helper_src, cls.highlight_src, cls.card_src, _JS_MOCKS)
        )

    def _run_js_block(self, js_block: str, ok_marker: str, runner_name: str) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        harness = self.helper_block + "\n" + js_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
        self.assertEqual(
            proc.returncode,
            0,
            f"JS unit test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn(ok_marker, proc.stdout)

    def test_fences_alias_streaming_malformed_and_object_fields(self) -> None:
        self._run_js_block(
            _JS_FENCES_STREAM_MALFORMED_OBJECTS,
            "ACTION_CARD_FENCES_STREAM_MALFORMED_OK",
            "run_action_card_fences.js",
        )

    def test_xss_escaping_audit(self) -> None:
        self._run_js_block(
            _JS_XSS_AUDIT,
            "ACTION_CARD_XSS_AUDIT_OK",
            "run_action_card_xss.js",
        )

    def test_categories_recommendation_pills_styles_multi_select_and_note(self) -> None:
        self._run_js_block(
            _JS_CATEGORIES_RECOMMENDATION,
            "ACTION_CARD_CATEGORIES_RECOMMENDATION_OK",
            "run_action_card_categories.js",
        )

    def test_strict_api_action_allowlist_and_click_rejection(self) -> None:
        self._run_js_block(
            _JS_ALLOWLIST,
            "ACTION_CARD_ALLOWLIST_OK",
            "run_action_card_allowlist.js",
        )

    def test_chat_reply_api_action_multi_select_note_and_reload_persistence(self) -> None:
        self._run_js_block(
            _JS_REPLY_API_MULTI_NOTE_RELOAD,
            "ACTION_CARD_REPLY_API_MULTI_NOTE_RELOAD_OK",
            "run_action_card_reply_reload.js",
        )

    def test_double_click_guard_and_error_recovery(self) -> None:
        self._run_js_block(
            _JS_DOUBLE_CLICK_ERROR_RECOVERY,
            "ACTION_CARD_DOUBLE_CLICK_ERROR_RECOVERY_OK",
            "run_action_card_double_click.js",
        )


if __name__ == "__main__":
    unittest.main()
