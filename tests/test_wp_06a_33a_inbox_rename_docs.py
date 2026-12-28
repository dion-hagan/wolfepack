"""wp-06a.33 Slice A (frontend) tests: Inbox rename, file:/// doc extraction, rotation carry fix.

Hermetic checks for the frontend slice of wp-06a.33:

1. Static: user-facing "Visual Output Inbox" labels renamed to "Inbox" while
   DOM ids, CSS classes, JS identifiers and /api/inbox/* routes stay intact;
   glossary/FAQ renames keep legacy aliases and existing slugs stable.
2. Node unit: packages/wolfeden/js/sidebar-artifacts-title.js
   extractFileDocArtifacts — file:/// markdown links and bare URLs become
   "doc" artifacts in the "docs" filter group, with safe-path validation
   (.. traversal, .env/.ssh/.aws/key/secret rejection, NUL/control chars,
   non-doc extensions) and local-file metadata for the lazy /api/local-file
   preview modal.
3. Node vm: the index.html extractThreadArtifacts wiring (with and without
   the UMD module loaded) and the rotation carry fix in
   onSidePanelSessionSwitch / hydratePriorShiftArtifacts — carried
   panelPriorShiftArtifacts survive a same-lineage switch until the new
   shift's lineage metadata hydrates.
4. Monolith Freeze: scripts/check-monolith-freeze.py --strict passes.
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
for _p in (str(ROOT), str(ROOT / "packages" / "wolfeden")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import guide_content  # noqa: E402  (pure stdlib parser for docs/glossary.md & docs/faq.md)

JS_MODULE = ROOT / "packages" / "wolfeden" / "js" / "sidebar-artifacts-title.js"
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
GUIDE_HTML = ROOT / "packages" / "wolfeden" / "guide.html"
VISUAL_INBOX_JS = ROOT / "packages" / "wolfeden" / "js" / "visual-inbox.js"
BEAD_ATTACH_JS = ROOT / "packages" / "wolfeden" / "js" / "bead-attachments.js"
GUIDE_APP_JS = ROOT / "packages" / "wolfeden" / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
FAQ_MD = ROOT / "docs" / "faq.md"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"
NODE = shutil.which("node")

RENAMED_FILES = [
    INDEX_HTML,
    JS_MODULE,
    VISUAL_INBOX_JS,
    BEAD_ATTACH_JS,
    GUIDE_APP_JS,
    GLOSSARY_MD,
    FAQ_MD,
]

FAQ_ROUTINE_SLUG = "why-are-routine-pulse-beta-bridge-or-bead-status-html-cards"


def _slice_between(src: str, start_marker: str, end_marker: str) -> str:
    s = src.find(start_marker)
    e = src.find(end_marker)
    assert s >= 0 and e > s, f"could not locate {start_marker!r} .. {end_marker!r}"
    return src[s:e]


def _run_node(script: str) -> dict:
    assert NODE, "node is required for these tests"
    with tempfile.TemporaryDirectory() as td:
        script_path = pathlib.Path(td) / "test.js"
        script_path.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [NODE, str(script_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node test failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


class TestInboxLabelRename(unittest.TestCase):
    def test_index_html_user_facing_labels_renamed(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        # New user-facing labels are present.
        self.assertIn('<h2 class="sidebar-pane-title">Inbox</h2>', src)
        self.assertIn('aria-label="Inbox"', src)
        self.assertIn("<h1>Inbox</h1>", src)
        self.assertIn('label: "Switch to Inbox"', src)
        # Old user-facing strings are gone (CSS dev comments may keep the name).
        self.assertNotIn(">Visual Output Inbox<", src)
        self.assertNotIn('aria-label="Visual Output Inbox"', src)
        self.assertNotIn("<h1>Visual Output Inbox</h1>", src)
        self.assertNotIn('"Switch to Visual Output Inbox"', src)

    def test_index_html_dom_ids_routes_and_identifiers_preserved(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        # DOM ids, filter pills and view switching are untouched.
        self.assertIn('id="inboxView"', src)
        self.assertIn('data-artifact-filter="docs"', src)
        self.assertIn('switchView("inbox")', src)
        self.assertIn('<script src="/js/visual-inbox.js"></script>', src)

    def test_js_modules_renamed_with_identifiers_and_routes_intact(self) -> None:
        vi = VISUAL_INBOX_JS.read_text(encoding="utf-8")
        self.assertNotIn("Visual Output Inbox", vi)
        self.assertIn("WolfeDenVisualInbox", vi)  # window identifier unchanged
        self.assertIn("/api/inbox/outputs", vi)  # backend routes unchanged
        ba = BEAD_ATTACH_JS.read_text(encoding="utf-8")
        self.assertIn('"Could not reach the Inbox."', ba)
        self.assertIn('"Attached from the Inbox."', ba)
        self.assertNotIn("Visual Output Inbox", ba)

    def test_glossary_and_faq_renamed_with_legacy_alias_kept(self) -> None:
        gl = GLOSSARY_MD.read_text(encoding="utf-8")
        self.assertIn("### Inbox (Curated Feed / Visual Output Inbox)", gl)
        self.assertNotIn("### Visual Output Inbox", gl)
        self.assertIn("and the Inbox viewer;", gl)
        fa = FAQ_MD.read_text(encoding="utf-8")
        self.assertIn("missing from my Inbox?", fa)
        self.assertIn("in the **Inbox** sidebar", fa)
        self.assertNotIn("Visual Output Inbox", fa)

    def test_renamed_files_are_lf_and_bom_free(self) -> None:
        for path in RENAMED_FILES:
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM in {path.name}")
            self.assertNotIn(b"\r", raw, f"CRLF in {path.name}")

    def test_guide_html_has_no_stale_label_and_stays_untouched(self) -> None:
        src = GUIDE_HTML.read_text(encoding="utf-8")
        self.assertNotIn("Visual Output Inbox", src)


class TestGuideSlugsStable(unittest.TestCase):
    def test_glossary_inbox_term_slug_and_aliases(self) -> None:
        parsed = guide_content.parse_glossary_md(GLOSSARY_MD.read_text(encoding="utf-8"))
        terms = {t["slug"]: t for t in parsed["terms"]}
        self.assertIn("inbox", terms, "renamed glossary term must slug to 'inbox'")
        entry = terms["inbox"]
        self.assertEqual(entry["term"], "Inbox")
        self.assertIn("Curated Feed", entry["aliases"])
        self.assertIn("Visual Output Inbox", entry["aliases"])
        self.assertNotIn("visual-output-inbox", terms)
        # The slugs TestLivingGuideArtifacts pins are untouched by the rename.
        for slug in ("sprint-retro-watch", "anti-standstill-watchdog", "den-lead-sla-watchdog"):
            self.assertIn(slug, terms, f"regression: glossary slug {slug} disappeared")

    def test_faq_routine_status_slug_unchanged(self) -> None:
        parsed = guide_content.parse_faq_md(FAQ_MD.read_text(encoding="utf-8"))
        entries = {e["slug"]: e for e in parsed["entries"]}
        self.assertIn(FAQ_ROUTINE_SLUG, entries, "64-char slug truncation must be unaffected by the rename")
        question = entries[FAQ_ROUTINE_SLUG]["question"]
        self.assertIn("Inbox", question)
        self.assertNotIn("Visual Output Inbox", question)
        self.assertIn(
            "why-did-my-old-custom-schedules-disappear-after-the-upgrade",
            entries,
            "regression: TestLivingGuideArtifacts FAQ slug disappeared",
        )

    def test_guide_app_fallback_entry_matches_docs(self) -> None:
        src = GUIDE_APP_JS.read_text(encoding="utf-8")
        self.assertIn('slug: "inbox"', src)
        self.assertIn('term: "Inbox"', src)
        self.assertIn('aliases: ["Curated Feed", "Visual Output Inbox"]', src)
        self.assertNotIn('slug: "visual-output-inbox"', src)
        self.assertNotIn("Visual Output Inbox viewer", src)


class TestFileDocExtractionNodeUnit(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not available")
    def test_extract_file_doc_artifacts(self) -> None:
        mod_path_json = json.dumps(str(JS_MODULE))
        script = f"""
const sat = require({mod_path_json});

function assertEq(actual, expected, label) {{
  if (actual !== expected) {{
    throw new Error(label + ": expected " + JSON.stringify(expected) + ", got " + JSON.stringify(actual));
  }}
}}

// --- happy paths: links, bare URLs, every doc extension, anchors, dedupe ---
const arts = sat.extractFileDocArtifacts([
  {{
    msgIndex: 3, kind: "assistant", sender: "Wolfe", timestamp: 1700000000,
    text: [
      "See [the design guide](file:///C:/Code/w/docs/guide.md) and bare",
      "file:///C:/Code/w/report.pdf plus ranged file:///C:/Code/w/notes.md#L10-L20",
      "dup bare file:///C:/Code/w/docs/guide.md and single #L7 anchor file:///C:/Code/w/a.md#L7",
      "[rst](file:///C:/w/readme.rst) [mdx](file:///C:/w/app.mdx) [md2](file:///C:/w/other.markdown)",
      "upper ext [u](file:///C:/w/Spec.MD) and encoded [e](file:///C:/My%20Docs/r%20e.md)"
    ].join("\\n")
  }},
  // Distinct name: dedupe keys are lowercased (Windows is case-insensitive),
  // so a second "spec.md" would collide with arts[4]'s Spec.MD.
  {{ msgIndex: 5, kind: "user", speaker_type: "user", content: "see [your spec](file:///C:/w/user-spec.md)" }}
]);

// Per message: markdown links pass first in order of appearance, then bare
// URLs; bare dupes of link targets dedupe away. Message 1 yields 9, msg 2 one.
assertEq(arts.length, 10, "accepted file-doc count");
for (const a of arts) {{
  assertEq(a.type, "doc", "type doc");
  assertEq(a.filterGroup, "docs", "filterGroup docs");
  assertEq(a.id.startsWith("filedoc-"), true, "id prefix filedoc-");
}}
assertEq(arts[0].title, "the design guide", "markdown label title wins");
assertEq(arts[0].lang, "markdown", ".md -> markdown");
assertEq(arts[0].localFilePath, "file:///C:/Code/w/docs/guide.md", "full URI carried for the modal");
assertEq(arts[0].filename, "guide.md", "basename filename");
assertEq(arts[0].msgIndex, 3, "msgIndex");
assertEq(arts[0].role, "assistant", "assistant role");
assertEq(arts[0].sender, "Wolfe", "sender");
assertEq(arts[0].timestamp, 1700000000, "timestamp");
assertEq(arts[0].content, "file:///C:/Code/w/docs/guide.md", "content carries the path");
assertEq(arts[1].lang, "rst", ".rst");
assertEq(arts[1].title, "rst", "link label title");
assertEq(arts[2].lang, "mdx", ".mdx");
assertEq(arts[3].lang, "markdown", ".markdown");
assertEq(arts[3].title, "md2", "label wins over basename");
assertEq(arts[4].lang, "markdown", "upper-case .MD");
assertEq(arts[4].filename, "Spec.MD", "filename keeps original basename");
assertEq(arts[5].filename, "r_e.md", "unsafe filename chars sanitized");
assertEq(arts[5].localFilePath, "file:///C:/My%20Docs/r%20e.md", "encoded URI carried as written");
assertEq(arts[6].lang, "pdf", ".pdf -> pdf");
assertEq(arts[6].title, "report.pdf", "bare URL title falls back to basename");
assertEq(arts[7].localFileLines, "10-20", "range line anchor");
assertEq(arts[7].title, "notes.md", "bare anchor title from basename");
assertEq(arts[8].localFileLines, "7", "single line anchor");
assertEq(arts[9].role, "user", "user message role");
assertEq(arts[9].msgIndex, 5, "second message msgIndex");
assertEq(arts[9].title, "your spec", "second message label");

// dedupe: dup bare URL of arts[0] produced no extra artifact; case-insensitive key
const dedupe = sat.extractFileDocArtifacts([
  {{ kind: "assistant", text: "[A](file:///C:/X/Docs/Guide.md)" }},
  {{ kind: "assistant", text: "[B](file:///C:/x/docs/guide.md) file:///C:/X/DOCS/guide.md" }}
]);
assertEq(dedupe.length, 1, "case-insensitive path dedupe across messages");
assertEq(dedupe[0].title, "A", "first candidate wins");

// --- fenced code blocks are ignored ---
const fenced = sat.extractFileDocArtifacts([
  {{ kind: "assistant", text: "```markdown\\n[fenced](file:///C:/w/inside-fence.md)\\n```\\n[real](file:///C:/w/outside.md)" }}
]);
assertEq(fenced.length, 1, "fenced links ignored");
assertEq(fenced[0].title, "real", "outside link kept");

// --- safe-path validation: everything rejected ---
// Mirrors server.py _is_sensitive_local_file: .env names by PREFIX (.env, .env.*),
// identity files by exact name (known_hosts, authorized_keys) or id_* prefix, and
// secret/credential/private-key name substrings. "prod.env.md" and "known_hosts.md"
// match none of those rules (and pass the doc-extension gate), so they are
// deliberately NOT in this list — the backend accepts them too.
const rejects = [
  ["traversal raw", "[t](file:///C:/w/../secret.md)"],
  ["traversal deep", "[t](file:///C:/w/docs/../../etc/passwd.md)"],
  ["traversal encoded", "[t](file:///C:/w/%2E%2E/etc.md)"],
  ["env file", "[t](file:///C:/w/.env)"],
  ["env variant", "[t](file:///C:/w/.env.local.md)"],
  ["ssh dir", "[t](file:///C:/Users/x/.ssh/id_rsa.md)"],
  ["aws dir", "[t](file:///C:/Users/x/.aws/creds.md)"],
  ["secret name", "[t](file:///C:/w/my-secret-notes.md)"],
  ["credential name", "[t](file:///C:/w/credentials.md)"],
  ["private key name", "[t](file:///C:/w/private_key.md)"],
  ["id_rsa name", "[t](file:///C:/w/id_rsa.md)"],
  ["nul byte", "[t](file:///C:/w/a%00b.md)"],
  ["control char", "[t](file:///C:/w/a\\u0001b.md)"],
  ["non-doc ext", "[t](file:///C:/w/tool.exe.md.exe)"],
  ["bare ext", "file:///C:/w/pic.png"],
  ["remote scheme", "[t](https://example.com/x.md)"],
  ["remote host", "[t](file://example.com/x.md)"],
  ["unc path", "[t](file:////server/share/x.md)"],
  ["double slash after host", "[t](file://localhost//server/x.md)"]
];
for (const [label, text] of rejects) {{
  const got = sat.extractFileDocArtifacts([{{ kind: "assistant", text: text }}]);
  assertEq(got.length, 0, "reject " + label);
}}

// --- titles: HTML stripped, markdown inline cleaned, basename fallback, clip ---
const titles = sat.extractFileDocArtifacts([
  {{ kind: "assistant", text: "[<b>Big</b> **Rep**ort](file:///C:/w/r.md) [] (file:///C:/w/fallback-name.md)" }}
]);
assertEq(titles[0].title, "Big Report", "HTML + bold cleaned from label");
assertEq(titles[1].title, "fallback-name.md", "empty label falls back to basename");
const longTitle = sat.extractFileDocArtifacts([
  {{ kind: "assistant", text: "[" + "x".repeat(200) + "](file:///C:/w/long.md)" }}
]);
assertEq(longTitle[0].title.length <= 60, true, "title clipped to default max");

// --- scanMessage override mirrors the index.html wiring contract ---
function strictScan(msg) {{
  if (!msg || typeof msg !== "object" || typeof msg.content !== "string") return null;
  return {{ text: msg.content, kind: String(msg.kind || "") }};
}}
const overridden = sat.extractFileDocArtifacts([
  {{ text: "[ignored](file:///C:/w/no.md)", content: "[used](file:///C:/w/yes.md)", kind: "assistant" }}
], {{ scanMessage: strictScan }});
assertEq(overridden.length, 1, "custom scanner only reads content");
assertEq(overridden[0].title, "used", "custom scanner artifact");

// --- tool/thinking kinds are skipped by the default scanner ---
const skipped = sat.extractFileDocArtifacts([
  {{ kind: "tool_result", content: "[t](file:///C:/w/t.md)" }},
  {{ kind: "tool_use", content: "[t](file:///C:/w/t2.md)" }},
  {{ kind: "thinking", content: "[t](file:///C:/w/t3.md)" }}
]);
assertEq(skipped.length, 0, "non-chat kinds skipped");

process.stdout.write(JSON.stringify({{ ok: true }}));
"""
        res = _run_node(script)
        self.assertTrue(res.get("ok"))


class TestIndexHtmlFileDocWiring(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not available")
    def test_extract_thread_artifacts_wires_file_docs(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        snippet = _slice_between(src, "function _panelNormalizeLang(", "function _extractCodeSegments(")
        const_defs = []
        for const_name in ("DRAWER_CODE_ARTIFACT_MIN_LINES", "DRAWER_ARTIFACT_FILTERS"):
            m = re.search(rf"const\s+{const_name}\s*=[^;]+;", src)
            if m and m.start() < src.find("function _panelNormalizeLang("):
                const_defs.append(m.group(0))
        prefix = "\n".join(const_defs) + "\n"
        mod_path_json = json.dumps(str(JS_MODULE))
        snippet_json = json.dumps(prefix + snippet)

        script = f"""
const vm = require("vm");
const sat = require({mod_path_json});

function runInSandbox(withSat) {{
  const sandbox = {{
    console: console, Math: Math, JSON: JSON, Object: Object, Array: Array,
    String: String, Number: Number, Boolean: Boolean, Date: Date, RegExp: RegExp,
    parseInt: parseInt, parseFloat: parseFloat, isFinite: isFinite
  }};
  sandbox.globalThis = sandbox;
  if (withSat) {{
    sandbox.WolfeDenSidebarArtifactsTitle = sat;
  }}
  vm.createContext(sandbox);
  vm.runInContext({snippet_json}, sandbox);
  return sandbox;
}}

function assertEq(actual, expected, label) {{
  if (actual !== expected) {{
    throw new Error(label + ": expected " + JSON.stringify(expected) + ", got " + JSON.stringify(actual));
  }}
}}

const messages = [{{
  msgIndex: 0,
  kind: "assistant",
  sender: "Torin",
  text: [
    "```html",
    "<h3>Fenced Report</h3><p>Body</p>",
    "```",
    "Docs: [the guide](file:///C:/w/docs/guide.md), bare file:///C:/w/report.pdf, and",
    "a traversal [t](file:///C:/w/../secret.md) plus .env [e](file:///C:/w/.env.md)"
  ].join("\\n")
}}];

// With the UMD module loaded: fence artifacts + file-doc artifacts coexist.
const sb = runInSandbox(true);
const arts = sb.extractThreadArtifacts(messages);
assertEq(arts.length, 3, "html fence + md link + pdf bare");
assertEq(arts[0].type, "html", "fence artifact first");
assertEq(arts[1].type, "doc", "file doc artifact");
assertEq(arts[1].filterGroup, "docs", "file doc in Docs filter group");
assertEq(arts[1].title, "the guide", "markdown label title");
assertEq(arts[1].localFilePath, "file:///C:/w/docs/guide.md", "modal path metadata");
assertEq(arts[1].filename, "guide.md", "download filename");
assertEq(arts[2].lang, "pdf", "bare pdf artifact");
assertEq(arts[2].localFilePath, "file:///C:/w/report.pdf", "bare pdf path metadata");

// Without the UMD module: the guarded wiring degrades silently.
const bare = runInSandbox(false);
const bareArts = bare.extractThreadArtifacts(messages);
assertEq(bareArts.length, 1, "bare vm keeps only fence artifact");
assertEq(bareArts[0].type, "html", "bare vm fence intact");

// Unsafe links never become artifacts even with the module loaded.
const unsafe = sb.extractThreadArtifacts([{{
  msgIndex: 1, kind: "assistant",
  text: "[s](file:///C:/w/my-secret.md) [t](file:///C:/w/..%2Fx.md) [e](file:///C:/w/.env)"
}}]);
assertEq(unsafe.length, 0, "unsafe links rejected through the wiring");

process.stdout.write(JSON.stringify({{ ok: true }}));
"""
        res = _run_node(script)
        self.assertTrue(res.get("ok"))

    def test_wired_block_stays_dom_free(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        block = _slice_between(src, "const DRAWER_CODE_ARTIFACT_MIN_LINES", "function _extractCodeSegments(")
        self.assertIn("extractFileDocArtifacts", block)
        for forbidden in ("document.", "window.", "localStorage", "getElementById", "fetch("):
            self.assertNotIn(forbidden, block, f"forbidden DOM token {forbidden!r} in pure helper block")


class TestRotationCarryFix(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not available")
    def test_same_lineage_switch_preserves_carried_priors_until_hydrated(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        slice_a = _slice_between(src, "const DRAWER_MAX_PRIOR_SHIFTS", "function formatArtifactShiftBadge(")
        # The declaration is "async function ...": the marker must include the
        # keyword or the slice drops "async" and the await breaks parsing.
        slice_b = _slice_between(src, "async function hydratePriorShiftArtifacts(", "function drawerViewportWidth(")
        script = (
            'const vm = require("vm");\n'
            + "function makeSandbox() {\n"
            "  const sandbox = {\n"
            "    console: console, Math: Math, JSON: JSON, Object: Object, Array: Array,\n"
            "    String: String, Number: Number, Boolean: Boolean, Date: Date, RegExp: RegExp,\n"
            "    parseInt: parseInt, parseFloat: parseFloat, isFinite: isFinite\n"
            "  };\n"
            "  sandbox.globalThis = sandbox;\n"
            "  vm.createContext(sandbox);\n"
            + "  vm.runInContext(" + json.dumps(slice_a + "\n" + slice_b + "\n" + _ROTATION_STUBS_JS) + ", sandbox);\n"
            "  return sandbox;\n"
            "}\n"
            + _ROTATION_SCENARIOS_JS
        )
        res = _run_node(script)
        self.assertTrue(res.get("ok"))

    def test_carry_state_field_exists_in_source(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn("panelRotationCarrySessionId", src)
        # State init, same-lineage set, unrelated-branch clear and the hydrate guard.
        self.assertGreaterEqual(src.count("panelRotationCarrySessionId"), 4)


_ROTATION_STUBS_JS = """
var state = {
  activeId: "", sessions: [], sessionCache: undefined, activeMeta: null,
  threadItems: [], panelArtifacts: [], panelPriorShiftArtifacts: [],
  panelActiveLineageKey: "", panelHydrateSeq: 0, panelHydratedForSessionId: "",
  panelRotationCarrySessionId: "", panelArtifactMode: "preview",
  panelArtifactFilter: "all", panelArtifactIdx: 0,
  drawerOpen: false, drawerTab: "artifacts"
};
var refreshCalls = 0;
function refreshThreadArtifacts(force) { refreshCalls += 1; }
function _collectExtraMetaById() { return {}; }
function getActiveShiftLineageKey(meta) { return ""; }
function recordLineageAlias(a, b) {}
function recordLineageAliases(ids, key) {}
var _priorShiftArtifactCache = new Map();
function _snapshotArtifactsForPriorCache(sid, meta, items) {
  _priorShiftArtifactCache.set(sid, {
    sessionId: sid, meta: meta || { id: sid }, shiftNumber: null,
    artifacts: (items || []).map(function (it) {
      return Object.assign({}, it, { fromPriorShift: true, originSessionId: sid });
    }),
    fetchedAt: 1
  });
}
function _setPriorShiftCacheEntry(sid, entry) { _priorShiftArtifactCache.set(sid, entry); }
function currentArtifact() { return null; }
function getPersistedSidePanelRecord(key) { return null; }
function persistSidePanelDocument(art, opts) { return null; }
function restorePersistedSidePanelForLineage(key, opts) { return false; }
function _findSessionMetaById(id) { return null; }
"""

_ROTATION_SCENARIOS_JS = """
function assertEq(actual, expected, label) {
  if (actual !== expected) {
    throw new Error(label + ": expected " + JSON.stringify(expected) + ", got " + JSON.stringify(actual));
  }
}

// Scenario 1 — the race: same-lineage switch carries priors, then the new
// shift's meta arrives WITHOUT rotated_from/prior_session_ids yet. The empty
// hydrate queue must NOT wipe the carried panelPriorShiftArtifacts.
function scenarioRace() {
  const sb = makeSandbox();
  sb.state.activeId = "shiftA";
  sb.state.threadItems = [{ id: "art-0-0", type: "html", title: "Shift A Report" }];
  sb.onSidePanelSessionSwitch({
    prevId: "shiftA",
    prevMeta: { id: "shiftA", rotated_to: "shiftB", shift_number: 1 },
    nextId: "shiftB",
    nextMeta: null
  });
  assertEq(sb.state.panelPriorShiftArtifacts.length, 1, "carry: shift A artifacts carried");
  assertEq(sb.state.panelRotationCarrySessionId, "shiftB", "carry: flag set to next shift");
  assertEq(sb.state.threadItems.length, 0, "carry: thread items cleared");
  sb.state.activeId = "shiftB";
  const metaB = { id: "shiftB", shift_number: 2 }; // lineage metadata not hydrated yet
  return sb.onSidePanelMetaLoaded(metaB).then(function (res) {
    assertEq(res.length, 1, "race: carried priors returned");
    assertEq(res[0].title, "Shift A Report", "race: carried artifact intact");
    assertEq(sb.state.panelPriorShiftArtifacts.length, 1, "race: prior state preserved");
    assertEq(sb.refreshCalls >= 2, true, "race: panel refreshed");
  });
}

// Scenario 2 — unrelated switch still wipes (no regression of the clear path).
function scenarioUnrelated() {
  const sb = makeSandbox();
  sb.state.activeId = "shiftA";
  sb.state.panelPriorShiftArtifacts = [{ id: "prior-x" }];
  sb.state.panelRotationCarrySessionId = "";
  sb.onSidePanelSessionSwitch({
    prevId: "shiftA", prevMeta: { id: "shiftA" },
    nextId: "otherZ", nextMeta: { id: "otherZ" }
  });
  assertEq(sb.state.panelPriorShiftArtifacts.length, 0, "unrelated: priors wiped");
  assertEq(sb.state.panelRotationCarrySessionId, "", "unrelated: carry flag cleared");
  return Promise.resolve();
}

// Scenario 3 — carry flag mismatch (different target session) still wipes.
function scenarioFlagMismatch() {
  const sb = makeSandbox();
  sb.state.activeId = "shiftC";
  sb.state.panelPriorShiftArtifacts = [{ id: "prior-x" }];
  sb.state.panelRotationCarrySessionId = "shiftB";
  return sb.hydratePriorShiftArtifacts({ id: "shiftC", shift_number: 1 }).then(function (res) {
    assertEq(res.length, 0, "mismatch: empty result");
    assertEq(sb.state.panelPriorShiftArtifacts.length, 0, "mismatch: priors wiped");
  });
}

// Scenario 4 — when the lineage metadata DOES arrive, hydrate replaces the
// carried set with the fetched prior-shift artifacts (no duplication).
function scenarioHydratedReplacement() {
  const sb = makeSandbox();
  sb.state.activeId = "shiftB";
  sb.state.sessions = [{ id: "shiftA", shift_number: 1 }, { id: "shiftB", shift_number: 2 }];
  sb._priorShiftArtifactCache.set("shiftA", {
    sessionId: "shiftA", meta: { id: "shiftA", shift_number: 1 }, shiftNumber: 1,
    artifacts: [{ id: "prior-shiftA-art-0-0", type: "html", title: "Shift A Report", fromPriorShift: true }],
    fetchedAt: 1
  });
  sb.state.panelPriorShiftArtifacts = [{ id: "prior-shiftA-art-0-0", fromPriorShift: true }];
  sb.state.panelRotationCarrySessionId = "shiftB";
  return sb.hydratePriorShiftArtifacts({ id: "shiftB", shift_number: 2, rotated_from: "shiftA" }).then(function (res) {
    assertEq(res.length, 1, "hydrated: single prior set");
    assertEq(res[0].fromPriorShift, true, "hydrated: fromPriorShift flag");
    assertEq(sb.state.panelPriorShiftArtifacts.length, 1, "hydrated: state replaced not duplicated");
  });
}

Promise.resolve()
  .then(scenarioRace)
  .then(scenarioUnrelated)
  .then(scenarioFlagMismatch)
  .then(scenarioHydratedReplacement)
  .then(function () {
    process.stdout.write(JSON.stringify({ ok: true }));
  })
  .catch(function (err) {
    process.stderr.write(String((err && err.stack) || err));
    process.exitCode = 1;
  });
"""


class TestMonolithFreeze(unittest.TestCase):
    def test_monolith_freeze_strict_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(FREEZE_SCRIPT), "--strict"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()