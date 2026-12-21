"""Hermetic JS + Python test suite for Bead wp-88t.

Covers *Native Inline Bead Ref Highlighting, Hover/Click Bead Preview Deck &
Pretty-Printed HTML Summary* in ``packages/wolfeden/index.html`` and the
matching documentation in ``skills/wolfeden-cards-and-fleet/SKILL.md``.

Class 1 (``TestBeadPreviewDeckStaticInvariants``) asserts static invariants:
file hygiene (UTF-8 without BOM, LF only, zero NUL), ``node --check`` on every
inline script block, unique + correctly placed wp-88t markers, dark/light CSS
parity, the viewer-local timezone rule, browser-wiring tokens plus the
``#beadShowView`` integration, and SKILL.md Section 7 parity.

Class 2 (``TestBeadPreviewDeckNodeBehavior``) extracts the verbatim wp-88t JS
slices from ``index.html`` and executes them under Node.js inside per-test
temp directories: inline bead-ref highlighting & XSS safety, ``bead-cards``
fence parsing + ref extraction, the hover/click deck state machine, the
client preview cache, and the pretty-printed summary renderer. Skipped when
Node.js is not on PATH.

Hermetic: the shared test sandbox is installed at import time; nothing under
the live home directory is read or written; every Node runner lives in a
``tempfile.TemporaryDirectory`` that is removed afterwards.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
SKILL_MD = ROOT / "skills" / "wolfeden-cards-and-fleet" / "SKILL.md"
THIS_TEST = pathlib.Path(__file__).resolve()

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

NODE = shutil.which("node")

# --------------------------------------------------------------------------
# wp-88t / neighbour markers in packages/wolfeden/index.html. Each of the six
# wp-88t markers must occur exactly once and sit in its documented region.
# --------------------------------------------------------------------------
WP88T_CSS_START = "/* Native Inline Bead Ref Highlighting & Preview Deck (wp-88t) */"
WP88T_CSS_END = "/* End Native Inline Bead Ref Highlighting & Preview Deck (wp-88t) */"
WP88T_HELPERS_START = "// --- Native Inline Bead Ref Highlighting & Preview Deck (wp-88t) ---"
WP88T_HELPERS_END = "// --- End Native Inline Bead Ref Highlighting & Preview Deck helpers (wp-88t) ---"
WP88T_WIRING_START = "// --- Browser wiring for Native Inline Bead Ref Highlighting & Preview Deck (wp-88t) ---"
WP88T_WIRING_END = "// --- End Browser wiring for Native Inline Bead Ref Highlighting & Preview Deck (wp-88t) ---"
WP88T_MARKERS = (
    WP88T_CSS_START,
    WP88T_CSS_END,
    WP88T_HELPERS_START,
    WP88T_HELPERS_END,
    WP88T_WIRING_START,
    WP88T_WIRING_END,
)

MD_MENTION_CSS = ".md-mention {"
MUQ_HELPERS_END = "// --- End Interactive Action / Decision Cards helpers (wp-muq) ---"
MUQ_WIRING_START = "// --- Browser wiring for Interactive Action / Decision Cards (wp-muq) ---"
RENDER_MARKDOWN_DEF = "function renderMarkdown(text) {"
BEAD_SHOW_SECTION_DEF = "function beadShowSectionBlock("
OPEN_BEAD_SHOW_DEF = "async function openBeadShowPage("

# Verbatim JS slice anchors (same extraction the wp-muq card tests use).
JS_SLICE1_START = "const COPY_ICON_SVG ="
JS_SLICE2_START = "function esc(str) {"
JS_SLICE2_END = "const ANSI_ESCAPE_RE"
JS_SLICE3_START = "const _HL_KEYWORDS = new Set(["
JS_SLICE3_END = "window._onChatImgError = function"
JS_SLICE4_START = "function splitTableRow("
JS_SLICE4_END = "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---"

# --------------------------------------------------------------------------
# Selectors that must be styled in the dark CSS block of the wp-88t region.
# Six of them carry theme-dependent colours and therefore need an explicit
# override under every light-theme prefix; the other five are purely
# structural, so their dark rule bodies must stay free of colour properties
# (a light override would be dead weight).
# --------------------------------------------------------------------------
CSS_ALL_SELECTORS = (
    ".bead-ref",
    ".bead-ref-code",
    ".bead-preview-deck",
    ".bead-deck-tab",
    ".bead-deck-stage",
    ".bead-pretty",
    ".bead-pretty-head",
    ".bead-pretty-telemetry",
    ".bead-pretty-progress-track",
    ".bead-pretty-file-chip",
    ".bead-show-pretty-legacy",
)
CSS_COLOUR_SELECTORS = (
    ".bead-ref",
    ".bead-ref-code",
    ".bead-preview-deck",
    ".bead-deck-tab",
    ".bead-deck-toggle",
    ".bead-pretty-progress-track",
    ".bead-pretty-file-chip",
)
CSS_STRUCTURAL_SELECTORS = (
    ".bead-deck-stage",
    ".bead-pretty",
    ".bead-pretty-head",
    ".bead-pretty-telemetry",
    ".bead-show-pretty-legacy",
)
LIGHT_PREFIXES = (
    ':root[data-theme="light"]',
    "body.theme-light",
    "body.light",
)
COLOUR_PROPERTY_FRAGMENTS = (
    "color",
    "background",
    "border",
    "box-shadow",
    "fill",
    "stroke",
)

# Timezone literals that must never be hardcoded (viewer-local time only).
TZ_LITERAL_PATTERNS = (
    ("America/Los_Angeles", re.compile(re.escape("America/Los_Angeles"))),
    ("PST", re.compile(r"\bPST\b")),
    ("PDT", re.compile(r"\bPDT\b")),
    ("Pacific", re.compile(re.escape("Pacific"))),
)

MACHINE_PATH_RE = re.compile(r"c:[/\\]code[/\\]wolfepack", re.IGNORECASE)

SCRIPT_TAG_RE = re.compile(r"<script(?![^>]*\bsrc=)([^>]*)>(.*?)</script>", re.DOTALL | re.IGNORECASE)


def _extract_inline_js(html: str) -> str:
    """Join the four verbatim helper slices + the shared JS mocks.

    Function declarations hoist across the concatenation and ``const``
    declarations evaluate in order, which is safe because every cross-slice
    call happens at call time (inside test code appended after the mocks).
    """
    def _between(start_anchor: str, end_anchor: str) -> str:
        i = html.index(start_anchor)
        j = html.index(end_anchor, i)
        return html[i:j]

    i1 = html.index(JS_SLICE1_START)
    slice1 = html[i1 : html.index("\n", i1) + 1]
    slice2 = _between(JS_SLICE2_START, JS_SLICE2_END)
    slice3 = _between(JS_SLICE3_START, JS_SLICE3_END)
    slice4 = _between(JS_SLICE4_START, JS_SLICE4_END)
    return "\n".join((slice1, slice2, slice3, slice4)) + "\n" + _JS_MOCKS


# --------------------------------------------------------------------------
# Minimal harness mocks prepended to every Node runner. Names are chosen so
# they cannot collide with declarations inside the extracted slices.
# --------------------------------------------------------------------------
_JS_MOCKS = r"""
function assertEq(actual, expected, label) {
  if (actual !== expected) {
    throw new Error((label || "assertEq") + ": expected " + JSON.stringify(expected)
      + ", got " + JSON.stringify(actual));
  }
}
function assertIncludes(haystack, needle, label) {
  const s = String(haystack == null ? "" : haystack);
  if (s.indexOf(String(needle)) === -1) {
    throw new Error((label || "assertIncludes") + ": missing " + JSON.stringify(String(needle))
      + " in " + JSON.stringify(s.slice(0, 600)));
  }
}
function assertNotIncludes(haystack, needle, label) {
  const s = String(haystack == null ? "" : haystack);
  if (s.indexOf(String(needle)) !== -1) {
    throw new Error((label || "assertNotIncludes") + ": unexpected " + JSON.stringify(String(needle))
      + " in " + JSON.stringify(s.slice(0, 600)));
  }
}
function unescapeHtml(s) {
  return String(s == null ? "" : s)
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, "\"")
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, "&");
}
function assertNoLiveBreakout(html, label) {
  const s = String(html == null ? "" : html);
  const low = s.toLowerCase();
  if (low.indexOf("<script") !== -1 || low.indexOf("<img") !== -1 || low.indexOf("<iframe") !== -1) {
    throw new Error((label || "xss") + ": live tag literal in output");
  }
  const blanked = s.replace(/="[^"]*"/g, '=""');
  const tagRe = /<[a-zA-Z][^>]*>/g;
  let m;
  while ((m = tagRe.exec(blanked)) !== null) {
    if (/\son[a-zA-Z]+\s*=/.test(m[0])) {
      throw new Error((label || "xss") + ": unescaped event-handler attribute");
    }
  }
  if (s.indexOf("\" onclick=\"") !== -1) {
    throw new Error((label || "xss") + ": attribute quote breakout");
  }
}
function installMockLocalStorage() {
  const mem = new Map();
  globalThis.localStorage = {
    getItem: function (k) { const key = String(k); return mem.has(key) ? mem.get(key) : null; },
    setItem: function (k, v) { mem.set(String(k), String(v)); },
    removeItem: function (k) { mem.delete(String(k)); },
    clear: function () { mem.clear(); },
  };
}
installMockLocalStorage();
globalThis.state = { activeId: "thread-wp88t-test" };
function jsonRes(status, ok, body) {
  return {
    status: status,
    ok: ok,
    json: function () { return Promise.resolve(body); },
  };
}
"""

# --------------------------------------------------------------------------
# Node behavior blocks. Each block is appended (verbatim, after the extracted
# helper slices + mocks) and run under Node.js in a temp directory.
# --------------------------------------------------------------------------

_JS_BEAD_REFS = r"""
// ---- Positive inline bead refs get wrapped ----
const prose = renderMarkdown("Track wp-88t and wp-4yc.2 plus bd-a1b2, proj-123.4, acme-9x2, wp-muq, wp-p47.");
for (const id of ["wp-88t", "wp-4yc.2", "bd-a1b2", "proj-123.4", "acme-9x2", "wp-muq", "wp-p47"]) {
  assertIncludes(prose, 'data-bead-ref="' + id + '"', "prose ref " + id);
}
assertIncludes(prose, '<span class="bead-ref" role="button" tabindex="0"', "bead-ref span markup");
assertIncludes(prose, 'title="Hover to preview wp-88t', "hover title");
assertIncludes(prose, "Click to pin", "click hint in title");

// A standalone backticked ref becomes a clickable code chip.
const codeRef = renderMarkdown("see `wp-88t` now");
assertIncludes(codeRef, "bead-ref bead-ref-code", "code chip classes");
assertIncludes(codeRef, 'data-bead-ref="wp-88t"', "code chip ref");

// Multi-token inline code stays plain (no ref highlighting inside).
const multiCode = renderMarkdown("run `bd show wp-88t --json` first");
assertNotIncludes(multiCode, "data-bead-ref", "multi-token code protected");
assertIncludes(multiCode, "<code>bd show wp-88t --json</code>", "plain code preserved");

// ---- Negatives are never wrapped ----
const negatives = [
  "read-only", "dry-run", "hover-out", "action-card", "dispatch-card",
  "bead-cards", "non-empty", "single-select", "dark-mode",
  "sha-256", "iso-8601", "rfc-3339", "gpt-4o", "v2-alpha",
  "glm-530", "api-123", "brg-999",
  "page-404", "error-500", "room-101", "todo-2do", "word-2vec", "utf8-4byte",
];
const negProse = renderMarkdown("Uses " + negatives.join(", ") + " plus vesper/wp-88t-bead-preview-deck and wp-88t-spec.md.");
assertNotIncludes(negProse, "data-bead-ref", "hyphenated English / stop prefixes / branch / filename not wrapped");

// Fenced code blocks never highlight.
const fenced = renderMarkdown("```bash\nwp-88t wp-muq deploy\n```");
assertNotIncludes(fenced, "data-bead-ref", "fenced code protected");

// Zero corruption: links, bare URLs, file links, @mentions, other card fences.
const linkMd = renderMarkdown("[wp-88t](https://example.com/beads/wp-88t) and bare https://example.com/beads/wp-88t done");
assertIncludes(linkMd, 'href="https://example.com/beads/wp-88t"', "anchor href intact");
assertNotIncludes(linkMd, "data-bead-ref", "link/URL text protected");

const fileMd = renderMarkdown("[wp-88t notes](file:///C:/repo/wp-88t.md)");
assertIncludes(fileMd, 'data-local-file-path="file:///C:/repo/wp-88t.md"', "file link path attr");
assertNotIncludes(fileMd, "data-bead-ref", "file link protected");

const mentionMd = renderMarkdown("cc @wolfepack about wp-88t");
assertIncludes(mentionMd, "md-mention", "mention span kept");
assertIncludes(mentionMd, 'data-bead-ref="wp-88t"', "prose ref beside mention still wraps");

const actionMd = renderMarkdown("```action-card\nnot-json\n```");
assertIncludes(actionMd, "action-card-invalid", "action-card fence keeps its own invalid path");
assertNotIncludes(actionMd, "data-bead-ref", "action-card fence untouched");
const dispatchMd = renderMarkdown("```dispatch-card\nnot-json\n```");
assertIncludes(dispatchMd, "dispatch-card-invalid", "dispatch-card fence keeps its own invalid path");
const htmlMd = renderMarkdown("```html\n<div>panel</div>\n<div>body</div>\n```");
assertIncludes(htmlMd, "html-report-card", "html fence routed to the report card");
assertNotIncludes(htmlMd, "data-bead-ref", "html fence untouched");

// ---- XSS safety audit ----
const xssProse = renderMarkdown('wp-88t <script>alert(1)</script> <img src=x onerror=alert(2)> "q" \'s\' &amp;');
assertNoLiveBreakout(xssProse, "hostile prose");
assertIncludes(xssProse, 'data-bead-ref="wp-88t"', "ref still highlighted in hostile prose");

const hostileFenceId = JSON.stringify({ beads: ['wp-88t" onclick="alert(3)'] });
const xssFence = renderMarkdown("```bead-cards\n" + hostileFenceId + "\n```");
assertNoLiveBreakout(xssFence, "hostile fence id");
assertIncludes(xssFence, 'data-bead-cards-invalid="1"', "hostile id rejected as invalid");

const hostileHint = JSON.stringify({ beads: [{ id: "wp-88t", title: "<script>alert(4)</script>", labels: ["<img src=x onerror=alert(5)>"] }] });
const xssHint = renderMarkdown("```bead-cards\n" + hostileHint + "\n```");
assertNoLiveBreakout(xssHint, "hostile fence hint");
const extHint = extractBeadRefsFromHtml(xssHint);
assertEq(JSON.stringify(extHint.refs), '["wp-88t"]', "hostile hint still yields the valid id");
const deckHint = buildBeadPreviewDeckHtml(extHint.refs, { hints: extHint.hints, deckState: createBeadDeckState(extHint.refs, { initialSelected: extHint.selected }) });
assertNoLiveBreakout(deckHint, "hostile hint deck");
assertIncludes(deckHint, "&lt;script&gt;", "hint title escaped in deck");

const hostileBead = {
  id: 'wp-88t" onmouseover="alert(6)',
  title: "<script>alert(7)</script>",
  description: "Done when: <img src=x onerror=alert(8)> and `run tests` and packages/wolfeden/index.html",
  assignee: "<iframe src=evil></iframe>",
  labels: ["<svg onload=alert(9)>"],
  status: "open",
};
const xssSummary = renderPrettyBeadSummaryHtml(hostileBead, { showOpenButton: true, locale: "en-US", timeZone: "UTC" });
assertNoLiveBreakout(xssSummary, "hostile bead fields");
assertIncludes(xssSummary, "&lt;script&gt;", "bead title escaped in summary");
assertIncludes(xssSummary, "wp-88t&quot; onmouseover", "bead id escaped in attribute");

const xssBody = renderPrettyBeadBodyHtml(hostileBead.description, { labels: hostileBead.labels });
assertNoLiveBreakout(xssBody, "hostile description");

console.log("BEAD_PREVIEW_DECK_REFS_OK");
"""

_JS_BEAD_CARDS = r"""
// ---- bead-cards fence language detection ----
assertEq(isBeadCardsFenceLang("bead-cards"), true, "lang bead-cards");
assertEq(isBeadCardsFenceLang("bead-card"), true, "lang singular alias");
assertEq(isBeadCardsFenceLang("  BEAD-CARDS  "), true, "lang trimmed + case-insensitive");
assertEq(isBeadCardsFenceLang("json"), false, "lang json rejected");
assertEq(isBeadCardsFenceLang("action-card"), false, "lang action-card rejected");
assertEq(isBeadCardsFenceLang("beadcards"), false, "lang beadcards rejected");
assertEq(isBeadCardsFenceLang(""), false, "lang empty rejected");

// ---- JSON shapes ----
let p = parseBeadCardsFenceJson('["wp-88t", "wp-muq"]');
assertEq(p.ok, true, "string array ok");
assertEq(JSON.stringify(p.refs), '["wp-88t","wp-muq"]', "string array refs");
assertEq(p.selected, "", "no selected by default");
assertEq(p.title, "", "no title by default");

p = parseBeadCardsFenceJson('[{"id":"wp-88t","title":"T","status":"open"},{"bead_id":"wp-p47","summary":"S"},{"ref":"bd-1a2b"}]');
assertEq(p.ok, true, "hint objects ok");
assertEq(JSON.stringify(p.refs), '["wp-88t","wp-p47","bd-1a2b"]', "id/bead_id/ref extraction");
assertEq(p.hints["wp-88t"].title, "T", "title hint kept");
assertEq(p.hints["wp-p47"].summary, "S", "summary hint kept");
assertEq(JSON.stringify(p.hints["bd-1a2b"]), "{}", "ref-only entry gets an empty hint object");

p = parseBeadCardsFenceJson('{"beads":["wp-88t","wp-muq"],"selected":"wp-muq","title":"Merge order"}');
assertEq(p.ok, true, "beads object ok");
assertEq(p.selected, "wp-muq", "selected passthrough");
assertEq(p.title, "Merge order", "title passthrough");

p = parseBeadCardsFenceJson('{"items":["wp-88t"]}');
assertEq(p.ok, true, "items object ok");
assertEq(JSON.stringify(p.refs), '["wp-88t"]', "items refs");

p = parseBeadCardsFenceJson('{"refs":["wp-muq"]}');
assertEq(p.ok, true, "refs object ok");
assertEq(JSON.stringify(p.refs), '["wp-muq"]', "refs refs");

// Dedupe preserves first-seen order.
p = parseBeadCardsFenceJson('["wp-88t", "wp-88t", "wp-muq"]');
assertEq(p.ok, true, "dedupe ok");
assertEq(JSON.stringify(p.refs), '["wp-88t","wp-muq"]', "deduped refs");

// Hint keys are filtered to the known list.
p = parseBeadCardsFenceJson('[{"id":"wp-88t","bogus":"x","title":"T"}]');
assertEq(p.ok, true, "hint filtering ok");
assertEq(JSON.stringify(p.hints["wp-88t"]), '{"title":"T"}', "unknown hint keys dropped");

// ---- Rejections ----
assertEq(parseBeadCardsFenceJson("").ok, false, "empty rejected");
assertEq(parseBeadCardsFenceJson("   ").ok, false, "whitespace rejected");
assertIncludes(parseBeadCardsFenceJson("").error, "Empty bead-cards block.", "empty error text");
let bad = parseBeadCardsFenceJson("{not json");
assertEq(bad.ok, false, "malformed rejected");
assertIncludes(bad.error, "Malformed JSON", "malformed error text");
bad = parseBeadCardsFenceJson('"just a string"');
assertEq(bad.ok, false, "scalar rejected");
assertIncludes(bad.error, "Expected a JSON array or object.", "scalar error text");
bad = parseBeadCardsFenceJson('{"foo":1}');
assertEq(bad.ok, false, "unknown shape rejected");
assertIncludes(bad.error, "Expected an array of Bead ids/hints or an object with beads/items/refs.", "shape error text");
bad = parseBeadCardsFenceJson('[]');
assertEq(bad.ok, false, "empty list rejected");
assertIncludes(bad.error, "No valid Bead ids found.", "empty list error text");
bad = parseBeadCardsFenceJson('["has spaces"]');
assertEq(bad.ok, false, "bad id rejected");
assertIncludes(bad.error, "invalid Bead id", "bad id error text");
bad = parseBeadCardsFenceJson('["wp-88t", 42]');
assertEq(bad.ok, false, "non-string entry rejected");
assertIncludes(bad.error, "invalid Bead id", "non-string entry error text");

// ---- Meta carriers through renderMarkdown ----
let md = renderMarkdown('Deck:\n\n```bead-cards\n["wp-88t","wp-muq"]\n```\n');
assertIncludes(md, 'data-bead-cards-meta="1"', "valid meta carrier");
assertIncludes(md, 'data-bead-cards-payload="', "valid payload carrier");
let ext = extractBeadRefsFromHtml(md);
assertEq(JSON.stringify(ext.refs), '["wp-88t","wp-muq"]', "payload refs");
assertEq(ext.selected, "wp-88t", "selected falls back to first ref");
assertEq(ext.deckTitle, "", "no deck title");

md = renderMarkdown('```bead-cards\n["wp-88t"');
assertIncludes(md, 'data-bead-cards-streaming="1"', "streaming carrier");
assertIncludes(md, "Loading bead deck metadata", "streaming text");
ext = extractBeadRefsFromHtml(md);
assertEq(JSON.stringify(ext.refs), "[]", "streaming fence yields no refs");

md = renderMarkdown('```bead-cards\n{oops\n```\n');
assertIncludes(md, 'data-bead-cards-invalid="1"', "invalid carrier");
assertIncludes(md, "Invalid bead-cards block", "invalid text");
ext = extractBeadRefsFromHtml(md);
assertEq(JSON.stringify(ext.refs), "[]", "invalid fence yields no refs");

// Document-order merge tracks inlineRefs vs fenceRefs separately (wp-fat.14).
md = renderMarkdown('First wp-88t inline.\n\n```bead-cards\n["wp-muq","wp-p47","wp-88t"]\n```\n');
ext = extractBeadRefsFromHtml(md);
assertEq(JSON.stringify(ext.refs), '["wp-88t","wp-muq","wp-p47"]', "document order, fence dupes dropped");
assertEq(JSON.stringify(ext.inlineRefs), '["wp-88t"]', "inlineRefs tracked separately");
assertEq(JSON.stringify(ext.fenceRefs), '["wp-muq","wp-p47","wp-88t"]', "fenceRefs tracked separately");
assertEq(ext.hasExplicitFence, true, "hasExplicitFence true when bead-cards fence present");
assertEq(ext.selected, "wp-88t", "selected falls back to first ref in document order");

const inlineOnlyExt = extractBeadRefsFromHtml(renderMarkdown('Only inline wp-88t and wp-muq here.'));
assertEq(inlineOnlyExt.hasExplicitFence, false, "hasExplicitFence false for inline-only");
assertEq(JSON.stringify(inlineOnlyExt.inlineRefs), '["wp-88t","wp-muq"]', "inline-only refs");
assertEq(JSON.stringify(inlineOnlyExt.fenceRefs), '[]', "inline-only fenceRefs empty");

md = renderMarkdown('```bead-cards\n{"beads":["wp-muq","wp-p47"],"selected":"wp-p47","title":"T"}\n```\n');
ext = extractBeadRefsFromHtml(md);
assertEq(ext.selected, "wp-p47", "fence selected preserved");
assertEq(ext.deckTitle, "T", "fence deck title preserved");

// selected pointing outside the ref list falls back to the first ref.
md = renderMarkdown('```bead-cards\n{"beads":["wp-muq"],"selected":"wp-88t"}\n```\n');
ext = extractBeadRefsFromHtml(md);
assertEq(ext.selected, "wp-muq", "orphan selected falls back");

// ok:false payloads are skipped; inline refs still count.
const syn = '<div data-bead-cards-payload="{&quot;ok&quot;:false,&quot;refs&quot;:[&quot;wp-zz&quot;]}"></div>'
  + '<span data-bead-ref="wp-88t">x</span>';
ext = extractBeadRefsFromHtml(syn);
assertEq(JSON.stringify(ext.refs), '["wp-88t"]', "ok:false payload skipped");

console.log("BEAD_PREVIEW_DECK_CARDS_OK");
"""

_JS_BEAD_STATE = r"""
// ---- Pure state machine: immutable, refs-guarded ----
let st = createBeadDeckState(["wp-88t", "wp-muq", "wp-p47", "wp-88t"], {});
assertEq(JSON.stringify(st.refs), '["wp-88t","wp-muq","wp-p47"]', "creation dedupes");
assertEq(st.selectedBeadId, "wp-88t", "default selection is first ref");
assertEq(st.hoveredBeadId, null, "hovered starts null");
assertEq(getBeadDeckActiveId(st), "wp-88t", "active id follows selection");

st = createBeadDeckState(["wp-88t", "wp-muq"], { initialSelected: "wp-muq" });
assertEq(st.selectedBeadId, "wp-muq", "initialSelected honored");
st = createBeadDeckState(["wp-88t", "wp-muq"], { initialSelected: "zz-zzzz" });
assertEq(st.selectedBeadId, "wp-88t", "invalid initialSelected falls back");

const empty = createBeadDeckState([], {});
assertEq(empty.selectedBeadId, "", "empty selection");
assertEq(getBeadDeckActiveId(empty), "", "empty active id");
assertEq(getBeadDeckActiveId(null), "", "null state active id");

// Hover previews without overwriting the pin; transitions are immutable.
const s0 = createBeadDeckState(["wp-88t", "wp-muq", "wp-p47"], {});
const s1 = beadDeckHoverEnter(s0, "wp-p47");
assertEq(s1.selectedBeadId, "wp-88t", "hover preserves selection");
assertEq(s1.hoveredBeadId, "wp-p47", "hover recorded");
assertEq(getBeadDeckActiveId(s1), "wp-p47", "hover wins over selection");
assertEq(s0.hoveredBeadId, null, "original untouched by transition");
assertEq(beadDeckHoverEnter(s1, "wp-unknown") === s1, true, "unknown hover no-op same ref");
assertEq(beadDeckHoverEnter(s0, null) === s0, true, "null hover no-op");
assertEq(beadDeckHoverLeave(s1, "wp-muq") === s1, true, "stale hover leave no-op");
const s2 = beadDeckHoverLeave(s1, "wp-p47");
assertEq(s2.hoveredBeadId, null, "hover cleared");
assertEq(getBeadDeckActiveId(s2), "wp-88t", "selection resumes after hover-out");
assertEq(beadDeckHoverLeave(s1).hoveredBeadId, null, "idless hover leave clears");

// Click pins; a hover cycle previews then restores the pin.
const s3 = beadDeckSelect(s2, "wp-muq");
assertEq(s3.selectedBeadId, "wp-muq", "click pins");
assertEq(beadDeckSelect(s3, "nope-nope") === s3, true, "unknown select no-op");
const s4 = beadDeckHoverEnter(s3, "wp-88t");
assertEq(getBeadDeckActiveId(s4), "wp-88t", "hover previews inside pinned deck");
const s5 = beadDeckHoverLeave(s4, "wp-88t");
assertEq(getBeadDeckActiveId(s5), "wp-muq", "hover-out restores the pin");

// syncRefs keeps what survives, falls back, nulls removed hover, creates fresh from null.
const s6 = beadDeckSyncRefs(s3, ["wp-88t", "wp-muq", "wp-ff2"], {});
assertEq(s6.selectedBeadId, "wp-muq", "selection kept when still in refs");
assertEq(JSON.stringify(s6.refs), '["wp-88t","wp-muq","wp-ff2"]', "refs replaced");
const s7 = beadDeckSyncRefs(s4, ["wp-p47", "wp-ff2"], {});
assertEq(s7.selectedBeadId, "wp-p47", "removed selection falls back to first ref");
assertEq(s7.hoveredBeadId, null, "removed hover nulled");
const s8 = beadDeckSyncRefs(s4, ["wp-88t", "wp-p47"], { initialSelected: "wp-p47" });
assertEq(s8.selectedBeadId, "wp-p47", "initialSelected used as fallback");
const s9 = beadDeckSyncRefs(null, ["wp-muq"], {});
assertEq(s9.selectedBeadId, "wp-muq", "null state creates fresh");
assertEq(s9.hoveredBeadId, null, "fresh state hover null");

// ---- Deck shell ----
assertEq(buildBeadPreviewDeckHtml([], {}), "", "empty refs render nothing");
const deckRefs = ["wp-88t", "wp-muq"];
const deckHints = { "wp-88t": { title: "Preview Deck" }, "wp-muq": { title: "Action Cards" } };
let deckState = createBeadDeckState(deckRefs, {});
let deck = buildBeadPreviewDeckHtml(deckRefs, { deckState: deckState, hints: deckHints });
assertIncludes(deck, "bead-preview-deck", "wrapper class");
assertIncludes(deck, 'data-bead-preview-deck="1"', "wrapper marker");
assertIncludes(deck, "bead-deck-tabs", "tab strip");
assertIncludes(deck, "bead-deck-stage", "stage");
assertIncludes(deck, 'data-bead-deck-tab="wp-88t"', "tab wp-88t");
assertIncludes(deck, 'data-bead-deck-tab="wp-muq"', "tab wp-muq");
assertIncludes(deck, 'aria-selected="true"', "selected tab aria");
assertIncludes(deck, "is-selected", "selected class");
assertIncludes(deck, "is-active", "active class");
assertIncludes(deck, "Beads (2)", "default bar title");
assertIncludes(deck, "Hover to preview · Click to pin", "hint line");
assertIncludes(deck, "Pinned", "pinned badge");
assertIncludes(deck, 'data-bead-deck-open="wp-88t"', "open button targets selected bead");

// Hovering another tab previews it, flips the badge and retargets the button.
deckState = beadDeckHoverEnter(deckState, "wp-muq");
deck = buildBeadPreviewDeckHtml(deckRefs, { deckState: deckState, hints: deckHints });
assertIncludes(deck, "is-hovered", "hovered class");
assertIncludes(deck, "Previewing", "previewing badge");
assertIncludes(deck, 'data-bead-deck-open="wp-muq"', "open button follows hover");

// A custom deck title replaces the default bar title.
deck = buildBeadPreviewDeckHtml(deckRefs, { deckState: createBeadDeckState(deckRefs, {}), deckTitle: "Merge order" });
assertIncludes(deck, "Merge order", "custom bar title");
assertNotIncludes(deck, "Beads (2)", "custom title replaces default");

// innerOnly drops the outer wrapper marker.
deck = buildBeadPreviewDeckHtml(deckRefs, { deckState: createBeadDeckState(deckRefs, {}), innerOnly: true });
assertNotIncludes(deck, 'data-bead-preview-deck="1"', "innerOnly has no wrapper marker");

// Long hint titles truncate at a word boundary inside the tab.
const longTitle = "Native Inline Bead Ref Highlighting, Hover/Click Bead Preview Deck & Pretty-Printed HTML Summary";
deck = buildBeadPreviewDeckHtml(["wp-88t"], {
  deckState: createBeadDeckState(["wp-88t"], {}),
  hints: { "wp-88t": { title: longTitle } },
});
assertIncludes(deck, "Preview…", "tab title truncated with ellipsis");

// ---- Collapsed chip bar state & toggle helpers (wp-fat.14) ----
let collapsedSt = createBeadDeckState(["wp-88t", "wp-muq"], { expanded: false });
assertEq(collapsedSt.expanded, false, "collapsed state honors expanded:false");
assertEq(isBeadDeckStageVisible(collapsedSt), false, "stage hidden while collapsed and unhovered");
let collapsedDeck = buildBeadPreviewDeckHtml(["wp-88t", "wp-muq"], { deckState: collapsedSt, source: "inline" });
assertIncludes(collapsedDeck, "is-collapsed", "collapsed deck carries is-collapsed class");
assertIncludes(collapsedDeck, 'data-bead-deck-collapsed="1"', "collapsed data attr");
assertIncludes(collapsedDeck, 'data-bead-deck-source="inline"', "inline source attr");
assertIncludes(collapsedDeck, 'data-bead-deck-toggle="1"', "toggle button present");
assertIncludes(collapsedDeck, 'aria-expanded="false"', "toggle aria-expanded false");
assertIncludes(collapsedDeck, 'hidden aria-hidden="true"', "stage hidden while collapsed");
assertNotIncludes(collapsedDeck, "bead-pretty-shimmer", "no eager loading shimmer while collapsed");

// Hovering a chip on a collapsed deck makes stage visible without flipping expanded.
const hovCollapsed = beadDeckHoverEnter(collapsedSt, "wp-muq");
assertEq(hovCollapsed.expanded, false, "hover does not permanently expand");
assertEq(isBeadDeckStageVisible(hovCollapsed), true, "hover makes stage visible");
const hovLeaveCollapsed = beadDeckHoverLeave(hovCollapsed, "wp-muq");
assertEq(isBeadDeckStageVisible(hovLeaveCollapsed), false, "hover-out collapses stage back");

// Selecting (clicking) or toggling expands; toggling again collapses.
const selExpanded = beadDeckSelect(collapsedSt, "wp-muq");
assertEq(selExpanded.expanded, true, "click select expands stage");
assertEq(selExpanded.selectedBeadId, "wp-muq", "click pins selected bead");
const toggledOff = beadDeckToggleExpanded(selExpanded);
assertEq(toggledOff.expanded, false, "toggle collapses expanded deck");
const toggledOn = beadDeckToggleExpanded(toggledOff);
assertEq(toggledOn.expanded, true, "toggle re-expands collapsed deck");

console.log("BEAD_PREVIEW_DECK_STATE_OK");
"""

_JS_BEAD_CACHE = r"""
(async function main() {
  try {
    const bead = { id: "wp-88t", title: "Deck", description: "Body." };
    let calls = [];
    const okFetch = async function (url, init) {
      calls.push({ url: url, init: init });
      return jsonRes(200, true, { bead: bead });
    };

    // ---- In-flight dedup (the Map is set synchronously) ----
    clearBeadPreviewCache();
    calls = [];
    const pair = await Promise.all([
      fetchBeadPreviewDetail("wp-88t", { fetchImpl: okFetch }),
      fetchBeadPreviewDetail("wp-88t", { fetchImpl: okFetch }),
    ]);
    assertEq(calls.length, 1, "concurrent fetches deduped to one request");
    assertEq(calls[0].url, "/api/beads/wp-88t", "bare URL without project");
    assertEq(calls[0].init.cache, "no-store", "no-store cache mode");
    assertEq(pair[0], pair[1], "both callers share one entry object");
    assertEq(pair[0].status, "ok", "ok status");
    assertEq(pair[0].bead, bead, "bead passthrough");

    // ---- 60s ok TTL ----
    clearBeadPreviewCache();
    calls = [];
    const t0 = Date.now();
    const e1 = await fetchBeadPreviewDetail("wp-88t", { fetchImpl: okFetch, nowMs: t0 });
    const e2 = await fetchBeadPreviewDetail("wp-88t", { fetchImpl: okFetch, nowMs: t0 + 59000 });
    assertEq(calls.length, 1, "cache hit inside the 60s TTL");
    assertEq(e2, e1, "same entry object on hit");
    const e3 = await fetchBeadPreviewDetail("wp-88t", {
      fetchImpl: okFetch,
      nowMs: t0 + BEAD_PREVIEW_CACHE_TTL_MS + 5000,
    });
    assertEq(calls.length, 2, "expired entry refetches");
    assertEq(e3 === e1, false, "fresh entry object after expiry");

    // ---- 30s not-found TTL ----
    clearBeadPreviewCache();
    calls = [];
    const nfFetch = async function () {
      calls.push(1);
      return jsonRes(404, false, { error: "Nope" });
    };
    const n1 = await fetchBeadPreviewDetail("wp-muq", { fetchImpl: nfFetch });
    assertEq(n1.status, "not_found", "404 maps to not_found");
    assertEq(n1.error, "Nope", "server error text kept");
    assertEq(n1.bead, null, "no bead on 404");
    const n2 = await fetchBeadPreviewDetail("wp-muq", { fetchImpl: nfFetch, nowMs: n1.fetchedAt + 29000 });
    assertEq(calls.length, 1, "not-found cached for 30s");
    assertEq(n2, n1, "same not-found entry");
    await fetchBeadPreviewDetail("wp-muq", { fetchImpl: nfFetch, nowMs: n1.fetchedAt + 31000 });
    assertEq(calls.length, 2, "not-found entry expires");

    // Default not-found message when the body carries no error text.
    clearBeadPreviewCache();
    const n3 = await fetchBeadPreviewDetail("wp-p47", {
      fetchImpl: async function () { return jsonRes(404, false, {}); },
    });
    assertEq(n3.error, "Bead not found", "default not-found message");

    // ---- Errors are never cached (Retry works immediately) ----
    clearBeadPreviewCache();
    calls = [];
    let mode = "http500";
    const errFetch = async function () {
      calls.push(1);
      if (mode === "http500") return jsonRes(500, false, {});
      if (mode === "throw") throw new Error("network down");
      return jsonRes(200, true, { nope: true });
    };
    let r = await fetchBeadPreviewDetail("wp-88t", { fetchImpl: errFetch });
    assertEq(r.status, "error", "500 maps to error");
    assertEq(r.error, "HTTP 500", "http status message");
    r = await fetchBeadPreviewDetail("wp-88t", { fetchImpl: errFetch });
    assertEq(calls.length, 2, "http errors never cached");
    mode = "throw";
    r = await fetchBeadPreviewDetail("wp-88t", { fetchImpl: errFetch });
    assertEq(r.error, "network down", "throw message kept");
    r = await fetchBeadPreviewDetail("wp-88t", { fetchImpl: errFetch });
    assertEq(calls.length, 4, "network errors never cached");
    mode = "shape";
    r = await fetchBeadPreviewDetail("wp-88t", { fetchImpl: errFetch });
    assertEq(r.error, "Unexpected API response", "missing-bead shape error");
    r = await fetchBeadPreviewDetail("wp-88t", { fetchImpl: errFetch });
    assertEq(calls.length, 6, "shape errors never cached");

    // ---- forceRefresh bypasses the fresh cache ----
    clearBeadPreviewCache();
    calls = [];
    await fetchBeadPreviewDetail("wp-88t", { fetchImpl: okFetch });
    const f2 = await fetchBeadPreviewDetail("wp-88t", { fetchImpl: okFetch, forceRefresh: true });
    assertEq(calls.length, 2, "forceRefresh refetches");
    assertEq(f2.status, "ok", "fresh entry ok");

    // ---- Project scoping, cache keys, URL encoding ----
    clearBeadPreviewCache();
    calls = [];
    await fetchBeadPreviewDetail("wp-88t", { fetchImpl: okFetch, projectId: "p1" });
    assertEq(calls[0].url, "/api/beads/wp-88t?project_id=p1", "project query string");
    await fetchBeadPreviewDetail("wp-88t", { fetchImpl: okFetch });
    assertEq(calls.length, 2, "different scope -> different entry");
    assertEq(calls[1].url, "/api/beads/wp-88t", "no project -> bare URL");
    await fetchBeadPreviewDetail("wp-88t", { fetchImpl: okFetch, projectId: "p1" });
    assertEq(calls.length, 2, "p1 entry still cached");
    assertEq(getBeadPreviewCacheKey("wp-88t", ""), "_::wp-88t", "empty project key");
    assertEq(getBeadPreviewCacheKey("wp-88t", "p1"), "p1::wp-88t", "project key");
    await fetchBeadPreviewDetail("a b", { fetchImpl: okFetch, projectId: "proj x" });
    assertEq(calls[calls.length - 1].url, "/api/beads/a%20b?project_id=proj%20x", "encoded URL");

    // ---- Missing id: zero fetches ----
    calls = [];
    let miss = await fetchBeadPreviewDetail("", { fetchImpl: okFetch });
    assertEq(miss.status, "error", "empty id errors");
    assertEq(miss.error, "Missing bead id", "missing id message");
    miss = await fetchBeadPreviewDetail(null, { fetchImpl: okFetch });
    assertEq(miss.error, "Missing bead id", "null id message");
    assertEq(calls.length, 0, "no fetch for a missing id");

    // ---- Offline fallback ----
    const savedFetch = globalThis.fetch;
    globalThis.fetch = undefined;
    try {
      const off = await fetchBeadPreviewDetail("wp-offline", {});
      assertEq(off.status, "error", "offline errors");
      assertEq(off.error, "Offline", "offline message");
    } finally {
      globalThis.fetch = savedFetch;
    }

    console.log("BEAD_PREVIEW_DECK_CACHE_OK");
  } catch (err) {
    console.error(err && err.stack ? err.stack : String(err));
    process.exit(1);
  }
})();
"""

_JS_BEAD_PRETTY = r"""
// ---- Viewer-local time formatting (never a hardcoded zone) ----
const iso = "2026-12-20T09:30:00Z";
const utcOut = formatPrettyBeadLocalTime(iso, { locale: "en-US", timeZone: "UTC" });
assertIncludes(utcOut, "Dec 20, 2026", "UTC date parts");
assertIncludes(utcOut, "9:30 AM", "UTC hour");
const tokyoOut = formatPrettyBeadLocalTime(iso, { locale: "en-US", timeZone: "Asia/Tokyo" });
assertIncludes(tokyoOut, "6:30 PM", "Tokyo hour");
if (!/GMT\+9|JST/.test(tokyoOut)) throw new Error("Tokyo zone abbreviation missing: " + tokyoOut);
assertEq(utcOut === tokyoOut, false, "zone changes the output");
assertEq(formatPrettyBeadLocalTime(iso, { locale: "en-US", timeZone: "UTC" }), utcOut, "deterministic");
assertEq(formatPrettyBeadLocalTime("", {}), "", "empty input");
assertEq(formatPrettyBeadLocalTime("not-a-date", {}), "", "invalid input");
assertEq(formatPrettyBeadLocalTime(null, {}), "", "null input");
const landing = formatPrettyBeadLocalTime("2026-12-20T18:00:00Z", { locale: "en-US", timeZone: "UTC" });
assertIncludes(landing, "6:00 PM", "landing hour");

// ---- Pure formatters ----
assertEq(formatPrettyMinutes(45), "~45m", "45 minutes");
assertEq(formatPrettyMinutes(80), "1h 20m", "80 minutes");
assertEq(formatPrettyMinutes(120), "2h", "120 minutes");
assertEq(formatPrettySeconds(3700), "1h 1m", "3700 seconds");
assertIncludes(formatPrettyCompactTokens(12345), "12.3k", "compact tokens");
assertIncludes(formatPrettyCompactTokens(999), "999", "small token counts stay plain");

// ---- SITREP body: interactive checkboxes + progress ----
const sitrep = [
  "### 1. MISSION",
  "Ship the bead preview deck hermetically.",
  "",
  "### 2. ACCEPTANCE",
  "- [x] Refs highlight",
  "- [x] Deck mounts",
  "- [ ] Cache honored",
  "",
  "### 3. FLEET & SCOPE",
  "- 2 Pups staffed",
  "",
  "### 4. RISKS & BLOCKERS",
  "None recorded.",
].join("\n");
const sitrepHtml = renderPrettyBeadBodyHtml(sitrep, { interactiveCheckboxes: true });
assertIncludes(sitrepHtml, "1. MISSION", "mission head");
assertIncludes(sitrepHtml, "2. ACCEPTANCE", "acceptance head");
assertIncludes(sitrepHtml, "3. FLEET &amp; SCOPE", "fleet head escaped");
assertIncludes(sitrepHtml, "4. RISKS &amp; BLOCKERS", "risks head escaped");
assertIncludes(sitrepHtml, "Ship the bead preview deck hermetically.", "mission prose");
assertIncludes(sitrepHtml, '<label class="bead-pretty-check-item sitrep-check-item is-checked">', "checked item");
assertIncludes(sitrepHtml, '<label class="bead-pretty-check-item sitrep-check-item">', "unchecked item");
assertIncludes(sitrepHtml, '<input type="checkbox" data-sitrep-line="4" checked>', "line 4 checked");
assertIncludes(sitrepHtml, '<input type="checkbox" data-sitrep-line="5" checked>', "line 5 checked");
assertIncludes(sitrepHtml, '<input type="checkbox" data-sitrep-line="6">', "line 6 unchecked");
assertIncludes(sitrepHtml, '<span class="bead-pretty-check-text">Refs highlight</span>', "check text span");
assertIncludes(sitrepHtml, 'id="beadShowSitrepProgress"', "progress fill id");
assertIncludes(sitrepHtml, 'style="width:67%"', "progress width");
assertIncludes(sitrepHtml, 'id="beadShowSitrepProgressLabel"', "progress label id");
assertIncludes(sitrepHtml, "2/3", "progress fraction");
assertIncludes(sitrepHtml, "67%", "progress percent");

const flatHtml = renderPrettyBeadBodyHtml(sitrep, {});
assertNotIncludes(flatHtml, "data-sitrep-line", "flat body has no line inputs");
assertNotIncludes(flatHtml, "beadShowSitrepProgress", "flat body has no progress ids");
assertIncludes(flatHtml, "bead-pretty-check-icon", "flat check icons");
assertIncludes(flatHtml, "✓", "done icon");
assertIncludes(flatHtml, "○", "todo icon");

// Empty sections + preamble lead.
const sparseHtml = renderPrettyBeadBodyHtml(
  "## 1. MISSION\nShip it.\n\n## 2. ACCEPTANCE\n\n## 3. FLEET & SCOPE\n\n## 4. RISKS & BLOCKERS\n",
  { interactiveCheckboxes: true }
);
assertIncludes(sparseHtml, "No acceptance items recorded.", "empty acceptance");
assertIncludes(sparseHtml, "Nothing recorded.", "empty sections");
const leadHtml = renderPrettyBeadBodyHtml("Intro line before sections.\n\n" + sitrep, { interactiveCheckboxes: true });
assertIncludes(leadHtml, '<p class="bead-pretty-lead">Intro line before sections.</p>', "preamble lead");

// ---- Legacy single paragraph ----
const legacy = "Ship the bead preview deck with highlighting (1) inline refs and hover deck (2) pretty summaries (3) hermetic tests. Done when: `pytest tests/test_bead_preview_deck.py` is green in packages/wolfeden/index.html.";
const parsedLegacy = parsePrettyBeadDescription(legacy);
assertEq(parsedLegacy.mode, "legacy", "legacy mode");
assertIncludes(parsedLegacy.leadSummary, "Ship the bead preview deck with highlighting", "lead summary");
assertEq(parsedLegacy.scopeItems.length, 3, "three inline-numbered scope items");
assertIncludes(parsedLegacy.doneWhen, "pytest tests/test_bead_preview_deck.py", "done-when clause");
assertIncludes(parsedLegacy.filePaths.join("|"), "tests/test_bead_preview_deck.py", "py file path badge");
assertIncludes(parsedLegacy.filePaths.join("|"), "packages/wolfeden/index.html", "html file path badge");

const legacyHtml = renderPrettyBeadBodyHtml(legacy, { labels: ["feature", "test"] });
assertIncludes(legacyHtml, '<p class="bead-pretty-lead">Ship the bead preview deck with highlighting</p>', "legacy lead");
assertIncludes(legacyHtml, '<ol class="bead-pretty-scope-list">', "scope list");
assertIncludes(legacyHtml, "inline refs and hover deck", "scope item 1");
assertIncludes(legacyHtml, "pretty summaries", "scope item 2");
assertIncludes(legacyHtml, '<div class="bead-pretty-done-when">', "done-when block");
assertIncludes(legacyHtml, "Done when</span>", "done-when label");
assertIncludes(legacyHtml, '<code class="bead-pretty-code">pytest tests/test_bead_preview_deck.py</code>', "code chip");
assertIncludes(legacyHtml, '<span class="bead-pretty-file-inline">packages/wolfeden/index.html</span>', "file inline span");
assertIncludes(legacyHtml, "bead-pretty-file-chip", "file chips");
assertIncludes(legacyHtml, "bead-pretty-label-chip", "label chips");

// Legacy checkbox checklist keeps sitrep line indices + progress ids.
const legacyChecks = renderPrettyBeadBodyHtml("Legacy intro.\n- [x] First step\n- [ ] Second step", { interactiveCheckboxes: true });
assertIncludes(legacyChecks, 'data-sitrep-line="1"', "legacy line 1");
assertIncludes(legacyChecks, 'data-sitrep-line="2"', "legacy line 2");
assertIncludes(legacyChecks, 'id="beadShowSitrepProgress"', "legacy progress fill");
assertIncludes(legacyChecks, 'id="beadShowSitrepProgressLabel"', "legacy progress label");

// Legacy What / Done when / Notes format: Done when must stop at end of line
// and MUST NOT swallow subsequent Notes/paragraphs.
const whatDoneNotes = "What: Ship preview deck.\nDone when: Hover and click work cleanly.\nNotes: Follow up with mobile polish.";
const parsedWdn = parsePrettyBeadDescription(whatDoneNotes);
assertEq(parsedWdn.mode, "legacy", "what/done/notes mode");
assertEq(parsedWdn.doneWhen, "Hover and click work cleanly.", "doneWhen is line-bounded");
assertNotIncludes(parsedWdn.doneWhen, "Notes:", "Notes not swallowed into doneWhen");
const wdnHtml = renderPrettyBeadBodyHtml(whatDoneNotes, {});
assertIncludes(wdnHtml, "What: Ship preview deck.", "What line preserved");
assertIncludes(wdnHtml, "Hover and click work cleanly.", "Done when rendered");
assertIncludes(wdnHtml, "Notes: Follow up with mobile polish.", "Notes preserved in body");

// Empty description.
assertIncludes(renderPrettyBeadBodyHtml("", {}), '<div class="bead-pretty-empty">No description recorded yet.</div>', "empty body");
assertIncludes(renderPrettyBeadBodyHtml(null, {}), "bead-pretty-empty", "null body");

// Regression (wp-88t review): label chips survive an empty description, XSS-safe.
const emptyLabeledBody = renderPrettyBeadBodyHtml("", { labels: ["feature", '<img src=x onerror=alert(1)>'] });
assertIncludes(emptyLabeledBody, "No description recorded yet.", "empty + labels keeps empty note");
assertIncludes(emptyLabeledBody, "bead-pretty-label-chip", "empty + labels keeps chip row");
assertIncludes(emptyLabeledBody, "feature", "label text preserved");
assertNoLiveBreakout(emptyLabeledBody, "empty body with hostile label");

// Regression (wp-88t review): summary of a bead with no description keeps its labels.
const emptyDescSummary = renderPrettyBeadSummaryHtml({ id: "wp-88t", title: "Empty desc", status: "open", labels: ["feature"] }, { status: "ok" });
assertIncludes(emptyDescSummary, "bead-pretty-label-chip", "summary empty desc label chip");
assertIncludes(emptyDescSummary, "feature", "summary empty desc label text");

// Regression (wp-88t review): a section's prose renders before its numbered list.
const mixedSitrep = [
  "### 1. MISSION",
  "Ship it.",
  "",
  "### 2. ACCEPTANCE",
  "- [ ] Verify",
  "",
  "### 3. FLEET & SCOPE",
  "Two Pups staffed.",
  "1. Pup A builds",
  "2. Pup B reviews",
  "",
  "### 4. RISKS & BLOCKERS",
  "None.",
].join("\n");
const mixedSitrepHtml = renderPrettyBeadBodyHtml(mixedSitrep, {});
const fleetHeadIdx = mixedSitrepHtml.indexOf("3. FLEET &amp; SCOPE");
const fleetProseIdx = mixedSitrepHtml.indexOf("Two Pups staffed.", fleetHeadIdx);
const fleetListIdx = mixedSitrepHtml.indexOf('<ol class="bead-pretty-scope-list">', fleetHeadIdx);
if (fleetHeadIdx === -1 || fleetProseIdx === -1 || fleetListIdx === -1) throw new Error("mixed sitrep markers missing");
if (fleetProseIdx >= fleetListIdx) throw new Error("section prose must render before the numbered scope list");

// Regression (wp-88t review): not_found fallback offers Retry like the error branch.
const nfRetry = renderPrettyBeadSummaryHtml(null, { beadId: "wp-404", status: "not_found" });
assertIncludes(nfRetry, 'data-bead-deck-retry="wp-404"', "not-found retry attr");

// ---- KPI header + telemetry ----
const bead = {
  id: "wp-88t",
  title: "Native Inline Bead Preview Deck",
  status: "in_progress",
  priority: 1,
  issue_type: "feature",
  assignee: "wolfepack",
  updated_at: "2026-12-20T09:30:00Z",
  description: sitrep,
  wolfeden: {
    eta: { total_eta_minutes: 80, estimated_landing_at: "2026-12-20T18:00:00Z", phase: "active" },
    logstat: { runs_total: 3, pups_total: 2, tokens_total: 12345, cost_usd: 0.42, cycle_seconds: 3700 },
  },
};
const summary = renderPrettyBeadSummaryHtml(bead, { showOpenButton: true, modeBadge: "pinned", locale: "en-US", timeZone: "UTC" });
assertIncludes(summary, "bead-pretty-pri-p1", "priority class");
assertIncludes(summary, "P1", "priority badge text");
assertIncludes(summary, "bead-pretty-status-in_progress", "status pill class");
assertIncludes(summary, "In Progress", "status pill text");
assertIncludes(summary, "@wolfepack", "assignee auto-mention");
assertIncludes(summary, "Updated Dec 20, 2026, 9:30 AM", "updated timestamp viewer-local");
assertIncludes(summary, "bead-pretty-telemetry", "telemetry strip");
assertIncludes(summary, "1h 20m", "eta pill");
assertIncludes(summary, "lands Dec 20, 2026, 6:00 PM", "landing pill");
assertIncludes(summary, "3 runs · 2 pups", "runs/pups pill");
assertIncludes(summary, "12.3k tok", "tokens pill");
assertIncludes(summary, "$0.42", "cost pill");
assertIncludes(summary, "1h 1m cycle", "cycle pill");
assertIncludes(summary, 'data-bead-deck-open="wp-88t"', "open show page button");
assertIncludes(summary, "Open Show Page", "open button text");
assertIncludes(summary, "Pinned", "mode badge");

const previewSummary = renderPrettyBeadSummaryHtml(bead, { showOpenButton: false, modeBadge: "previewing", locale: "en-US", timeZone: "UTC" });
assertIncludes(previewSummary, "is-previewing", "previewing class");
assertIncludes(previewSummary, "Previewing", "previewing text");
assertNotIncludes(previewSummary, "bead-deck-open-btn", "open button suppressed");
assertNotIncludes(previewSummary, "Open Show Page", "open text suppressed");

// Closed / closed_at beads suppress the landing pill; singular + zero-cost pills.
const closedBead = Object.assign({}, bead, {
  status: "closed",
  wolfeden: {
    eta: { total_eta_minutes: 45, estimated_landing_at: "2026-12-20T18:00:00Z" },
    logstat: { runs_total: 1, pups_total: 1, tokens_total: 999, cost_usd: 0, cycle_seconds: 60 },
  },
});
const closedHtml = renderPrettyBeadSummaryHtml(closedBead, { showOpenButton: true, locale: "en-US", timeZone: "UTC" });
assertIncludes(closedHtml, "~45m", "closed eta");
assertNotIncludes(closedHtml, "lands ", "closed suppresses landing pill");
assertIncludes(closedHtml, "$0 local", "zero cost pill");
assertIncludes(closedHtml, "1 run · 1 pup", "singular pills");
assertIncludes(closedHtml, "999 tok", "small token pill");
const closedAtBead = Object.assign({}, bead, { closed_at: "2026-12-19T00:00:00Z" });
assertNotIncludes(renderPrettyBeadSummaryHtml(closedAtBead, { locale: "en-US", timeZone: "UTC" }), "lands ", "closed_at suppresses landing");

// No wolfeden block -> no telemetry strip.
const bareHtml = renderPrettyBeadSummaryHtml({ id: "wp-muq", title: "Cards", status: "open", description: "Body." }, { locale: "en-US", timeZone: "UTC" });
assertNotIncludes(bareHtml, "bead-pretty-telemetry", "no wolfeden -> no telemetry");

// Status pill classes for every common status.
for (const s of ["open", "in_progress", "blocked", "closed"]) {
  const pill = renderPrettyBeadSummaryHtml(Object.assign({}, bead, { status: s }), { locale: "en-US", timeZone: "UTC" });
  assertIncludes(pill, "bead-pretty-status-" + s, "status pill " + s);
}

// ---- Fallback panels: loading / not_found / error / offline ----
const loadSummary = renderPrettyBeadSummaryHtml({ id: "wp-load" }, { status: "loading", beadId: "wp-load", locale: "en-US", timeZone: "UTC" });
assertIncludes(loadSummary, "Loading wp-load", "loading text");
assertIncludes(loadSummary, "bead-pretty-shimmer", "shimmer");

const nfSummary = renderPrettyBeadSummaryHtml(null, {
  beadId: "wp-gone",
  status: "not_found",
  error: "Bead not found",
  hint: { title: "Cached Hint", summary: "Offline hint" },
  showOpenButton: true,
});
assertIncludes(nfSummary, "bead-pretty-fallback", "not-found fallback panel");
assertIncludes(nfSummary, "Cached Hint", "hint title kept");

const nfBare = renderPrettyBeadSummaryHtml(null, { beadId: "wp-88t", status: "not_found", showOpenButton: true });
assertIncludes(nfBare, "Bead wp-88t not found in active project", "not-found message");

const errSummary = renderPrettyBeadSummaryHtml(null, { beadId: "wp-err", status: "error", error: "HTTP 500", showOpenButton: true });
assertIncludes(errSummary, "Could not load wp-err: HTTP 500", "error fallback text");
assertIncludes(errSummary, "bead-deck-retry-btn", "retry button class");
assertIncludes(errSummary, 'data-bead-deck-retry="wp-err"', "retry attr");
assertIncludes(errSummary, "Retry", "retry text");

const offSummary = renderPrettyBeadSummaryHtml(null, { beadId: "wp-off", status: "error", showOpenButton: true });
assertIncludes(offSummary, "Could not load wp-off: Offline", "offline fallback text");

// ---- Hostile payloads across every pretty field ----
const xssStr = '"><script>alert(1)</script><img src=x onerror=alert(2)>" onclick="evil()';
const hostileBead = {
  id: "wp-xss1",
  title: xssStr,
  status: xssStr,
  priority: 0,
  assignee: xssStr,
  labels: [xssStr],
  description: "### 1. MISSION\n" + xssStr + "\n### 2. ACCEPTANCE\n- [ ] " + xssStr + "\n`code " + xssStr + "`",
};
const hostileSummary = renderPrettyBeadSummaryHtml(hostileBead, { showOpenButton: true });
assertNoLiveBreakout(hostileSummary, "hostile bead summary");
assertIncludes(hostileSummary, "&lt;script&gt;", "title escaped in summary");
const hostileBody = renderPrettyBeadBodyHtml(hostileBead.description, { labels: hostileBead.labels });
assertNoLiveBreakout(hostileBody, "hostile description body");

console.log("BEAD_PREVIEW_DECK_PRETTY_OK");
"""


# --------------------------------------------------------------------------
# Class 1: static invariants over index.html / SKILL.md (no browser needed).
# --------------------------------------------------------------------------

class TestBeadPreviewDeckStaticInvariants(unittest.TestCase):
    """File hygiene, script syntax, markers, CSS parity, TZ rule, wiring, docs."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_bytes().decode("utf-8")
        cls.skill = SKILL_MD.read_bytes().decode("utf-8")

    def test_file_hygiene_no_bom_lf(self) -> None:
        targets = (
            ("index.html", INDEX_HTML),
            ("SKILL.md", SKILL_MD),
            ("test_bead_preview_deck.py", THIS_TEST),
        )
        for label, path in targets:
            with self.subTest(label=label):
                data = path.read_bytes()
                self.assertFalse(data.startswith(b"\xef\xbb\xbf"), f"{label} starts with a UTF-8 BOM")
                self.assertNotIn(b"\r\n", data, f"{label} contains CRLF line endings")
                self.assertNotIn(b"\x00", data, f"{label} contains a NUL byte")
                data.decode("utf-8")  # raises if the file is not valid UTF-8

    def test_inline_scripts_pass_node_check(self) -> None:
        if NODE is None:
            self.skipTest("Node.js is not on PATH")
        blocks = []
        for m in SCRIPT_TAG_RE.finditer(self.html):
            attrs = m.group(1).lower()
            code = m.group(2)
            if not code.strip():
                continue
            if "type=" in attrs and "javascript" not in attrs and "module" not in attrs:
                continue
            blocks.append((attrs, code))
        self.assertGreater(len(blocks), 0, "no inline <script> blocks found")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmpdir = pathlib.Path(tmp)
            for i, (attrs, code) in enumerate(blocks):
                suffix = ".mjs" if "module" in attrs else ".js"
                path = tmpdir / f"inline_{i}{suffix}"
                path.write_text(code, encoding="utf-8", newline="\n")
                proc = subprocess.run(
                    [NODE, "--check", str(path)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    cwd=tmp,
                )
                with self.subTest(block=i):
                    self.assertEqual(
                        proc.returncode, 0,
                        f"node --check failed for inline block {i}:\n{proc.stderr}",
                    )

    def test_wp88t_markers_unique_and_ordered(self) -> None:
        html = self.html
        for marker in WP88T_MARKERS:
            with self.subTest(marker=marker[:60]):
                self.assertEqual(html.count(marker), 1, f"marker not unique: {marker}")
        css_s = html.index(WP88T_CSS_START)
        css_e = html.index(WP88T_CSS_END)
        self.assertLess(html.index(MD_MENTION_CSS), css_s, "CSS block must follow .md-mention")
        self.assertLess(css_s, css_e, "CSS end must follow CSS start")
        helpers_s = html.index(WP88T_HELPERS_START)
        helpers_e = html.index(WP88T_HELPERS_END)
        self.assertLess(html.index(MUQ_HELPERS_END), helpers_s, "helpers must follow the wp-muq helper block")
        self.assertLess(helpers_s, helpers_e, "helper end must follow helper start")
        self.assertLess(helpers_e, html.index(RENDER_MARKDOWN_DEF), "helpers must end before renderMarkdown")
        wiring_s = html.index(WP88T_WIRING_START)
        wiring_e = html.index(WP88T_WIRING_END)
        self.assertLess(helpers_e, wiring_s, "wiring must follow the helpers")
        self.assertLess(wiring_s, wiring_e, "wiring end must follow wiring start")
        self.assertLess(wiring_e, html.index(MUQ_WIRING_START), "wiring must precede the wp-muq wiring block")

    def test_dark_light_css_parity(self) -> None:
        css_s = self.html.index(WP88T_CSS_START)
        css_e = self.html.index(WP88T_CSS_END) + len(WP88T_CSS_END)
        block = self.html[css_s:css_e]
        # Every wp-88t selector is styled in the dark block.
        for sel in CSS_ALL_SELECTORS:
            with self.subTest(selector=sel, region="dark"):
                self.assertIsNotNone(
                    re.search(re.escape(sel) + r"(?![\w-])", block),
                    f"dark CSS block lacks selector {sel}",
                )
        # Colour-bearing selectors carry an explicit override under every
        # light-theme prefix.
        for prefix in LIGHT_PREFIXES:
            for sel in CSS_COLOUR_SELECTORS:
                with self.subTest(selector=sel, prefix=prefix):
                    pat = re.escape(prefix) + r"\s+" + re.escape(sel) + r"(?![\w-])"
                    self.assertIsNotNone(
                        re.search(pat, block),
                        f"light override missing for {prefix} {sel}",
                    )
        # Purely structural selectors stay colour-free in their dark bodies,
        # so they need no light overrides at all.
        for sel in CSS_STRUCTURAL_SELECTORS:
            with self.subTest(selector=sel, region="structural"):
                bodies = re.findall(
                    r"(?<![\w-])" + re.escape(sel) + r"(?![\w-])[^{}]*\{([^{}]*)\}",
                    block,
                )
                self.assertGreater(len(bodies), 0, f"no dark rule body found for {sel}")
                for body in bodies:
                    low = body.lower()
                    for frag in COLOUR_PROPERTY_FRAGMENTS:
                        self.assertNotIn(frag, low, f"structural selector {sel} carries {frag}")

    def test_no_hardcoded_timezone_in_wp88t_blocks(self) -> None:
        helper_block = self.html[self.html.index(WP88T_HELPERS_START) : self.html.index(WP88T_HELPERS_END)]
        wiring_block = self.html[self.html.index(WP88T_WIRING_START) : self.html.index(WP88T_WIRING_END)]
        self.assertIn("Intl.DateTimeFormat", helper_block, "viewer-local formatting must use Intl")
        self.assertIn("timeZoneName", helper_block, "Intl options must include timeZoneName")
        for name, rx in TZ_LITERAL_PATTERNS:
            with self.subTest(literal=name):
                self.assertIsNone(rx.search(helper_block), f"hardcoded {name} in helper block")
                self.assertIsNone(rx.search(wiring_block), f"hardcoded {name} in wiring block")

    def test_browser_wiring_and_bead_show_integration(self) -> None:
        wiring_block = self.html[self.html.index(WP88T_WIRING_START) : self.html.index(WP88T_WIRING_END)]
        for token in (
            "WeakMap",
            "hydrateBeadPreviewDecks",
            "syncBeadDeckDom",
            "pointerover",
            "pointerout",
            "focusin",
            "focusout",
            "keydown",
            "[data-bead-deck-open]",
            "openBeadShowPage",
            "[data-bead-deck-retry]",
            "MutationObserver",
        ):
            with self.subTest(token=token):
                self.assertIn(token, wiring_block, f"wiring block lacks {token}")
        self.assertIn('id="beadShowView"', self.html, "bead show view section missing")
        self.assertIn(OPEN_BEAD_SHOW_DEF, self.html, "openBeadShowPage missing")
        self.assertIn(BEAD_SHOW_SECTION_DEF, self.html, "beadShowSectionBlock missing")
        window = self.html[self.html.index(BEAD_SHOW_SECTION_DEF) : self.html.index(OPEN_BEAD_SHOW_DEF)]
        self.assertIn("renderPrettyBeadBodyHtml", window, "bead show must render the pretty body")
        self.assertIn("interactiveCheckboxes: true", window, "bead show must opt into interactive checkboxes")
        self.assertIn("bead-show-pretty-legacy", window, "bead show must keep the legacy wrapper class")

    def test_skill_section_7_parity(self) -> None:
        self.assertIn("## 7. Inline Bead references & Bead Preview Deck", self.skill)
        for token in ("bead-cards", "#bead=", "Open Show Page", "Intl.DateTimeFormat"):
            with self.subTest(token=token):
                self.assertIn(token, self.skill)
        self.assertIsNone(MACHINE_PATH_RE.search(self.skill), "SKILL.md carries a machine-local path")


# --------------------------------------------------------------------------
# Class 2: live Node.js behaviour of the verbatim wp-88t JS slices.
# --------------------------------------------------------------------------

@unittest.skipIf(NODE is None, "Node.js is not on PATH")
class TestBeadPreviewDeckNodeBehavior(unittest.TestCase):
    """Execute the extracted helper slices under Node in per-test temp dirs."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.helper_block = _extract_inline_js(INDEX_HTML.read_bytes().decode("utf-8"))

    def _run_js_block(self, js_block: str, ok_marker: str, runner_name: str) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runner = pathlib.Path(tmp) / runner_name
            runner.write_text(self.helper_block + "\n" + js_block, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [NODE, str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                cwd=tmp,
            )
        self.assertEqual(
            proc.returncode,
            0,
            f"{runner_name} failed (exit {proc.returncode}):\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}",
        )
        self.assertIn(ok_marker, proc.stdout, f"{runner_name} did not reach its success marker")

    def test_inline_bead_refs_and_xss_safety(self) -> None:
        self._run_js_block(_JS_BEAD_REFS, "BEAD_PREVIEW_DECK_REFS_OK", "run_bead_refs.js")

    def test_bead_cards_fence_and_extractor(self) -> None:
        self._run_js_block(_JS_BEAD_CARDS, "BEAD_PREVIEW_DECK_CARDS_OK", "run_bead_cards.js")

    def test_hover_click_state_machine_and_deck_shell(self) -> None:
        self._run_js_block(_JS_BEAD_STATE, "BEAD_PREVIEW_DECK_STATE_OK", "run_bead_state.js")

    def test_preview_cache_dedup_ttl_and_fallbacks(self) -> None:
        self._run_js_block(_JS_BEAD_CACHE, "BEAD_PREVIEW_DECK_CACHE_OK", "run_bead_cache.js")

    def test_pretty_summary_sitrep_legacy_tz_and_xss(self) -> None:
        self._run_js_block(_JS_BEAD_PRETTY, "BEAD_PREVIEW_DECK_PRETTY_OK", "run_bead_pretty.js")

    def test_browser_wiring_dom_hover_click_and_fallback(self) -> None:
        html = INDEX_HTML.read_bytes().decode("utf-8")
        w_start = html.index(WP88T_WIRING_START)
        w_end = html.index(WP88T_WIRING_END, w_start) + len(WP88T_WIRING_END)
        wiring_src = html[w_start:w_end]
        dom_script = r"""
(async function () {
  // Minimal DOM mock for testing the verbatim browser-wiring block in Node.
  function makeClassList(initial) {
    const set = new Set((initial || "").split(/\s+/).filter(Boolean));
    return {
      add: function (c) { set.add(c); },
      remove: function (c) { set.delete(c); },
      contains: function (c) { return set.has(c); },
      toggle: function (c, force) {
        if (force === undefined) { if (set.has(c)) { set.delete(c); return false; } set.add(c); return true; }
        if (force) set.add(c); else set.delete(c);
        return !!force;
      },
      toString: function () { return Array.from(set).join(" "); },
    };
  }
  function makeEl(tag, classStr, attrs) {
    const attrMap = Object.assign({}, attrs || {});
    const el = {
      nodeType: 1,
      tagName: String(tag || "DIV").toUpperCase(),
      classList: makeClassList(classStr),
      parentNode: null,
      children: [],
      textContent: "",
      _innerHTML: "",
      get className() { return el.classList.toString(); },
      set className(v) { el.classList = makeClassList(v); },
      getAttribute: function (k) { return Object.prototype.hasOwnProperty.call(attrMap, k) ? attrMap[k] : null; },
      setAttribute: function (k, v) { attrMap[k] = String(v); },
      removeAttribute: function (k) { delete attrMap[k]; },
      hasAttribute: function (k) { return Object.prototype.hasOwnProperty.call(attrMap, k); },
      appendChild: function (child) { child.parentNode = el; el.children.push(child); return child; },
      removeChild: function (child) {
        const idx = el.children.indexOf(child);
        if (idx !== -1) el.children.splice(idx, 1);
        child.parentNode = null;
        return child;
      },
      contains: function (other) {
        let cur = other;
        while (cur) { if (cur === el) return true; cur = cur.parentNode; }
        return false;
      },
      matches: function (sel) {
        const parts = sel.split(",").map(function (s) { return s.trim(); });
        for (const p of parts) {
          if (p === "[data-bead-ref]" && el.hasAttribute("data-bead-ref")) return true;
          if (p === "[data-bead-deck-tab]" && el.hasAttribute("data-bead-deck-tab")) return true;
          if (p === "[data-bead-deck-open]" && el.hasAttribute("data-bead-deck-open")) return true;
          if (p === "[data-bead-deck-retry]" && el.hasAttribute("data-bead-deck-retry")) return true;
          if (p === "[data-bead-deck-toggle]" && el.hasAttribute("data-bead-deck-toggle")) return true;
          if (p === ".bead-preview-deck" && el.classList.contains("bead-preview-deck")) return true;
          if (p === '[data-bead-cards-meta="1"]' && el.getAttribute("data-bead-cards-meta") === "1") return true;
          if (p === ".md" && el.classList.contains("md")) return true;
          if (p === ".msg-assistant" && el.classList.contains("msg-assistant")) return true;
          if (p === ".council-turn:not(.user)" && el.classList.contains("council-turn") && !el.classList.contains("user")) return true;
          if (p === ".bead-deck-stage" && el.classList.contains("bead-deck-stage")) return true;
          if (p === ".bead-deck-tabs" && el.classList.contains("bead-deck-tabs")) return true;
          if (p === ".bead-deck-tab-title" && el.classList.contains("bead-deck-tab-title")) return true;
        }
        return false;
      },
      closest: function (sel) {
        let cur = el;
        while (cur) { if (cur.matches && cur.matches(sel)) return cur; cur = cur.parentNode; }
        return null;
      },
      querySelectorAll: function (sel) {
        const out = [];
        function walk(node) {
          for (const ch of node.children) {
            if (ch.matches && ch.matches(sel)) out.push(ch);
            walk(ch);
          }
        }
        walk(el);
        return out;
      },
      querySelector: function (sel) {
        const list = el.querySelectorAll(sel);
        return list.length ? list[0] : null;
      },
      get innerHTML() { return el._innerHTML; },
      set innerHTML(v) { el._innerHTML = String(v == null ? "" : v); },
    };
    return el;
  }

  const listeners = {};
  const openedShowPages = [];
  const fetchedUrls = [];
  global.state = { activeProjectId: "proj_dom_1" };
  global.openBeadShowPage = function (id, opts) { openedShowPages.push({ id: id, opts: opts }); };
  global.fetch = async function (url) {
    fetchedUrls.push(url);
    if (url.indexOf("/api/beads/batch") !== -1) {
      const q = (url.split("ids=")[1] || "").split("&")[0];
      const ids = decodeURIComponent(q).split(",").filter(Boolean);
      const beads = {};
      const projects = {};
      for (const bid of ids) {
        beads[bid] = { id: bid, title: "Title for " + bid, status: "in_progress", priority: 1, description: "Summary for " + bid };
        projects[bid] = "proj_dom_1";
      }
      return { ok: true, status: 200, json: async function () { return { ok: true, view: "preview", beads: beads, projects: projects, missing: [], count: ids.length }; } };
    }
    const id = decodeURIComponent(url.split("/api/beads/")[1].split("?")[0]);
    return {
      ok: true,
      status: 200,
      json: async function () {
        return { ok: true, bead: { id: id, title: "Title for " + id, status: "in_progress", priority: 1, description: "Summary for " + id } };
      },
    };
  };
  const body = makeEl("body", "");
  global.document = {
    body: body,
    createElement: function (tag) { return makeEl(tag, ""); },
    addEventListener: function (type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    querySelectorAll: function (sel) { return body.querySelectorAll(sel); },
  };
  global.window = { PointerEvent: function () {} };
  function dispatch(type, ev) {
    for (const fn of (listeners[type] || [])) fn(ev);
  }
""" + "\n" + wiring_src + r"""
  clearBeadPreviewCache();
  // 1. Thread-level latest-only dedupe + collapsed chip bar + 0 eager fetches (wp-fat.14):
  //    3 consecutive assistant messages citing wp-88t (latest also cites wp-muq).
  const msgOld1 = makeEl("div", "msg-assistant");
  const mdOld1 = makeEl("div", "md");
  const oldRef1 = makeEl("span", "bead-ref", { "data-bead-ref": "wp-88t" });
  mdOld1.appendChild(oldRef1);
  msgOld1.appendChild(mdOld1);
  body.appendChild(msgOld1);

  const msgOld2 = makeEl("div", "msg-assistant");
  const mdOld2 = makeEl("div", "md");
  const oldRef2 = makeEl("span", "bead-ref", { "data-bead-ref": "wp-88t" });
  mdOld2.appendChild(oldRef2);
  msgOld2.appendChild(mdOld2);
  body.appendChild(msgOld2);

  const msg = makeEl("div", "msg-assistant");
  const md = makeEl("div", "md");
  const ref1 = makeEl("span", "bead-ref", { "data-bead-ref": "wp-88t" });
  const ref2 = makeEl("span", "bead-ref", { "data-bead-ref": "wp-muq" });
  md.appendChild(ref1);
  md.appendChild(ref2);
  msg.appendChild(md);
  body.appendChild(msg);

  hydrateBeadPreviewDecks(document);
  await new Promise(function (r) { setTimeout(r, 30); });

  assertEq(fetchedUrls.length, 0, "0 eager fetches on thread load for inline refs");
  assertEq(msgOld1.children.some(function (c) { return c.classList.contains("bead-preview-deck"); }), false, "older msg 1 deck omitted by dedupe");
  assertEq(msgOld2.children.some(function (c) { return c.classList.contains("bead-preview-deck"); }), false, "older msg 2 deck omitted by dedupe");

  const deck = msg.children.find(function (c) { return c.classList.contains("bead-preview-deck"); });
  assertEq(Boolean(deck), true, "single collapsed deck mounted beneath latest assistant message");
  assertEq(deck.getAttribute("data-bead-preview-deck"), "1", "deck data attribute set");
  assertEq(deck.getAttribute("data-bead-deck-collapsed"), "1", "inline deck starts collapsed");
  assertEq(deck.classList.contains("is-collapsed"), true, "inline deck has is-collapsed class");
  assertEq(ref1.classList.contains("is-bead-active"), false, "collapsed inline ref not active before hover/click");
  assertEq(ref2.classList.contains("is-bead-active"), false, "second ref not active before hover/click");

  // 2. Hover wp-muq on latest msg -> lazily expands preview & fetches after 150ms debounce; hover-out collapses back.
  dispatch("pointerover", { target: ref2, relatedTarget: null });
  assertEq(deck.classList.contains("is-collapsed"), false, "hover expands collapsed deck stage");
  assertEq(ref2.classList.contains("is-bead-hovered"), true, "hovered ref gets is-bead-hovered");
  assertEq(ref2.classList.contains("is-bead-active"), true, "hovered ref gets is-bead-active");
  await new Promise(function (r) { setTimeout(r, 180); });
  assertEq(fetchedUrls.length, 1, "hover lazily fetched wp-muq after debounce");
  assertIncludes(fetchedUrls[0], "project_id=proj_dom_1", "activeProjectId passed");
  assertIncludes(fetchedUrls[0], "wp-muq", "hovered bead id requested");
  assertIncludes(deck.innerHTML, "Title for wp-muq", "hover lazily previews hovered bead");
  assertIncludes(deck.innerHTML, "Previewing", "preview mode badge shown on hover");

  dispatch("pointerout", { target: ref2, relatedTarget: body });
  assertEq(ref2.classList.contains("is-bead-hovered"), false, "hover-out clears is-bead-hovered");
  assertEq(deck.classList.contains("is-collapsed"), true, "hover-out re-collapses unpinned deck");

  // 3. Click wp-muq -> pins & expands; click Open Show Page -> calls openBeadShowPage; toggle collapses cleanly.
  let prevented = false;
  dispatch("click", { target: ref2, preventDefault: function () { prevented = true; } });
  await new Promise(function (r) { setTimeout(r, 20); });
  assertEq(prevented, true, "click prevented default");
  assertEq(deck.classList.contains("is-collapsed"), false, "click expands deck");
  assertEq(ref2.classList.contains("is-bead-selected"), true, "click pins wp-muq");
  assertIncludes(deck.innerHTML, "Title for wp-muq", "stage shows pinned wp-muq");
  assertIncludes(deck.innerHTML, "Pinned", "pinned badge shown after click");

  const openBtn = makeEl("button", "bead-deck-open-btn", { "data-bead-deck-open": "wp-muq" });
  deck.appendChild(openBtn);
  dispatch("click", { target: openBtn, preventDefault: function () {} });
  assertEq(openedShowPages.length, 1, "Open Show Page invoked once");
  assertEq(openedShowPages[0].id, "wp-muq", "Open Show Page called with pinned bead id");
  assertEq(openedShowPages[0].opts.projectId, "proj_dom_1", "Open Show Page received projectId");

  const toggleBtn = makeEl("button", "bead-deck-toggle", { "data-bead-deck-toggle": "1" });
  deck.appendChild(toggleBtn);
  dispatch("click", { target: toggleBtn, preventDefault: function () {} });
  assertEq(deck.classList.contains("is-collapsed"), true, "toggle collapses pinned deck");

  // 4. Older deduped inline ref still lazily previews on hover & pins on click!
  dispatch("pointerover", { target: oldRef1, relatedTarget: null });
  await new Promise(function (r) { setTimeout(r, 180); });
  const oldTransientDeck = msgOld1.children.find(function (c) { return c.classList.contains("bead-preview-deck"); });
  assertEq(Boolean(oldTransientDeck), true, "hovering older deduped ref mounts transient preview deck");
  assertIncludes(oldTransientDeck.innerHTML, "Title for wp-88t", "older ref lazily fetches & previews wp-88t");
  dispatch("pointerout", { target: oldRef1, relatedTarget: body });
  assertEq(msgOld1.children.some(function (c) { return c.classList.contains("bead-preview-deck"); }), false, "hover-out removes transient deck on older msg");

  dispatch("click", { target: oldRef1, preventDefault: function () {} });
  await new Promise(function (r) { setTimeout(r, 20); });
  const oldPinnedDeck = msgOld1.children.find(function (c) { return c.classList.contains("bead-preview-deck"); });
  assertEq(Boolean(oldPinnedDeck), true, "clicking older deduped ref mounts pinned deck");
  assertEq(oldPinnedDeck.classList.contains("is-collapsed"), false, "older clicked deck is expanded");
  assertIncludes(oldPinnedDeck.innerHTML, "Title for wp-88t", "older clicked deck shows wp-88t summary");

  // 5. Explicit bead-cards fence renders expanded by default & eagerly batch-fetches,
  //    even when the same message also mentions the bead inline (no duplicate tabs).
  const fenceMsg = makeEl("div", "msg-assistant");
  const fenceMd = makeEl("div", "md");
  const fenceInlineRef = makeEl("span", "bead-ref", { "data-bead-ref": "wp-fence1" });
  const fenceMeta = makeEl("div", "bead-cards-fence-meta", {
    "data-bead-cards-meta": "1",
    "data-bead-cards-payload": JSON.stringify({ ok: true, refs: ["wp-fence1"], hints: {}, selected: "wp-fence1", title: "Milestone" }),
  });
  fenceMd.appendChild(fenceInlineRef);
  fenceMd.appendChild(fenceMeta);
  fenceMsg.appendChild(fenceMd);
  body.appendChild(fenceMsg);
  hydrateBeadPreviewDecks(document);
  await new Promise(function (r) { setTimeout(r, 30); });
  const fenceDeck = fenceMsg.children.find(function (c) { return c.classList.contains("bead-preview-deck"); });
  assertEq(Boolean(fenceDeck), true, "explicit bead-cards fence mounts deck");
  assertEq(fenceDeck.classList.contains("is-collapsed"), false, "explicit bead-cards fence starts expanded");
  assertEq(fenceDeck.getAttribute("data-bead-deck-source"), "fence", "explicit fence source attribute set");
  assertEq((fenceDeck.innerHTML.match(/data-bead-deck-tab="wp-fence1"/g) || []).length, 1, "shared inline + fence bead renders exactly 1 tab");
  assertIncludes(fenceDeck.innerHTML, "Title for wp-fence1", "explicit fence eagerly hydrated via batch");

  // 5b. Inline-to-fence streaming upgrade: inline-only msg starts collapsed, then upgrades
  //     to expanded once a bead-cards fence streams in.
  const upgMsg = makeEl("div", "msg-assistant");
  const upgMd = makeEl("div", "md");
  upgMd.appendChild(makeEl("span", "bead-ref", { "data-bead-ref": "wp-upg1" }));
  upgMsg.appendChild(upgMd);
  body.appendChild(upgMsg);
  hydrateBeadPreviewDecks(document);
  let upgDeck = upgMsg.children.find(function (c) { return c.classList.contains("bead-preview-deck"); });
  assertEq(upgDeck.classList.contains("is-collapsed"), true, "starts collapsed before fence arrives");
  upgMd.appendChild(makeEl("div", "bead-cards-fence-meta", {
    "data-bead-cards-meta": "1",
    "data-bead-cards-payload": JSON.stringify({ ok: true, refs: ["wp-upg1"], hints: {}, selected: "wp-upg1", title: "Upgraded" }),
  }));
  hydrateBeadPreviewDecks(document);
  await new Promise(function (r) { setTimeout(r, 30); });
  upgDeck = upgMsg.children.find(function (c) { return c.classList.contains("bead-preview-deck"); });
  assertEq(upgDeck.classList.contains("is-collapsed"), false, "inline-to-fence upgrade expands deck");
  assertEq(upgDeck.getAttribute("data-bead-deck-source"), "fence", "upgraded deck source becomes fence");

  // 5c. Removing a hovered inline ref during re-render cleans up transient hover deck (never stuck!).
  dispatch("pointerover", { target: oldRef2, relatedTarget: null });
  assertEq(msgOld2.children.some(function (c) { return c.classList.contains("bead-preview-deck"); }), true, "transient hover deck mounted on msgOld2");
  mdOld2.removeChild(oldRef2);
  hydrateBeadPreviewDecks(document);
  assertEq(msgOld2.children.some(function (c) { return c.classList.contains("bead-preview-deck"); }), false, "transient hover deck cleaned up when hovered ref disappears");

  // 5d. Keyboard focusin on an older deduped ref lazily opens preview immediately.
  const msgOld3 = makeEl("div", "msg-assistant");
  const mdOld3 = makeEl("div", "md");
  const oldRef3 = makeEl("span", "bead-ref", { "data-bead-ref": "wp-88t" });
  mdOld3.appendChild(oldRef3);
  msgOld3.appendChild(mdOld3);
  body.children.unshift(msgOld3);
  msgOld3.parentNode = body;
  hydrateBeadPreviewDecks(document);
  assertEq(msgOld3.children.some(function (c) { return c.classList.contains("bead-preview-deck"); }), false, "msgOld3 deduped before focus");
  dispatch("focusin", { type: "focusin", target: oldRef3, relatedTarget: null });
  await new Promise(function (r) { setTimeout(r, 30); });
  const kbdDeck = msgOld3.children.find(function (c) { return c.classList.contains("bead-preview-deck"); });
  assertEq(Boolean(kbdDeck), true, "keyboard focusin lazily mounts older deduped preview");
  assertEq(kbdDeck.classList.contains("is-hover-preview"), true, "keyboard preview has is-hover-preview class");
  assertIncludes(kbdDeck.innerHTML, "Title for wp-88t", "keyboard focusin hydrates older deduped ref");
  dispatch("keydown", { key: "Escape", target: oldRef3, preventDefault: function () {} });
  assertEq(msgOld3.children.some(function (c) { return c.classList.contains("bead-preview-deck"); }), false, "Escape dismisses transient hover preview");

  // 6. Click an inline ref OUTSIDE an assistant message (e.g. file preview modal) -> falls back to openBeadShowPage.
  const modalWrap = makeEl("div", "local-file-md-view");
  const modalRef = makeEl("span", "bead-ref", { "data-bead-ref": "wp-p47" });
  modalWrap.appendChild(modalRef);
  body.appendChild(modalWrap);
  dispatch("click", { target: modalRef, preventDefault: function () {} });
  assertEq(openedShowPages.length, 2, "outside-deck ref click falls back to Open Show Page");
  assertEq(openedShowPages[1].id, "wp-p47", "fallback opens clicked bead id");

  console.log("BEAD_PREVIEW_DECK_DOM_WIRING_OK");
})().catch(function (err) {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
        self._run_js_block(dom_script, "BEAD_PREVIEW_DECK_DOM_WIRING_OK", "run_bead_dom_wiring.js")


if __name__ == "__main__":
    unittest.main()
