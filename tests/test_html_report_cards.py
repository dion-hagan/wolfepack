#!/usr/bin/env python3
"""Hermetic tests for the Inline HTML Report Cards (Bead wp-z20).

Fenced html / htm / svg blocks in chat and council renders become sandboxed
"report cards" in packages/wolfeden/index.html: a Preview | HTML segmented
toggle, an Expand modal, a Copy button, ResizeObserver auto-height and
WolfeDen dark/light theme sync.

Covers:
1. Static invariants in index.html: file hygiene (no BOM, LF); the
   #htmlReportModal* DOM ids and el registry; every sandbox= attribute and
   setAttribute("sandbox", ...) call granting exactly allow-scripts (never
   allow-same-origin / allow-top-navigation[-by-user-activation] /
   allow-popups / allow-forms); the report-card, modal and light-theme CSS;
   the Escape-key ordering (image lightbox first, report modal right after);
   and the core JS invariants (HTML_REPORT_CSP default-deny constant, the
   height-clamp constants, ResizeObserver, MutationObserver theme sync, the
   message listener and the ev.source === contentWindow validation).
2. ``node --check`` over every inline <script> block.
3. Live Node.js execution of the code extracted verbatim from index.html
   (COPY_ICON_SVG, esc/toText, the highlighter block and the whole report
   card + renderMarkdown block): unclosed streaming fences never mount an
   iframe and disable Preview; closed rich html/HTML/htm/svg fences
   auto-preview with the full control set and one strictly sandboxed
   srcdoc iframe; tiny snippets stay in HTML view; non-html fences keep the
   plain code wrap; manual Preview|HTML preferences survive re-renders;
   the srcdoc CSP injection for fragments, full documents and raw SVG;
   the XSS breakout audit (exactly one iframe, entity-escaped srcdoc,
   unescaping recovers the wrapped document with its CSP meta);
   handleHtmlReportMessage source/cardId/height validation and clamping
   against a mock document; and dark/light theme token sync plus the
   in-iframe resize/theme bridge.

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


# Sandbox tokens that would let framed content touch the parent page,
# navigate the top frame, open windows or submit forms. A report-card iframe
# must grant exactly "allow-scripts".
_FORBIDDEN_SANDBOX_TOKENS = (
    "allow-same-origin",
    "allow-top-navigation-by-user-activation",
    "allow-top-navigation",
    "allow-popups",
    "allow-forms",
)


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


# ---------------------------------------------------------------------------
# Node.js harness assertion blocks (appended to the extracted helpers)
# ---------------------------------------------------------------------------

_JS_STREAM_SAFETY = r'''
const assert = require("assert");

// Every rendered iframe tag in the output must be strictly sandboxed.
function sandboxedIframeCount(html, label) {
  const re = /<iframe\b[^>]*>/g;
  let m;
  let n = 0;
  while ((m = re.exec(html)) !== null) {
    n += 1;
    const sm = m[0].match(/sandbox="([^"]*)"/);
    assert.ok(sm, label + ": iframe must carry a sandbox attribute: " + m[0]);
    assert.strictEqual(sm[1], "allow-scripts", label + ": sandbox must be exactly allow-scripts: " + m[0]);
  }
  return n;
}

// a. Unclosed streaming html fence: raw HTML view, zero iframe, Preview off.
let md = "```html\n<style>body{color:red}</style><div class=\"card\">Hello ";
let html = renderMarkdown(md);
assert.ok(html.indexOf("html-report-card") !== -1, "streaming html fence must render a report card: " + html);
assert.ok(html.indexOf("mode-html") !== -1, "streaming must stay in the raw HTML view");
assert.strictEqual(html.split("<iframe").length - 1, 0, "streaming card must contain no iframe at all: " + html);
assert.strictEqual(sandboxedIframeCount(html, "streaming html"), 0, "streaming html iframe count");
assert.ok(html.indexOf("Streaming") !== -1, "streaming indicator must show");
assert.ok(html.indexOf("html-report-streaming-pill") !== -1, "streaming pill markup must show");
assert.ok(html.indexOf('data-report-mode="preview" disabled') !== -1, "Preview button must be disabled while streaming");
assert.ok(html.indexOf('data-report-mode="html"') !== -1, "HTML toggle stays available while streaming");
assert.ok(html.indexOf("<pre><code>") !== -1, "code pane must be present while streaming");

// b. Unclosed streaming svg fence: same treatment, zero iframe.
md = "```svg\n<svg viewBox=\"0 0 100 100\"><circle ";
html = renderMarkdown(md);
assert.ok(html.indexOf("html-report-card") !== -1, "streaming svg fence must render a report card");
assert.ok(html.indexOf("mode-html") !== -1, "streaming svg must stay in the raw HTML view");
assert.strictEqual(html.split("<iframe").length - 1, 0, "streaming svg card must contain no iframe");
assert.strictEqual(sandboxedIframeCount(html, "streaming svg"), 0, "streaming svg iframe count");
assert.ok(html.indexOf("Streaming") !== -1, "streaming indicator must show for svg");

// c. Closed rich fences auto-preview with the full control set.
const RICH_HTML = '<section class="rep"><style>.rep{padding:12px}</style><h1>Quarterly Report</h1><p>Body copy.</p></section>';
const RICH_HTM = '<section class="rep"><style>.rep{margin:0}</style><p>Hi</p></section>';
const RICH_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 40"><rect width="100" height="40" fill="#333"/></svg>';
const closedCases = [
  ["html", RICH_HTML],
  ["HTML", RICH_HTML],
  ["htm", RICH_HTM],
  ["svg", RICH_SVG],
];
closedCases.forEach(function (pair) {
  const lang = pair[0];
  const label = "closed " + lang + " fence";
  md = "```" + lang + "\n" + pair[1] + "\n```";
  html = renderMarkdown(md);
  assert.ok(html.indexOf("html-report-card") !== -1, label + ": report card");
  assert.ok(html.indexOf("mode-preview") !== -1, label + ": must auto-switch to preview");
  assert.ok(html.indexOf('data-report-mode="preview"') !== -1, label + ": preview toggle");
  assert.ok(html.indexOf('data-report-mode="html"') !== -1, label + ": html toggle");
  assert.ok(html.indexOf('data-report-expand="1"') !== -1, label + ": expand button");
  assert.ok(html.indexOf('data-copy-code="1"') !== -1, label + ": copy button");
  assert.strictEqual(sandboxedIframeCount(html, label), 1, label + ": exactly one iframe");
  assert.ok(html.indexOf('srcdoc="') !== -1, label + ": iframe must carry srcdoc");
  assert.ok(html.indexOf("<pre><code>") !== -1, label + ": code pane retained for lossless copy/html view");
  assert.ok(html.indexOf("Streaming") === -1, label + ": no streaming pill once closed");
});

// d. Tiny one-line snippets stay in HTML view with no mounted iframe.
assert.strictEqual(isRichHtmlReportContent("<div>foo</div>", "html"), false, "tiny div snippet is not rich");
assert.strictEqual(isRichHtmlReportContent("<span>hi</span>", "html"), false, "tiny span snippet is not rich");
assert.strictEqual(isRichHtmlReportContent("", "html"), false, "empty content is not rich");
assert.strictEqual(isRichHtmlReportContent(null, "html"), false, "null content is not rich");
md = "```html\n<div>foo</div>\n```";
html = renderMarkdown(md);
assert.ok(html.indexOf("mode-html") !== -1, "tiny snippet must default to the HTML view");
assert.strictEqual(html.split("<iframe").length - 1, 0, "tiny snippet must not mount an iframe initially");
assert.ok(html.indexOf('data-report-mode="preview"') !== -1, "preview toggle stays available for a manual switch");

// e. Non-HTML fences keep rendering as plain code wraps.
[["python", "print('hello')"], ["js", "const x = 1;"], ["json", '{"a": 1}'], ["bash", "echo hi"]].forEach(function (pair) {
  const label = "fence " + pair[0];
  md = "```" + pair[0] + "\n" + pair[1] + "\n```";
  html = renderMarkdown(md);
  assert.ok(html.indexOf('class="code-wrap"') !== -1, label + ": plain code wrap");
  assert.ok(html.indexOf("html-report-card") === -1, label + ": no report card");
  assert.strictEqual(html.split("<iframe").length - 1, 0, label + ": no iframe");
});

console.log("HTML_REPORT_STREAM_SAFETY_OK");
'''

_JS_MODE_PREF = r'''
const assert = require("assert");

// a. A rich closed fence defaults to preview; a manual HTML toggle sticks.
const md = '```html\n<section class="rep"><style>.rep{padding:12px}</style><h1>Report</h1><p>Body copy.</p></section>\n```';
let html = renderMarkdown(md);
assert.ok(html.indexOf("mode-preview") !== -1, "rich fence must default to preview: " + html);
const keyM = html.match(/data-report-key="([^"]+)"/);
assert.ok(keyM, "card must carry a data-report-key");
const cardKey = keyM[1];
assert.ok(cardKey.indexOf("hr") === 0, "report card keys are hr-prefixed: " + cardKey);

// The browser click handler stores the user's choice under the card key.
htmlReportModePrefs.set(cardKey, "html");

// Simulate a streaming/council re-render of the same message text.
const html2 = renderMarkdown(md);
assert.ok(html2.indexOf('data-report-key="' + cardKey + '"') !== -1, "the same card key must survive re-render");
assert.ok(html2.indexOf("mode-html") !== -1, "manual HTML preference must survive re-render");
assert.ok(html2.indexOf("mode-preview") === -1, "card must not snap back to preview");
assert.ok(html2.indexOf("<iframe") === -1, "mode-html card must not mount an iframe");
assert.ok(html2.indexOf('data-report-mode="html"') !== -1, "HTML toggle present after re-render");

// b. Reverse direction: a tiny snippet defaults to HTML; a manual preview sticks.
const tiny = "```html\n<div>foo</div>\n```";
const htmlT1 = renderMarkdown(tiny);
assert.ok(htmlT1.indexOf("mode-html") !== -1, "tiny snippet defaults to the HTML view");
assert.ok(htmlT1.indexOf("<iframe") === -1, "tiny snippet has no iframe initially");
const tinyKeyM = htmlT1.match(/data-report-key="([^"]+)"/);
assert.ok(tinyKeyM, "tiny card must carry a data-report-key");
const tinyKey = tinyKeyM[1];
assert.notStrictEqual(tinyKey, cardKey, "distinct cards get distinct keys");

htmlReportModePrefs.set(tinyKey, "preview");
const htmlT2 = renderMarkdown(tiny);
assert.ok(htmlT2.indexOf("mode-preview") !== -1, "manual preview must survive re-render for a tiny snippet");
assert.ok(htmlT2.indexOf("<iframe") !== -1, "preview mode mounts the iframe");
assert.ok(htmlT2.indexOf('sandbox="allow-scripts"') !== -1, "mounted iframe is sandboxed");

// c. Keys are deterministic per (lang, code, occurrence).
assert.strictEqual(_hashHtmlReportKey("html", "<p>a</p>", 0), _hashHtmlReportKey("html", "<p>a</p>", 0), "same input hashes the same");
assert.notStrictEqual(_hashHtmlReportKey("html", "<p>a</p>", 0), _hashHtmlReportKey("html", "<p>b</p>", 0), "different code hashes differently");
assert.notStrictEqual(_hashHtmlReportKey("html", "<p>a</p>", 0), _hashHtmlReportKey("svg", "<p>a</p>", 0), "different lang hashes differently");
assert.notStrictEqual(_hashHtmlReportKey("html", "<p>a</p>", 0), _hashHtmlReportKey("html", "<p>a</p>", 1), "different occurrence hashes differently");

console.log("HTML_REPORT_MODE_PREF_OK");
'''

_JS_SRCDOC_CSP = r'''
const assert = require("assert");

const CSP_CONTENT = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; font-src data:;";
const CSP_META = '<meta http-equiv="Content-Security-Policy" content="' + CSP_CONTENT + '">';

// a. HTML fragment gets wrapped with charset + CSP + theme CSS + bridge.
let srcdoc = buildHtmlReportSrcdoc('<div style="padding:12px">Hi</div>', "html", { cardId: "c1", theme: "dark" });
assert.ok(srcdoc.indexOf("<!DOCTYPE html>") === 0, "fragment srcdoc is a full wrapped document: " + srcdoc.slice(0, 80));
assert.ok(srcdoc.indexOf(CSP_META) !== -1, "fragment srcdoc must inject the CSP meta");
assert.ok(srcdoc.indexOf('<div style="padding:12px">Hi</div>') !== -1, "fragment content preserved verbatim");
assert.ok(srcdoc.indexOf("wd-html-report-resize") !== -1, "fragment srcdoc carries the resize bridge");

// b. Full document gets head resources injected and the bridge before </body>.
srcdoc = buildHtmlReportSrcdoc("<!DOCTYPE html><html><head><title>T</title></head><body><h1>Hi</h1></body></html>", "html", { cardId: "c2", theme: "light" });
assert.ok(srcdoc.indexOf(CSP_META) !== -1, "full-document srcdoc must inject the CSP meta");
assert.ok(srcdoc.indexOf("<title>T</title>") !== -1, "full-document head content preserved");
assert.ok(srcdoc.indexOf("<h1>Hi</h1>") !== -1, "full-document body content preserved");
assert.ok(srcdoc.indexOf("wd-html-report-resize") !== -1, "full-document srcdoc carries the bridge");
assert.ok(srcdoc.indexOf(CSP_META) < srcdoc.indexOf("</head>"), "CSP meta must sit inside <head>");

// b2. Commented <!-- <head> --> before the real <head> must NOT trap the CSP meta inside the comment.
srcdoc = buildHtmlReportSrcdoc("<!DOCTYPE html><html><!-- <head> --><head><title>Real</title></head><body><h1>OK</h1></BODY></html>", "html", { cardId: "c2b", theme: "dark" });
assert.ok(srcdoc.indexOf(CSP_META) > srcdoc.indexOf("-->"), "CSP meta must be injected after the real <head>, not inside the comment");
assert.ok(srcdoc.indexOf(CSP_META) < srcdoc.indexOf("</head>"), "CSP meta must sit inside the real <head>");
assert.ok(srcdoc.indexOf("wd-html-report-resize") < srcdoc.indexOf("</BODY>"), "bridge must sit before uppercase </BODY>");

// c. Raw SVG is wrapped in the svg host/stage with the same CSP.
srcdoc = buildHtmlReportSrcdoc('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 40"><rect width="100" height="40"/></svg>', "svg", { cardId: "c3", theme: "dark" });
assert.ok(srcdoc.indexOf(CSP_META) !== -1, "svg srcdoc must inject the CSP meta");
assert.ok(srcdoc.indexOf("wd-svg-stage") !== -1, "svg wrapped in the svg stage");
assert.ok(srcdoc.indexOf("<rect") !== -1, "svg content preserved");

// d. The CSP constant itself is the strict default-deny policy.
assert.strictEqual(HTML_REPORT_CSP, CSP_CONTENT, "HTML_REPORT_CSP must be the default-deny policy");

console.log("HTML_REPORT_SRCDOC_CSP_OK");
'''

_JS_XSS_BREAKOUT = r'''
const assert = require("assert");

const CSP_CONTENT = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; font-src data:;";
const CSP_META = '<meta http-equiv="Content-Security-Policy" content="' + CSP_CONTENT + '">';

// Hostile payloads inside one closed ```html fence: quote breakout,
// script-close/iframe injection and an img onerror breakout.
const hostile = [
  '<div>" onload="alert(1)</div>',
  '<script>alert("</script><iframe src=evil>")</script><div style="color:red">Report</div>',
  "</iframe><img src=x onerror=alert(1)>",
].join("\n");
const md = "```html\n" + hostile + "\n```";
const html = renderMarkdown(md);

// a. The hostile markup is rich enough to auto-preview, but yields exactly
//    one iframe: the sandboxed preview pane. Everything else is escaped.
assert.ok(html.indexOf("mode-preview") !== -1, "hostile fence must render as a preview card");
assert.strictEqual(html.split("<iframe").length - 1, 1, "exactly one <iframe in the card: " + html);
assert.strictEqual(html.split("<iframe ").length - 1, 1, "exactly one <iframe tag with attributes");
assert.ok(html.indexOf('<iframe class="html-report-iframe" sandbox="allow-scripts"') !== -1, "the one iframe is the sandboxed preview");

// b. Outside the escaped srcdoc attribute there is no live breakout: no raw
//    event-handler attributes, no script or img tags, no evil src.
const srcdocM = html.match(/srcdoc="([^"]*)"/);
assert.ok(srcdocM, "card must carry an escaped srcdoc attribute");
const escapedSrcdoc = srcdocM[1];
const outside = html.replace(/srcdoc="[^"]*"/, "");
assert.ok(outside.indexOf('onload="alert(1)"') === -1, "no live onload breakout outside srcdoc");
assert.ok(outside.indexOf("onerror=alert(1)") === -1, "no live onerror breakout outside srcdoc");
assert.ok(outside.indexOf("<script>") === -1, "no live script tag outside srcdoc");
assert.ok(outside.indexOf("<img ") === -1, "no live img tag outside srcdoc");
assert.ok(outside.indexOf('src="evil"') === -1, "no live evil src outside srcdoc");

// c. Inside the escaped srcdoc the payload can only appear entity-escaped:
//    quotes become &quot; so the attribute can never terminate early.
assert.ok(escapedSrcdoc.indexOf('onload="alert(1)"') === -1, "raw quotes must not survive inside srcdoc");
assert.ok(escapedSrcdoc.indexOf("onload=&quot;alert(1)") !== -1, "escaped onload form inside srcdoc");
assert.ok(escapedSrcdoc.indexOf("onerror=alert(1)") !== -1, "inert payload text survives inside the escaped attribute");
assert.ok(escapedSrcdoc.indexOf("&lt;iframe src=evil&gt;") !== -1, "hostile iframe tag is entity-escaped inside srcdoc");

// d. Un-escaping the srcdoc attribute recovers a valid wrapped document that
//    still carries the strict CSP meta (the payload is sandboxed, not stripped).
function unescapeHtml(s) {
  return String(s)
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, "&");
}
const recovered = unescapeHtml(escapedSrcdoc);
assert.ok(recovered.indexOf("<!DOCTYPE html>") === 0, "recovered srcdoc is a wrapped document");
assert.ok(recovered.indexOf(CSP_META) !== -1, "recovered srcdoc contains the CSP meta");
assert.ok(recovered.indexOf(hostile) !== -1, "recovered srcdoc preserves the payload inside the sandbox");
assert.ok(recovered.indexOf("wd-html-report-resize") !== -1, "recovered srcdoc carries the bridge");

console.log("HTML_REPORT_XSS_BREAKOUT_OK");
'''

_JS_MESSAGE_HANDLER = r'''
const assert = require("assert");

// The clamp constants are part of the contract.
assert.strictEqual(HTML_REPORT_MIN_HEIGHT, 80, "min height constant");
assert.strictEqual(HTML_REPORT_MAX_HEIGHT, 760, "max height constant");

function makeIframe(cardId, win, expanded) {
  const attrs = {};
  if (cardId != null) attrs["data-report-card-id"] = cardId;
  if (expanded) attrs["data-report-expanded"] = "1";
  return {
    dataset: {},
    style: {},
    contentWindow: win,
    getAttribute: function (name) {
      return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null;
    },
    hasAttribute: function (name) {
      return Object.prototype.hasOwnProperty.call(attrs, name);
    },
  };
}

const winA = { tag: "winA" };
const winB = { tag: "winB" };
const winC = { tag: "winC" };
const iframeA = makeIframe("cardA", winA, false);
const iframeB = makeIframe("cardB", winB, false);
const iframeC = makeIframe("cardC", winC, true); // expanded modal iframe
const allIframes = [iframeA, iframeB, iframeC];

// Lightweight stand-in for the live DOM: querySelectorAll returns the mocks.
global.document = {
  querySelectorAll: function () { return allIframes; },
};

function msg(cardId, height, source) {
  return { data: { type: "wd-html-report-resize", cardId: cardId, height: height }, source: source };
}

// a. A message not originating from a known iframe's contentWindow is ignored.
handleHtmlReportMessage(msg("cardA", 300, {}));
assert.strictEqual(iframeA.style.height, undefined, "wrong ev.source must be ignored");

// b. Unknown cardId is ignored and touches no iframe.
handleHtmlReportMessage(msg("cardZZZ", 300, winA));
assert.strictEqual(iframeA.style.height, undefined, "unknown cardId must be ignored");
assert.strictEqual(iframeB.style.height, undefined, "unknown cardId must not touch other iframes");

// c. Wrong message type and malformed events are ignored.
handleHtmlReportMessage({ data: { type: "wd-html-report-theme", cardId: "cardA", height: 300 }, source: winA });
assert.strictEqual(iframeA.style.height, undefined, "non-resize message must be ignored");
handleHtmlReportMessage(null);
handleHtmlReportMessage({});
handleHtmlReportMessage({ data: { type: "wd-html-report-resize", cardId: "", height: 300 }, source: winA });
assert.strictEqual(iframeA.style.height, undefined, "empty cardId must be ignored");

// d. Non-finite / non-positive / unparseable heights are ignored.
[NaN, Infinity, -Infinity, 0, -5, "9999px", "abc", "", null, undefined].forEach(function (h) {
  handleHtmlReportMessage(msg("cardA", h, winA));
  assert.strictEqual(iframeA.style.height, undefined, "height " + String(h) + " must be ignored");
});

// e. Valid heights clamp into [MIN, MAX] with ceil().
handleHtmlReportMessage(msg("cardA", 20, winA));
assert.strictEqual(iframeA.style.height, "80px", "height below min clamps to 80px");
handleHtmlReportMessage(msg("cardA", 340.2, winA));
assert.strictEqual(iframeA.style.height, "341px", "fractional height ceils to 341px");
handleHtmlReportMessage(msg("cardA", 5000, winA));
assert.strictEqual(iframeA.style.height, "760px", "height above max clamps to 760px");
handleHtmlReportMessage(msg("cardA", "300", winA));
assert.strictEqual(iframeA.style.height, "300px", "numeric-string height is accepted");

// f. An in-range height applies as-is on the matching iframe.
handleHtmlReportMessage(msg("cardB", 345, winB));
assert.strictEqual(iframeB.style.height, "345px", "in-range height applies as-is");

// g. A source mismatch on a matching cardId is still ignored (defense in
//    depth): another window cannot resize a different iframe.
handleHtmlReportMessage(msg("cardB", 300, winA));
assert.strictEqual(iframeB.style.height, "345px", "a different window's message must not resize another iframe");

// h. The expanded modal iframe is CSS-managed: never clamped.
handleHtmlReportMessage(msg("cardC", 5000, winC));
assert.strictEqual(iframeC.style.height, undefined, "expanded modal iframe must never be clamped");

// i. Duplicate cardId across two messages: message from second iframe's
//    contentWindow must still resize the second iframe without touching the first.
const winD = { tag: "winD" };
const iframeADup = makeIframe("cardA", winD, false);
allIframes.push(iframeADup);
handleHtmlReportMessage(msg("cardA", 420, winD));
assert.strictEqual(iframeADup.style.height, "420px", "duplicate cardId resizes matching contentWindow");
assert.strictEqual(iframeA.style.height, "300px", "first iframe height stays untouched");

delete global.document;

console.log("HTML_REPORT_MESSAGE_HANDLER_OK");
'''

_JS_THEME_SYNC = r'''
const assert = require("assert");

// a. Dark theme: obsidian & ember tokens + dark color-scheme + data-theme stamp.
let srcdoc = buildHtmlReportSrcdoc('<div style="padding:12px">Hi</div>', "html", { cardId: "c1", theme: "dark" });
assert.ok(srcdoc.indexOf('data-theme="dark"') !== -1, "dark srcdoc stamps data-theme=dark on <html>");
assert.ok(srcdoc.indexOf('class="theme-dark"') !== -1, "dark srcdoc stamps the theme-dark class");
assert.ok(/color-scheme:\s*dark/.test(srcdoc), "dark srcdoc sets color-scheme dark");
assert.ok(srcdoc.indexOf("--bg:#0b0a09") !== -1, "dark obsidian background token");
assert.ok(srcdoc.indexOf("--text:#f4eee5") !== -1, "dark obsidian text token");

// b. Light theme: warm ivory & ember tokens + light color-scheme.
srcdoc = buildHtmlReportSrcdoc('<div style="padding:12px">Hi</div>', "html", { cardId: "c2", theme: "light" });
assert.ok(srcdoc.indexOf('data-theme="light"') !== -1, "light srcdoc stamps data-theme=light on <html>");
assert.ok(srcdoc.indexOf('class="theme-light"') !== -1, "light srcdoc stamps the theme-light class");
assert.ok(/color-scheme:\s*light/.test(srcdoc), "light srcdoc sets color-scheme light");
assert.ok(srcdoc.indexOf("--bg:#f8f5ef") !== -1, "light background token");
assert.ok(srcdoc.indexOf("--text:#171310") !== -1, "light text token");

// c. The bridge script drives live theme sync inside the iframe.
const bridge = buildHtmlReportBridgeScript("c3");
assert.ok(bridge.indexOf("ResizeObserver") !== -1, "bridge observes content resizes");
assert.ok(bridge.indexOf("wd-html-report-resize") !== -1, "bridge posts resize messages to the parent");
assert.ok(bridge.indexOf("wd-html-report-theme") !== -1, "bridge listens for theme sync messages");
assert.ok(bridge.indexOf("applyTheme") !== -1, "bridge applies theme updates");
assert.ok(srcdoc.indexOf("wd-html-report-theme") !== -1, "the latest srcdoc carries the theme-sync bridge");

// d. Without a browser getActiveWolfeDenTheme defaults to light (wp-06a.101).
assert.strictEqual(getActiveWolfeDenTheme(), "light", "no-DOM fallback theme is light");
const cardSrcdoc = buildHtmlReportSrcdoc("<p>x</p>", "html", { cardId: "c4" });
assert.ok(cardSrcdoc.indexOf('data-theme="dark"') !== -1, "opts.theme defaults to dark");

console.log("HTML_REPORT_THEME_SYNC_OK");
'''


# ---------------------------------------------------------------------------
# 1. Static DOM / CSS / security invariants (index.html)
# ---------------------------------------------------------------------------


class TestHtmlReportCardsStatic(unittest.TestCase):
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

    def test_report_modal_dom_elements_and_registry(self) -> None:
        self.assertIn(
            '<div class="modal-backdrop html-report-modal-backdrop" id="htmlReportModal" role="dialog" aria-modal="true"',
            self.html,
        )
        for elem_id in (
            "htmlReportModal",
            "htmlReportModalTitle",
            "htmlReportModalCopyBtn",
            "htmlReportModalCloseBtn",
            "htmlReportModalIframe",
        ):
            self.assertIn('id="%s"' % elem_id, self.html)
            self.assertIn(
                '%s: document.getElementById("%s")' % (elem_id, elem_id),
                self.html,
                "el registry is missing %s" % elem_id,
            )

    def test_modal_iframe_sandbox_markup(self) -> None:
        m = re.search(r'<iframe[^>]*id="htmlReportModalIframe"[^>]*>', self.html)
        self.assertIsNotNone(m, "htmlReportModalIframe iframe tag not found")
        tag = m.group(0)
        self.assertIn('sandbox="allow-scripts"', tag)
        for token in _FORBIDDEN_SANDBOX_TOKENS:
            self.assertNotIn(token, tag, "modal iframe sandbox grants %s" % token)

    def test_all_sandbox_attributes_are_scripts_only(self) -> None:
        # Markup and JS-string sandbox="..." attributes (card iframe, modal
        # iframe and any comment mentioning the attribute).
        attr_values = re.findall(r'sandbox="([^"]*)"', self.html)
        self.assertTrue(attr_values, "no sandbox= attributes found in index.html")
        # setAttribute("sandbox", "...") calls (modal open + lazy mount).
        set_values = re.findall(r'setAttribute\(\s*"sandbox"\s*,\s*"([^"]*)"\s*\)', self.html)
        self.assertTrue(set_values, "no setAttribute sandbox calls found")
        for value in attr_values + set_values:
            for token in _FORBIDDEN_SANDBOX_TOKENS:
                self.assertNotIn(
                    token, value,
                    "sandbox value %r grants %s" % (value, token),
                )
            self.assertEqual(
                value, "allow-scripts",
                "sandbox must be exactly allow-scripts, got %r" % value,
            )

    def test_report_card_css_selectors(self) -> None:
        for frag in (
            ".html-report-card {",
            ".html-report-head {",
            ".html-report-head-right {",
            ".html-report-seg {",
            ".html-report-seg-btn {",
            ".html-report-seg-btn.active {",
            ".html-report-seg-btn:disabled {",
            ".html-report-action-btn {",
            ".html-report-streaming-pill {",
            ".html-report-preview-pane {",
            ".html-report-code-pane pre {",
            ".html-report-iframe {",
            ".html-report-card.mode-preview .html-report-code-pane {",
            ".html-report-card.mode-html .html-report-preview-pane {",
        ):
            self.assertIn(frag, self.html, "missing CSS rule: %s" % frag)

    def test_report_modal_css_selectors(self) -> None:
        for frag in (
            ".modal-backdrop.html-report-modal-backdrop {",
            ".html-report-modal-dialog {",
            ".html-report-modal-toolbar {",
            ".html-report-modal-title {",
            ".html-report-modal-actions {",
            ".html-report-modal-stage {",
            ".html-report-modal-iframe {",
        ):
            self.assertIn(frag, self.html, "missing modal CSS rule: %s" % frag)

    def test_light_theme_overrides(self) -> None:
        for frag in (
            ':root[data-theme="light"] .html-report-card,',
            "body.theme-light .html-report-card,",
            "body.light .html-report-card {",
            ':root[data-theme="light"] .html-report-seg,',
            "body.light .html-report-seg-btn {",
            ':root[data-theme="light"] .html-report-preview-pane,',
            ':root[data-theme="light"] .html-report-iframe,',
            ':root[data-theme="light"] .modal-backdrop.html-report-modal-backdrop,',
            ':root[data-theme="light"] .html-report-modal-toolbar,',
            "body.theme-light .html-report-modal-toolbar,",
            ':root[data-theme="light"] .html-report-modal-stage,',
            ':root[data-theme="light"] .html-report-modal-iframe,',
            "body.light .html-report-modal-iframe {",
        ):
            self.assertIn(frag, self.html, "missing light-theme override: %s" % frag)

    def test_escape_closes_lightbox_then_report_modal(self) -> None:
        pattern = (
            r'if \(ev\.key === "Escape"\) \{\s*'
            r'if \(el\.imgLightboxModal && el\.imgLightboxModal\.classList\.contains\("open"\)\) \{ closeImgLightbox\(\); return; \}\s*'
            r'if \(el\.htmlReportModal && el\.htmlReportModal\.classList\.contains\("open"\)\) \{ closeHtmlReportModal\(\); return; \}'
        )
        self.assertIsNotNone(
            re.search(pattern, self.html),
            "Escape must close the image lightbox first and the HTML report modal right after it",
        )

    def test_core_js_invariants(self) -> None:
        # Strict default-deny CSP constant.
        self.assertIn(
            '''const HTML_REPORT_CSP = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; font-src data:;";''',
            self.html,
        )
        # Height-clamp constants.
        self.assertIn("const HTML_REPORT_MIN_HEIGHT = 80;", self.html)
        self.assertIn("const HTML_REPORT_MAX_HEIGHT = 760;", self.html)
        # In-iframe bridge: ResizeObserver + postMessage channel names.
        self.assertIn("new ResizeObserver(", self.html)
        self.assertIn("wd-html-report-resize", self.html)
        self.assertIn("wd-html-report-theme", self.html)
        # Parent-side message validation: the event must come from the iframe.
        self.assertIn("ev.source !== iframe.contentWindow", self.html)
        self.assertIn('window.addEventListener("message", handleHtmlReportMessage)', self.html)
        # Live theme sync observes data-theme/class mutations on the root.
        self.assertIn("new MutationObserver(", self.html)
        self.assertIn('attributeFilter: ["data-theme", "class"]', self.html)


# ---------------------------------------------------------------------------
# 2. node --check over every inline <script> block
# ---------------------------------------------------------------------------


class TestHtmlReportCardsNodeCheck(unittest.TestCase):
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
            js_path = pathlib.Path(tmpdir) / "index_inline_wp_z20.js"
            js_path.write_text(joined, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=120,
            )
        self.assertEqual(proc.returncode, 0, "node --check failed:\n" + proc.stderr)


# ---------------------------------------------------------------------------
# 3. Node-executed JS units over the extracted report-card code
# ---------------------------------------------------------------------------


class TestHtmlReportCardsJSUnits(unittest.TestCase):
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
            "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---",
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
        # d. The whole report-card block: splitTableRow .. renderMarkdown
        #    (stops before the browser wiring, which needs the live DOM).
        card_start = cls.html.index("function splitTableRow(")
        card_end = cls.html.index(
            "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---", card_start
        )
        cls.report_src = cls.html[card_start:card_end]
        # Concatenation order matters: consts must initialise before use.
        cls.helper_block = "\n".join(
            (cls.copy_icon_src, cls.helper_src, cls.highlight_src, cls.report_src)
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
                timeout=60,
            )
        self.assertEqual(
            proc.returncode, 0,
            "JS unit test failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout)

    def test_streaming_and_closed_fence_rendering(self) -> None:
        self._run_js_block(
            _JS_STREAM_SAFETY, "HTML_REPORT_STREAM_SAFETY_OK",
            "run_html_report_stream_safety.js",
        )

    def test_mode_preference_survives_rerender(self) -> None:
        self._run_js_block(
            _JS_MODE_PREF, "HTML_REPORT_MODE_PREF_OK",
            "run_html_report_mode_pref.js",
        )

    def test_srcdoc_csp_injection(self) -> None:
        self._run_js_block(
            _JS_SRCDOC_CSP, "HTML_REPORT_SRCDOC_CSP_OK",
            "run_html_report_srcdoc_csp.js",
        )

    def test_xss_breakout_is_escaped(self) -> None:
        self._run_js_block(
            _JS_XSS_BREAKOUT, "HTML_REPORT_XSS_BREAKOUT_OK",
            "run_html_report_xss.js",
        )

    def test_handle_html_report_message_validation(self) -> None:
        self._run_js_block(
            _JS_MESSAGE_HANDLER, "HTML_REPORT_MESSAGE_HANDLER_OK",
            "run_html_report_message.js",
        )

    def test_theme_sync_tokens_and_bridge(self) -> None:
        self._run_js_block(
            _JS_THEME_SYNC, "HTML_REPORT_THEME_SYNC_OK",
            "run_html_report_theme.js",
        )


if __name__ == "__main__":
    unittest.main()