"""Hermetic parity tests for right-sidebar Artifacts titles (wp-06a.8 / brg_93165e11d6).

Verifies full parity between packages/wolfeden/js/sidebar-artifacts-title.js
(wired via thin delegations in packages/wolfeden/index.html) and
packages/wolfeden/visual_inbox.py:508-650:

1. Static contract & Monolith Freeze compliance (LF, no BOM, node --check,
   thin script tag, DOM-free pure helper block, check-monolith-freeze --strict).
2. HTTP asset serving: GET /js/sidebar-artifacts-title.js via WolfeDenServer.
3. Node unit tests on the UMD module directly via require().
4. Node vm integration tests running the actual index.html functions
   (_panelExtractTitle, _panelScanTextForArtifacts, extractThreadArtifacts,
   buildArtifactDownloadName) both with and without the UMD module loaded.
"""

from __future__ import annotations

import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "packages" / "wolfeden")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tests import _isolation
except ImportError:  # pragma: no cover
    sys.path.insert(0, str(ROOT))
    from tests import _isolation

_isolation.install_test_sandbox()

import server as _server  # noqa: E402

JS_MODULE = ROOT / "packages" / "wolfeden" / "js" / "sidebar-artifacts-title.js"
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"
NODE = shutil.which("node")


def _extract_panel_helpers_block(index_src: str) -> str:
    """Slice the wp-uu3 pure helpers block containing _panelExtractTitle and extractThreadArtifacts."""
    start_marker = "const DRAWER_CODE_ARTIFACT_MIN_LINES"
    end_marker = "function filterThreadArtifacts("
    s = index_src.find(start_marker)
    if s < 0:
        s = index_src.find("function _panelNormalizeLang(")
    if s < 0:
        s = index_src.find("function _panelResolveSafeImageSrc(")
    e = index_src.find("function _extractCodeSegments(")
    assert s >= 0 and e > s, "Could not locate right-side panel helper block in index.html"
    return index_src[s:e]


def _run_node(script: str, cwd: pathlib.Path | None = None) -> dict:
    assert NODE, "node is required for JS parity tests"
    if cwd is not None:
        cwd.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".js",
            dir=str(cwd),
            encoding="utf-8",
            newline="\n",
            delete=False,
        ) as fh:
            fh.write(script)
            script_path = pathlib.Path(fh.name)
        try:
            proc = subprocess.run(
                [NODE, str(script_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
        finally:
            try:
                script_path.unlink(missing_ok=True)
            except OSError:
                pass
    else:
        with tempfile.TemporaryDirectory() as td:
            script_path = pathlib.Path(td) / "test.js"
            script_path.write_text(script, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [NODE, str(script_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node test failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


class TestStaticAndFreeze(unittest.TestCase):
    def test_module_exists_lf_and_no_bom(self) -> None:
        self.assertTrue(JS_MODULE.is_file(), f"missing {JS_MODULE}")
        raw = JS_MODULE.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM not allowed")
        self.assertNotIn(b"\r", raw, "CRLF not allowed; use LF")

    def test_node_syntax_check(self) -> None:
        if not NODE:
            self.skipTest("node not available")
        proc = subprocess.run(
            [NODE, "--check", str(JS_MODULE)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_index_html_loads_module_once_and_stays_dom_free(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        tag = '<script src="/js/sidebar-artifacts-title.js"></script>'
        self.assertEqual(src.count(tag), 1, "index.html must include exactly one thin script tag")
        helpers = _extract_panel_helpers_block(src)
        self.assertIn("WolfeDenSidebarArtifactsTitle", helpers)
        for forbidden in ("document.", "window.", "localStorage", "getElementById", "fetch("):
            self.assertNotIn(forbidden, helpers, f"forbidden DOM token {forbidden!r} in pure helper block")

    def test_monolith_freeze_strict(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(FREEZE_SCRIPT), "--strict"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")


class TestAssetServing(unittest.TestCase):
    def test_serves_js_module_over_http(self) -> None:
        httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/js/sidebar-artifacts-title.js")
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            ctype = resp.getheader("Content-Type", "")
            conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
        self.assertEqual(resp.status, 200)
        self.assertIn("javascript", ctype.lower())
        self.assertIn("WolfeDenSidebarArtifactsTitle", body)
        self.assertIn("extractHtmlTitle", body)


class TestNodeUnitParity(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not available")
    def test_html_card_json_and_xss_parity(self) -> None:
        mod_path_json = json.dumps(str(JS_MODULE))
        script = f"""
const sat = require({mod_path_json});

function assertEq(actual, expected, label) {{
  if (actual !== expected) {{
    throw new Error(label + ": expected " + JSON.stringify(expected) + ", got " + JSON.stringify(actual));
  }}
}}
function assertTrue(cond, label) {{
  if (!cond) throw new Error("Assertion failed: " + label);
}}

// --- HTML heading & styled title parity ---
assertEq(sat.extractHtmlTitle("<html><head><title>Weekly Fleet</title></head><body><h1>Other</h1></body></html>", "html"), "Weekly Fleet", "<title>");
assertEq(sat.extractHtmlTitle("<title>Document</title><h3>Section Three Title</h3>", "html"), "Section Three Title", "skip generic Document -> h3");
assertEq(sat.extractHtmlTitle("<title>Untitled</title><h4>Section Four Title</h4>", "html"), "Section Four Title", "skip generic Untitled -> h4");
assertEq(sat.extractHtmlTitle("<h1>First Heading</h1>", "html"), "First Heading", "h1");
assertEq(sat.extractHtmlTitle("<h2>Second Heading</h2>", "html"), "Second Heading", "h2");
assertEq(sat.extractHtmlTitle("<div role=\\"heading\\">Accessible Heading</div>", "html"), "Accessible Heading", "role=heading");
assertEq(sat.extractHtmlTitle("<div class=\\"title\\">Class Title</div>", "html"), "Class Title", ".title");
assertEq(sat.extractHtmlTitle("<div class=\\"card-title\\">Card Heading</div>", "html"), "Card Heading", ".card-title");
assertEq(sat.extractHtmlTitle("<div class=\\"card-title\\"><b>Q4</b> Targets</div>", "html"), "Q4 Targets", "nested .card-title");
assertEq(
  sat.extractHtmlTitle("<span style=\\"font-weight:700\\">NEW</span><div style=\\"font-weight:700\\">Revenue Summary</div>", "html"),
  "Revenue Summary",
  "inline font-weight:700 deprioritizes all-caps badge"
);
assertEq(
  sat.extractHtmlTitle("<div style=\\"font-size:18px\\">Prominent Header</div>", "html"),
  "Prominent Header",
  "inline font-size >= 15px"
);
assertEq(
  sat.extractHtmlTitle("<section aria-label=\\"Quota Overview\\"><p>Body</p></section>", "html"),
  "Quota Overview",
  "aria-label"
);
assertEq(
  sat.extractHtmlTitle("<style>.x {{ font-weight:700; }}</style><script>const h = '<h1>Fake</h1>';</script><p>Plain</p>", "html", "### Preceding Audit"),
  "Preceding Audit",
  "style/script stripped; falls back to preceding heading"
);
assertEq(
  sat.extractHtmlTitle("<p>Body only</p>", "html", "**Fleet Health Check:**\\n"),
  "Fleet Health Check",
  "preceding bold label"
);
assertEq(
  sat.extractHtmlTitle("<p>Body only</p>", "html", "### Earlier Heading\\n```\\nplain line\\n"),
  "HTML Report",
  "fence boundary prevents stealing heading from earlier section"
);
assertEq(
  sat.extractHtmlTitle("<svg viewBox=\\"0 0 10 10\\"><text x=\\"0\\" y=\\"5\\">Latency Chart</text></svg>", "svg"),
  "Latency Chart",
  "svg <text> fallback"
);

// --- XSS-safe plain-text title stripping ---
assertEq(
  sat.extractHtmlTitle("<title>Safe <script>alert(1)</script><img src=x onerror=alert(2)> Title</title>", "html"),
  "Safe Title",
  "strips script and img onerror"
);
assertEq(
  sat.extractHtmlTitle("<h3>Alpha &amp; Beta &mdash; Check</h3>", "html"),
  "Alpha & Beta \\u2014 Check",
  "decodes entities once"
);
assertEq(
  sat.extractHtmlTitle("<h3>No Double &amp;lt;script&amp;gt;</h3>", "html"),
  "No Double &lt;script&gt;",
  "no double entity unescape"
);
assertEq(
  sat.extractHtmlTitle("<h3>Clean <script>alert(1)</h3>", "html"),
  "Clean",
  "strips unclosed script tail inside title"
);

// --- Card classification & titles ---
assertEq(sat.classifyCardLang("dispatch-card").type, "card", "dispatch-card type");
assertEq(sat.classifyCardLang("action-card").type, "card", "action-card type");
assertEq(sat.classifyCardLang("decision-card").type, "card", "decision-card type");
assertEq(sat.classifyCardLang("bead-cards").type, "card", "bead-cards type");
assertEq(sat.classifyCardLang("bead-card").type, "card", "bead-card alias type");
assertEq(sat.classifyCardLang("python"), null, "python is not a card");

assertEq(
  sat.extractCardTitle("dispatch-card", JSON.stringify({{ target_project: "wolfepack", payload: {{ subject: "Sync v2 webhook" }} }}), "Dispatch Card"),
  "Sync v2 webhook",
  "dispatch-card payload.subject"
);
assertEq(
  sat.extractCardTitle("action-card", JSON.stringify({{ title: "Prune <b>merged</b> worktrees?", options: [] }}), "Action Card"),
  "Prune merged worktrees?",
  "action-card title stripped"
);
assertEq(
  sat.extractCardTitle("decision-card", JSON.stringify({{ category: "policy", options: [] }}), "Decision Card"),
  "Decision Card",
  "decision-card without title falls back cleanly"
);
assertEq(
  sat.extractCardTitle("bead-cards", JSON.stringify({{ beads: [{{ id: "wp-06a.8", title: "Artifacts Title Parity" }}] }}), "Bead Cards"),
  "wp-06a.8 \\u2014 Artifacts Title Parity",
  "bead-cards single bead summary"
);
assertEq(
  sat.extractCardTitle("bead-cards", JSON.stringify({{ beads: ["wp-06a.8", "wp-06a.23", "wp-06a.25"] }}), "Bead Cards"),
  "3 Beads: wp-06a.8, wp-06a.23 (+1)",
  "bead-cards multi bead summary"
);
assertEq(
  sat.extractCardTitle("bead-cards", JSON.stringify(["wp-1j5.2", "wp-1j5.3"]), "Bead Cards"),
  "2 Beads: wp-1j5.2, wp-1j5.3",
  "bead-cards array root"
);
const badCardTitle = sat.extractCardTitle("action-card", "{{\\n  \\"broken\\": [\\n", "Action Card");
assertEq(badCardTitle, "Action Card", "malformed card JSON never returns {{");

// --- Plain JSON & code blocks ---
assertEq(
  sat.extractJsonOrCodeTitle("json", JSON.stringify({{ title: "Config Export", port: 4100 }}), ""),
  "Config Export",
  "plain JSON with title"
);
assertEq(
  sat.extractJsonOrCodeTitle("json", JSON.stringify({{ host: "localhost", port: 4100, retries: 3, timeout: 10 }}), ""),
  "JSON: host, port (+2)",
  "plain JSON top-level keys summary"
);
assertEq(
  sat.extractJsonOrCodeTitle("json", "{{}}", ""),
  "JSON (1 line)",
  "empty JSON object"
);
assertEq(
  sat.extractJsonOrCodeTitle("json", "[1, 2, 3]", ""),
  "JSON array (3 items)",
  "JSON array"
);
assertEq(
  sat.extractJsonOrCodeTitle("json", "{{\\n  \\"a\\": 1,\\n  \\"b\\":\\n", ""),
  "JSON (3 lines)",
  "invalid JSON fallback"
);
assertTrue(
  sat.extractJsonOrCodeTitle("js", "{{\\n[\\n---\\nconst x = 1;\\n", "") === "const x = 1;",
  "code block skips punctuation-only lines"
);
assertEq(
  sat.extractJsonOrCodeTitle("txt", "{{\\n}}\\n[\\n]\\n", ""),
  "JSON (4 lines)",
  "untyped JSON-like block never returns {{"
);

// --- Meaningfulness guard ---
assertEq(sat.isMeaningfulTitle("{{"), false, "brace");
assertEq(sat.isMeaningfulTitle("["), false, "bracket");
assertEq(sat.isMeaningfulTitle("}}"), false, "close brace");
assertEq(sat.isMeaningfulTitle("---"), false, "dashes");
assertEq(sat.isMeaningfulTitle("a1"), true, "alnum");

process.stdout.write(JSON.stringify({{ ok: true }}));
"""
        res = _run_node(script)
        self.assertTrue(res.get("ok"))


class TestIndexHtmlVmIntegration(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not available")
    def test_extract_thread_artifacts_end_to_end(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        # Grab from _panelNormalizeLang through buildArtifactDownloadName.
        s = src.find("function _panelNormalizeLang(")
        e = src.find("function _extractCodeSegments(")
        self.assertGreaterEqual(s, 0)
        self.assertGreater(e, s)
        snippet = src[s:e]

        # Prepend DRAWER_CODE_ARTIFACT_MIN_LINES and DRAWER_ARTIFACT_FILTERS if defined above s.
        const_defs = []
        for const_name in ("DRAWER_CODE_ARTIFACT_MIN_LINES", "DRAWER_ARTIFACT_FILTERS"):
            m = re.search(rf"const\s+{const_name}\s*=[^;]+;", src)
            if m and m.start() < s:
                const_defs.append(m.group(0))
        prefix = "\n".join(const_defs) + "\n"
        mod_path_json = json.dumps(str(JS_MODULE))

        script = f"""
const vm = require("vm");
const sat = require({mod_path_json});

function runInSandbox(withSat) {{
  const sandbox = {{
    console: console,
    Math: Math,
    JSON: JSON,
    Object: Object,
    Array: Array,
    String: String,
    Number: Number,
    Boolean: Boolean,
    Date: Date,
    RegExp: RegExp,
    parseInt: parseInt,
    parseFloat: parseFloat,
    isFinite: isFinite
  }};
  sandbox.globalThis = sandbox;
  if (withSat) {{
    sandbox.WolfeDenSidebarArtifactsTitle = sat;
  }}
  vm.createContext(sandbox);
  vm.runInContext({json.dumps(prefix + snippet)}, sandbox);
  return sandbox;
}}

function assertEq(actual, expected, label) {{
  if (actual !== expected) {{
    throw new Error(label + ": expected " + JSON.stringify(expected) + ", got " + JSON.stringify(actual));
  }}
}}

const longJsonLines = [
  "{{",
  "  \\"alpha\\": 1,",
  "  \\"beta\\": 2,",
  "  \\"gamma\\": 3,",
  "  \\"delta\\": 4,",
  "  \\"epsilon\\": 5,",
  "  \\"zeta\\": 6,",
  "  \\"eta\\": 7,",
  "  \\"theta\\": 8,",
  "  \\"iota\\": 9,",
  "}}"
].join("\\n");

const messages = [
  {{
    msgIndex: 0,
    kind: "assistant",
    sender: "Torin",
    text: [
      "### Capacity Snapshot",
      "```html",
      "<div><p>Plain body without heading tag</p></div>",
      "```",
      "```html",
      "<div class=\\"card-title\\">Styled Card Heading</div><p>Details</p>",
      "```",
      "```html",
      "<h3>Heading Level Three</h3><p>Details</p>",
      "```",
      "```dispatch-card",
      JSON.stringify({{ target_project: "wolfepack", payload: {{ subject: "Sync Contract" }} }}),
      "```",
      "```action-card",
      JSON.stringify({{ title: "Prune worktrees?", options: [{{ id: "y", label: "Yes" }}] }}),
      "```",
      "```decision-card",
      JSON.stringify({{ title: "Ship v2?", options: [{{ id: "y", label: "Ship" }}] }}),
      "```",
      "```bead-cards",
      JSON.stringify({{ beads: ["wp-06a.8", "wp-06a.23", "wp-06a.25"] }}),
      "```",
      "```json",
      longJsonLines,
      "```"
    ].join("\\n")
  }}
];

// With UMD parity module loaded
const sb = runInSandbox(true);
const arts = sb.extractThreadArtifacts(messages);
assertEq(arts.length, 8, "total extracted artifacts");

assertEq(arts[0].type, "html", "preceding heading html type");
assertEq(arts[0].title, "Capacity Snapshot", "preceding markdown heading title");

assertEq(arts[1].title, "Styled Card Heading", ".card-title title");
assertEq(arts[2].title, "Heading Level Three", "<h3> title");

assertEq(arts[3].type, "card", "dispatch-card type");
assertEq(arts[3].filterGroup, "cards", "dispatch-card filterGroup");
assertEq(arts[3].title, "Sync Contract", "dispatch-card payload.subject");
assertEq(arts[3].filename.endsWith(".json"), true, "dispatch-card .json ext");

assertEq(arts[4].type, "card", "action-card type");
assertEq(arts[4].filterGroup, "cards", "action-card filterGroup");
assertEq(arts[4].title, "Prune worktrees?", "action-card title");
assertEq(arts[4].filename.endsWith(".json"), true, "action-card .json ext");

assertEq(arts[5].type, "card", "decision-card type");
assertEq(arts[5].filterGroup, "cards", "decision-card filterGroup");
assertEq(arts[5].title, "Ship v2?", "decision-card title");
assertEq(arts[5].filename.endsWith(".json"), true, "decision-card .json ext");

assertEq(arts[6].type, "card", "bead-cards type");
assertEq(arts[6].filterGroup, "cards", "bead-cards filterGroup");
assertEq(arts[6].title, "3 Beads: wp-06a.8, wp-06a.23 (+1)", "bead-cards summary");
assertEq(arts[6].filename.endsWith(".json"), true, "bead-cards .json ext");

assertEq(arts[7].type, "code", "plain JSON stays code");
assertEq(arts[7].title, "JSON (11 lines)", "trailing-comma JSON falls back to line count, never {{");

// Valid plain JSON >= 10 lines -> top-level keys summary
const validLongJson = JSON.stringify({{
  alpha: 1, beta: 2, gamma: 3, delta: 4, epsilon: 5,
  zeta: 6, eta: 7, theta: 8, iota: 9
}}, null, 2);
const arts2 = sb.extractThreadArtifacts([{{
  msgIndex: 1,
  kind: "assistant",
  text: "```json\\n" + validLongJson + "\\n```"
}}]);
assertEq(arts2.length, 1, "valid long json extracted");
assertEq(arts2[0].title, "JSON: alpha, beta (+7)", "valid plain JSON top-level keys summary");

// Fallback without UMD module loaded (bare vm safety)
const bare = runInSandbox(false);
const bareArts = bare.extractThreadArtifacts([{{
  msgIndex: 0,
  kind: "assistant",
  text: "```dispatch-card\\n{{\\"title\\": \\"Bare Dispatch\\"}}\\n```"
}}]);
assertEq(bareArts.length, 1, "bare vm dispatch-card");
assertEq(bareArts[0].type, "card", "bare vm dispatch-card type");
assertEq(bareArts[0].title, "Bare Dispatch", "bare vm dispatch-card title");

process.stdout.write(JSON.stringify({{ ok: true, count: arts.length }}));
"""
        res = _run_node(script)
        self.assertTrue(res.get("ok"))


if __name__ == "__main__":
    unittest.main()
