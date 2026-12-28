"""Hermetic verification suite for wp-06a.33 Slice C:
Unified Saved/Favorites & Shift-Lineage Hydration UI.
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
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox

install_test_sandbox()

from tests.test_wolfeden_e2e_smoke import _HermeticE2EServerMixin  # noqa: E402

SAVED_JS = WOLFEDEN_DIR / "js" / "artifacts-saved-ui.js"
SAVED_CSS = WOLFEDEN_DIR / "css" / "artifacts-saved-ui.css"
INBOX_JS = WOLFEDEN_DIR / "js" / "visual-inbox.js"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"
NODE = shutil.which("node")

_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_FUNC_COLOR_RE = re.compile(r"\b(?:rgba?|hsla?)\s*\(", re.IGNORECASE)
_CSS_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_FUNC_DEF_RE = re.compile(r"^[ \t]{0,8}(?:async[ \t]+)?function[ \t]+[A-Za-z_$]")


def _run_node(script: str) -> dict:
    assert NODE, "node is required for JS verification tests"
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


class TestSavedLineageStaticContract(unittest.TestCase):
    def test_node_syntax_check(self) -> None:
        self.assertIsNotNone(NODE, "node binary must be available")
        for path in (SAVED_JS, INBOX_JS):
            proc = subprocess.run(
                [NODE, "--check", str(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed for {path}: {proc.stderr}")

    def test_lf_and_no_bom(self) -> None:
        for path in (SAVED_JS, SAVED_CSS, INBOX_JS, INDEX_HTML, pathlib.Path(__file__)):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {path}")

    def test_css_uses_theme_tokens_only_and_responsive(self) -> None:
        css = SAVED_CSS.read_text(encoding="utf-8")
        stripped = _CSS_COMMENT_RE.sub("", css)
        self.assertEqual(_HEX_COLOR_RE.findall(stripped), [], "CSS must not contain hardcoded hex colors")
        self.assertEqual(_FUNC_COLOR_RE.findall(stripped), [], "CSS must not contain rgb/rgba/hsl literals")
        self.assertIn("var(--", stripped)
        self.assertIn("@media (max-width: 820px)", stripped)
        self.assertIn("@media (max-width: 640px)", stripped)

    def test_index_html_thin_wiring_and_order(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/artifacts-saved-ui.css">', html)
        saved_idx = html.find('<script src="/js/artifacts-saved-ui.js"></script>')
        inbox_idx = html.find('<script src="/js/visual-inbox.js"></script>')
        self.assertGreater(saved_idx, 0)
        self.assertGreater(inbox_idx, saved_idx, "artifacts-saved-ui.js must load before visual-inbox.js")
        self.assertIn('data-artifact-filter="saved"', html)
        self.assertIn('data-inbox-type="saved"', html)

        proc = subprocess.run(
            ["git", "diff", "HEAD", "--", "packages/wolfeden/index.html"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        added = [ln[1:] for ln in proc.stdout.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        deleted = [ln[1:] for ln in proc.stdout.splitlines() if ln.startswith("-") and not ln.startswith("---")]
        net = len(added) - len(deleted)
        self.assertLessEqual(net, 35, f"index.html net growth must be <= +35 lines, got {net:+d}")
        for ln in added:
            self.assertIsNone(_FUNC_DEF_RE.match(ln), f"New inline function declaration in index.html: {ln!r}")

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


class TestSavedLineageAssetServing(_HermeticE2EServerMixin, unittest.TestCase):
    def test_serves_js_and_css_assets(self) -> None:
        for route, marker, ctype in (
            ("/js/artifacts-saved-ui.js", "WolfeDenArtifactsSavedUI", "javascript"),
            ("/css/artifacts-saved-ui.css", ".artifact-star-btn", "css"),
            ("/js/visual-inbox.js", "WolfeDenVisualInbox", "javascript"),
        ):
            with urllib.request.urlopen(f"{self.base_url}{route}", timeout=10) as resp:
                self.assertEqual(resp.status, 200, route)
                content_type = resp.headers.get("Content-Type", "").lower()
                self.assertIn(ctype, content_type, f"{route}: {content_type}")
                body = resp.read().decode("utf-8")
                self.assertIn(marker, body, route)


class TestSavedLineageNodeBehavior(unittest.TestCase):
    def test_lineage_hydration_more_than_five_shifts_no_dupes_and_rotation_carry(self) -> None:
        script = f"""
const assert = require("assert");
const savedUI = require({json.dumps(str(SAVED_JS))});

const calls = [];
const backendArtifacts = [];
for (let s = 1; s <= 7; s++) {{
  backendArtifacts.push({{
    artifact_key: "shift" + s + "key000000",
    id: "shift" + s + "key000000",
    kind: s % 2 === 0 ? "markdown" : "html",
    type: s % 2 === 0 ? "markdown" : "html",
    lang: s % 2 === 0 ? "markdown" : "html",
    title: "Shift " + s + " Report",
    content: "<h1>Shift " + s + "</h1>",
    session_id: "harness:s" + s,
    project_id: "proj_alpha",
    shift_number: s,
    created_at: "2026-12-2" + s + "T00:00:00Z",
    saved: s === 1 || s === 5,
  }});
}}
// Current shift (shift 8) artifact present in BOTH client threadItems and backend response
backendArtifacts.push({{
  artifact_key: "shift8live000000",
  id: "shift8live000000",
  kind: "html",
  type: "html",
  lang: "html",
  title: "Live Shift 8 Report",
  content: "<h1>Live Shift 8</h1>",
  session_id: "harness:s8",
  project_id: "proj_alpha",
  shift_number: 8,
  created_at: "2026-12-28T00:00:00Z",
  saved: false,
}});

const ctrl = savedUI.createSavedArtifactsController({{
  fetchJson: async (url) => {{
    calls.push(url);
    return {{
      ok: true,
      status: 200,
      data: {{
        ok: true,
        session_id: "harness:s8",
        lineage_count: 8,
        lineage: [1,2,3,4,5,6,7,8].map(n => ({{ session_id: "harness:s" + n, shift_number: n }})),
        artifacts: backendArtifacts,
        saved_keys: ["shift1key000000", "shift5key000000"],
      }},
    }};
  }},
}});

const currentClient = [{{
  id: "art-0-0",
  type: "html",
  filterGroup: "html",
  lang: "html",
  title: "Live Shift 8 Report",
  content: "<h1>Live Shift 8</h1>",
  msgIndex: 0,
  originSessionId: "harness:s8",
  shiftNumber: 8,
}}];

const state = {{
  activeId: "harness:s8",
  panelHydrateSeq: 1,
  panelRotationCarrySessionId: "harness:s8",
  panelPriorShiftArtifacts: [
    // Duplicate of shift 7 from rotation carry snapshot
    {{
      id: "prior-harness:s7-art-0-0",
      sourceId: "shift7key000000",
      type: "html",
      filterGroup: "html",
      title: "Shift 7 Report",
      content: "<h1>Shift 7</h1>",
      originSessionId: "harness:s7",
      shiftNumber: 7,
      fromPriorShift: true,
    }},
    // Live rotation carry-only item not yet persisted on backend
    {{
      id: "prior-harness:s7-carry-only",
      type: "code",
      filterGroup: "code",
      lang: "python",
      title: "Carry Only Snippet",
      content: "def carry_only():\\n    return 42\\n",
      originSessionId: "harness:s7",
      shiftNumber: 7,
      fromPriorShift: true,
    }},
  ],
}};

let refreshCount = 0;
ctrl.hydrateLineage({{
  targetSessionId: "harness:s8",
  meta: {{ id: "harness:s8", shift_number: 8 }},
  state,
  reqSeq: 1,
  refresh: () => {{ refreshCount += 1; }},
}}).then((priors) => {{
  assert.strictEqual(calls[0], "/api/sessions/harness%3As8/artifacts?include_prior=1");
  assert.strictEqual(refreshCount, 1);
  // 7 archived shifts + 1 carry-only item = 8 priors (no duplicate shift 7!)
  assert.strictEqual(priors.length, 8, "expected 7 prior shifts + 1 carry-only without dupes, got " + priors.length);
  assert.deepStrictEqual(ctrl.getSavedKeys(), ["shift1key000000", "shift5key000000"]);
  // Current shift enriched with backend artifactKey without duplicating
  const merged = ctrl.enrichArtifacts(currentClient.concat(priors), {{ sessionId: "harness:s8", projectId: "proj_alpha" }});
  assert.strictEqual(merged.length, 9, "expected 1 current + 8 prior = 9 total, got " + merged.length);
  const live = merged.find(a => a.title === "Live Shift 8 Report");
  assert.strictEqual(live.artifactKey, "shift8live000000");
  assert.strictEqual(live.msgIndex, 0, "msgIndex must be preserved on current-shift artifact");
  assert.strictEqual(ctrl.filterArtifacts(merged, "saved").length, 2);

  // Offline / failed hydrate during live rotation MUST preserve carried priors
  const failCtrl = savedUI.createSavedArtifactsController({{
    fetchJson: async () => ({{ ok: false, status: 503, error: "offline" }}),
  }});
  const rotState = {{
    activeId: "harness:s9",
    panelHydrateSeq: 2,
    panelRotationCarrySessionId: "harness:s9",
    panelPriorShiftArtifacts: [{{ id: "carry-1", title: "Carried", fromPriorShift: true }}],
  }};
  return failCtrl.hydrateLineage({{
    targetSessionId: "harness:s9",
    meta: {{ id: "harness:s9" }},
    state: rotState,
    reqSeq: 2,
    refresh: () => {{}},
  }}).then((res) => {{
    assert.strictEqual(res.length, 1);
    assert.strictEqual(rotState.panelPriorShiftArtifacts.length, 1);
    process.stdout.write(JSON.stringify({{ ok: true }}));
  }});
}}).catch(err => {{
  process.stderr.write(String(err.stack || err));
  process.exitCode = 1;
}});
"""
        self.assertTrue(_run_node(script)["ok"])

    def test_star_toggle_post_delete_and_rollback_on_error_and_403(self) -> None:
        script = f"""
const assert = require("assert");
const savedUI = require({json.dumps(str(SAVED_JS))});

function makeBtn() {{
  const attrs = {{}};
  const cls = new Set();
  return {{
    attrs,
    cls,
    setAttribute(k, v) {{ attrs[k] = String(v); }},
    getAttribute(k) {{ return attrs[k]; }},
    classList: {{
      toggle(name, on) {{ if (on) cls.add(name); else cls.delete(name); }},
      contains(name) {{ return cls.has(name); }},
    }},
  }};
}}

const reqs = [];
const errors = [];
let nextResponse = {{ ok: true, status: 200, data: {{ ok: true, saved: true, saved_keys: ["abcd1234abcd1234"] }} }};
const ctrl = savedUI.createSavedArtifactsController({{
  fetchJson: async (url, init) => {{
    reqs.push({{ url, method: init.method, body: init.body ? JSON.parse(init.body) : null }});
    return nextResponse;
  }},
  onError: (msg) => errors.push(msg),
}});

const art = {{
  artifact_key: "abcd1234abcd1234",
  title: "Q4 Architecture Report",
  type: "html",
  session_id: "harness:s1",
  project_id: "proj_alpha",
  path: "docs/q4.html",
}};
const btn = makeBtn();

(async () => {{
  // 1. Save (POST)
  const r1 = await ctrl.toggleSaveArtifact(art, btn);
  assert.strictEqual(r1.ok, true);
  assert.strictEqual(r1.saved, true);
  assert.strictEqual(reqs[0].url, "/api/artifacts/saved");
  assert.strictEqual(reqs[0].method, "POST");
  assert.strictEqual(reqs[0].body.artifact_key, "abcd1234abcd1234");
  assert.strictEqual(reqs[0].body.title, "Q4 Architecture Report");
  assert.strictEqual(reqs[0].body.type, "html");
  assert.strictEqual(btn.getAttribute("aria-pressed"), "true");
  assert.strictEqual(btn.classList.contains("is-saved"), true);
  assert.strictEqual(ctrl.hasSavedKey("abcd1234abcd1234"), true);

  // 2. Unsave failure (403 cross_project_denied) -> clean rollback to saved=true
  nextResponse = {{ ok: false, status: 403, error: "cross_project_denied" }};
  const r2 = await ctrl.toggleSaveArtifact(art, btn);
  assert.strictEqual(r2.ok, false);
  assert.strictEqual(r2.rolledBack, true);
  assert.strictEqual(r2.saved, true);
  assert.strictEqual(reqs[1].url, "/api/artifacts/saved/abcd1234abcd1234");
  assert.strictEqual(reqs[1].method, "DELETE");
  assert.strictEqual(btn.getAttribute("aria-pressed"), "true");
  assert.strictEqual(btn.classList.contains("is-saved"), true);
  assert.strictEqual(ctrl.hasSavedKey("abcd1234abcd1234"), true);
  assert.strictEqual(errors[0], "cross_project_denied");

  // 3. Unsave success (DELETE)
  nextResponse = {{ ok: true, status: 200, data: {{ ok: true, deleted: true, saved: false, saved_keys: [] }} }};
  const r3 = await ctrl.toggleSaveArtifact(art, btn);
  assert.strictEqual(r3.ok, true);
  assert.strictEqual(r3.saved, false);
  assert.strictEqual(btn.getAttribute("aria-pressed"), "false");
  assert.strictEqual(btn.classList.contains("is-saved"), false);
  assert.strictEqual(ctrl.hasSavedKey("abcd1234abcd1234"), false);

  // 4. Save failure (500) -> clean rollback to saved=false
  nextResponse = {{ ok: false, status: 500, error: "server boom" }};
  const r4 = await ctrl.toggleSaveArtifact(art, btn);
  assert.strictEqual(r4.ok, false);
  assert.strictEqual(r4.rolledBack, true);
  assert.strictEqual(r4.saved, false);
  assert.strictEqual(art.saved, false);
  assert.strictEqual(btn.getAttribute("aria-pressed"), "false");
  assert.strictEqual(btn.classList.contains("is-saved"), false);
  assert.strictEqual(ctrl.hasSavedKey("abcd1234abcd1234"), false);
  assert.strictEqual(errors[1], "server boom");

  process.stdout.write(JSON.stringify({{ ok: true }}));
}})().catch(err => {{
  process.stderr.write(String(err.stack || err));
  process.exitCode = 1;
}});
"""
        self.assertTrue(_run_node(script)["ok"])

    def test_shared_saved_keys_sync_and_saved_filter_in_inbox_and_sidebar(self) -> None:
        script = f"""
const assert = require("assert");
const savedUI = require({json.dumps(str(SAVED_JS))});
const inboxMod = require({json.dumps(str(INBOX_JS))});

function makeEl() {{
  const listeners = {{}};
  return {{
    innerHTML: "",
    textContent: "",
    disabled: false,
    classList: {{ toggle() {{}}, add() {{}}, remove() {{}}, contains() {{ return false; }} }},
    setAttribute() {{}},
    getAttribute() {{ return null; }},
    addEventListener(type, fn) {{ listeners[type] = fn; }},
    querySelector() {{ return null; }},
    querySelectorAll() {{ return []; }},
    _emit(type, ev) {{ if (listeners[type]) listeners[type](ev); }},
  }};
}}

const requestedUrls = [];
const serverSaved = new Map([[
  "sidebar_only_01",
  {{
    artifact_key: "sidebar_only_01",
    title: "Saved Code Spec",
    type: "code",
    session_id: "harness:s1",
    project_id: "proj_alpha",
    saved_at: "2026-12-27T10:00:00Z",
  }},
]]);
const ctrl = savedUI.createSavedArtifactsController({{
  fetchJson: async (url, init) => {{
    if (url.startsWith("/api/artifacts/saved") && (!init || !init.method || init.method === "GET")) {{
      return {{
        ok: true,
        status: 200,
        data: {{
          ok: true,
          saved: Array.from(serverSaved.values()),
          saved_keys: Array.from(serverSaved.keys()),
        }},
      }};
    }}
    if (url === "/api/artifacts/saved" && init && init.method === "POST") {{
      const b = JSON.parse(init.body);
      serverSaved.set(b.artifact_key, b);
      return {{ ok: true, status: 200, data: {{ ok: true, saved: true, artifact: b, saved_keys: Array.from(serverSaved.keys()) }} }};
    }}
    if (url.startsWith("/api/artifacts/saved/") && init && init.method === "DELETE") {{
      const delKey = decodeURIComponent(url.slice("/api/artifacts/saved/".length));
      serverSaved.delete(delKey);
      return {{ ok: true, status: 200, data: {{ ok: true, deleted: true, saved: false, saved_keys: Array.from(serverSaved.keys()) }} }};
    }}
    return {{ ok: false, status: 404, error: "unexpected " + url }};
  }},
}});

global.fetch = async (url) => {{
  requestedUrls.push(String(url));
  return {{
    ok: true,
    status: 200,
    text: async () => JSON.stringify({{
      ok: true,
      unread_count: 1,
      filtered_out_count: 0,
      items: [
        {{ id: "inbox_item_a", kind: "html", title: "Alpha HTML Report", project_id: "proj_alpha", reviewed: false, html_content: "<p>hi</p>" }},
        {{ id: "inbox_item_b", kind: "markdown", title: "Beta Notes", project_id: "proj_beta", reviewed: true, markdown_content: "# note" }},
      ],
    }}),
  }};
}};

const st = {{
  inboxFilter: "all",
  inboxUnreadOnly: false,
  inboxIncludeAll: false,
  inboxSearch: "",
  inboxProjectId: "",
  view: "inbox",
  projects: [],
}};
const sidebarEl = makeEl();
const stageEl = makeEl();
const inbox = inboxMod.init({{
  el: {{ inboxSidebarList: sidebarEl, inboxStageBody: stageEl }},
  getState: () => st,
  savedUI: ctrl,
}});

(async () => {{
  await ctrl.loadSavedArtifacts({{ force: true }});
  await inbox.refresh({{ silent: false }});
  assert.strictEqual(inbox.getVisibleItems().length, 2);

  // Star inbox_item_a from "Right-Sidebar" using the shared controller
  await ctrl.toggleSaveArtifact({{ id: "inbox_item_a", title: "Alpha HTML Report", type: "html", project_id: "proj_alpha" }}, null);
  assert.strictEqual(sidebarEl.innerHTML.includes('data-artifact-star-key="inbox_item_a"'), true);
  assert.strictEqual(sidebarEl.innerHTML.includes('class="artifact-star-btn is-saved inbox-card-star"'), true);

  // Switch Inbox to Saved filter pill
  st.inboxFilter = "saved";
  await inbox.refresh({{ silent: false }});
  assert.ok(requestedUrls.some(u => u.includes("kind=all") && u.includes("include_all=1")), "saved view fetches kind=all&include_all=1");
  const visibleSaved = inbox.getVisibleItems();
  assert.deepStrictEqual(visibleSaved.map(x => x.id).sort(), ["inbox_item_a", "sidebar_only_01"]);
  assert.strictEqual(stageEl.innerHTML.includes("inbox-viewer-star"), true);

  // Unstar inbox_item_a -> drops out of BOTH Inbox Saved view and Sidebar Saved filter immediately
  await ctrl.toggleSaveArtifact({{ id: "inbox_item_a", title: "Alpha HTML Report", type: "html" }}, null);
  assert.deepStrictEqual(inbox.getVisibleItems().map(x => x.id), ["sidebar_only_01"]);
  assert.strictEqual(ctrl.filterArtifacts([{{ id: "inbox_item_a" }}, {{ id: "sidebar_only_01" }}], "saved").length, 1);

  // Pure helper filterInboxItems supports savedOnly + savedKeys
  const pureRes = inboxMod.filterInboxItems(
    [{{ id: "k1", title: "One" }}, {{ id: "k2", title: "Two" }}],
    {{ kind: "saved", savedKeys: new Set(["k2"]) }}
  );
  assert.deepStrictEqual(pureRes.map(x => x.id), ["k2"]);

  inbox.dispose();
  process.stdout.write(JSON.stringify({{ ok: true }}));
}})().catch(err => {{
  process.stderr.write(String(err.stack || err));
  process.exitCode = 1;
}});
"""
        self.assertTrue(_run_node(script)["ok"])

    def test_xss_escaping_in_star_and_inbox(self) -> None:
        script = f"""
const assert = require("assert");
const savedUI = require({json.dumps(str(SAVED_JS))});
const inboxMod = require({json.dumps(str(INBOX_JS))});

const xssTitle = '<img src=x onerror="alert(1)"> & "quote"';
const xssPath = '/tmp/"><script>alert(2)</script>';
const html = savedUI.renderStarButtonHtml({{ artifact_key: "safe_key_1", title: xssTitle }}, {{ context: "sidebar", showLabel: true }});
assert.strictEqual(html.includes("<img"), false);
assert.strictEqual(html.includes("<script"), false);
assert.strictEqual(html.includes("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;"), true);

const ctrl = savedUI.createSavedArtifactsController({{
  fetchJson: async () => ({{
    ok: true,
    status: 200,
    data: {{
      ok: true,
      saved: [{{ artifact_key: "xss_stub_1", title: xssTitle, type: "doc", path: xssPath, saved_at: "2026-12-27T10:00:00Z" }}],
      saved_keys: ["xss_stub_1"],
    }},
  }}),
}});

function makeEl() {{
  return {{
    innerHTML: "",
    textContent: "",
    disabled: false,
    classList: {{ toggle() {{}}, add() {{}}, remove() {{}}, contains() {{ return false; }} }},
    setAttribute() {{}},
    getAttribute() {{ return null; }},
    addEventListener() {{}},
    querySelector() {{ return null; }},
    querySelectorAll() {{ return []; }},
  }};
}}
const sidebarEl = makeEl();
const stageEl = makeEl();
global.fetch = async () => ({{
  ok: true,
  status: 200,
  text: async () => JSON.stringify({{ ok: true, unread_count: 0, items: [] }}),
}});
const inbox = inboxMod.init({{
  el: {{ inboxSidebarList: sidebarEl, inboxStageBody: stageEl }},
  getState: () => ({{ inboxFilter: "saved", inboxUnreadOnly: false, inboxIncludeAll: false, inboxSearch: "", inboxProjectId: "", view: "inbox", projects: [] }}),
  savedUI: ctrl,
}});
(async () => {{
  await ctrl.loadSavedArtifacts({{ force: true }});
  await inbox.refresh({{ silent: false }});
  assert.strictEqual(sidebarEl.innerHTML.includes("<img src=x"), false);
  assert.strictEqual(stageEl.innerHTML.includes("<script>"), false);
  assert.strictEqual(stageEl.innerHTML.includes("&lt;script&gt;alert(2)&lt;/script&gt;"), true);
  assert.strictEqual(stageEl.innerHTML.includes("&lt;img src=x"), true);
  inbox.dispose();
  process.stdout.write(JSON.stringify({{ ok: true }}));
}})().catch(err => {{
  process.stderr.write(String(err.stack || err));
  process.exitCode = 1;
}});
"""
        self.assertTrue(_run_node(script)["ok"])


if __name__ == "__main__":
    unittest.main()
