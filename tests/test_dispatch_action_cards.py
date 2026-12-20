#!/usr/bin/env python3
"""Hermetic tests for the Interactive Dispatch/Queue Action Cards (Bead wp-p64).

A fenced ```dispatch-card block carrying JSON renders in chat and council as an
interactive dark-obsidian/amber card in packages/wolfeden/index.html:
scale-accurate copy, an explicit Recommended highlight, a live Den Size
mini-summary strip (snapshot with coalescing/TTL cache and a degraded
cockpit/config fallback) and one-click Dispatch Now / Queue to Inbox / Dismiss
actions with persisted confirmed state, a strict double-click guard and error
recovery.

Covers:
1. Static invariants in index.html: file hygiene (no BOM, LF); the
   .dispatch-card* dark-obsidian/amber CSS block; the light-theme overrides for
   :root[data-theme="light"], body.theme-light and body.light; the three
   wp-p64 marker comments and the browser wiring ([data-dispatch-action],
   MutationObserver, hydrateDispatchActionCards).
2. ``node --check`` over every inline <script> block.
3. Live Node.js execution of the code extracted verbatim from index.html
   (COPY_ICON_SVG, esc/toText, the highlighter block, the whole report-card +
   dispatch-card + renderMarkdown block): scale-accurate copy for all five
   work_size values and its normalization; case-insensitive fences, unclosed
   streaming fences, malformed JSON / arrays / primitives / missing fields and
   coexistence with python, json and html fences; the XSS escaping audit over
   every card and Den snapshot field; recommendation highlighting and the
   bead/Pup pills; the Den Size strip against a mocked /api/fleet/snapshot with
   coalescing + TTL and the cockpit/config fallback; and the one-click actions
   (dispatch / queue / dismiss) with localStorage persistence, the strict
   synchronous double-click guard and error/retry recovery; and the
   client-side bridge body length guard (the 4000-char cap warning callout,
   the pre-POST auto-trim and the inline HTTP 400 error recovery).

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

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()


_MARKER_HELPERS = "// --- Interactive Dispatch/Queue Action Cards (wp-p64) ---"
_MARKER_HELPERS_END = "// --- End Interactive Dispatch/Queue Action Cards helpers (wp-p64) ---"
_MARKER_WIRING = "// --- Browser wiring for Interactive Dispatch/Queue Action Cards (wp-p64) ---"
_MARKER_REPORT_WIRING = "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---"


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

// A card element stand-in exposing exactly the surface the action handlers use.
function createMockCardEl(attrs) {
  const a = Object.assign({}, attrs || {});
  const el = { _attrs: a, _cls: new Set(String(a["class"] || "").split(/\s+/).filter(Boolean)) };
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
  el._buttons = [
    { action: "dispatch", disabled: false },
    { action: "queue", disabled: false },
    { action: "dismiss", disabled: false },
  ];
  el._status = { textContent: "" };
  el._error = { textContent: "" };
  el.querySelectorAll = function (sel) {
    return sel === ".dispatch-card-btn" ? el._buttons : [];
  };
  el.querySelector = function (sel) {
    if (sel === ".dispatch-card-status") return el._status;
    if (sel === ".dispatch-card-error") return el._error;
    return null;
  };
  return el;
}

// Builds a mock card element straight from the rendered markdown attributes.
function mockCardFromMarkdown(md) {
  const html = renderMarkdown(md);
  const key = html.match(/data-dispatch-card-key="([^"]*)"/);
  const proj = html.match(/data-dispatch-target-project="([^"]*)"/);
  const alpha = html.match(/data-dispatch-target-alpha="([^"]*)"/);
  const payload = html.match(/data-dispatch-payload="([^"]*)"/);
  if (!key || !proj) throw new Error("rendered markdown carries no dispatch card: " + html);
  const el = createMockCardEl({
    "data-dispatch-card-key": unescapeHtml(key[1]),
    "data-dispatch-target-project": unescapeHtml(proj[1]),
    "data-dispatch-target-alpha": alpha ? unescapeHtml(alpha[1]) : "",
    "data-dispatch-payload": payload ? unescapeHtml(payload[1]) : "",
  });
  return { el: el, html: html, key: unescapeHtml(key[1]) };
}

function installMockLocalStorage() {
  const store = new Map();
  global.localStorage = {
    getItem: function (k) { return store.has(k) ? store.get(k) : null; },
    setItem: function (k, v) { store.set(k, String(v)); },
    removeItem: function (k) { store.delete(k); },
    clear: function () { store.clear(); },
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
    json: async function () { return body; },
  };
}

function cardMd(obj) {
  return "```dispatch-card\n" + JSON.stringify(obj, null, 2) + "\n```";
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


# ---------------------------------------------------------------------------
# Node.js assertion blocks
# ---------------------------------------------------------------------------

_JS_SCALE_COPY = r'''
const assert = require("assert");

// a. Every one of the five work sizes renders its exact, scale-accurate prompt.
const CASES = [
  ["quick_fix", "@torin", "Quick Fix", "Ready to Dispatch or Queue this Quick Fix to @torin?"],
  ["task", "@vela", "Task", "Ready to Dispatch or Queue this Task to @vela?"],
  ["feature", "@torin", "Feature", "Ready to Dispatch or Queue this Feature to @torin?"],
  ["epic", "@torin", "Epic", "Ready to Dispatch or Queue this Epic to @torin?"],
  ["initiative", "@den", "Initiative", "Ready to Dispatch or Queue this Initiative to @den?"],
];
assert.deepStrictEqual(DISPATCH_CARD_WORK_SIZES, ["quick_fix", "task", "feature", "epic", "initiative"]);
CASES.forEach(function (c) {
  const size = c[0];
  const alpha = c[1];
  const label = c[2];
  const prompt = c[3];
  assert.strictEqual(getDispatchCardPromptText(size, alpha), prompt, "prompt for " + size);
  assert.strictEqual(DISPATCH_CARD_WORK_SIZE_LABELS[size], label, "label for " + size);
  const html = renderMarkdown(cardMd({
    target_project: "wolfepack",
    target_alpha: alpha,
    work_size: size,
    title: "Do the thing",
  }));
  assert.ok(html.indexOf('class="dispatch-card-prompt">' + prompt + "</div>") !== -1,
    size + ": prompt must be rendered verbatim: " + html);
  assert.ok(html.indexOf('<span class="dispatch-card-size">' + label + "</span>") !== -1,
    size + ": size badge must show " + label);
  assert.strictEqual(html.split('data-dispatch-action="').length - 1, 3,
    size + ": exactly three action buttons");
});

// b. work_size normalization: case, separators, surrounding space, unknown.
assert.strictEqual(normalizeDispatchWorkSize("Quick-Fix"), "quick_fix", "Quick-Fix normalizes");
assert.strictEqual(normalizeDispatchWorkSize("QUICK FIX"), "quick_fix", "QUICK FIX normalizes");
assert.strictEqual(normalizeDispatchWorkSize("EPIC"), "epic", "EPIC normalizes");
assert.strictEqual(normalizeDispatchWorkSize("  feature "), "feature", "padded feature normalizes");
assert.strictEqual(normalizeDispatchWorkSize("gigantic"), "task", "unknown size falls back to task");
assert.strictEqual(normalizeDispatchWorkSize(""), "task", "empty size falls back to task");
assert.strictEqual(normalizeDispatchWorkSize(null), "task", "null size falls back to task");
assert.strictEqual(normalizeDispatchWorkSize(undefined), "task", "undefined size falls back to task");
assert.strictEqual(
  getDispatchCardPromptText("gigantic", "@torin"),
  "Ready to Dispatch or Queue this Task to @torin?",
  "unknown work_size renders the Task prompt"
);
assert.strictEqual(
  getDispatchCardPromptText("  feature ", "vela"),
  "Ready to Dispatch or Queue this Feature to @vela?",
  "normalization applies to the rendered prompt"
);

// c. target_alpha normalization: bare, doubled and padded handles; empty default.
assert.strictEqual(formatDispatchCardAlpha("torin"), "@torin", "bare handle gets one @");
assert.strictEqual(formatDispatchCardAlpha("@@torin"), "@torin", "doubled @ collapses to one");
assert.strictEqual(formatDispatchCardAlpha("  torin  "), "@torin", "padded handle trims");
assert.strictEqual(formatDispatchCardAlpha("@vela"), "@vela", "already-normalized handle is stable");
assert.strictEqual(formatDispatchCardAlpha(""), "@alpha", "empty handle defaults to @alpha");
assert.strictEqual(formatDispatchCardAlpha(null), "@alpha", "null handle defaults to @alpha");
assert.strictEqual(formatDispatchCardAlpha(undefined), "@alpha", "undefined handle defaults to @alpha");

// d. The same normalization is visible in the rendered card.
let html = renderMarkdown(cardMd({ target_project: "p", target_alpha: "torin", work_size: "EPIC", title: "T" }));
assert.ok(html.indexOf("Ready to Dispatch or Queue this Epic to @torin?") !== -1, "EPIC + bare alpha render normalized");
assert.ok(html.indexOf('<span class="dispatch-card-target-alpha">@torin</span>') !== -1, "target alpha badge normalized");
html = renderMarkdown(cardMd({ target_project: "p", title: "T" }));
assert.ok(html.indexOf("Ready to Dispatch or Queue this Task to @alpha?") !== -1, "missing work_size/alpha default cleanly");
assert.ok(html.indexOf('<span class="dispatch-card-target-alpha">@alpha</span>') !== -1, "default alpha badge renders");
html = renderMarkdown(cardMd({ target_project: "p", target_alpha: "@@vela", title: "T" }));
assert.ok(html.indexOf('<span class="dispatch-card-target-alpha">@vela</span>') !== -1, "doubled @ normalizes in the badge");

// e. Card keys are deterministic per card content.
const card = parseDispatchCardJson(JSON.stringify({ target_project: "p", title: "T" })).card;
const keyA = computeDispatchCardKey(card, "raw");
const keyB = computeDispatchCardKey(parseDispatchCardJson(JSON.stringify({ target_project: "p", title: "T" })).card, "raw");
const keyC = computeDispatchCardKey(parseDispatchCardJson(JSON.stringify({ target_project: "p", title: "U" })).card, "raw");
assert.strictEqual(keyA, keyB, "identical cards hash to the same key");
assert.notStrictEqual(keyA, keyC, "different titles hash differently");
assert.strictEqual(keyA.indexOf("dc_"), 0, "dispatch card keys are dc_-prefixed: " + keyA);

console.log("DISPATCH_CARD_SCALE_COPY_OK");
'''

_JS_FENCES_AND_STREAM = r'''
const assert = require("assert");

// a. Fence detection is case-insensitive and tolerates surrounding whitespace.
["dispatch-card", "DISPATCH-CARD", "Dispatch-Card", "dispatch-card  ", "DiSpAtCh-CaRd"].forEach(function (lang) {
  const html = renderMarkdown("```" + lang + "\n" + JSON.stringify({ target_project: "p", title: "T" }) + "\n```");
  assert.ok(html.indexOf("dispatch-card") !== -1, lang + ": renders a dispatch card");
  assert.strictEqual(html.split('data-dispatch-action="').length - 1, 3, lang + ": three action buttons");
  assert.strictEqual(html.indexOf("dispatch-card-invalid"), -1, lang + ": valid JSON is not flagged invalid");
});
// The fence-language predicate itself trims and lowercases.
["dispatch-card", "DISPATCH-CARD", "Dispatch-Card", "  dispatch-card  "].forEach(function (lang) {
  assert.strictEqual(isDispatchCardFenceLang(lang), true, "isDispatchCardFenceLang(" + JSON.stringify(lang) + ")");
});
["", "code", "html", "dispatch-cards", "dispatchcard", null, undefined].forEach(function (lang) {
  assert.strictEqual(isDispatchCardFenceLang(lang), false, "isDispatchCardFenceLang(" + JSON.stringify(lang) + ") must be false");
});

// b. Unclosed streaming fence: streaming shell, no actions, never throws, raw escaped.
let md = '```dispatch-card\n{"target_project": "p", "title": "<script>alert(1)</script>"';
let html = renderMarkdown(md);
assert.ok(html.indexOf("dispatch-card dispatch-card-streaming") !== -1, "streaming fence renders the streaming shell");
assert.ok(html.indexOf("Preparing dispatch card…") !== -1, "streaming copy must show verbatim");
assert.ok(html.indexOf("dispatch-card-pulse") !== -1, "streaming pulse present");
assert.strictEqual(html.split('data-dispatch-action="').length - 1, 0, "streaming card offers zero actions");
assert.strictEqual(html.split("dispatch-card-btn").length - 1, 0, "streaming card renders no buttons at all");
assert.strictEqual(html.indexOf("dispatch-card-invalid"), -1, "streaming is not flagged invalid");
assert.ok(html.indexOf("dispatch-card-raw") !== -1, "streaming card keeps the raw snippet");
assert.ok(html.indexOf("&lt;script&gt;alert(1)&lt;/script&gt;") !== -1, "streaming raw snippet is escaped");
assertNoLiveBreakout(html, "streaming fence");
assert.strictEqual(html.indexOf("Streaming") !== -1, false, "no html-report streaming pill leaks in");

// c. Closed malformed JSON / array / primitive: invalid card, zero actions, escaped raw.
const INVALID_CASES = [
  ["malformed JSON", '{"target_project": "p", oops', "Malformed JSON"],
  ["JSON array", "[1, 2, 3]", "must be a single object"],
  ["JSON primitive", "42", "must be a single object"],
  ["JSON string primitive", '"hello"', "must be a single object"],
  ["JSON null", "null", "must be a single object"],
  ["missing target_project", JSON.stringify({ title: "T" }), "Missing target_project"],
  ["blank target_project", JSON.stringify({ target_project: "   ", title: "T" }), "Missing target_project"],
  ["missing title", JSON.stringify({ target_project: "p" }), "Missing title (or payload.subject)"],
  ["blank title and payload.subject", JSON.stringify({ target_project: "p", title: "  ", payload: { subject: " " } }), "Missing title"],
];
INVALID_CASES.forEach(function (c) {
  const label = c[0];
  const raw = c[1];
  const expected = c[2];
  const out = renderMarkdown("```dispatch-card\n" + raw + "\n```");
  assert.ok(out.indexOf("dispatch-card dispatch-card-invalid") !== -1, label + ": invalid card class");
  assert.ok(out.indexOf("dispatch-card-badge-invalid") !== -1, label + ": invalid badge");
  assert.ok(out.indexOf("Invalid dispatch card") !== -1, label + ": invalid copy");
  assert.ok(out.indexOf(expected) !== -1, label + ": reason must mention " + expected + " -> " + out);
  assert.strictEqual(out.split('data-dispatch-action="').length - 1, 0, label + ": zero action buttons");
  assert.strictEqual(out.split("dispatch-card-btn").length - 1, 0, label + ": no buttons rendered");
  assert.ok(out.indexOf("dispatch-card-raw") !== -1, label + ": raw snippet retained");
});

// d. Hostile raw JSON in an invalid card is escaped, never live.
const hostileInvalid = '```dispatch-card\n{"target_project": "<img src=x onerror=alert(1)>", "title": "<script>alert(2)</script>", oops\n```';
const hostileOut = renderMarkdown(hostileInvalid);
assert.ok(hostileOut.indexOf("dispatch-card-invalid") !== -1, "hostile malformed JSON renders invalid");
assertNoLiveBreakout(hostileOut, "hostile invalid card");
assert.ok(hostileOut.indexOf("&lt;img src=x onerror=alert(1)&gt;") !== -1, "hostile raw payload is entity-escaped");

// e. parseDispatchCardJson never throws and reports the exact reason.
assert.strictEqual(parseDispatchCardJson("{").ok, false, "unparseable JSON is not ok");
assert.strictEqual(parseDispatchCardJson("").ok, false, "empty body is not ok");
assert.strictEqual(parseDispatchCardJson(null).ok, false, "null body is not ok");
assert.strictEqual(parseDispatchCardJson(undefined).ok, false, "undefined body is not ok");
assert.strictEqual(parseDispatchCardJson("[1]").error, "Dispatch card JSON must be a single object", "array reason");
assert.strictEqual(parseDispatchCardJson("{}").error, "Missing target_project", "missing project reason");
assert.strictEqual(parseDispatchCardJson('{"target_project":"p"}').error, "Missing title (or payload.subject)", "missing title reason");

// e2. Object-valued / hostile-prototype fields never throw and never turn into "[object Object]".
[
  ['{"target_project":"p","title":{"toString":1}}', "title must be a string"],
  ['{"target_project":{"toString":1},"title":"T"}', "target_project must be a string"],
  ['{"target_project":"p","title":{}}', "title must be a string"],
  ['{"target_project":"p","payload":{"subject":{"toString":1}}}', "payload.subject must be a string"],
].forEach(function (pair) {
  const res = parseDispatchCardJson(pair[0]);
  assert.strictEqual(res.ok, false, "object-valued required field must fail: " + pair[0]);
  assert.strictEqual(res.error, pair[1], "object-valued field reason: " + pair[0]);
  const rendered = renderMarkdown("```dispatch-card\n" + pair[0] + "\n```");
  assert.ok(rendered.indexOf("dispatch-card-invalid") !== -1, "renderMarkdown safely degrades on " + pair[0]);
  assert.strictEqual(rendered.indexOf("[object Object]"), -1, "must never render [object Object]");
});
const objOptRes = parseDispatchCardJson(JSON.stringify({
  target_project: "wolfepack",
  title: "Safe card",
  target_alpha: { toString: 1 },
  work_size: { toString: 1 },
  summary: { toString: 1 },
  rationale: { toString: 1 },
  recommended_action: { toString: 1 },
  bead_count: { valueOf: 1 },
  est_pups: { valueOf: 1 },
  payload: { body: { toString: 1 } },
}));
assert.strictEqual(objOptRes.ok, true, "object-valued optional fields degrade cleanly without throwing");
assert.strictEqual(objOptRes.card.target_alpha, "@alpha", "non-string target_alpha falls back to @alpha");
assert.strictEqual(objOptRes.card.work_size, "task", "non-string work_size falls back to task");
assert.strictEqual(objOptRes.card.summary, "", "non-string summary becomes empty");
assert.strictEqual(objOptRes.card.rationale, "", "non-string rationale becomes empty");
assert.strictEqual(objOptRes.card.recommended_action, "", "non-string recommended_action becomes empty");
assert.strictEqual(objOptRes.card.bead_count, null, "object bead_count becomes null");
assert.strictEqual(objOptRes.card.est_pups, null, "object est_pups becomes null");
assert.strictEqual(objOptRes.card.payload.body, "Safe card", "object payload.body falls back to title");
const objOptHtml = renderMarkdown("```dispatch-card\n" + JSON.stringify({
  target_project: "wolfepack",
  title: "Safe card",
  summary: { toString: 1 },
  bead_count: { valueOf: 1 },
}) + "\n```");
assert.ok(objOptHtml.indexOf("Safe card") !== -1, "card renders cleanly when optional fields are objects");
assert.strictEqual(objOptHtml.indexOf("[object Object]"), -1, "optional object fields never render [object Object]");

// f. payload defaults: subject/body are filled in from title/summary.
let parsed = parseDispatchCardJson(JSON.stringify({ target_project: "p", title: "T", summary: "S" })).card;
assert.strictEqual(parsed.payload.subject, "T", "payload.subject defaults to title");
assert.strictEqual(parsed.payload.body, "S", "payload.body defaults to summary");
parsed = parseDispatchCardJson(JSON.stringify({ target_project: "p", title: "T" })).card;
assert.strictEqual(parsed.payload.body, "T", "payload.body falls back to title");
parsed = parseDispatchCardJson(JSON.stringify({ target_project: "p", payload: { subject: "PS" } })).card;
assert.strictEqual(parsed.title, "PS", "title falls back to payload.subject");
assert.strictEqual(parsed.payload.subject, "PS", "explicit payload.subject is preserved");

// g. Coexistence: python / json / html / dispatch-card fences in one document.
const doc = [
  "# Mixed document",
  "",
  "```python",
  "print('hello')",
  "```",
  "",
  "```json",
  '{"a": 1}',
  "```",
  "",
  "```html",
  '<section class="rep"><style>.rep{padding:12px}</style><h1>Report</h1><p>Body copy.</p></section>',
  "```",
  "",
  "```dispatch-card",
  JSON.stringify({ target_project: "wolfepack", target_alpha: "torin", work_size: "epic", title: "Ship it" }),
  "```",
].join("\n");
const mixed = renderMarkdown(doc);
assert.strictEqual(mixed.split('data-dispatch-action="').length - 1, 3, "exactly one dispatch card's three buttons");
assert.ok(mixed.indexOf("dispatch-card dispatch-card-invalid") === -1, "the dispatch fence parsed cleanly");
assert.strictEqual(mixed.split("html-report-card").length - 1, 1, "the html fence still renders its report card");
assert.ok(mixed.indexOf('data-report-mode="preview"') !== -1, "the html report card keeps its Preview toggle");
assert.ok(mixed.indexOf('class="code-wrap"') !== -1, "plain fences still render as code wraps");
assert.ok(mixed.indexOf("code-lang\">python") !== -1, "the python fence keeps its language badge");
assert.ok(mixed.indexOf("code-lang\">json") !== -1, "the json fence keeps its language badge");
assert.ok(mixed.indexOf("<h1>Mixed document</h1>") !== -1, "prose still renders as markdown");

console.log("DISPATCH_CARD_FENCES_AND_STREAM_OK");
'''

_JS_XSS_AUDIT = r'''
const assert = require("assert");

// a. Every card field carries a hostile payload at once.
const hostileCard = {
  target_project: "<script>alert(1)</script>",
  target_alpha: "<img src=x onerror=alert(2)>",
  work_size: "epic",
  title: '" onclick="alert(3)',
  summary: "<script>alert(4)</script>",
  rationale: "<img src=x onerror=alert(5)>",
  recommended_action: "dispatch",
  bead_count: 2,
  est_pups: 3,
  payload: {
    subject: "<script>alert(6)</script>",
    body: "<img src=x onerror=alert(7)>",
  },
};
const html = renderMarkdown(cardMd(hostileCard));
assert.strictEqual(html.indexOf("dispatch-card-invalid"), -1, "the hostile card still parses");
assert.strictEqual(html.split('data-dispatch-action="').length - 1, 3, "the hostile card still offers its three actions");
assertNoLiveBreakout(html, "hostile card");

// b. Each payload survives only in entity-escaped form.
assert.ok(html.indexOf("&lt;script&gt;alert(1)&lt;/script&gt;") !== -1, "target_project escaped");
assert.ok(html.indexOf("&lt;script&gt;alert(4)&lt;/script&gt;") !== -1, "summary escaped");
assert.ok(html.indexOf("&lt;script&gt;alert(6)&lt;/script&gt;") !== -1, "payload.subject escaped");
assert.ok(html.indexOf("&lt;img src=x onerror=alert(2)&gt;") !== -1, "target_alpha escaped");
assert.ok(html.indexOf("&lt;img src=x onerror=alert(5)&gt;") !== -1, "rationale escaped");
assert.ok(html.indexOf("&lt;img src=x onerror=alert(7)&gt;") !== -1, "payload.body escaped");
assert.ok(html.indexOf("&quot; onclick=&quot;alert(3)") !== -1, "title quote-breakout escaped");
assert.strictEqual(html.indexOf('" onclick="alert(3)'), -1, "title cannot break out of an attribute");

// c. The escaped payload attribute can never terminate early.
const payloadAttr = html.match(/data-dispatch-payload="([^"]*)"/);
assert.ok(payloadAttr, "the card carries a data-dispatch-payload attribute");
assert.strictEqual(payloadAttr[1].indexOf('"'), -1, "no raw quote survives inside the payload attribute");
const recovered = JSON.parse(unescapeHtml(payloadAttr[1]));
assert.strictEqual(recovered.subject, "<script>alert(6)</script>", "unescaping recovers the payload verbatim");
assert.strictEqual(recovered.body, "<img src=x onerror=alert(7)>", "unescaping recovers the hostile body");

// d. Den snapshot fields are escaped too.
const hostileSnap = {
  mini_summary: {
    seats_label: "<script>alert(8)</script>",
    active_betas: 1,
    basalt_slot_cap: 4,
    active_basalt_pups: 1,
    basalt_label: "<img src=x onerror=alert(9)>",
    basalt_online: true,
    active_pack_name: "<script>alert(10)</script>",
    used_pct: 42,
    pace_status: "<img src=x onerror=alert(11)>",
    days_to_100pct: 1,
    days_to_reset: 2,
    target_alpha: { handle: "<script>alert(12)</script>", status: "running" },
  },
  projects: [],
};
const summary = normalizeDispatchDenSummary(hostileSnap, "wolfepack", "@torin");
assert.strictEqual(summary.packName, "<script>alert(10)</script>", "packName survives as data");
const strip = renderDispatchDenStripHtml(summary);
assertNoLiveBreakout(strip, "hostile den strip");
assert.ok(strip.indexOf("&lt;script&gt;alert(8)&lt;/script&gt;") !== -1, "seatsLabel escaped in the strip");
assert.ok(strip.indexOf("&lt;img src=x onerror=alert(9)&gt;") !== -1, "basaltLabel escaped in the strip");
assert.ok(strip.indexOf("&lt;img src=x onerror=alert(11)&gt;") !== -1, "paceStatus escaped in the strip");
assert.ok(strip.indexOf("&lt;script&gt;alert(12)&lt;/script&gt;") !== -1, "targetAlphaHandle escaped in the strip");
assert.ok(strip.indexOf("dispatch-card-den-dot-running") !== -1, "a known alpha status keeps its dot");
// An unrecognized status never reaches the class name: it degrades to offline.
const oddStatus = normalizeDispatchDenSummary({
  mini_summary: { target_alpha: { handle: "@torin", status: "running\"><script>alert(14)</script>" } },
  projects: [],
}, "wolfepack", "@torin");
assert.strictEqual(oddStatus.targetAlphaStatus, "unknown", "an unrecognized alpha status normalizes to unknown");
const oddStrip = renderDispatchDenStripHtml(oddStatus);
assertNoLiveBreakout(oddStrip, "odd-status strip");
assert.ok(oddStrip.indexOf("dispatch-card-den-dot-offline") !== -1, "an unrecognized alpha status degrades to the offline dot");
assert.ok(oddStrip.indexOf(">@torin · unknown<") !== -1, "the unknown status is shown as text: " + oddStrip);

// e. The hostile strip embedded in a rendered card stays inert.
const hostileProjectCard = renderMarkdown(cardMd({
  target_project: "wolfepack",
  title: "T",
  summary: "<img src=x onerror=alert(13)>",
}));
assertNoLiveBreakout(hostileProjectCard, "hostile project card");

console.log("DISPATCH_CARD_XSS_AUDIT_OK");
'''

_JS_RECOMMENDATION_AND_PILLS = r'''
const assert = require("assert");

// a. recommended_action: "dispatch" highlights Dispatch Now only.
let html = renderMarkdown(cardMd({
  target_project: "wolfepack",
  target_alpha: "torin",
  work_size: "task",
  title: "T",
  rationale: "The pack has free seats.",
  recommended_action: "dispatch",
}));
assert.ok(html.indexOf('class="dispatch-card-btn dispatch-card-btn-dispatch is-recommended"') !== -1,
  "the dispatch button carries is-recommended");
assert.ok(html.indexOf('class="dispatch-card-btn dispatch-card-btn-queue"') !== -1,
  "the queue button is not recommended");
assert.strictEqual(html.indexOf("dispatch-card-btn-queue is-recommended"), -1, "queue button must not be recommended");
assert.strictEqual(html.indexOf("dispatch-card-btn-dismiss is-recommended"), -1, "dismiss is never recommended");
assert.ok(html.indexOf('class="dispatch-card-rec-badge">Recommended</span>') !== -1, "explicit Recommended badge");
assert.ok(html.indexOf('class="dispatch-card-rec-action">Dispatch Now</span>') !== -1, "rationale line names Dispatch Now");
assert.ok(html.indexOf("The pack has free seats.") !== -1, "the rationale text renders");
assert.strictEqual(html.split(">Recommended</span>").length - 1, 2, "badge plus the button pill");

// b. recommended_action: "queue" mirrors it.
html = renderMarkdown(cardMd({
  target_project: "wolfepack",
  target_alpha: "torin",
  work_size: "feature",
  title: "T",
  rationale: "Wait for the quota reset.",
  recommended_action: "queue",
}));
assert.ok(html.indexOf('class="dispatch-card-btn dispatch-card-btn-queue is-recommended"') !== -1,
  "the queue button carries is-recommended");
assert.ok(html.indexOf('class="dispatch-card-btn dispatch-card-btn-dispatch"') !== -1,
  "the dispatch button is not recommended");
assert.strictEqual(html.indexOf("dispatch-card-btn-dispatch is-recommended"), -1, "dispatch button must not be recommended");
assert.ok(html.indexOf('class="dispatch-card-rec-action">Queue to Inbox</span>') !== -1, "rationale line names Queue to Inbox");
assert.ok(html.indexOf("Wait for the quota reset.") !== -1, "the rationale text renders");

// c. No recommendation and no rationale: no rec block, no highlight at all.
html = renderMarkdown(cardMd({ target_project: "wolfepack", title: "T", work_size: "task" }));
assert.strictEqual(html.indexOf("is-recommended"), -1, "no highlight without a recommendation");
assert.strictEqual(html.indexOf("dispatch-card-rec\""), -1, "no rec block without a recommendation or rationale");
assert.strictEqual(html.indexOf("Recommended"), -1, "no Recommended badge at all");

// d. A rationale without a recommendation still shows the badge, with no action label.
html = renderMarkdown(cardMd({ target_project: "wolfepack", title: "T", rationale: "Just a note." }));
assert.ok(html.indexOf('class="dispatch-card-rec-badge">Recommended</span>') !== -1, "badge shows with a bare rationale");
assert.strictEqual(html.indexOf("dispatch-card-rec-action"), -1, "no action label without a recommendation");
assert.ok(html.indexOf("Just a note.") !== -1, "the rationale text renders");
assert.strictEqual(html.indexOf("is-recommended"), -1, "a bare rationale highlights no button");

// e. An unknown recommended_action value is ignored entirely.
html = renderMarkdown(cardMd({ target_project: "wolfepack", title: "T", recommended_action: "yolo" }));
assert.strictEqual(html.indexOf("is-recommended"), -1, "an unknown recommendation highlights nothing");
assert.strictEqual(html.indexOf("dispatch-card-rec"), -1, "an unknown recommendation renders no rec block");

// f. Compact pills: singular and plural bead / Pup counts.
html = renderMarkdown(cardMd({ target_project: "p", title: "T", bead_count: 1, est_pups: 1 }));
assert.ok(html.indexOf('<span class="dispatch-card-metric">1 bead</span>') !== -1, "singular bead pill");
assert.ok(html.indexOf('<span class="dispatch-card-metric">1 Pup</span>') !== -1, "singular Pup pill");
html = renderMarkdown(cardMd({ target_project: "p", title: "T", bead_count: 4, est_pups: 2 }));
assert.ok(html.indexOf('<span class="dispatch-card-metric">4 beads</span>') !== -1, "plural bead pill");
assert.ok(html.indexOf('<span class="dispatch-card-metric">2 Pups</span>') !== -1, "plural Pup pill");
html = renderMarkdown(cardMd({ target_project: "p", title: "T", bead_count: 0, est_pups: 0 }));
assert.ok(html.indexOf('<span class="dispatch-card-metric">0 beads</span>') !== -1, "a zero bead count still renders");
assert.ok(html.indexOf('<span class="dispatch-card-metric">0 Pups</span>') !== -1, "a zero Pup count still renders");

// g. Absent or unusable counts render no pill at all.
html = renderMarkdown(cardMd({ target_project: "p", title: "T" }));
assert.strictEqual(html.indexOf("dispatch-card-metric"), -1, "no pills without counts");
html = renderMarkdown(cardMd({ target_project: "p", title: "T", bead_count: -1, est_pups: "abc" }));
assert.strictEqual(html.indexOf("dispatch-card-metric"), -1, "negative / non-numeric counts render no pill");
assert.strictEqual(_dispatchCardCount(-1), null, "negative counts are rejected");
assert.strictEqual(_dispatchCardCount("abc"), null, "non-numeric counts are rejected");
assert.strictEqual(_dispatchCardCount(""), null, "empty counts are rejected");
assert.strictEqual(_dispatchCardCount(null), null, "null counts are rejected");
assert.strictEqual(_dispatchCardCount("3"), 3, "numeric strings are accepted");
assert.strictEqual(_dispatchCardCount(2.9), 2, "counts floor to whole units");

console.log("DISPATCH_CARD_RECOMMENDATION_AND_PILLS_OK");
'''

_JS_DEN_STRIP = r'''
const assert = require("assert");

const SNAPSHOT = {
  mini_summary: {
    max_total_seats: 15,
    active_total: 5,
    seats_label: "5/15",
    active_betas: 2,
    basalt_slot_cap: 4,
    active_basalt_pups: 2,
    basalt_label: "2/4",
    basalt_online: true,
    active_pack_name: "wolfepack-core",
    used_pct: 42,
    pace_status: "on_track",
    days_to_100pct: 3.2,
    days_to_reset: 5,
    target_alpha: { handle: "torin", status: "running" },
  },
  seats: { max_total_seats: 15, active_total: 5, active_betas: 2, seat_label: "5/15" },
  workers: { basalt_slot_cap: 4, active_basalt_pups: 2, basalt_label: "2/4" },
  quota: { pack_name: "wolfepack-core", used_pct: 42, pace_status: "on_track", days_to_100pct: 3.2, days_to_reset: 5 },
  projects: [{ slug: "wolfepack", lead_alpha_handle: "torin", lead_status: "running" }],
};

function routedFetch(routes, log) {
  return async function (url, opts) {
    const path = String(url).split("?")[0];
    if (log) log.push(String(url));
    const handler = routes[path];
    if (!handler) throw new Error("no route for " + url);
    return typeof handler === "function" ? handler(url, opts) : handler;
  };
}

(async function () {
  // a. A healthy /api/fleet/snapshot drives every chip.
  const log = [];
  const okFetch = routedFetch({
    "/api/fleet/snapshot": jsonRes(200, SNAPSHOT),
    "/api/cockpit/health": jsonRes(200, {}),
    "/api/config": jsonRes(200, {}),
  }, log);
  clearDispatchCardSnapshotCache();
  let summary = await fetchDispatchDenSummary("wolfepack", "@torin", { fetchImpl: okFetch, nowMs: 1, force: true });
  assert.strictEqual(summary.ok, true, "the fleet snapshot is usable");
  assert.strictEqual(summary.source, "fleet", "a healthy snapshot reports source=fleet");
  assert.strictEqual(log.length, 1, "a healthy snapshot needs exactly one request");
  assert.strictEqual(log[0], "/api/fleet/snapshot?project_id=wolfepack", "the snapshot URL carries project_id");

  let strip = renderDispatchDenStripHtml(summary);
  assert.ok(strip.indexOf(">Seats<") !== -1, "Seats chip present");
  assert.ok(strip.indexOf(">5/15<") !== -1, "Seats value is 5/15");
  assert.ok(strip.indexOf(">Betas<") !== -1, "Betas chip present");
  assert.ok(strip.indexOf(">2 Betas<") !== -1, "Betas value is 2 Betas");
  assert.ok(strip.indexOf(">Basalt GPU<") !== -1, "Basalt GPU chip present");
  assert.ok(strip.indexOf(">2/4<") !== -1, "Basalt GPU value is 2/4");
  assert.ok(strip.indexOf(">Pack Quota<") !== -1, "Pack Quota chip present");
  assert.ok(strip.indexOf(">42% · on_track · 3.2d/5d<") !== -1, "Pack Quota reads 42% · on_track · 3.2d/5d: " + strip);
  assert.ok(strip.indexOf(">Target Alpha<") !== -1, "Target Alpha chip present");
  assert.ok(strip.indexOf(">@torin · running<") !== -1, "Target Alpha reads @torin · running: " + strip);
  assert.ok(strip.indexOf("dispatch-card-den-dot dispatch-card-den-dot-running") !== -1, "the running dot is set");
  assert.strictEqual(strip.split("dispatch-card-den-chip").length - 1, 5, "exactly five chips");

  // b. The same summary lands in a live card's strip through hydration.
  //    hydrateDispatchActionCards() takes no fetch override, so stub the global.
  clearDispatchCardSnapshotCache();
  const savedFetch = global.fetch;
  global.fetch = okFetch;
  const stripEl = { innerHTML: "" };
  const cardEl = {
    _attrs: { "data-dispatch-target-project": "wolfepack", "data-dispatch-target-alpha": "@torin" },
    classList: { contains: function () { return false; } },
    getAttribute: function (n) { return Object.prototype.hasOwnProperty.call(this._attrs, n) ? this._attrs[n] : null; },
    setAttribute: function (n, v) { this._attrs[n] = String(v); },
    querySelector: function (sel) { return sel === ".dispatch-card-den-strip" ? stripEl : null; },
  };
  global.document = { querySelectorAll: function () { return [cardEl]; } };
  hydrateDispatchActionCards(global.document);
  assert.strictEqual(cardEl._attrs["data-den-hydrated"], "1", "hydration marks the card");
  await new Promise(function (r) { setTimeout(r, 0); });
  assert.ok(stripEl.innerHTML.indexOf(">5/15<") !== -1, "hydrated strip shows the seats");
  assert.ok(stripEl.innerHTML.indexOf("dispatch-card-den-dot-running") !== -1, "hydrated strip shows the running dot");
  delete global.document;
  if (savedFetch === undefined) delete global.fetch; else global.fetch = savedFetch;

  // c. Basalt offline renders "offline" instead of the slot count.
  const offline = normalizeDispatchDenSummary(
    Object.assign({}, SNAPSHOT, { mini_summary: Object.assign({}, SNAPSHOT.mini_summary, { basalt_online: false }) }),
    "wolfepack",
    "@torin"
  );
  assert.strictEqual(offline.basaltOnline, false, "basalt_online=false is honoured");
  const offlineStrip = renderDispatchDenStripHtml(offline);
  assert.ok(offlineStrip.indexOf(">Basalt GPU<") !== -1, "the offline strip keeps the Basalt chip");
  assert.ok(offlineStrip.indexOf(">offline<") !== -1, "the offline strip reads offline");
  assert.strictEqual(offlineStrip.indexOf(">2/4<"), -1, "the slot count is not shown when offline");

  // d. Coalescing: simultaneous calls share one request; the TTL bounds the cache.
  clearDispatchCardSnapshotCache();
  let calls = 0;
  const countingFetch = function () { calls += 1; return Promise.resolve(jsonRes(200, SNAPSHOT)); };
  const p1 = fetchDispatchDenSummary("wolfepack", "@torin", { fetchImpl: countingFetch, nowMs: 1000 });
  const p2 = fetchDispatchDenSummary("wolfepack", "@torin", { fetchImpl: countingFetch, nowMs: 1000 });
  const p3 = fetchDispatchDenSummary("wolfepack", "@torin", { fetchImpl: countingFetch, nowMs: 1000 });
  assert.strictEqual(calls, 1, "three simultaneous calls trigger exactly one fetch");
  const settled = await Promise.all([p1, p2, p3]);
  settled.forEach(function (s, i) {
    assert.strictEqual(s.seatsLabel, "5/15", "call " + i + " resolves the shared summary");
  });
  await fetchDispatchDenSummary("wolfepack", "@torin", { fetchImpl: countingFetch, nowMs: 6000 });
  assert.strictEqual(calls, 1, "a call inside the 10s TTL still uses the cache");
  await fetchDispatchDenSummary("wolfepack", "@torin", { fetchImpl: countingFetch, nowMs: 16000 });
  assert.strictEqual(calls, 2, "a call past the 10s TTL refreshes");
  assert.strictEqual(DISPATCH_CARD_SNAPSHOT_TTL_MS, 10000, "the snapshot TTL is 10s");

  // e. Fallback: a failing snapshot degrades to /api/cockpit/health + /api/config.
  clearDispatchCardSnapshotCache();
  const fbLog = [];
  const fbFetch = routedFetch({
    "/api/fleet/snapshot": jsonRes(500, { error: "boom" }),
    "/api/cockpit/health": jsonRes(200, { pack: { running_count: 3, active_betas: 1, active_pups: 2, active_alphas: 1 } }),
    "/api/config": jsonRes(200, { fleet: { max_total_seats: 15 }, quota: { pack_name: "wolfepack-core", used_pct: 10, pace_status: "on_track", days_to_100pct: 2, days_to_reset: 4 } }),
  }, fbLog);
  summary = await fetchDispatchDenSummary("wolfepack", "@torin", { fetchImpl: fbFetch, nowMs: 1, force: true });
  assert.strictEqual(summary.ok, true, "the fallback still produces a summary");
  assert.strictEqual(summary.source, "fallback", "a degraded summary reports source=fallback");
  assert.deepStrictEqual(fbLog, [
    "/api/fleet/snapshot?project_id=wolfepack",
    "/api/cockpit/health?project_id=wolfepack",
    "/api/config",
  ], "the fallback hits cockpit health and config exactly once");
  strip = renderDispatchDenStripHtml(summary);
  assert.ok(strip.indexOf(">Seats<") !== -1, "fallback Seats chip present");
  assert.ok(strip.indexOf(">3/15<") !== -1, "fallback Seats reads 3/15");
  assert.ok(strip.indexOf(">1 Beta<") !== -1, "fallback Betas is singular for one beta");
  assert.ok(strip.indexOf(">Basalt GPU<") !== -1, "fallback Basalt chip present");
  assert.ok(strip.indexOf(">2/4<") !== -1, "fallback Basalt reads 2/4");
  assert.ok(strip.indexOf(">10% · on_track · 2d/4d<") !== -1, "fallback Pack Quota reads 10% · on_track · 2d/4d: " + strip);
  assert.ok(strip.indexOf(">@torin · running<") !== -1, "fallback Target Alpha reads @torin · running");
  assert.ok(strip.indexOf("dispatch-card-den-dot-running") !== -1, "fallback sets the running dot");
  assert.strictEqual(strip.indexOf("Den capacity unavailable"), -1, "the fallback is not the unavailable state");

  // e2. A fallback with an idle pack reports an idle alpha.
  const idle = normalizeDispatchDenFallback({ pack: { running_count: 0, active_alphas: 0 } }, {}, "p", "@torin");
  assert.strictEqual(idle.targetAlphaStatus, "idle", "no active alphas means the target reads idle");
  assert.ok(renderDispatchDenStripHtml(idle).indexOf("dispatch-card-den-dot-idle") !== -1, "the idle dot is set");

  // f. Total failure renders the unavailable note without throwing.
  clearDispatchCardSnapshotCache();
  const deadFetch = routedFetch({});
  summary = await fetchDispatchDenSummary("wolfepack", "@torin", { fetchImpl: deadFetch, nowMs: 1, force: true });
  assert.strictEqual(summary.ok, false, "every endpoint failing yields ok=false");
  assert.strictEqual(summary.unavailable, true, "every endpoint failing yields unavailable=true");
  strip = renderDispatchDenStripHtml(summary);
  assert.ok(strip.indexOf("Den capacity unavailable") !== -1, "the unavailable note renders");
  assert.strictEqual(strip.indexOf("dispatch-card-den-chip"), -1, "no chips render in the unavailable state");
  assert.strictEqual(renderDispatchDenStripHtml(null).indexOf("Den capacity unavailable"), -1,
    "a null summary is treated as the neutral (not unavailable) shape");

  // g. No fetch implementation at all degrades cleanly.
  clearDispatchCardSnapshotCache();
  const noFetch = await fetchDispatchDenSummary("wolfepack", "@torin", { fetchImpl: null, nowMs: 1, force: true });
  assert.strictEqual(noFetch.unavailable, true, "a missing fetch implementation reports unavailable");

  console.log("DISPATCH_CARD_DEN_STRIP_OK");
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
'''

_JS_ACTIONS = r'''
const assert = require("assert");

(async function () {
  const store = installMockLocalStorage();
  installMockDocument();
  clearDispatchCardStates();
  clearDispatchCardSnapshotCache();

  const DISPATCH_MD = cardMd({
    target_project: "my project",
    target_alpha: "torin",
    work_size: "feature",
    title: "Ship the widget",
    summary: "Body copy",
    payload: { subject: "Ship the widget", body: "Body copy", extra: 7 },
  });

  // a. Dispatch Now POSTs to the bridge dispatch endpoint and confirms.
  const calls = [];
  const fetchImpl = async function (url, opts) {
    calls.push({ url: url, opts: opts });
    return jsonRes(202, { ok: true, bridge: { id: "brg_disp001" } });
  };
  let mock = mockCardFromMarkdown(DISPATCH_MD);
  assert.strictEqual(mock.el._buttons.length, 3, "the mock card exposes three buttons");
  let res = await handleDispatchCardAction(mock.el, "dispatch", { fetchImpl: fetchImpl });
  assert.strictEqual(res.ok, true, "dispatch succeeds: " + JSON.stringify(res));
  assert.strictEqual(res.status, "dispatched", "dispatch status");
  assert.strictEqual(res.bridgeId, "brg_disp001", "dispatch bridge id extracted from bridge.id");
  assert.strictEqual(calls.length, 1, "exactly one POST for one dispatch");
  assert.strictEqual(calls[0].url, "/api/projects/my%20project/bridge/dispatch", "the project is URL-encoded into the dispatch route");
  assert.strictEqual(calls[0].opts.method, "POST", "the dispatch request is a POST");
  assert.strictEqual(calls[0].opts.headers["Content-Type"], "application/json", "the dispatch request is JSON");
  const body = JSON.parse(calls[0].opts.body);
  assert.strictEqual(body.subject, "Ship the widget", "payload.subject is forwarded");
  assert.strictEqual(body.body, "Body copy", "payload.body is forwarded");
  assert.strictEqual(body.extra, 7, "extra payload keys are forwarded");
  assert.strictEqual(Object.prototype.hasOwnProperty.call(body, "from_project_id"), false,
    "from_project_id is never injected unless the payload provides it");
  assert.strictEqual(Object.prototype.hasOwnProperty.call(body, "from_thread_id"), false,
    "from_thread_id is only injected when a live thread state exists");
  assert.strictEqual(mock.el._cls.has("is-confirmed"), true, "the card is marked confirmed");
  assert.strictEqual(mock.el._status.textContent, "Dispatched brg_disp001", "the status line names the bridge id");
  assert.strictEqual(mock.el._buttons.every(function (b) { return b.disabled === true; }), true, "every button is disabled");
  assert.strictEqual(mock.el.getAttribute("data-dispatch-inflight"), null, "the in-flight marker is cleared");
  const persistedKey = DISPATCH_CARD_STATE_PREFIX + mock.key;
  const persisted = JSON.parse(store.getItem(persistedKey));
  assert.strictEqual(persisted.status, "dispatched", "the confirmed state is persisted to localStorage");
  assert.strictEqual(persisted.bridgeId, "brg_disp001", "the persisted state keeps the bridge id");
  assert.strictEqual(getDispatchCardState(mock.key).status, "dispatched", "the state cache agrees with localStorage");

  // b. Reload / re-render: the persisted state renders confirmed with no new fetch.
  clearDispatchCardStates();
  const rerender = renderMarkdown(DISPATCH_MD);
  assert.ok(rerender.indexOf("dispatch-card is-confirmed") !== -1, "a re-render keeps the confirmed class: " + rerender);
  assert.ok(rerender.indexOf("Dispatched brg_disp001") !== -1, "a re-render shows the confirmed label");
  assert.ok(rerender.indexOf('data-dispatch-action="dispatch" disabled') !== -1, "a re-render ships disabled buttons");
  assert.ok(rerender.indexOf('class="dispatch-card-state-pill">Dispatched brg_disp001</span>') !== -1,
    "a re-render shows the confirmed state pill");
  const reloaded = mockCardFromMarkdown(DISPATCH_MD);
  assert.strictEqual(reloaded.key, mock.key, "the card key survives a reload");
  let reloadCalls = 0;
  res = await handleDispatchCardAction(reloaded.el, "dispatch", {
    fetchImpl: async function () { reloadCalls += 1; return jsonRes(202, { ok: true }); },
  });
  assert.deepStrictEqual(res, { ok: false, skipped: true }, "an already-confirmed card is skipped");
  assert.strictEqual(reloadCalls, 0, "an already-confirmed card issues no fetch");

  // c. Queue to Inbox POSTs to the inbox endpoint and confirms as queued.
  const QUEUE_MD = cardMd({
    target_project: "wolfepack",
    target_alpha: "vela",
    work_size: "task",
    title: "Queue me",
    payload: { subject: "Queue me", body: "Later" },
  });
  const queueCalls = [];
  const queueFetch = async function (url, opts) {
    queueCalls.push({ url: url, opts: opts });
    return jsonRes(200, { ok: true, bridge: { id: "brg_queue002" } });
  };
  const queueMock = mockCardFromMarkdown(QUEUE_MD);
  res = await handleDispatchCardAction(queueMock.el, "queue", { fetchImpl: queueFetch });
  assert.strictEqual(res.ok, true, "queue succeeds");
  assert.strictEqual(res.status, "queued", "queue status");
  assert.strictEqual(res.bridgeId, "brg_queue002", "queue bridge id extracted");
  assert.strictEqual(queueCalls.length, 1, "exactly one POST for one queue action");
  assert.strictEqual(queueCalls[0].url, "/api/projects/wolfepack/bridge/inbox", "the queue route is /bridge/inbox");
  assert.strictEqual(queueCalls[0].opts.method, "POST", "the queue request is a POST");
  assert.strictEqual(queueMock.el._status.textContent, "Queued brg_queue002", "the status line names the queued bridge id");
  assert.strictEqual(queueMock.el._cls.has("is-confirmed"), true, "a queued card is confirmed");
  assert.strictEqual(queueMock.el._buttons.every(function (b) { return b.disabled === true; }), true, "queue disables the buttons");
  clearDispatchCardStates();
  const queueRerender = renderMarkdown(QUEUE_MD);
  assert.ok(queueRerender.indexOf("Queued brg_queue002") !== -1, "the queued state survives a reload");

  // d. Dismiss makes zero HTTP calls, marks the card and persists.
  const DISMISS_MD = cardMd({ target_project: "wolfepack", title: "Ignore me", work_size: "quick_fix" });
  let dismissCalls = 0;
  const dismissMock = mockCardFromMarkdown(DISMISS_MD);
  res = await handleDispatchCardAction(dismissMock.el, "dismiss", {
    fetchImpl: async function () { dismissCalls += 1; return jsonRes(200, {}); },
  });
  assert.deepStrictEqual(res, { ok: true, status: "dismissed" }, "dismiss reports its own status");
  assert.strictEqual(dismissCalls, 0, "dismiss issues zero HTTP calls");
  assert.strictEqual(dismissMock.el._cls.has("is-dismissed"), true, "dismiss adds is-dismissed");
  assert.strictEqual(dismissMock.el._status.textContent, "Dismissed", "the status line reads Dismissed");
  assert.strictEqual(dismissMock.el._buttons.every(function (b) { return b.disabled === true; }), true, "dismiss disables the buttons");
  clearDispatchCardStates();
  const dismissRerender = renderMarkdown(DISMISS_MD);
  assert.ok(dismissRerender.indexOf("dispatch-card is-dismissed") !== -1, "the dismissed class survives a reload");
  assert.ok(dismissRerender.indexOf(">Dismissed</span>") !== -1, "the dismissed pill survives a reload");
  assert.ok(dismissRerender.indexOf('data-dispatch-action="dispatch" disabled') !== -1, "a dismissed card reloads disabled");

  // e. Unknown actions and cards without a key are refused without touching the network.
  let strayCalls = 0;
  const strayFetch = async function () { strayCalls += 1; return jsonRes(200, {}); };
  const stray = mockCardFromMarkdown(cardMd({ target_project: "wolfepack", title: "Stray" }));
  assert.deepStrictEqual(await handleDispatchCardAction(stray.el, "explode", { fetchImpl: strayFetch }),
    { ok: false, skipped: true }, "an unknown action is skipped");
  assert.deepStrictEqual(await handleDispatchCardAction(null, "dispatch", { fetchImpl: strayFetch }),
    { ok: false, skipped: true }, "a missing card element is skipped");
  assert.deepStrictEqual(await handleDispatchCardAction({ getAttribute: function () { return null; } }, "dispatch", { fetchImpl: strayFetch }),
    { ok: false, skipped: true }, "a card without a key is skipped");
  assert.strictEqual(strayCalls, 0, "refused actions issue no fetch");
  const noProject = createMockCardEl({ "data-dispatch-card-key": "dc_noproj" });
  res = await handleDispatchCardAction(noProject, "dispatch", { fetchImpl: strayFetch });
  assert.strictEqual(res.ok, false, "a card with no target project fails");
  assert.strictEqual(res.error, "Missing target project", "the missing project is reported");
  assert.strictEqual(strayCalls, 0, "a missing target project issues no fetch");

  console.log("DISPATCH_CARD_ACTIONS_OK");
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
'''

_JS_DOUBLE_CLICK_AND_RETRY = r'''
const assert = require("assert");

(async function () {
  installMockLocalStorage();
  installMockDocument();
  clearDispatchCardStates();
  clearDispatchCardSnapshotCache();

  const MD = cardMd({
    target_project: "wolfepack",
    target_alpha: "torin",
    work_size: "epic",
    title: "Guard me",
    payload: { subject: "Guard me", body: "Body" },
  });

  // a. Strict synchronous double-click guard: one POST, one winner.
  const calls = [];
  let resolveFetch = null;
  const deferredFetch = function (url, opts) {
    calls.push({ url: url, opts: opts });
    return new Promise(function (resolve) { resolveFetch = resolve; });
  };
  const mock = mockCardFromMarkdown(MD);
  const p1 = handleDispatchCardAction(mock.el, "dispatch", { fetchImpl: deferredFetch });
  const p2 = handleDispatchCardAction(mock.el, "dispatch", { fetchImpl: deferredFetch });
  assert.strictEqual(calls.length, 1, "two rapid clicks issue exactly one POST");
  assert.strictEqual(mock.el._buttons.every(function (b) { return b.disabled === true; }), true,
    "buttons are disabled synchronously, before the fetch resolves");
  assert.strictEqual(mock.el.getAttribute("data-dispatch-inflight"), "1", "the in-flight marker is set synchronously");
  assert.strictEqual(mock.el._status.textContent, "Dispatching…", "the status line shows the in-flight copy");
  resolveFetch(jsonRes(202, { ok: true, bridge: { id: "brg_dbl003" } }));
  const r1 = await p1;
  const r2 = await p2;
  assert.deepStrictEqual(r1, { ok: true, status: "dispatched", bridgeId: "brg_dbl003" }, "the first click wins");
  assert.deepStrictEqual(r2, { ok: false, skipped: true }, "the second click is skipped");
  assert.strictEqual(calls.length, 1, "still exactly one POST after both settle");
  assert.strictEqual(mock.el.getAttribute("data-dispatch-inflight"), null, "the in-flight marker clears on success");
  assert.strictEqual(mock.el._status.textContent, "Dispatched brg_dbl003", "the winner's label stands");

  // b. A failed action restores the buttons and reports the server error.
  clearDispatchCardStates();
  const retryMock = mockCardFromMarkdown(cardMd({
    target_project: "wolfepack",
    title: "Retry me",
    work_size: "task",
    payload: { subject: "Retry me", body: "Body" },
  }));
  let attempts = 0;
  const retryFetch = async function () {
    attempts += 1;
    if (attempts === 1) return jsonRes(500, { error: "Bridge cooldown active" });
    return jsonRes(202, { ok: true, bridge: { id: "brg_retry004" } });
  };
  let res = await handleDispatchCardAction(retryMock.el, "dispatch", { fetchImpl: retryFetch });
  assert.strictEqual(res.ok, false, "the first attempt fails");
  assert.strictEqual(res.error, "Bridge cooldown active", "the server error message is surfaced");
  assert.strictEqual(retryMock.el._buttons.every(function (b) { return b.disabled === false; }), true,
    "a failed action re-enables every button for retry");
  assert.ok(retryMock.el._error.textContent.indexOf("Bridge cooldown active") !== -1,
    "the error line carries the server message");
  assert.strictEqual(retryMock.el._status.textContent, "", "the in-flight status line is cleared on failure");
  assert.strictEqual(retryMock.el.getAttribute("data-dispatch-inflight"), null, "the in-flight marker clears on failure");
  assert.strictEqual(retryMock.el._cls.has("is-confirmed"), false, "a failed action confirms nothing");
  assert.strictEqual(getDispatchCardState(retryMock.key), null, "a failed action persists no confirmed state");
  assert.strictEqual(localStorage.getItem(DISPATCH_CARD_STATE_PREFIX + retryMock.key), null,
    "a failed action writes nothing to localStorage");

  res = await handleDispatchCardAction(retryMock.el, "dispatch", { fetchImpl: retryFetch });
  assert.strictEqual(res.ok, true, "the retry succeeds");
  assert.strictEqual(res.bridgeId, "brg_retry004", "the retry extracts its own bridge id");
  assert.strictEqual(attempts, 2, "the retry issues a second POST");
  assert.strictEqual(retryMock.el._status.textContent, "Dispatched brg_retry004", "the retry transitions cleanly");
  assert.strictEqual(retryMock.el._cls.has("is-confirmed"), true, "the retry confirms the card");
  assert.ok(retryMock.el._error.textContent === "", "the retry clears the error line");
  assert.strictEqual(JSON.parse(localStorage.getItem(DISPATCH_CARD_STATE_PREFIX + retryMock.key)).bridgeId, "brg_retry004",
    "the retry persists its bridge id");

  // c. A network error restores the buttons just as cleanly.
  clearDispatchCardStates();
  const netMock = mockCardFromMarkdown(cardMd({
    target_project: "wolfepack",
    title: "Offline me",
    work_size: "task",
    payload: { subject: "Offline me", body: "Body" },
  }));
  let netAttempts = 0;
  const netFetch = function () {
    netAttempts += 1;
    if (netAttempts === 1) return Promise.reject(new Error("Offline"));
    return Promise.resolve(jsonRes(200, { ok: true, bridge: { id: "brg_net005" } }));
  };
  res = await handleDispatchCardAction(netMock.el, "queue", { fetchImpl: netFetch });
  assert.strictEqual(res.ok, false, "a network error fails the action");
  assert.strictEqual(res.error, "Offline", "the network error message is surfaced");
  assert.strictEqual(netMock.el._buttons.every(function (b) { return b.disabled === false; }), true,
    "a network error re-enables every button");
  assert.ok(netMock.el._error.textContent.indexOf("Offline") !== -1, "the error line carries the network message");
  assert.strictEqual(getDispatchCardState(netMock.key), null, "a network error persists no state");
  res = await handleDispatchCardAction(netMock.el, "queue", { fetchImpl: netFetch });
  assert.strictEqual(res.ok, true, "the queued retry succeeds");
  assert.strictEqual(res.status, "queued", "the queued retry reports queued");
  assert.strictEqual(res.bridgeId, "brg_net005", "the queued retry extracts its bridge id");
  assert.strictEqual(netMock.el._status.textContent, "Queued brg_net005", "the queued retry transitions cleanly");

  // d. An HTTP failure without a JSON body falls back to the status code.
  clearDispatchCardStates();
  const codeMock = mockCardFromMarkdown(cardMd({
    target_project: "wolfepack",
    title: "Code me",
    payload: { subject: "Code me", body: "Body" },
  }));
  res = await handleDispatchCardAction(codeMock.el, "dispatch", {
    fetchImpl: async function () { return { ok: false, status: 503, json: async function () { throw new Error("no body"); } }; },
  });
  assert.strictEqual(res.ok, false, "a bodyless failure fails the action");
  assert.strictEqual(res.error, "HTTP 503", "a bodyless failure reports the status code");
  assert.strictEqual(codeMock.el._buttons.every(function (b) { return b.disabled === false; }), true,
    "a bodyless failure still re-enables the buttons");

  // e. A missing fetch implementation fails loudly and recoverably.
  clearDispatchCardStates();
  const noFetchMock = mockCardFromMarkdown(cardMd({
    target_project: "wolfepack",
    title: "No fetch",
    payload: { subject: "No fetch", body: "Body" },
  }));
  const savedFetch = global.fetch;
  global.fetch = undefined;
  res = await handleDispatchCardAction(noFetchMock.el, "dispatch", {});
  if (savedFetch === undefined) delete global.fetch; else global.fetch = savedFetch;
  assert.strictEqual(res.ok, false, "an unavailable fetch fails the action");
  assert.strictEqual(res.error, "fetch is unavailable", "the unavailable fetch is reported");
  assert.strictEqual(noFetchMock.el._buttons.every(function (b) { return b.disabled === false; }), true,
    "an unavailable fetch still re-enables the buttons");

  console.log("DISPATCH_CARD_DOUBLE_CLICK_AND_RETRY_OK");
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
'''

_JS_LENGTH_GUARD_AND_400 = r'''
const assert = require("assert");

(async function () {
  installMockLocalStorage();
  installMockDocument();
  clearDispatchCardStates();
  clearDispatchCardSnapshotCache();

  // a. The client-side bridge guard constants.
  assert.strictEqual(DISPATCH_CARD_MAX_BODY_LEN, 4000, "the bridge body cap is 4000 chars");
  assert.ok(DISPATCH_CARD_TRUNCATION_SUFFIX.length > 0, "the truncation suffix is non-empty");
  assert.ok(DISPATCH_CARD_TRUNCATION_SUFFIX.indexOf("[truncated to 4000-char bridge limit]") !== -1,
    "the truncation suffix names the cap");

  // b. inspectDispatchCardBodyLength is pure and trims like bridge.py's .strip().
  assert.deepStrictEqual(
    inspectDispatchCardBodyLength("  abc  ", 4000),
    { length: 3, maxLen: 4000, overLimit: false, overflow: 0 },
    "inspection trims the body before measuring"
  );
  assert.strictEqual(inspectDispatchCardBodyLength(null).maxLen, 4000, "a missing cap falls back to 4000");
  assert.strictEqual(inspectDispatchCardBodyLength(undefined, 0).maxLen, 4000, "a zero cap falls back to 4000");
  assert.strictEqual(inspectDispatchCardBodyLength("x", -5).maxLen, 4000, "a negative cap falls back to 4000");
  assert.strictEqual(inspectDispatchCardBodyLength("x", 0.5).maxLen, 4000, "a sub-1 fractional cap falls back to 4000");
  assert.strictEqual(truncateDispatchCardBody("x", 0.5).maxLen, 4000, "truncate falls back on sub-1 fractional cap");
  assert.strictEqual(inspectDispatchCardBodyLength("x", 100.7).maxLen, 100, "a fractional cap floors");
  assert.strictEqual(inspectDispatchCardBodyLength("").length, 0, "the empty body measures 0");
  assert.strictEqual(inspectDispatchCardBodyLength("x".repeat(4000)).overLimit, false, "exactly 4000 is not over");
  assert.strictEqual(inspectDispatchCardBodyLength("x".repeat(4001)).overLimit, true, "4001 is over");
  assert.strictEqual(inspectDispatchCardBodyLength("x".repeat(4500)).overflow, 500, "4500 overflows by 500");

  // c. truncateDispatchCardBody: at/under the cap is verbatim; over keeps head + suffix.
  const under = truncateDispatchCardBody("  short  body  ", 4000);
  assert.deepStrictEqual(under, {
    body: "short  body", truncated: false, originalLength: 11, finalLength: 11, maxLen: 4000,
  }, "an under-cap body is returned trimmed and untouched");
  const exact = truncateDispatchCardBody("x".repeat(4000), 4000);
  assert.strictEqual(exact.truncated, false, "exactly 4000 chars is not truncated");
  assert.strictEqual(exact.body, "x".repeat(4000), "exactly 4000 chars survives verbatim");
  const over = truncateDispatchCardBody("x".repeat(4500), 4000);
  assert.strictEqual(over.truncated, true, "4500 chars is truncated");
  assert.strictEqual(over.originalLength, 4500, "the original length is reported");
  assert.strictEqual(over.maxLen, 4000, "the resolved cap is reported");
  assert.ok(over.finalLength <= 4000, "the final body fits the cap: " + over.finalLength);
  assert.strictEqual(over.finalLength, over.body.length, "the final length matches the body");
  assert.ok(over.body.endsWith(DISPATCH_CARD_TRUNCATION_SUFFIX), "the truncation notice is appended");
  assert.strictEqual(over.body.indexOf("x".repeat(100)), 0, "the head of the body survives");
  assert.strictEqual(over.body, over.body.trim(), "the trimmed body has no surrounding whitespace");
  // Degenerate cap: the suffix alone would not fit.
  const tiny = truncateDispatchCardBody("abcdefghij", 5);
  assert.strictEqual(tiny.truncated, true, "a cap below the suffix length still truncates");
  assert.ok(tiny.body.length <= 5, "the degenerate body respects the cap");
  assert.ok(tiny.body.length > 0, "the degenerate body is never empty");

  // Emoji code-point parity & surrogate-boundary safety (matching Python len()).
  const smiley = String.fromCodePoint(0x1F600);
  const emoji2100 = smiley.repeat(2100);
  assert.strictEqual(inspectDispatchCardBodyLength(emoji2100, 4000).length, 2100, "emoji count as 1 code point each");
  assert.strictEqual(inspectDispatchCardBodyLength(emoji2100, 4000).overLimit, false, "2100 emoji are under the 4000-char cap");
  assert.strictEqual(truncateDispatchCardBody(emoji2100, 4000).truncated, false, "2100 emoji are sent untruncated");
  const suffixCpLen = Array.from(DISPATCH_CARD_TRUNCATION_SUFFIX).length;
  const straddleEmoji = "x".repeat(4000 - suffixCpLen - 1) + smiley + "z".repeat(200);
  const emojiTrim = truncateDispatchCardBody(straddleEmoji, 4000);
  assert.strictEqual(emojiTrim.truncated, true, "over-limit emoji body truncates");
  assert.ok(emojiTrim.finalLength <= 4000, "trimmed emoji body respects 4000 code-point cap");
  assert.strictEqual(emojiTrim.finalLength, Array.from(emojiTrim.body).length, "finalLength matches code-point count");
  assert.strictEqual(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(emojiTrim.body), false,
    "truncation never leaves a lone UTF-16 surrogate");

  // d. Normal-length cards (3500 and exactly 4000 chars) render no warning at all.
  [3500, 4000].forEach(function (len) {
    const body = "z".repeat(len);
    const info = inspectDispatchCardBodyLength(body, DISPATCH_CARD_MAX_BODY_LEN);
    assert.strictEqual(info.overLimit, false, len + " chars is not over the cap");
    const html = renderMarkdown(cardMd({
      target_project: "wolfepack", target_alpha: "torin", work_size: "task",
      title: "Normal body",
      payload: { subject: "Normal body", body: body },
    }));
    assert.strictEqual(html.indexOf("dispatch-card-length-warn"), -1, len + " chars renders no warning callout");
    assert.strictEqual(html.indexOf("data-dispatch-body-over-limit"), -1, len + " chars sets no over-limit attribute");
    assert.strictEqual(html.indexOf("data-dispatch-body-len"), -1, len + " chars sets no length attribute");
  });

  // e. Normal-length actions POST the body verbatim with the unchanged shape.
  const NORMAL_CASES = [
    ["dispatch", 3500, "dispatched", "Dispatched brg_norm001"],
    ["queue", 4000, "queued", "Queued brg_norm001"],
  ];
  for (let ci = 0; ci < NORMAL_CASES.length; ci++) {
    clearDispatchCardStates();
    const action = NORMAL_CASES[ci][0];
    const len = NORMAL_CASES[ci][1];
    const wantStatus = NORMAL_CASES[ci][2];
    const wantLabel = NORMAL_CASES[ci][3];
    const body = "n".repeat(len);
    const sent = [];
    const okFetch = async function (url, opts) {
      sent.push(JSON.parse(opts.body));
      return jsonRes(202, { ok: true, bridge: { id: "brg_norm001" } });
    };
    const mock = mockCardFromMarkdown(cardMd({
      target_project: "wolfepack", target_alpha: "torin", work_size: "task",
      title: "Normal body",
      payload: { subject: "Normal body", body: body },
    }));
    const res = await handleDispatchCardAction(mock.el, action, { fetchImpl: okFetch });
    assert.deepStrictEqual(res, { ok: true, status: wantStatus, bridgeId: "brg_norm001" },
      action + " at " + len + " chars keeps the untruncated return shape");
    assert.strictEqual(sent.length, 1, "one POST for " + action + " at " + len + " chars");
    assert.strictEqual(sent[0].body, body, action + " at " + len + " chars POSTs the body verbatim");
    assert.strictEqual(sent[0].body.indexOf("[truncated"), -1, "no truncation notice for " + action);
    assert.strictEqual(mock.el._status.textContent, wantLabel, "the plain confirmed label stands for " + action);
  }

  // f. Over-limit card: warning attributes, callout copy and placement.
  const body4500 = "x".repeat(4500);
  const info4500 = inspectDispatchCardBodyLength(body4500, DISPATCH_CARD_MAX_BODY_LEN);
  assert.strictEqual(info4500.length, 4500, "the 4500-char body measures 4500");
  assert.strictEqual(info4500.overLimit, true, "4500 chars is over the cap");
  assert.strictEqual(info4500.overflow, 500, "the overflow is 500 chars");
  const longHtml = renderMarkdown(cardMd({
    target_project: "wolfepack", target_alpha: "torin", work_size: "task",
    title: "Long body",
    payload: { subject: "Long body", body: body4500 },
  }));
  assert.ok(longHtml.indexOf('class="dispatch-card-length-warn"') !== -1, "the warning callout renders");
  assert.ok(longHtml.indexOf('data-dispatch-length-warn="1"') !== -1, "the callout carries its marker attribute");
  assert.ok(longHtml.indexOf('data-dispatch-body-over-limit="1"') !== -1, "the root div flags the over-limit body");
  assert.ok(longHtml.indexOf('data-dispatch-body-len="4500"') !== -1, "the root div carries the measured length");
  assert.ok(longHtml.indexOf("4500/4000 chars") !== -1, "the callout reads 4500/4000 chars: " + longHtml);
  assert.ok(longHtml.indexOf("+500 over bridge limit") !== -1, "the callout reports the overflow");
  assert.ok(longHtml.indexOf('class="dispatch-card-length-warn-badge">Over 4000-char cap</span>') !== -1,
    "the callout badge names the cap");
  assert.ok(longHtml.indexOf("auto-trim to 4000 chars with a truncation notice") !== -1,
    "the callout promises the auto-trim");
  assert.ok(longHtml.indexOf("dispatch-card-length-warn") < longHtml.indexOf("dispatch-card-actions"),
    "the callout sits above the action buttons");
  assert.strictEqual(longHtml.indexOf("dispatch-card-invalid"), -1, "the over-limit card is still valid");

  // g. Over-limit queue: the POST is auto-trimmed and the status confirms it.
  clearDispatchCardStates();
  const queueCalls = [];
  const queueFetch = async function (url, opts) {
    queueCalls.push(opts);
    return jsonRes(200, { ok: true, bridge: { id: "brg_trim002" } });
  };
  const queueMock = mockCardFromMarkdown(cardMd({
    target_project: "wolfepack", target_alpha: "torin", work_size: "task",
    title: "Long body",
    payload: { subject: "Long body", body: body4500 },
  }));
  const queueRes = await handleDispatchCardAction(queueMock.el, "queue", { fetchImpl: queueFetch });
  assert.strictEqual(queueRes.ok, true, "the over-limit queue succeeds");
  assert.strictEqual(queueRes.truncated, true, "the response reports the trim");
  assert.strictEqual(queueRes.originalLength, 4500, "the response reports the original length");
  assert.ok(queueRes.sentLength <= DISPATCH_CARD_MAX_BODY_LEN, "the response reports the sent length: " + queueRes.sentLength);
  assert.strictEqual(queueCalls.length, 1, "one POST for the over-limit queue");
  const sentQueueBody = JSON.parse(queueCalls[0].body).body;
  assert.ok(sentQueueBody.length <= DISPATCH_CARD_MAX_BODY_LEN, "the POSTed body respects the cap: " + sentQueueBody.length);
  assert.strictEqual(queueRes.sentLength, sentQueueBody.length, "the reported sent length matches the POST");
  assert.ok(sentQueueBody.endsWith(DISPATCH_CARD_TRUNCATION_SUFFIX), "the POSTed body carries the truncation notice");
  assert.strictEqual(sentQueueBody.indexOf("x".repeat(200)), 0, "the head of the body survives the trim");
  assert.ok(queueMock.el._status.textContent.indexOf("Queued brg_trim002") === 0,
    "the status keeps the confirmed label: " + queueMock.el._status.textContent);
  assert.ok(queueMock.el._status.textContent.indexOf("trimmed from 4500 to " + queueRes.sentLength + " chars") !== -1,
    "the status confirms the trim: " + queueMock.el._status.textContent);
  assert.strictEqual(queueMock.el._cls.has("is-confirmed"), true, "the trimmed queue still confirms");
  assert.strictEqual(queueMock.el._buttons.every(function (b) { return b.disabled === true; }), true,
    "the trimmed queue disables the buttons");
  assert.strictEqual(queueMock.el.getAttribute("data-dispatch-inflight"), null, "the in-flight marker clears");

  // h. Over-limit dispatch: trimmed in-flight copy, then the trimmed confirmation.
  clearDispatchCardStates();
  const dispatchCalls = [];
  let resolveDispatch = null;
  const deferredFetch = function (url, opts) {
    dispatchCalls.push(opts);
    return new Promise(function (resolve) { resolveDispatch = resolve; });
  };
  const dispatchMock = mockCardFromMarkdown(cardMd({
    target_project: "wolfepack", target_alpha: "vela", work_size: "feature",
    title: "Long body",
    payload: { subject: "Long body", body: body4500 },
  }));
  const dispatchPromise = handleDispatchCardAction(dispatchMock.el, "dispatch", { fetchImpl: deferredFetch });
  assert.strictEqual(dispatchMock.el._status.textContent, "Dispatching (trimmed to 4000 chars)…",
    "the in-flight copy announces the trim");
  resolveDispatch(jsonRes(202, { ok: true, bridge: { id: "brg_trim003" } }));
  const dispatchRes = await dispatchPromise;
  assert.strictEqual(dispatchRes.ok, true, "the over-limit dispatch succeeds");
  assert.strictEqual(dispatchRes.truncated, true, "the dispatch response reports the trim");
  assert.strictEqual(dispatchRes.originalLength, 4500, "the dispatch reports the original length");
  const sentDispatchBody = JSON.parse(dispatchCalls[0].body).body;
  assert.ok(sentDispatchBody.length <= DISPATCH_CARD_MAX_BODY_LEN, "the dispatch POST respects the cap");
  assert.strictEqual(dispatchRes.sentLength, sentDispatchBody.length, "the dispatch sent length matches the POST");
  assert.ok(dispatchMock.el._status.textContent.indexOf("Dispatched brg_trim003") === 0,
    "the dispatch status keeps the confirmed label");
  assert.ok(dispatchMock.el._status.textContent.indexOf("trimmed from 4500 to " + dispatchRes.sentLength + " chars") !== -1,
    "the dispatch status confirms the trim");
  assert.strictEqual(dispatchMock.el._cls.has("is-confirmed"), true, "the trimmed dispatch confirms");

  // i. XSS: an over-limit hostile body stays inert in the warning and payload.
  const hostileBody = "<script>alert(9)</script>" + "y".repeat(4000) + '" onclick="alert(10)';
  const hostileInfo = inspectDispatchCardBodyLength(hostileBody, DISPATCH_CARD_MAX_BODY_LEN);
  assert.strictEqual(hostileInfo.overLimit, true, "the hostile body is over the cap");
  const hostileHtml = renderMarkdown(cardMd({
    target_project: "wolfepack", title: "Hostile", work_size: "task",
    payload: { subject: "Hostile", body: hostileBody },
  }));
  assert.ok(hostileHtml.indexOf("dispatch-card-length-warn") !== -1, "the hostile over-limit card warns");
  assert.ok(hostileHtml.indexOf('data-dispatch-body-over-limit="1"') !== -1, "the hostile card flags the over-limit body");
  assertNoLiveBreakout(hostileHtml, "over-limit hostile body");
  assert.ok(hostileHtml.indexOf("&lt;script&gt;alert(9)&lt;/script&gt;") !== -1, "the hostile body is entity-escaped");
  assert.strictEqual(hostileHtml.indexOf('" onclick="alert(10)'), -1, "the quote breakout stays escaped");
  const hostileTrim = truncateDispatchCardBody(hostileBody, DISPATCH_CARD_MAX_BODY_LEN);
  assert.strictEqual(hostileTrim.truncated, true, "the hostile body truncates");
  assert.ok(hostileTrim.body.length <= DISPATCH_CARD_MAX_BODY_LEN, "the hostile trim respects the cap");

  // j. HTTP 400 JSON error: exact inline message, clean recovery, retry succeeds.
  clearDispatchCardStates();
  const err400Mock = mockCardFromMarkdown(cardMd({
    target_project: "wolfepack", target_alpha: "torin", work_size: "task",
    title: "Rejected",
    payload: { subject: "Rejected", body: "Body" },
  }));
  let err400Attempts = 0;
  const err400Fetch = async function () {
    err400Attempts += 1;
    if (err400Attempts === 1) return jsonRes(400, { error: "body must be 4000 characters or fewer" });
    return jsonRes(202, { ok: true, bridge: { id: "brg_ok004" } });
  };
  let err400Res = await handleDispatchCardAction(err400Mock.el, "dispatch", { fetchImpl: err400Fetch });
  assert.strictEqual(err400Res.ok, false, "the 400 fails the action");
  assert.strictEqual(err400Res.error, "body must be 4000 characters or fewer", "the JSON error text is surfaced verbatim");
  assert.ok(err400Mock.el._error.textContent.indexOf("body must be 4000 characters or fewer") !== -1,
    "the inline error line carries the 400 reason");
  assert.strictEqual(err400Mock.el._buttons.every(function (b) { return b.disabled === false; }), true,
    "the 400 re-enables every button");
  assert.strictEqual(err400Mock.el.getAttribute("data-dispatch-inflight"), null, "the 400 clears the in-flight marker");
  assert.strictEqual(err400Mock.el._status.textContent, "", "the 400 clears the in-flight status copy");
  assert.strictEqual(err400Mock.el._cls.has("is-confirmed"), false, "the 400 confirms nothing");
  assert.strictEqual(getDispatchCardState(err400Mock.key), null, "the 400 persists no state");
  assert.strictEqual(localStorage.getItem(DISPATCH_CARD_STATE_PREFIX + err400Mock.key), null,
    "the 400 writes nothing to localStorage");
  err400Res = await handleDispatchCardAction(err400Mock.el, "dispatch", { fetchImpl: err400Fetch });
  assert.strictEqual(err400Res.ok, true, "the retry after the 400 succeeds");
  assert.strictEqual(err400Res.bridgeId, "brg_ok004", "the retry extracts its bridge id");
  assert.strictEqual(err400Attempts, 2, "the retry issues a second POST");
  assert.strictEqual(err400Mock.el._error.textContent, "", "the retry clears the inline error");

  // k. HTTP 400 plain-text error (with single-read Response semantics): trimmed text surfaces inline.
  clearDispatchCardStates();
  const text400Mock = mockCardFromMarkdown(cardMd({
    target_project: "wolfepack", title: "Text rejected", work_size: "task",
    payload: { subject: "Text rejected", body: "Body" },
  }));
  let textAttempts = 0;
  const text400Fetch = async function () {
    textAttempts += 1;
    if (textAttempts === 1) {
      let bodyUsed = false;
      return {
        ok: false, status: 400,
        json: async function () {
          if (bodyUsed) throw new TypeError("body stream already read");
          bodyUsed = true;
          throw new SyntaxError("not json");
        },
        text: async function () {
          if (bodyUsed) throw new TypeError("body stream already read");
          bodyUsed = true;
          return "   body must be 4000 characters or fewer   ";
        },
      };
    }
    return jsonRes(202, { ok: true, bridge: { id: "brg_ok005" } });
  };
  let textRes = await handleDispatchCardAction(text400Mock.el, "queue", { fetchImpl: text400Fetch });
  assert.strictEqual(textRes.ok, false, "the plain-text 400 fails the action");
  assert.strictEqual(textRes.error, "body must be 4000 characters or fewer", "the plain-text reason is trimmed and surfaced");
  assert.ok(text400Mock.el._error.textContent.indexOf("body must be 4000 characters or fewer") !== -1,
    "the plain-text reason renders inline");
  assert.strictEqual(text400Mock.el._buttons.every(function (b) { return b.disabled === false; }), true,
    "the plain-text 400 re-enables the buttons");
  assert.strictEqual(text400Mock.el.getAttribute("data-dispatch-inflight"), null, "the plain-text 400 clears the marker");
  textRes = await handleDispatchCardAction(text400Mock.el, "queue", { fetchImpl: text400Fetch });
  assert.strictEqual(textRes.ok, true, "the retry after the plain-text 400 succeeds");
  assert.strictEqual(textRes.bridgeId, "brg_ok005", "the plain-text retry extracts its bridge id");

  // l. A bodyless 400 (no JSON, no text()) falls back to the status code.
  clearDispatchCardStates();
  const bare400Mock = mockCardFromMarkdown(cardMd({
    target_project: "wolfepack", title: "Bare 400", work_size: "task",
    payload: { subject: "Bare 400", body: "Body" },
  }));
  const bareRes = await handleDispatchCardAction(bare400Mock.el, "dispatch", {
    fetchImpl: async function () { return { ok: false, status: 400, json: async function () { throw new Error("no body"); } }; },
  });
  assert.strictEqual(bareRes.ok, false, "a bodyless 400 fails the action");
  assert.strictEqual(bareRes.error, "HTTP 400", "a bodyless 400 reports the status code");
  assert.ok(bare400Mock.el._error.textContent.indexOf("HTTP 400") !== -1, "the status code renders inline");
  assert.strictEqual(bare400Mock.el._buttons.every(function (b) { return b.disabled === false; }), true,
    "the bodyless 400 re-enables the buttons");

  console.log("DISPATCH_CARD_LENGTH_GUARD_AND_400_OK");
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
'''


# ---------------------------------------------------------------------------
# 1. Static CSS / JS / hygiene invariants (index.html)
# ---------------------------------------------------------------------------


class TestDispatchCardStaticInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")

    def test_file_hygiene(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        own = pathlib.Path(__file__).read_bytes()
        self.assertFalse(own.startswith(b"\xef\xbb\xbf"), "this test file must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", own, "this test file must use LF line endings")

    def test_dispatch_card_css_selectors(self) -> None:
        for frag in (
            ".dispatch-card {",
            ".dispatch-card-head {",
            ".dispatch-card-head-left,",
            ".dispatch-card-size {",
            ".dispatch-card-target {",
            ".dispatch-card-target-project {",
            ".dispatch-card-target-alpha {",
            ".dispatch-card-metric {",
            ".dispatch-card-state-pill {",
            ".dispatch-card-body {",
            ".dispatch-card-prompt {",
            ".dispatch-card-title {",
            ".dispatch-card-summary {",
            ".dispatch-card-rec {",
            ".dispatch-card-rec-badge {",
            ".dispatch-card-rec-action {",
            ".dispatch-card-rec-text {",
            ".dispatch-card-den-strip {",
            ".dispatch-card-den-chip {",
            ".dispatch-card-den-dot {",
            ".dispatch-card-den-dot-running {",
            ".dispatch-card-den-dot-idle {",
            ".dispatch-card-den-dot-offline {",
            ".dispatch-card-actions {",
            ".dispatch-card-btn {",
            ".dispatch-card-btn:disabled {",
            ".dispatch-card-btn-dispatch {",
            ".dispatch-card-btn-queue {",
            ".dispatch-card-btn-dismiss {",
            ".dispatch-card-btn.is-recommended {",
            ".dispatch-card-btn-rec {",
            ".dispatch-card-status {",
            ".dispatch-card-error {",
            ".dispatch-card-length-warn {",
            ".dispatch-card-length-warn-badge {",
            ".dispatch-card-length-warn-text {",
            ".dispatch-card-error:not(:empty) {",
            ".dispatch-card.is-confirmed {",
            ".dispatch-card.is-confirmed .dispatch-card-actions {",
            ".dispatch-card.is-dismissed {",
            ".dispatch-card.is-dismissed .dispatch-card-body {",
            ".dispatch-card.is-dismissed .dispatch-card-state-pill {",
            ".dispatch-card-stream-head {",
            ".dispatch-card-pulse {",
            ".dispatch-card-stream-text {",
            ".dispatch-card-raw {",
            ".dispatch-card-raw code {",
            ".dispatch-card-invalid {",
            ".dispatch-card-invalid-head {",
            ".dispatch-card-badge-invalid {",
            ".dispatch-card-invalid-note {",
        ):
            self.assertIn(frag, self.html, "missing CSS rule: %s" % frag)

    def test_dark_obsidian_amber_tokens(self) -> None:
        # The card itself is the dark obsidian panel with an amber hairline.
        self.assertIn("background: linear-gradient(180deg, #1b1613 0%, #231d19 100%);", self.html)
        self.assertIn("border: 1px solid rgba(232, 156, 82, 0.32);", self.html)
        # Amber accents on the prompt, size badge, target alpha and rec badge.
        self.assertIn("color: #f0c48e;", self.html)
        self.assertIn("color: #f6c48a;", self.html)
        self.assertIn("background: #e89c52;", self.html)
        # The running / idle / offline Den dots.
        self.assertIn(".dispatch-card-den-dot-running { background: #7cc98d;", self.html)
        self.assertIn(".dispatch-card-den-dot-idle { background: #e8b85c; }", self.html)
        self.assertIn(".dispatch-card-den-dot-offline { background: #6b6259; }", self.html)

    def test_light_theme_overrides(self) -> None:
        for frag in (
            ':root[data-theme="light"] .dispatch-card,',
            "body.theme-light .dispatch-card,",
            "body.light .dispatch-card {",
            ':root[data-theme="light"] .dispatch-card-head,',
            "body.light .dispatch-card-head {",
            ':root[data-theme="light"] .dispatch-card-size,',
            ':root[data-theme="light"] .dispatch-card-prompt,',
            ':root[data-theme="light"] .dispatch-card-rec,',
            ':root[data-theme="light"] .dispatch-card-den-strip,',
            ':root[data-theme="light"] .dispatch-card-den-chip,',
            ':root[data-theme="light"] .dispatch-card-btn,',
            "body.theme-light .dispatch-card-btn,",
            "body.light .dispatch-card-btn {",
            ':root[data-theme="light"] .dispatch-card-btn-dispatch,',
            ':root[data-theme="light"] .dispatch-card-btn-queue,',
            ':root[data-theme="light"] .dispatch-card-btn-dismiss,',
            ':root[data-theme="light"] .dispatch-card-status,',
            ':root[data-theme="light"] .dispatch-card-error,',
            ':root[data-theme="light"] .dispatch-card-length-warn,',
            "body.theme-light .dispatch-card-length-warn-badge,",
            "body.light .dispatch-card-length-warn-text {",
            ':root[data-theme="light"] .dispatch-card-error:not(:empty),',
            "body.light .dispatch-card-error:not(:empty) {",
            ':root[data-theme="light"] .dispatch-card-invalid,',
            ':root[data-theme="light"] .dispatch-card-badge-invalid,',
        ):
            self.assertIn(frag, self.html, "missing light-theme override: %s" % frag)
        # Every light block must be anchored on all three theme markers somewhere
        # in the wp-p64 CSS section.
        section = self.html[self.html.index("/* Interactive Dispatch/Queue Action Cards (wp-p64) */"):]
        section = section[: section.index(".md-mention {")]
        self.assertIn(':root[data-theme="light"]', section)
        self.assertIn("body.theme-light", section)
        self.assertIn("body.light", section)

    def test_marker_comments_and_browser_wiring(self) -> None:
        self.assertIn(_MARKER_HELPERS, self.html)
        self.assertIn(_MARKER_HELPERS_END, self.html)
        self.assertIn(_MARKER_WIRING, self.html)
        # Helpers precede the end marker, which precedes renderMarkdown and the wiring.
        helpers_at = self.html.index(_MARKER_HELPERS)
        helpers_end_at = self.html.index(_MARKER_HELPERS_END)
        wiring_at = self.html.index(_MARKER_WIRING)
        self.assertLess(helpers_at, helpers_end_at)
        self.assertLess(helpers_end_at, wiring_at)
        # Browser wiring: delegated clicks, the observer and the initial hydrate.
        self.assertIn('t.closest("[data-dispatch-action]")', self.html)
        self.assertIn('btn.closest(".dispatch-card")', self.html)
        self.assertIn("handleDispatchCardAction(card, action)", self.html)
        self.assertIn("new MutationObserver(", self.html)
        self.assertIn("hydrateDispatchActionCards(node.parentNode || document);", self.html)
        self.assertIn("hydrateDispatchActionCards(document);", self.html)
        self.assertIn("childList: true, subtree: true", self.html)
        # The click handler only accepts the three known actions.
        self.assertIn(
            'if (action !== "dispatch" && action !== "queue" && action !== "dismiss") return;',
            self.html,
        )

    def test_core_js_invariants(self) -> None:
        self.assertIn('const DISPATCH_CARD_SNAPSHOT_TTL_MS = 10000;', self.html)
        self.assertIn('const DISPATCH_CARD_STATE_PREFIX = "wd_dispatch_card_state_v1:";', self.html)
        self.assertIn("const DISPATCH_CARD_DEFAULT_MAX_SEATS = 15;", self.html)
        self.assertIn("const DISPATCH_CARD_DEFAULT_BASALT_CAP = 4;", self.html)
        self.assertIn("const DISPATCH_CARD_MAX_BODY_LEN = 4000;", self.html)
        self.assertIn('const DISPATCH_CARD_WORK_SIZES = ["quick_fix", "task", "feature", "epic", "initiative"];', self.html)
        # The strict synchronous double-click guard is claimed before any await.
        self.assertIn("dispatchCardInFlight.add(cardKey);", self.html)
        self.assertIn('cardEl.setAttribute("data-dispatch-inflight", "1");', self.html)
        # The two bridge routes and the persisted-state localStorage prefix.
        self.assertIn('+ (action === "dispatch" ? "/bridge/dispatch" : "/bridge/inbox");', self.html)
        self.assertIn('"Content-Type": "application/json"', self.html)
        self.assertIn('"/api/projects/" + encodeURIComponent(targetProject)', self.html)
        # Confirmed / dismissed rendering and the fallback copy.
        self.assertIn("is-confirmed", self.html)
        self.assertIn("is-dismissed", self.html)
        self.assertIn("Den capacity unavailable", self.html)
        self.assertIn("Preparing dispatch card…", self.html)
        # The card renders from the fence inside renderMarkdown.
        self.assertIn("if (isDispatchCardFenceLang(fenceLang)) {", self.html)
        self.assertIn("buildDispatchCardHtml({", self.html)
        # Nothing in the wp-p64 helper block may reach the network on load.
        helpers = self.html[
            self.html.index(_MARKER_HELPERS):self.html.index(_MARKER_HELPERS_END)
        ]
        self.assertNotIn("XMLHttpRequest", helpers)
        self.assertNotIn("WebSocket", helpers)


# ---------------------------------------------------------------------------
# 2. node --check over every inline <script> block
# ---------------------------------------------------------------------------


class TestDispatchCardNodeCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_node_check_on_all_inline_scripts(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        joined = _extract_inline_js(self.html)
        self.assertTrue(joined.strip(), "no inline <script> blocks found in index.html")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            js_path = pathlib.Path(tmpdir) / "index_inline_wp_p64.js"
            js_path.write_text(joined, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=120,
            )
        self.assertEqual(proc.returncode, 0, "node --check failed:\n" + proc.stderr)


# ---------------------------------------------------------------------------
# 3. Node-executed JS units over the extracted dispatch-card code
# ---------------------------------------------------------------------------


class TestDispatchCardNodeExecution(unittest.TestCase):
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
            _MARKER_WIRING,
        ):
            if marker not in cls.html:
                raise AssertionError("index.html no longer contains %r" % marker)
        # a. The copy icon constant (single line).
        copy_start = cls.html.index("const COPY_ICON_SVG =")
        copy_end = cls.html.index("\n", copy_start)
        cls.copy_icon_src = cls.html[copy_start:copy_end]
        # b. esc() + toText() up to (not including) the ANSI stripper.
        esc_start = cls.html.index("function esc(str) {")
        ansi_start = cls.html.index("const ANSI_ESCAPE_RE", esc_start)
        cls.helper_src = cls.html[esc_start:ansi_start]
        # c. The highlighter block: _HL_KEYWORDS .. formatInline (stops before
        #    the window._onChatImgError DOM wiring).
        hl_start = cls.html.index("const _HL_KEYWORDS = new Set([")
        hl_end = cls.html.index("window._onChatImgError = function", hl_start)
        cls.highlight_src = cls.html[hl_start:hl_end]
        # d. splitTableRow .. the wp-z20 browser wiring marker: the whole
        #    report-card block, the dispatch-card helpers and renderMarkdown.
        #    Both browser-wiring blocks (which need the live DOM) come after it.
        card_start = cls.html.index("function splitTableRow(")
        card_end = cls.html.index(_MARKER_REPORT_WIRING, card_start)
        cls.card_src = cls.html[card_start:card_end]
        assert "function renderMarkdown(text) {" in cls.card_src, (
            "the extracted block must include renderMarkdown()"
        )
        assert _MARKER_HELPERS_END in cls.card_src, (
            "the extracted block must include the wp-p64 helper end marker"
        )
        # Concatenation order matters: consts must initialise before use.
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
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=90,
            )
        self.assertEqual(
            proc.returncode, 0,
            "JS unit test failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout)

    def test_scale_accurate_copy_for_all_work_sizes(self) -> None:
        self._run_js_block(
            _JS_SCALE_COPY, "DISPATCH_CARD_SCALE_COPY_OK",
            "run_dispatch_card_scale_copy.js",
        )

    def test_fences_streaming_and_malformed_json(self) -> None:
        self._run_js_block(
            _JS_FENCES_AND_STREAM, "DISPATCH_CARD_FENCES_AND_STREAM_OK",
            "run_dispatch_card_fences.js",
        )

    def test_xss_escaping_audit(self) -> None:
        self._run_js_block(
            _JS_XSS_AUDIT, "DISPATCH_CARD_XSS_AUDIT_OK",
            "run_dispatch_card_xss.js",
        )

    def test_recommendation_highlighting_and_pills(self) -> None:
        self._run_js_block(
            _JS_RECOMMENDATION_AND_PILLS, "DISPATCH_CARD_RECOMMENDATION_AND_PILLS_OK",
            "run_dispatch_card_rec.js",
        )

    def test_den_size_strip_snapshot_coalescing_and_fallback(self) -> None:
        self._run_js_block(
            _JS_DEN_STRIP, "DISPATCH_CARD_DEN_STRIP_OK",
            "run_dispatch_card_den_strip.js",
        )

    def test_one_click_actions_and_persistence(self) -> None:
        self._run_js_block(
            _JS_ACTIONS, "DISPATCH_CARD_ACTIONS_OK",
            "run_dispatch_card_actions.js",
        )

    def test_double_click_guard_and_error_recovery(self) -> None:
        self._run_js_block(
            _JS_DOUBLE_CLICK_AND_RETRY, "DISPATCH_CARD_DOUBLE_CLICK_AND_RETRY_OK",
            "run_dispatch_card_double_click.js",
        )

    def test_body_length_guard_truncation_and_400_recovery(self) -> None:
        self._run_js_block(
            _JS_LENGTH_GUARD_AND_400, "DISPATCH_CARD_LENGTH_GUARD_AND_400_OK",
            "run_dispatch_card_length_guard.js",
        )


if __name__ == "__main__":
    unittest.main()
