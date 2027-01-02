"""Hermetic tests for chat internal hash links (wp-mow / brg_5a184d4b02).

Covers, without a browser, a live server or live WolfeDen state:

  - `node --check` syntax gates for js/chat-hash-links.js and for the
    formatInline() slice of index.html that wires it in.
  - Resolver allow-list: #inbox, #inbox/<outputId>, #bead=<id>, #bead/<id>
    and verified view hashes resolve; traversal segments, scheme prefixes,
    XSS payloads, entity-smuggled markup, over-long ids and unknown views
    (#fleet has no view and normalizeViewName() would drop it on Threads)
    all resolve to null so the markdown stays literal text.
  - Renderer: same-tab pill markup (href="#", role="button", data hooks),
    never target="_blank"; the label is interpolated exactly once (no
    double-escaping); unsafe hashes render nothing.
  - Click routing: explicit host dispatch (openInbox/openBead/switchView),
    default-host preference chains (_wolfedenInboxHost.switchView ->
    _onInboxViewOpened -> _switchView; _openBeadShowPage -> _switchView),
    fail-soft with no window, and the delegated document click listener
    that calls preventDefault() and ignores non-pill clicks.
  - index.html wiring: the script tag sits next to visual-inbox.js and
    loads before the main inline script; formatInline() delegates to the
    module between the file:// pass and the bare-URL pass; the Monolith
    Freeze budget holds (net <= +20 lines, zero new inline named
    functions, check-monolith-freeze.py --strict clean); LF endings.
  - ui-polish-wave2.css carries the fenced .md-hash-link pill rules with
    dark + light theme anchors.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
MODULE_JS = WOLFEDEN_DIR / "js" / "chat-hash-links.js"
CSS_FILE = WOLFEDEN_DIR / "css" / "ui-polish-wave2.css"
# Repo scratch dir (git-ignored); never a dev-server-watched folder.
TMP_DIR = ROOT / ".wolfepack-tmp"

SCRIPT_TAG = '<script src="/js/chat-hash-links.js"></script>'
VISUAL_INBOX_TAG = '<script src="/js/visual-inbox.js"></script>'
BEAD_ATTACHMENTS_TAG = '<script src="/js/bead-attachments.js"></script>'

CSS_START_MARKER = "/* --- Chat internal hash links (wp-mow) ---"
CSS_END_MARKER = "/* --- End chat internal hash links (wp-mow) --- */"

#: Mirrors _FUNC_DEF_RE in scripts/check-monolith-freeze.py: a top-level-style
#: named function definition (<= 8 spaces of indent) on an added diff line.
_INLINE_FUNC_DEF_RE = re.compile(
    r"^[ \t]{0,8}(?:async[ \t]+)?function[ \t]+([A-Za-z_$][A-Za-z0-9_$]*)[ \t]*\("
)

_NODE_PRELUDE = r"""
const assertState = { fails: [] };
function eq(actual, expected, msg) {
  if (actual !== expected) {
    assertState.fails.push(msg + " -> got " + JSON.stringify(actual)
      + ", want " + JSON.stringify(expected));
  }
}
function ok(cond, msg) { if (!cond) assertState.fails.push(msg); }
// Exact mirror of index.html's esc().
function escMirror(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
function makeAnchor(href) {
  return {
    getAttribute: function (k) { return k === "data-chat-hash" ? href : null; },
  };
}
// The hash pass formatInline() runs, applied to already-escaped text.
function hashPass(s) {
  return s.replace(/\[([^\]]+)\]\((#[^\s)]+)\)/g, function (m, label, href) {
    var out = api.renderChatHashLinkHtml(label, href, escMirror);
    return out ? out : m;
  });
}
function finish() {
  console.log(JSON.stringify({ fails: assertState.fails }));
  if (assertState.fails.length) process.exitCode = 1;
}
"""


def _run_node_json(js_source: str, runner_name: str) -> dict:
    """Run ``js_source`` with Node.js and return its JSON stdout.

    The runner is written to the git-ignored ``.wolfepack-tmp/`` scratch dir
    and unconditionally removed afterwards. Skips when node is unavailable.
    """
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not installed; JS runtime gate skipped")
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    path = TMP_DIR / runner_name
    path.write_text(js_source, encoding="utf-8", newline="\n")
    try:
        proc = subprocess.run(
            [node, str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=90,
        )
    finally:
        path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise AssertionError(
            "node runner %s failed (%d):\n%s\n%s"
            % (runner_name, proc.returncode, proc.stdout, proc.stderr))
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _module_node(body: str, runner_name: str) -> list:
    """Run a module-level assertion script; return the failure list."""
    src = "const api = require(%s);\n" % json.dumps(
        str(MODULE_JS).replace("\\", "/"))
    src += _NODE_PRELUDE
    src += body
    src += "\nfinish();\n"
    out = _run_node_json(src, runner_name)
    return out["fails"]


def _extract_function(html: str, marker: str) -> str:
    """Verbatim source of ``<marker> { ... }`` via brace matching.

    Safe for formatInline(): none of its string literals, comments or
    regexes contain unbalanced braces.
    """
    start = html.find(marker)
    if start == -1:
        raise AssertionError("%s not found in index.html" % marker)
    open_pos = html.find("{", start)
    if open_pos == -1:
        raise AssertionError("no opening brace for %s" % marker)
    depth = 0
    for i in range(open_pos, len(html)):
        ch = html[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start:i + 1]
    raise AssertionError("unbalanced braces while extracting %s" % marker)


class TestChatHashLinksHygiene(unittest.TestCase):
    """File hygiene, the node --check gates and the module API surface."""

    @classmethod
    def setUpClass(cls):
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")
        cls.module_raw = MODULE_JS.read_bytes()
        cls.module_src = cls.module_raw.decode("utf-8")
        cls.css_raw = CSS_FILE.read_bytes()

    def test_module_utf8_no_bom_no_crlf(self):
        self.assertFalse(self.module_raw.startswith(b"\xef\xbb\xbf"),
                         "chat-hash-links.js must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.module_raw,
                         "chat-hash-links.js must use LF line endings")

    def test_index_html_no_bom_no_crlf(self):
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"),
                         "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")

    def test_css_no_bom_no_crlf(self):
        self.assertFalse(self.css_raw.startswith(b"\xef\xbb\xbf"),
                         "ui-polish-wave2.css must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.css_raw,
                         "ui-polish-wave2.css must use LF line endings")

    def test_this_test_file_hygiene(self):
        own = pathlib.Path(__file__).read_bytes()
        self.assertFalse(own.startswith(b"\xef\xbb\xbf"),
                         "this test file must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", own, "this test file must use LF line endings")

    def test_module_passes_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; JS syntax gate skipped")
        proc = subprocess.run(
            [node, "--check", str(MODULE_JS)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120,
        )
        self.assertEqual(proc.returncode, 0,
                         "node --check failed on chat-hash-links.js:\n%s" % proc.stderr)

    def test_format_inline_slice_passes_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; JS syntax gate skipped")
        fn_src = _extract_function(self.html, "function formatInline(raw) {")
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        path = TMP_DIR / "wpmow_format_inline_check.js"
        path.write_text(fn_src + "\n", encoding="utf-8", newline="\n")
        try:
            proc = subprocess.run(
                [node, "--check", str(path)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
            )
        finally:
            path.unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 0,
                         "node --check failed on the wired formatInline slice:\n%s"
                         % proc.stderr)

    def test_module_is_a_umd_module_with_expected_api(self):
        self.assertIn("module.exports", self.module_src,
                      "Node.js tests must be able to require() the module")
        self.assertIn("root.WolfeDenChatHashLinks = api", self.module_src)
        fails = _module_node(r"""
ok(typeof api.resolveChatHashHref === "function", "resolveChatHashHref");
ok(typeof api.renderChatHashLinkHtml === "function", "renderChatHashLinkHtml");
ok(typeof api.handleChatHashClick === "function", "handleChatHashClick");
ok(typeof api.installDelegation === "function", "installDelegation");
ok(typeof api.decodeEntities === "function", "decodeEntities");
ok(typeof api.defaultHost === "function", "defaultHost");
ok(api.VIEW_ROUTES && typeof api.VIEW_ROUTES === "object", "VIEW_ROUTES");
eq(Object.isFrozen(api.VIEW_ROUTES), true, "VIEW_ROUTES is frozen");
""", "wpmow_api_surface.js")
        self.assertEqual(fails, [])


class TestChatHashLinksResolver(unittest.TestCase):
    """The strict allow-list: what resolves, and what stays literal."""

    def test_internal_routes_resolve(self):
        fails = _module_node(r"""
eq(api.resolveChatHashHref("#inbox").kind, "inbox", "plain #inbox kind");
eq(api.resolveChatHashHref("#inbox").outputId, "", "plain #inbox outputId");
eq(api.resolveChatHashHref("#inbox/out_123").kind, "inbox", "inbox id kind");
eq(api.resolveChatHashHref("#inbox/out_123").outputId, "out_123", "inbox outputId");
eq(api.resolveChatHashHref("#inbox/abc.def:1-2/3").outputId, "abc.def:1-2/3",
   "output id charset");
eq(api.resolveChatHashHref("#inbox/" + "o".repeat(120)).outputId.length, 120,
   "output id at the 120-char limit");
eq(api.resolveChatHashHref("#bead=wp-4y0").kind, "bead", "bead= kind");
eq(api.resolveChatHashHref("#bead=wp-4y0").beadId, "wp-4y0", "bead= id");
eq(api.resolveChatHashHref("#bead/wp-3xg.3").beadId, "wp-3xg.3", "bead/ id");
eq(api.resolveChatHashHref("#bead=" + "w".repeat(48)).beadId.length, 48,
   "bead id at the 49-char limit");
eq(api.resolveChatHashHref("#command").kind, "view", "command kind");
eq(api.resolveChatHashHref("#command").view, "command", "command view");
eq(api.resolveChatHashHref("#threads").view, "threads", "threads view");
eq(api.resolveChatHashHref("#projects").view, "projects", "projects view");
eq(api.resolveChatHashHref("#tasks").view, "tasks", "tasks view");
eq(api.resolveChatHashHref("#beads").view, "tasks",
   "beads alias normalizes to tasks (VIEW_ALIASES)");
eq(api.resolveChatHashHref("#schedules").view, "schedules", "schedules view");
""", "wpmow_resolver_valid.js")
        self.assertEqual(fails, [])

    def test_unsafe_hashes_resolve_to_null(self):
        fails = _module_node(r"""
eq(api.resolveChatHashHref("#inbox/../../etc/passwd"), null, "dot-dot traversal");
eq(api.resolveChatHashHref("#inbox/a/../b"), null, "mid-path traversal");
eq(api.resolveChatHashHref("#inbox/%2e%2e%2f%2e%2e"), null, "percent-encoded traversal");
eq(api.resolveChatHashHref("#inbox/<script>"), null, "raw angle brackets");
eq(api.resolveChatHashHref("#inbox/&lt;script&gt;alert(1)&lt;/script&gt;"), null,
   "entity-encoded markup");
eq(api.resolveChatHashHref("#inbox/a&quot;onerror=1"), null, "entity-encoded quote");
eq(api.resolveChatHashHref("#inbox/a&apos;onerror=1"), null, "entity-encoded apostrophe");
eq(api.resolveChatHashHref("#inbox/a b"), null, "space in id");
eq(api.resolveChatHashHref('#inbox/a"b'), null, "raw double quote");
eq(api.resolveChatHashHref("#inbox/javascript:alert(1)"), null, "javascript scheme in id");
eq(api.resolveChatHashHref("#inbox/JAVASCRIPT:x"), null, "javascript scheme uppercase");
eq(api.resolveChatHashHref("#inbox/vbscript:x"), null, "vbscript scheme");
eq(api.resolveChatHashHref("#inbox/data:x,y"), null, "data scheme");
eq(api.resolveChatHashHref("#inbox///evil.example"), null, "protocol-relative id");
eq(api.resolveChatHashHref("javascript:alert(1)"), null, "bare javascript url");
eq(api.resolveChatHashHref("https://evil.example/#inbox"), null, "absolute url with hash");
eq(api.resolveChatHashHref("#unknown"), null, "unknown hash");
eq(api.resolveChatHashHref("#fleet"), null, "fleet has no view");
eq(api.resolveChatHashHref("#INBOX"), null, "uppercase inbox is not a route");
eq(api.resolveChatHashHref("#bead-show/wp-1"), null, "bead-show is not a hash route");
eq(api.resolveChatHashHref("#"), null, "bare hash");
eq(api.resolveChatHashHref(""), null, "empty string");
eq(api.resolveChatHashHref(null), null, "null input");
eq(api.resolveChatHashHref("#inbox/"), null, "empty output id");
eq(api.resolveChatHashHref("#bead="), null, "empty bead id");
eq(api.resolveChatHashHref("#bead/bad id"), null, "bead id with space");
eq(api.resolveChatHashHref("#bead=" + "w".repeat(50)), null, "bead id over the limit");
eq(api.resolveChatHashHref("#inbox/" + "o".repeat(121)), null, "output id over the limit");
eq(api.resolveChatHashHref("#inbox/a&b"), null, "raw ampersand");
eq(api.resolveChatHashHref("#inbox/a&amp;b"), null, "entity ampersand");
""", "wpmow_resolver_rejects.js")
        self.assertEqual(fails, [])

    def test_decode_entities_matches_index_html_esc(self):
        fails = _module_node(r"""
eq(api.decodeEntities("a&amp;b&lt;c&gt;d"), "a&b<c>d", "named entities");
eq(api.decodeEntities("Tom &quot;J&quot;"), 'Tom "J"', "quote entity");
eq(api.decodeEntities("it&#39;s"), "it's", "apostrophe entity");
eq(api.decodeEntities("plain"), "plain", "no entities");
eq(api.decodeEntities(null), "", "null input");
eq(api.decodeEntities(""), "", "empty input");
// Round trip: esc() then decode() restores the original.
var sample = '#inbox/<a b>&"c\'d';
eq(api.decodeEntities(escMirror(sample)), sample, "esc/decode round trip");
""", "wpmow_decode_entities.js")
        self.assertEqual(fails, [])


class TestChatHashLinksRenderer(unittest.TestCase):
    """Pill markup: same-tab, escaped, never a live href, never blank-target."""

    def test_renders_same_tab_pill(self):
        fails = _module_node(r"""
var html = api.renderChatHashLinkHtml("Open Inbox", "#inbox", escMirror);
ok(html.indexOf('class="md-hash-link"') !== -1, "pill class");
ok(html.indexOf('href="#"') !== -1, "href is # (same tab, no navigation)");
ok(html.indexOf('role="button"') !== -1, "role button");
ok(html.indexOf('data-chat-hash="#inbox"') !== -1, "data-chat-hash round trip");
ok(html.indexOf('data-hash-kind="inbox"') !== -1, "kind data hook");
ok(html.indexOf(">Open Inbox</a>") !== -1, "label verbatim");
ok(html.indexOf(" target=") === -1, "never target=_blank (data-hash-target is not an attribute)");
ok(html.indexOf("<script") === -1, "no script injection");
var audit = api.renderChatHashLinkHtml("View Audit", "#inbox/out_123", escMirror);
ok(audit.indexOf('data-hash-target="out_123"') !== -1, "output target hook");
var bead = api.renderChatHashLinkHtml("Open Bead", "#bead=wp-4y0", escMirror);
ok(bead.indexOf('data-hash-kind="bead"') !== -1, "bead kind hook");
ok(bead.indexOf('data-hash-target="wp-4y0"') !== -1, "bead target hook");
var cmd = api.renderChatHashLinkHtml("Command Center", "#command", escMirror);
ok(cmd.indexOf('data-hash-kind="view"') !== -1, "view kind hook");
ok(cmd.indexOf('data-hash-target="command"') !== -1, "view target hook");
// The data-chat-hash attribute feeds the resolver back identically.
var m = html.match(/data-chat-hash="([^"]+)"/);
ok(m && api.resolveChatHashHref(m[1]) !== null, "data-chat-hash re-resolves");
""", "wpmow_render_valid.js")
        self.assertEqual(fails, [])

    def test_unsafe_hashes_render_nothing(self):
        fails = _module_node(r"""
eq(api.renderChatHashLinkHtml("Evil", "#inbox/<script>"), null, "angle bracket href");
eq(api.renderChatHashLinkHtml("Evil", "#unknown"), null, "unknown hash");
eq(api.renderChatHashLinkHtml("Evil", "javascript:alert(1)"), null, "javascript url");
eq(api.renderChatHashLinkHtml("Evil", "#inbox/../../etc/passwd"), null, "traversal");
eq(api.renderChatHashLinkHtml("Evil", "#fleet"), null, "fleet stays literal");
""", "wpmow_render_rejects.js")
        self.assertEqual(fails, [])

    def test_label_interpolated_once_and_fallback_escaped(self):
        fails = _module_node(r"""
var lbl = api.renderChatHashLinkHtml("Tom &amp; Jerry", "#inbox", escMirror);
ok(lbl.indexOf(">Tom &amp; Jerry</a>") !== -1, "pre-escaped label stays verbatim");
ok(lbl.indexOf("&amp;amp;") === -1, "label is not double-escaped");
var fb = api.renderChatHashLinkHtml("", "#command", escMirror);
ok(fb.indexOf(">Command Center</a>") !== -1, "empty label falls back");
var fb2 = api.renderChatHashLinkHtml(null, "#inbox", escMirror);
ok(fb2.indexOf(">Inbox</a>") !== -1, "null label falls back");
var fb3 = api.renderChatHashLinkHtml("", "#inbox/<b>", escMirror);
eq(fb3, null, "unsafe href still rejected with an empty label");
""", "wpmow_render_label.js")
        self.assertEqual(fails, [])

    def test_escaped_markdown_end_to_end(self):
        fails = _module_node(r"""
// Simulate formatInline(): esc(raw) first, then the hash pass.
var s1 = hashPass(escMirror("[Open Inbox](#inbox)"));
ok(s1.indexOf('<a href="#" class="md-hash-link"') !== -1, "escaped input renders pill");
ok(s1.indexOf(">Open Inbox</a>") !== -1, "label survives the pass");
var s2 = hashPass(escMirror("[x](#inbox/<script>alert(1)</script>)"));
ok(s2.indexOf("<script") === -1, "no live script tag from the escaped payload");
ok(s2.indexOf("<a ") === -1, "payload stays literal text, no anchor");
ok(s2.indexOf("&lt;script&gt;") !== -1, "payload remains escaped literal text");
var s3 = hashPass(escMirror("[View Report](#inbox/out_9) and [Bead](#bead=wp-4y0)"));
ok(s3.indexOf('data-hash-target="out_9"') !== -1, "inbox pill in mixed text");
ok(s3.indexOf('data-hash-target="wp-4y0"') !== -1, "bead pill in mixed text");
""", "wpmow_render_e2e.js")
        self.assertEqual(fails, [])


class TestChatHashLinksClickRouting(unittest.TestCase):
    """Click dispatch: explicit hosts, default-host chains, fail-soft."""

    def test_explicit_host_dispatch(self):
        fails = _module_node(r"""
var calls = [];
var host = {
  openInbox: function (id) { calls.push(["inbox", id]); return true; },
  openBead: function (id) { calls.push(["bead", id]); return true; },
  switchView: function (v) { calls.push(["view", v]); return true; },
};
eq(api.handleChatHashClick(makeAnchor("#inbox"), host), true, "inbox click");
eq(api.handleChatHashClick(makeAnchor("#inbox/out_7"), host), true, "inbox output click");
eq(api.handleChatHashClick(makeAnchor("#bead=wp-4y0"), host), true, "bead click");
eq(api.handleChatHashClick(makeAnchor("#command"), host), true, "command click");
eq(api.handleChatHashClick(makeAnchor("#beads"), host), true, "beads alias click");
eq(JSON.stringify(calls), JSON.stringify([
  ["inbox", ""], ["inbox", "out_7"], ["bead", "wp-4y0"],
  ["view", "command"], ["view", "tasks"],
]), "host dispatch payloads");
eq(api.handleChatHashClick(makeAnchor("#unknown"), host), false, "unknown hash click");
eq(api.handleChatHashClick(null, host), false, "null anchor");
eq(api.handleChatHashClick({}, host), false, "anchor without getAttribute");
eq(api.handleChatHashClick(makeAnchor("#inbox"), {}), false, "host missing openInbox");
eq(api.handleChatHashClick(makeAnchor("#bead=wp-1"), { openInbox: function () { return true; } }),
   false, "host missing openBead");
""", "wpmow_click_host.js")
        self.assertEqual(fails, [])

    def test_default_host_prefers_inbox_host_then_callbacks(self):
        fails = _module_node(r"""
var calls = [];
globalThis.window = {
  _wolfedenInboxHost: {
    switchView: function (v, o) { calls.push(["hostSwitch", v, o]); },
  },
  _onInboxViewOpened: function (o) { calls.push(["opened", o]); },
  _openBeadShowPage: function (id) { calls.push(["bead", id]); },
  _switchView: function (v, o) { calls.push(["switch", v, o || null]); },
};
api.handleChatHashClick(makeAnchor("#inbox/out_9"));
api.handleChatHashClick(makeAnchor("#bead=wp-1"));
api.handleChatHashClick(makeAnchor("#tasks"));
eq(JSON.stringify(calls), JSON.stringify([
  ["hostSwitch", "inbox", { outputId: "out_9" }],
  ["bead", "wp-1"],
  ["switch", "tasks", null],
]), "default host preference order");
api.handleChatHashClick(makeAnchor("#inbox"));
eq(JSON.stringify(calls[calls.length - 1]),
   JSON.stringify(["hostSwitch", "inbox", {}]), "plain #inbox passes empty opts");
delete globalThis.window;
""", "wpmow_click_defaults.js")
        self.assertEqual(fails, [])

    def test_default_host_fallback_chain(self):
        fails = _module_node(r"""
var calls = [];
// No _wolfedenInboxHost: _onInboxViewOpened takes the inbox click.
globalThis.window = {
  _onInboxViewOpened: function (o) { calls.push(["opened", o.outputId || ""]); },
  _openBeadShowPage: null,
  _switchView: function (v) { calls.push(["switch", v]); },
};
api.handleChatHashClick(makeAnchor("#inbox/out_3"));
// No usable _openBeadShowPage: the bead click falls back to switchView.
api.handleChatHashClick(makeAnchor("#bead=wp-2"));
eq(JSON.stringify(calls),
   JSON.stringify([["opened", "out_3"], ["switch", "bead-show"]]),
   "fallback chain payloads");
delete globalThis.window;
// Only _switchView available: both inbox and view routes go through it.
calls = [];
globalThis.window = {
  _switchView: function (v, o) { calls.push([v, o ? o.outputId : ""]); },
};
api.handleChatHashClick(makeAnchor("#inbox/out_4"));
api.handleChatHashClick(makeAnchor("#command"));
eq(JSON.stringify(calls),
   JSON.stringify([["inbox", "out_4"], ["command", ""]]), "switchView-only host");
delete globalThis.window;
// No window at all: clicks fail soft instead of throwing.
eq(api.handleChatHashClick(makeAnchor("#inbox")), false, "no window fails soft");
eq(api.handleChatHashClick(makeAnchor("#bead=wp-1")), false, "no window bead fails soft");
eq(api.handleChatHashClick(makeAnchor("#tasks")), false, "no window view fails soft");
""", "wpmow_click_fallback.js")
        self.assertEqual(fails, [])

    def test_delegated_click_prevents_default_and_routes(self):
        fails = _module_node(r"""
var handler = null;
var fakeDoc = {
  addEventListener: function (type, fn) { if (type === "click") handler = fn; },
};
eq(api.installDelegation(fakeDoc), true, "install on fake doc");
eq(api.installDelegation(fakeDoc), false, "double install is guarded");
eq(api.installDelegation({}), false, "doc without addEventListener");
eq(api.installDelegation(null), false, "null doc without document fails soft");
ok(typeof handler === "function", "click handler installed");
var routed = [];
globalThis.window = { _switchView: function (v) { routed.push(v); } };
var anchor = makeAnchor("#inbox/out_5");
anchor.closest = function (sel) {
  return sel === "a.md-hash-link[data-chat-hash]" ? anchor : null;
};
var prevented = false;
handler({ target: anchor, preventDefault: function () { prevented = true; } });
eq(prevented, true, "preventDefault called for pill clicks");
eq(JSON.stringify(routed), JSON.stringify(["inbox"]), "delegated routing");
// Non-matching target: no preventDefault, no routing.
var other = { closest: function () { return null; } };
var prevented2 = false;
handler({ target: other, preventDefault: function () { prevented2 = true; } });
eq(prevented2, false, "non-anchor clicks are untouched");
// Target without closest(): no throw, no preventDefault.
handler({ target: {}, preventDefault: function () {
  assertState.fails.push("preventDefault called for a non-pill target");
} });
// Event without target: no throw.
handler({ preventDefault: function () {} });
delete globalThis.window;
""", "wpmow_delegation.js")
        self.assertEqual(fails, [])


class TestIndexHtmlWiring(unittest.TestCase):
    """Thin boot wiring in index.html: tag order + formatInline delegation."""

    @classmethod
    def setUpClass(cls):
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")

    def test_script_tag_sits_next_to_visual_inbox(self):
        self.assertEqual(self.html.count(SCRIPT_TAG), 1,
                         "index.html must load chat-hash-links.js exactly once")
        inbox_pos = self.html.find(VISUAL_INBOX_TAG)
        bead_pos = self.html.find(BEAD_ATTACHMENTS_TAG)
        tag_pos = self.html.find(SCRIPT_TAG)
        self.assertNotEqual(inbox_pos, -1, "visual-inbox.js anchor missing")
        self.assertNotEqual(bead_pos, -1, "bead-attachments.js anchor missing")
        self.assertLess(inbox_pos, tag_pos,
                        "chat-hash-links.js must load next to visual-inbox.js")
        self.assertLess(tag_pos, bead_pos,
                        "chat-hash-links.js must stay in the module tag block")

    def test_script_tag_precedes_the_inline_script_that_renders_chat(self):
        fmt_pos = self.html.find("function formatInline(raw) {")
        self.assertNotEqual(fmt_pos, -1, "formatInline anchor missing")
        inline_pos = self.html.rfind("<script>\n", 0, fmt_pos)
        self.assertNotEqual(inline_pos, -1, "main inline script anchor missing")
        self.assertLess(self.html.find(SCRIPT_TAG), inline_pos,
                        "the module must load before the inline script runs")

    def test_format_inline_delegates_to_the_module(self):
        fn_src = _extract_function(self.html, "function formatInline(raw) {")
        self.assertIn("window.WolfeDenChatHashLinks", fn_src,
                      "formatInline must delegate to window.WolfeDenChatHashLinks")
        self.assertIn("hashApi.renderChatHashLinkHtml(label, hrefEsc, esc)", fn_src,
                      "the already-escaped label and href plus esc() must be passed")
        self.assertIn(r"s = s.replace(/\[([^\]]+)\]\((#[^\s)]+)\)/g", fn_src,
                      "formatInline must match [label](#hash) markdown")
        # Order: file:// pass, then the hash pass, then the bare-URL pass.
        file_pos = fn_src.find("md-file-link-label")
        hash_pos = fn_src.find("WolfeDenChatHashLinks")
        bare_pos = fn_src.find(r"(?=[\s<]|$)")
        self.assertNotEqual(file_pos, -1, "file:// pass anchor missing")
        self.assertNotEqual(bare_pos, -1, "bare-URL pass anchor missing")
        self.assertLess(file_pos, hash_pos,
                        "the hash pass must follow the file:// pass")
        self.assertLess(hash_pos, bare_pos,
                        "the hash pass must precede the bare-URL pass")


class TestMonolithFreezeBudget(unittest.TestCase):
    """index.html stays thin: net line budget, no inline named functions."""

    def _git(self, *args):
        try:
            proc = subprocess.run(
                ["git", "-C", str(ROOT)] + list(args),
                capture_output=True, timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise unittest.SkipTest("git unavailable: %s" % exc)
        if proc.returncode != 0:
            raise unittest.SkipTest(
                "git %s failed: %s" % (" ".join(args),
                                       proc.stderr.decode("utf-8", "replace")))
        return proc.stdout.decode("utf-8", "replace")

    def test_index_html_net_line_budget(self):
        out = self._git("diff", "--numstat", "HEAD", "--", "packages/wolfeden/index.html")
        rows = [ln for ln in out.splitlines() if ln.strip()]
        self.assertTrue(rows, "expected an index.html diff carrying the wp-mow wiring")
        added = deleted = 0
        for row in rows:
            parts = row.split("\t")
            self.assertNotEqual(parts[0], "-", "binary diff unexpected for index.html")
            added += int(parts[0])
            deleted += int(parts[1])
        net = added - deleted
        self.assertLessEqual(net, 20,
                             "index.html net growth +%d exceeds the +20 line "
                             "wp-mow budget (added %d, deleted %d)"
                             % (net, added, deleted))

    def test_no_new_inline_named_functions_in_index_html(self):
        out = self._git("diff", "HEAD", "--", "packages/wolfeden/index.html")
        offenders = []
        for ln in out.splitlines():
            if ln.startswith("+") and not ln.startswith("+++"):
                match = _INLINE_FUNC_DEF_RE.match(ln[1:])
                if match:
                    offenders.append(match.group(1))
        self.assertEqual(offenders, [],
                         "new inline named functions in index.html: %s" % offenders)

    def test_freeze_script_passes_strict(self):
        script = ROOT / "scripts" / "check-monolith-freeze.py"
        if not script.exists():
            self.skipTest("check-monolith-freeze.py not present")
        try:
            proc = subprocess.run(
                [sys.executable, str(script), "--strict"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", cwd=str(ROOT), timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise unittest.SkipTest("freeze script unavailable: %s" % exc)
        self.assertEqual(proc.returncode, 0,
                         "check-monolith-freeze.py --strict failed:\n%s\n%s"
                         % (proc.stdout, proc.stderr))


class TestWave2CssPill(unittest.TestCase):
    """The fenced pill rules: present, dark + light safe."""

    @classmethod
    def setUpClass(cls):
        cls.css = CSS_FILE.read_text(encoding="utf-8")

    def test_pill_rules_present_inside_the_fence(self):
        self.assertIn(CSS_START_MARKER, self.css,
                      "wp-mow CSS slice start marker missing")
        start = self.css.index(CSS_START_MARKER)
        end = self.css.index(CSS_END_MARKER, start)
        slice_css = self.css[start:end]
        self.assertIn(".md .md-hash-link {", slice_css)
        self.assertIn(".md .md-hash-link:hover", slice_css)
        self.assertIn(".md .md-hash-link:focus-visible", slice_css)

    def test_light_theme_anchors_present(self):
        self.assertIsNotNone(
            re.search(r'\[data-theme="light"\][^{]*\.md \.md-hash-link', self.css),
            "light theme anchor for .md-hash-link missing")
        self.assertIn("body.theme-light .md .md-hash-link", self.css)
        self.assertIn("body.light .md .md-hash-link", self.css)


if __name__ == "__main__":
    unittest.main(verbosity=2)