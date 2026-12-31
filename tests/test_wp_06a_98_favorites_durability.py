"""Hermetic & DOM verification suite for wp-06a.98:
Fix Favorite Inbox visibility & long-term durability.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox

install_test_sandbox()

import artifacts_lineage as _artifacts_lineage  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402
import visual_inbox as _visual_inbox  # noqa: E402
from tests.test_wolfeden_e2e_smoke import _HermeticE2EServerMixin  # noqa: E402

SAVED_JS = WOLFEDEN_DIR / "js" / "artifacts-saved-ui.js"
SAVED_CSS = WOLFEDEN_DIR / "css" / "artifacts-saved-ui.css"
INBOX_JS = WOLFEDEN_DIR / "js" / "visual-inbox.js"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
NODE = shutil.which("node")

MINIMAL_PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
MINIMAL_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
    b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)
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


def _write_harness_session(
    runs_dir: pathlib.Path,
    run_id: str,
    *,
    project_id: str,
    cwd: pathlib.Path,
    updated_at: str,
    items: list[dict],
    label: str = "",
) -> str:
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": run_id,
        "label": label or run_id,
        "project_id": project_id,
        "cwd": str(cwd),
        "role": "alpha",
        "status": "idle",
        "archived": False,
        "shift_number": 1,
        "rotated_from": None,
        "prior_session_ids": [],
        "started_at": updated_at,
        "updated_at": updated_at,
    }
    (runs_dir / f"{run_id}.meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    lines: list[str] = []
    for it in items:
        role = it.get("kind", "assistant")
        ts = it.get("timestamp", updated_at)
        text = it.get("text", "")
        if role == "user":
            ev = {"type": "user", "message": {"role": "user", "content": text}, "timestamp": ts}
        else:
            ev = {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
                "timestamp": ts,
            }
        lines.append(json.dumps(ev))
    (runs_dir / f"{run_id}.events.jsonl").write_text(
        ("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n"
    )
    return f"harness:{run_id}"


class TestFavoritesStaticContract(unittest.TestCase):
    def test_node_syntax_and_lf_utf8(self) -> None:
        self.assertIsNotNone(NODE)
        for path in (SAVED_JS, INBOX_JS):
            proc = subprocess.run(
                [NODE, "--check", str(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
        for path in (
            SAVED_JS,
            SAVED_CSS,
            INBOX_JS,
            INDEX_HTML,
            WOLFEDEN_DIR / "visual_inbox.py",
            WOLFEDEN_DIR / "artifacts_lineage.py",
            pathlib.Path(__file__),
        ):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM in {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF in {path}")

    def test_index_html_favorites_chip_and_minimal_diff(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        # Inbox ★ Favorites (N) chip keeps existing selectors & IDs intact.
        self.assertIn('class="inbox-chip inbox-chip-saved"', html)
        self.assertIn('data-inbox-type="saved"', html)
        self.assertIn('id="inboxFavoritesCount"', html)
        self.assertIn("&#9733;</span> Favorites", html)
        # Artifacts drawer ★ Favorites (N) pill keeps existing selectors intact.
        self.assertIn('data-artifact-filter="saved"', html)
        self.assertIn('id="artifactFavoritesCount"', html)
        self.assertIn("Favorites (0)", html)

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
        self.assertLessEqual(net, 5, f"index.html net lines must be <= +5, got {net:+d}")
        for ln in added:
            self.assertIsNone(_FUNC_DEF_RE.match(ln), f"New inline function in index.html: {ln!r}")
            self.assertNotIn("<script", ln.lower())

    def test_css_theme_tokens_only(self) -> None:
        css = SAVED_CSS.read_text(encoding="utf-8")
        stripped = _CSS_COMMENT_RE.sub("", css)
        self.assertEqual(_HEX_COLOR_RE.findall(stripped), [])
        self.assertEqual(_FUNC_COLOR_RE.findall(stripped), [])
        self.assertIn(".inbox-chip-star", stripped)
        self.assertIn(".inbox-chip-count", stripped)


class TestFavoritesNodeBehavior(unittest.TestCase):
    def test_live_count_naming_and_unread_autoclear_and_bypass(self) -> None:
        script = f"""
const assert = require("assert");
const savedUI = require({json.dumps(str(SAVED_JS))});
const inboxMod = require({json.dumps(str(INBOX_JS))});

function makeClassList() {{
  const set = new Set();
  return {{
    toggle(name, on) {{
      const next = on === undefined ? !set.has(name) : Boolean(on);
      if (next) set.add(name); else set.delete(name);
      return next;
    }},
    add(name) {{ set.add(name); }},
    remove(name) {{ set.delete(name); }},
    contains(name) {{ return set.has(name); }},
  }};
}}

function makeEl(attrsInit) {{
  const attrs = Object.assign({{}}, attrsInit || {{}});
  const listeners = {{}};
  return {{
    innerHTML: "",
    textContent: "",
    disabled: false,
    classList: makeClassList(),
    setAttribute(k, v) {{ attrs[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; }},
    addEventListener(type, fn) {{ listeners[type] = fn; }},
    querySelector() {{ return null; }},
    querySelectorAll() {{ return []; }},
    _emit(type, ev) {{ if (listeners[type]) listeners[type](ev); }},
    _attrs: attrs,
  }};
}}

const countSpan = makeEl();
const savedChip = makeEl({{ "data-inbox-type": "saved", "aria-label": "Favorites (0)" }});
const readAllBtn = makeEl({{ "data-inbox-read": "all", "aria-pressed": "false" }});
const readUnreadBtn = makeEl({{ "data-inbox-read": "unread", "aria-pressed": "true" }});
readUnreadBtn.classList.add("active");

const typeFiltersEl = makeEl();
typeFiltersEl.querySelector = (sel) => {{
  if (sel === "#inboxFavoritesCount") return countSpan;
  if (sel === '[data-inbox-type="saved"]') return savedChip;
  return null;
}};
const unreadToggleEl = makeEl();
unreadToggleEl.querySelectorAll = (sel) => sel === "[data-inbox-read]" ? [readAllBtn, readUnreadBtn] : [];

const drawerCountSpan = makeEl();
const drawerSavedPill = makeEl({{ "data-artifact-filter": "saved" }});
const drawerFilterBar = makeEl();
drawerFilterBar.querySelector = (sel) => {{
  if (sel.includes("artifactFavoritesCount")) return drawerCountSpan;
  if (sel === '[data-artifact-filter="saved"]') return drawerSavedPill;
  return null;
}};

const serverSaved = new Map([
  ["fav_alpha_1", {{ artifact_key: "fav_alpha_1", title: "Alpha Old HTML", type: "html", project_id: "proj_a", saved_at: "2026-12-20T00:00:00Z", preview_html: "<div>Alpha Old</div>" }}],
  ["fav_beta_1", {{ artifact_key: "fav_beta_1", title: "Beta Old MD", type: "markdown", project_id: "proj_b", saved_at: "2026-12-20T00:00:00Z", markdown: "# Beta Old" }}],
]);

const ctrl = savedUI.createSavedArtifactsController({{
  fetchJson: async (url, init) => {{
    if (url.startsWith("/api/artifacts/saved") && (!init || !init.method || init.method === "GET")) {{
      const rows = Array.from(serverSaved.values());
      return {{ ok: true, status: 200, data: {{ ok: true, saved: rows, saved_keys: rows.map(r => r.artifact_key) }} }};
    }}
    if (url === "/api/artifacts/saved" && init && init.method === "POST") {{
      const b = JSON.parse(init.body);
      serverSaved.set(b.artifact_key, b);
      const rows = Array.from(serverSaved.values());
      return {{ ok: true, status: 200, data: {{ ok: true, saved: true, artifact: b, saved_keys: rows.map(r => r.artifact_key) }} }};
    }}
    if (url.startsWith("/api/artifacts/saved/") && init && init.method === "DELETE") {{
      const key = decodeURIComponent(url.slice("/api/artifacts/saved/".length));
      serverSaved.delete(key);
      const rows = Array.from(serverSaved.values());
      return {{ ok: true, status: 200, data: {{ ok: true, deleted: true, saved: false, saved_keys: rows.map(r => r.artifact_key) }} }};
    }}
    return {{ ok: false, status: 404, error: "unexpected" }};
  }},
}});

const requestedUrls = [];
global.fetch = async (url) => {{
  requestedUrls.push(String(url));
  return {{
    ok: true,
    status: 200,
    text: async () => JSON.stringify({{
      ok: true,
      unread_count: 0,
      filtered_out_count: 0,
      items: [
        {{ id: "fav_alpha_1", kind: "html", title: "Alpha Old HTML", project_id: "proj_a", reviewed: true, html_content: "<div>Alpha Old</div>" }},
        {{ id: "live_alpha_2", kind: "html", title: "Alpha Live Report", project_id: "proj_a", reviewed: true, html_content: "<div>Live 2</div>" }},
      ],
    }}),
  }};
}};

const st = {{
  inboxFilter: "all",
  inboxUnreadOnly: true,
  inboxIncludeAll: false,
  inboxSearch: "",
  inboxProjectId: "",
  view: "inbox",
  projects: [],
}};
const sidebarEl = makeEl();
const stageEl = makeEl();
const inbox = inboxMod.init({{
  el: {{
    inboxSidebarList: sidebarEl,
    inboxStageBody: stageEl,
    inboxTypeFilters: typeFiltersEl,
    inboxUnreadToggle: unreadToggleEl,
  }},
  getState: () => st,
  savedUI: ctrl,
}});

(async () => {{
  await ctrl.loadSavedArtifacts({{ force: true }});
  await inbox.refresh({{ silent: false }});

  // 1. Live count counts unique favorites (fav_alpha_1 is in BOTH items and savedRecords -> 2, not 3)
  assert.strictEqual(countSpan.textContent, "(2)");
  assert.strictEqual(savedChip.getAttribute("aria-label"), "Favorites (2)");

  // 2. Project filter scopes count dynamically
  st.inboxProjectId = "proj_a";
  inbox.syncFavoritesCount();
  assert.strictEqual(countSpan.textContent, "(1)");
  assert.strictEqual(savedChip.getAttribute("aria-label"), "Favorites (1)");

  st.inboxProjectId = "";
  inbox.syncFavoritesCount();
  assert.strictEqual(countSpan.textContent, "(2)");

  // 3. Consistent star tooltips across BOTH modules
  const unsavedBtn = ctrl.renderStarButtonHtml({{ artifact_key: "k_u", title: "Test" }}, {{ showLabel: true }});
  assert.ok(unsavedBtn.includes('title="Save to Favorites"'));
  assert.ok(!unsavedBtn.includes("Remove from Saved"));
  const savedBtn = ctrl.renderStarButtonHtml({{ artifact_key: "fav_alpha_1", title: "Test" }}, {{ showLabel: true }});
  assert.ok(savedBtn.includes('title="Remove from Favorites"'));
  assert.ok(!savedBtn.includes("Remove from Saved"));

  // Artifacts drawer pill live count sync
  ctrl.syncFavoritesPillCount(drawerFilterBar, [
    {{ id: "fav_alpha_1" }},
    {{ id: "live_alpha_2" }},
  ]);
  assert.strictEqual(drawerCountSpan.textContent, "(1)");
  assert.strictEqual(drawerSavedPill.getAttribute("aria-label"), "Favorites (1)");

  // 4. Starring a new item increments live count immediately
  await ctrl.toggleSaveArtifact({{ id: "live_alpha_2", title: "Alpha Live Report", type: "html", project_id: "proj_a" }}, null);
  assert.strictEqual(countSpan.textContent, "(3)");
  assert.strictEqual(sidebarEl.innerHTML.includes('title="Remove from Favorites"'), true);

  // 5. Clicking ★ Favorites chip auto-clears Unread filter and updates toggle buttons
  assert.strictEqual(st.inboxUnreadOnly, true);
  typeFiltersEl._emit("click", {{ target: {{ closest: (s) => s === "[data-inbox-type]" ? savedChip : null }} }});
  assert.strictEqual(st.inboxUnreadOnly, false);
  assert.strictEqual(readAllBtn.classList.contains("active"), true);
  assert.strictEqual(readAllBtn.getAttribute("aria-pressed"), "true");
  assert.strictEqual(readUnreadBtn.classList.contains("active"), false);
  assert.strictEqual(readUnreadBtn.getAttribute("aria-pressed"), "false");

  // 6. Even if unreadOnly were forced true, saved view still shows ALL read favorites & stubs
  st.inboxFilter = "saved";
  st.inboxUnreadOnly = true;
  await inbox.refresh({{ silent: false }});
  assert.ok(requestedUrls.some(u => u.includes("kind=all") && u.includes("status=all") && u.includes("include_all=1")));
  assert.strictEqual(inbox.getVisibleItems().length, 3);
  const pureBypass = inboxMod.filterInboxItems(
    [{{ id: "r1", reviewed: true, saved: true }}, {{ id: "r2", reviewed: true, saved: false }}],
    {{ kind: "saved", unreadOnly: true }}
  );
  assert.deepStrictEqual(pureBypass.map(x => x.id), ["r1"]);

  // 7. Unstarring decrements count immediately
  await ctrl.toggleSaveArtifact({{ id: "live_alpha_2", title: "Alpha Live Report", type: "html" }}, null);
  assert.strictEqual(countSpan.textContent, "(2)");

  inbox.dispose();
  process.stdout.write(JSON.stringify({{ ok: true }}));
}})().catch(err => {{
  process.stderr.write(String(err.stack || err));
  process.exitCode = 1;
}});
"""
        self.assertTrue(_run_node(script)["ok"])

    def test_saved_snapshot_renders_full_previews_and_resolved_paths(self) -> None:
        script = f"""
const assert = require("assert");
const savedUI = require({json.dumps(str(SAVED_JS))});
const inboxMod = require({json.dumps(str(INBOX_JS))});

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

const savedRows = [
  {{
    artifact_key: "old_html_01",
    title: "Old HTML Dashboard",
    type: "html",
    project_id: "proj_a",
    saved_at: "2026-12-25T10:00:00Z",
    preview_html: "<section><h1>Persisted Dashboard</h1><p>Still here after 50 shifts.</p></section>",
  }},
  {{
    artifact_key: "old_md_01",
    title: "Old Worktree Spec",
    type: "markdown",
    project_id: "proj_a",
    saved_at: "2026-12-24T10:00:00Z",
    file_path: "C:/repo-wt/branch/docs/spec.md",
    resolved_file_path: "C:/repo/docs/spec.md",
    path_fallback_used: true,
    markdown: "# Spec from Main Repo\\n\\nFull markdown preview.",
  }},
  {{
    artifact_key: "old_img_01",
    title: "Old Image Render",
    type: "image",
    project_id: "proj_a",
    saved_at: "2026-12-23T10:00:00Z",
    file_path: "C:/repo-wt/branch/docs/diagram.png",
    resolved_file_path: "C:/repo/docs/diagram.png",
    path_fallback_used: true,
    preview_url: "/api/local-image?path=C%3A%2Frepo%2Fdocs%2Fdiagram.png",
  }},
  {{
    artifact_key: "old_pdf_01",
    title: "Old PDF Report",
    type: "pdf",
    project_id: "proj_a",
    saved_at: "2026-12-22T10:00:00Z",
    file_path: "C:/repo-wt/branch/docs/report.pdf",
    resolved_file_path: "C:/repo/docs/report.pdf",
    path_fallback_used: true,
  }},
];

const ctrl = savedUI.createSavedArtifactsController({{
  fetchJson: async () => ({{
    ok: true,
    status: 200,
    data: {{ ok: true, saved: savedRows, saved_keys: savedRows.map(r => r.artifact_key) }},
  }}),
}});

global.fetch = async () => ({{
  ok: true,
  status: 200,
  text: async () => JSON.stringify({{ ok: true, unread_count: 0, filtered_out_count: 0, items: [] }}),
}});

const sidebarEl = makeEl();
const stageEl = makeEl();
const st = {{ inboxFilter: "saved", inboxUnreadOnly: false, inboxIncludeAll: false, inboxSearch: "", inboxProjectId: "", view: "inbox", projects: [] }};
const inbox = inboxMod.init({{
  el: {{ inboxSidebarList: sidebarEl, inboxStageBody: stageEl }},
  getState: () => st,
  savedUI: ctrl,
}});

(async () => {{
  await ctrl.loadSavedArtifacts({{ force: true }});
  await inbox.refresh({{ silent: false }});

  // HTML renders full iframe, NOT bare stub card
  inbox.selectItem("old_html_01");
  assert.ok(stageEl.innerHTML.includes("inbox-html-iframe"), "expected HTML iframe preview");
  assert.ok(stageEl.innerHTML.includes("Persisted Dashboard"));
  assert.ok(!stageEl.innerHTML.includes("inbox-saved-doc-card"));

  // Markdown renders full markdown stage with resolved main-repo path
  inbox.selectItem("old_md_01");
  assert.ok(stageEl.innerHTML.includes("inbox-md-stage"), "expected Markdown stage preview");
  assert.ok(stageEl.innerHTML.includes("Spec from Main Repo"));

  // Image renders full image viewer using resolved main-repo URL
  inbox.selectItem("old_img_01");
  assert.ok(stageEl.innerHTML.includes("inbox-viewer-img"), "expected image viewer preview");
  assert.ok(stageEl.innerHTML.includes("C%3A%2Frepo%2Fdocs%2Fdiagram.png"));

  // PDF renders full PDF iframe using resolved_file_path
  inbox.selectItem("old_pdf_01");
  assert.ok(stageEl.innerHTML.includes("inbox-pdf-iframe"), "expected PDF iframe preview");
  assert.ok(stageEl.innerHTML.includes("C%3A%2Frepo%2Fdocs%2Freport.pdf"));

  // buildSavePayload captures bounded snapshot & repo_rel_path
  const payload = savedUI.buildSavePayload({{
    artifact_key: "snap_01",
    title: "Big HTML",
    type: "html",
    html_content: "A".repeat(300 * 1024),
    repo_rel_path: "docs/big.html",
    file_path: "C:/repo/docs/big.html",
  }});
  assert.ok(payload.preview_html.length <= 256 * 1024);
  assert.strictEqual(payload.snapshot_truncated, true);
  assert.strictEqual(payload.repo_rel_path, "docs/big.html");

  inbox.dispose();
  process.stdout.write(JSON.stringify({{ ok: true }}));
}})().catch(err => {{
  process.stderr.write(String(err.stack || err));
  process.exitCode = 1;
}});
"""
        self.assertTrue(_run_node(script)["ok"])


class TestFavoritesBackendDurability(_HermeticE2EServerMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._orig_patches: list[tuple[object, str, object]] = []
        self._orig_env: dict[str, str | None] = {}
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wp06a98-")
        self.root = pathlib.Path(self._tmpdir.name).resolve()

        self.alpha_dir = self.root / "proj-alpha"
        self.alpha_wt_dir = self.root / "proj-alpha-wt" / "feat-durable"
        self.alpha_claude_wt = self.alpha_dir / ".claude" / "worktrees" / "wt1"
        self.beta_dir = self.root / "proj-beta"
        self.outside_dir = self.root / "outside"
        self.runs_dir = self.root / "runs"
        self.state_file = self.root / ".wolfepack" / "visual-inbox-state.json"
        self.projects_file = self.root / ".claude" / "wolfeden-projects.json"
        self.projects_dir = self.root / ".wolfepack" / "projects"
        self.tokens_file = self.root / ".wolfepack" / "runtime-tokens.json"

        for d in (
            self.alpha_dir / "docs",
            self.beta_dir / "docs",
            self.outside_dir,
            self.runs_dir,
            self.projects_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        self._patch_env("WOLFEPACK_VISUAL_INBOX_STATE_FILE", str(self.state_file))
        self._patch_env("WOLFEPACK_PROJECTS_DIR", str(self.projects_dir))
        self._patch_env("WOLFEPACK_RUNTIME_TOKENS_PATH", str(self.tokens_file))
        self._patch(_server, "RUNS_DIR", self.runs_dir)
        self._patch(_server, "EXTRA_RUNS_DIRS", ())
        self._patch(_server, "PROJECTS_DIR", self.root / ".claude" / "projects")
        self._patch(_server, "RUNTIME_TOKENS_PATH", self.tokens_file)
        self._patch(_projects, "PROJECTS_PATH", self.projects_file)
        self._patch(_projects, "PROJECTS_DIR", self.projects_dir)
        self._patch(_visual_inbox, "DEFAULT_INBOX_STATE_PATH", self.state_file)
        self._patch(_server, "DEMO_MODE", False)

        self.proj_a_id = "proj-alpha"
        self.proj_b_id = "proj-beta"
        projects_state = {
            "version": 1,
            "projects": [
                {
                    "id": self.proj_a_id,
                    "name": "Alpha Project",
                    "slug": "alpha",
                    "root_cwd": str(self.alpha_dir),
                    "cwd": str(self.alpha_dir),
                },
                {
                    "id": self.proj_b_id,
                    "name": "Beta Project",
                    "slug": "beta",
                    "root_cwd": str(self.beta_dir),
                    "cwd": str(self.beta_dir),
                },
            ],
            "thread_projects": {},
        }
        self.projects_file.parent.mkdir(parents=True, exist_ok=True)
        self.projects_file.write_text(json.dumps(projects_state, indent=2) + "\n", encoding="utf-8", newline="\n")

        self.spec_md = self.alpha_dir / "docs" / "spec.md"
        self.spec_md.write_text("# Durable Spec\n\nLives in main repo after worktree cleanup.\n", encoding="utf-8", newline="\n")
        self.diagram_png = self.alpha_dir / "docs" / "diagram.png"
        self.diagram_png.write_bytes(MINIMAL_PNG_BYTES)
        self.report_pdf = self.alpha_dir / "docs" / "report.pdf"
        self.report_pdf.write_bytes(MINIMAL_PDF_BYTES)
        self.alpha_env = self.alpha_dir / ".env"
        self.alpha_env.write_text("SECRET=never-expose\n", encoding="utf-8", newline="\n")
        self.alpha_secret_md = self.alpha_dir / "docs" / "credentials.md"
        self.alpha_secret_md.write_text("# Creds\n", encoding="utf-8", newline="\n")
        self.beta_md = self.beta_dir / "docs" / "beta-spec.md"
        self.beta_md.write_text("# Beta Only\n", encoding="utf-8", newline="\n")
        self.outside_md = self.outside_dir / "secret-outside.md"
        self.outside_md.write_text("# Outside\n", encoding="utf-8", newline="\n")

        # Create 46 sessions so session 1 is strictly OUTSIDE MAX_SESSIONS_TO_SCAN (40).
        self.old_sid = _write_harness_session(
            self.runs_dir,
            "old-sess-001",
            project_id=self.proj_a_id,
            cwd=self.alpha_dir,
            updated_at="2026-11-01T00:00:00Z",
            label="Old Favorited Session",
            items=[
                {"kind": "user", "timestamp": "2026-11-01T00:00:00Z", "text": "Build an HTML architecture report"},
                {
                    "kind": "assistant",
                    "timestamp": "2026-11-01T00:00:01Z",
                    "text": (
                        "```html mockup\n"
                        "<div><h2>Forty Five Shifts Ago</h2><p>Durable HTML preview content.</p></div>\n"
                        "```\n\n"
                        f"See [Durable Spec]({self.spec_md.as_uri()}) and ![Diagram]({self.diagram_png.as_uri()}) "
                        f"and [Report PDF]({self.report_pdf.as_uri()}).\n"
                    ),
                },
            ],
        )
        for idx in range(2, 47):
            day = min(28, 1 + (idx // 2))
            hour = idx % 24
            _write_harness_session(
                self.runs_dir,
                f"newer-sess-{idx:03d}",
                project_id=self.proj_a_id,
                cwd=self.alpha_dir,
                updated_at=f"2026-12-{day:02d}T{hour:02d}:00:00Z",
                items=[
                    {"kind": "user", "timestamp": f"2026-12-{day:02d}T{hour:02d}:00:00Z", "text": f"Create report {idx}"},
                    {
                        "kind": "assistant",
                        "timestamp": f"2026-12-{day:02d}T{hour:02d}:00:05Z",
                        "text": f"```html mockup\n<div><h3>Newer Report {idx}</h3><p>Recent item.</p></div>\n```\n",
                    },
                ],
            )

        _visual_inbox.clear_inbox_cache()
        cache = getattr(_server, "_ALL_RUNS_DIRS_CACHE", None)
        if isinstance(cache, dict):
            cache["key"] = None
            cache["ts"] = 0.0
        self._start_server()
        self.human_hdrs = {
            _server.HUMAN_SESSION_HEADER: _server.get_human_session_token(),
            "Content-Type": "application/json",
        }

    def tearDown(self) -> None:
        self._stop_server()
        _visual_inbox.clear_inbox_cache()
        for obj, attr, orig in reversed(self._orig_patches):
            setattr(obj, attr, orig)
        for k, orig in self._orig_env.items():
            if orig is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = orig
        self._tmpdir.cleanup()

    def _patch(self, obj: object, attr: str, value: object) -> None:
        self._orig_patches.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, value)

    def _patch_env(self, key: str, value: str) -> None:
        if key not in self._orig_env:
            self._orig_env[key] = os.environ.get(key)
        os.environ[key] = value

    def _api(self, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers=headers if headers is not None else self.human_hdrs,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_snapshot_cap_and_utf8_truncation(self) -> None:
        big_html = "<div>" + ("é" * 200_000) + "</div>"
        rec, created = _visual_inbox.save_artifact({
            "artifact_key": "cap_test_01",
            "title": "Oversized HTML",
            "type": "html",
            "project_id": self.proj_a_id,
            "preview_html": big_html,
            "content": "Z" * 100_000,
        })
        self.assertTrue(created)
        self.assertTrue(rec.get("snapshot_truncated"))
        total_bytes = sum(
            len(str(rec.get(k) or "").encode("utf-8"))
            for k in ("preview_html", "markdown", "content", "body")
        )
        self.assertLessEqual(total_bytes, _visual_inbox.MAX_SAVED_SNAPSHOT_BYTES)
        # Valid UTF-8 round-trip
        rec["preview_html"].encode("utf-8").decode("utf-8")

    def test_over_40_sessions_snapshot_and_legacy_rehydration(self) -> None:
        # Confirm old session IS outside the 40-session inbox window.
        st_all, all_res = self._api("GET", "/api/inbox/outputs?kind=all&include_all=1&limit=200")
        self.assertEqual(st_all, 200)
        in_window_threads = {it["thread_id"] for it in all_res["items"]}
        self.assertNotIn(self.old_sid, in_window_threads, "fixture must push old_sid past 40-session scan")

        # Extract the exact artifact keys from the old session directly.
        enc_old = urllib.parse.quote(self.old_sid, safe="")
        st_old, old_arts = self._api("GET", f"/api/sessions/{enc_old}/artifacts?include_prior=1")
        self.assertEqual(st_old, 200)
        html_art = next(a for a in old_arts["artifacts"] if a["type"] == "html")
        md_art = next(a for a in old_arts["artifacts"] if a["type"] == "markdown")
        img_art = next(a for a in old_arts["artifacts"] if a["type"] == "image")
        pdf_art = next(a for a in old_arts["artifacts"] if a["type"] == "pdf")

        # 1. Save HTML WITHOUT sending preview_html -> server auto-extracts & persists snapshot!
        st_save, save_res = self._api("POST", "/api/artifacts/saved", {
            "artifact_key": html_art["artifact_key"],
            "title": html_art["title"],
            "type": "html",
            "session_id": self.old_sid,
            "project_id": self.proj_a_id,
        })
        self.assertEqual(st_save, 200, save_res)
        self.assertIn("Durable HTML preview content.", save_res["artifact"].get("preview_html", ""))
        disk = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertIn("Durable HTML preview content.", disk["saved_artifacts"][html_art["artifact_key"]]["preview_html"])

        # 2. Write LEGACY snapshot-less saved entries directly to disk for md/img/pdf!
        for art in (md_art, img_art, pdf_art):
            disk["saved_artifacts"][art["artifact_key"]] = {
                "artifact_key": art["artifact_key"],
                "title": art["title"],
                "type": art["type"],
                "session_id": self.old_sid,
                "project_id": self.proj_a_id,
                "path": "",
                "meta": {},
                "saved_at": "2026-11-01T00:05:00Z",
            }
        self.state_file.write_text(json.dumps(disk, indent=2) + "\n", encoding="utf-8", newline="\n")
        _visual_inbox.clear_inbox_cache()

        # 3. GET /api/artifacts/saved serves full previews for ALL 4 past-40-session favorites.
        st_ls, ls_res = self._api("GET", f"/api/artifacts/saved?project_id={self.proj_a_id}")
        self.assertEqual(st_ls, 200)
        by_key = {it["artifact_key"]: it for it in ls_res["saved"]}
        self.assertIn("Durable HTML preview content.", by_key[html_art["artifact_key"]]["preview_html"])
        self.assertIn("Lives in main repo after worktree cleanup.", by_key[md_art["artifact_key"]]["markdown"])
        self.assertTrue(by_key[img_art["artifact_key"]]["preview_url"].startswith("/api/local-image?"))
        self.assertTrue(by_key[pdf_art["artifact_key"]]["preview_url"].startswith("/api/local-pdf?"))

        # 4. GET /api/inbox/outputs?kind=saved&status=unread returns ALL 4 (unread filter bypassed!)
        st_inb_saved, inb_saved = self._api("GET", f"/api/inbox/outputs?kind=saved&status=unread&project_id={self.proj_a_id}")
        self.assertEqual(st_inb_saved, 200)
        self.assertEqual(inb_saved["favorites_count"], 4)
        saved_keys = {it["id"] for it in inb_saved["items"]}
        for art in (html_art, md_art, img_art, pdf_art):
            self.assertIn(art["artifact_key"], saved_keys)

    def test_worktree_path_extraction_fallback_and_security(self) -> None:
        wt_sibling_spec = str(self.alpha_wt_dir / "docs" / "spec.md")
        claude_wt_spec = str(self.alpha_claude_wt / "docs" / "spec.md")

        # 1. Extract normalized POSIX repo_rel_path across worktree conventions
        self.assertEqual(
            _artifacts_lineage.extract_repo_rel_path(wt_sibling_spec, project_root=str(self.alpha_dir)),
            "docs/spec.md",
        )
        self.assertEqual(
            _artifacts_lineage.extract_repo_rel_path(claude_wt_spec, project_root=str(self.alpha_dir)),
            "docs/spec.md",
        )
        self.assertEqual(
            _artifacts_lineage.extract_repo_rel_path(
                str(self.alpha_dir / ".worktrees" / "tmp-wt" / "docs" / "spec.md"),
                project_root=str(self.alpha_dir),
            ),
            "docs/spec.md",
        )
        self.assertEqual(
            _artifacts_lineage.extract_repo_rel_path("C:/code/myrepo-wt/branch-x/docs/spec.md"),
            "docs/spec.md",
        )
        # Reject traversal & NUL
        self.assertEqual(_artifacts_lineage.extract_repo_rel_path("C:/code/myrepo-wt/branch/../.env"), "")
        self.assertEqual(_artifacts_lineage.extract_repo_rel_path("docs/../../etc/passwd"), "")

        # 2. Deleted sibling worktree falls back cleanly to main root_cwd
        res_sibling = _artifacts_lineage.resolve_saved_artifact_path(
            wt_sibling_spec,
            project_id=self.proj_a_id,
            srv=_server,
        )
        self.assertTrue(res_sibling["exists"])
        self.assertTrue(res_sibling["path_fallback_used"])
        self.assertEqual(res_sibling["repo_rel_path"], "docs/spec.md")
        self.assertEqual(os.path.normcase(res_sibling["resolved_file_path"]), os.path.normcase(os.path.realpath(self.spec_md)))

        # 3. Deleted .claude/worktrees/wt1 falls back cleanly to main root_cwd
        res_claude = _artifacts_lineage.resolve_saved_artifact_path(
            claude_wt_spec,
            project_id=self.proj_a_id,
            srv=_server,
        )
        self.assertTrue(res_claude["exists"])
        self.assertTrue(res_claude["path_fallback_used"])
        self.assertEqual(os.path.normcase(res_claude["resolved_file_path"]), os.path.normcase(os.path.realpath(self.spec_md)))

        # 4. Existing file uses original path (path_fallback_used=False)
        res_orig = _artifacts_lineage.resolve_saved_artifact_path(
            str(self.spec_md),
            project_id=self.proj_a_id,
            srv=_server,
        )
        self.assertTrue(res_orig["exists"])
        self.assertFalse(res_orig["path_fallback_used"])

        # 5. End-to-end API: legacy saved record pointing at deleted worktree resolves & hydrates markdown
        disk = {"version": 1, "reviewed": {}, "saved_artifacts": {
            "wt_fallback_md": {
                "artifact_key": "wt_fallback_md",
                "title": "Worktree Spec",
                "type": "markdown",
                "session_id": "",
                "project_id": self.proj_a_id,
                "path": wt_sibling_spec,
                "file_path": wt_sibling_spec,
                "repo_rel_path": "docs/spec.md",
                "meta": {},
                "saved_at": "2026-12-01T00:00:00Z",
            }
        }}
        self.state_file.write_text(json.dumps(disk, indent=2) + "\n", encoding="utf-8", newline="\n")
        st_api, api_res = self._api("GET", f"/api/artifacts/saved?project_id={self.proj_a_id}")
        self.assertEqual(st_api, 200)
        entry = api_res["saved"][0]
        self.assertTrue(entry["path_fallback_used"])
        self.assertEqual(os.path.normcase(entry["resolved_file_path"]), os.path.normcase(os.path.realpath(self.spec_md)))
        self.assertIn("Lives in main repo after worktree cleanup.", entry.get("markdown", ""))

        # 6. SECURITY: Reject .. traversal, %2e%2e, sensitive files, cross-project escape, symlink escape
        for bad_fp, bad_rel in (
            (str(self.alpha_wt_dir / ".." / ".." / "outside" / "secret-outside.md"), ""),
            (wt_sibling_spec, "../outside/secret-outside.md"),
            (wt_sibling_spec, "%2e%2e/outside/secret-outside.md"),
            (str(self.alpha_wt_dir / ".env"), ".env"),
            (str(self.alpha_wt_dir / "docs" / "credentials.md"), "docs/credentials.md"),
            (str(self.beta_md), ""),
            (str(self.root / "proj-beta-wt" / "branch" / "docs" / "beta-spec.md"), ""),
        ):
            bad_res = _artifacts_lineage.resolve_saved_artifact_path(
                bad_fp,
                repo_rel_path=bad_rel,
                project_id=self.proj_a_id,
                srv=_server,
            )
            self.assertFalse(bad_res["exists"], f"SECURITY FAIL: allowed {bad_fp!r} / {bad_rel!r}: {bad_res}")
            self.assertEqual(bad_res["resolved_file_path"], "")

        # Deterministic symlink-escape simulation (works on Windows without Developer Mode!)
        orig_realpath = os.path.realpath

        def fake_realpath(p: str) -> str:
            if str(p).replace("\\", "/").endswith("docs/escape-link.md"):
                return orig_realpath(self.outside_md)
            return orig_realpath(p)

        escape_path = str(self.alpha_wt_dir / "docs" / "escape-link.md")
        with mock.patch("os.path.realpath", side_effect=fake_realpath):
            sym_res = _artifacts_lineage.resolve_saved_artifact_path(
                escape_path,
                repo_rel_path="docs/escape-link.md",
                project_id=self.proj_a_id,
                srv=_server,
            )
        self.assertFalse(sym_res["exists"], "symlink escape outside root_cwd MUST be rejected")
        self.assertEqual(sym_res["resolved_file_path"], "")

    def test_thread_id_fencing_strict_rehydrate_and_hardening(self) -> None:
        # Create one Beta session and one unassigned (empty project_id) session.
        beta_sid = _write_harness_session(
            self.runs_dir,
            "beta-sess-sec",
            project_id=self.proj_b_id,
            cwd=self.beta_dir,
            updated_at="2026-12-20T01:00:00Z",
            label="Beta Secret Thread",
            items=[{
                "kind": "assistant",
                "timestamp": "2026-12-20T01:00:01Z",
                "text": "```html mockup\n<div><p>Beta secret preview</p></div>\n```\n",
            }],
        )
        unassigned_sid = _write_harness_session(
            self.runs_dir,
            "unassigned-sess-sec",
            project_id="",
            cwd=self.outside_dir,
            updated_at="2026-12-20T02:00:00Z",
            label="Unassigned Secret Thread",
            items=[{
                "kind": "assistant",
                "timestamp": "2026-12-20T02:00:01Z",
                "text": "```html mockup\n<div><p>Unassigned secret preview</p></div>\n```\n",
            }],
        )
        # Prior shift with empty project_id linked from an Alpha shift.
        alpha_shift_sid = _write_harness_session(
            self.runs_dir,
            "alpha-shift-sec",
            project_id=self.proj_a_id,
            cwd=self.alpha_dir,
            updated_at="2026-12-20T03:00:00Z",
            label="Alpha Shift Thread",
            items=[{
                "kind": "assistant",
                "timestamp": "2026-12-20T03:00:01Z",
                "text": "```html mockup\n<div><p>Alpha own preview</p></div>\n```\n",
            }],
        )
        alpha_meta_path = self.runs_dir / "alpha-shift-sec.meta.json"
        alpha_meta = json.loads(alpha_meta_path.read_text(encoding="utf-8"))
        alpha_meta["prior_session_ids"] = [unassigned_sid]
        alpha_meta_path.write_text(json.dumps(alpha_meta, indent=2) + "\n", encoding="utf-8", newline="\n")

        tok_a = _server._issue_thread_token("harness:alpha-agent", project_id=self.proj_a_id, tier="alpha")
        alpha_hdrs = {
            "Authorization": f"Bearer {tok_a}",
            "Content-Type": "application/json",
        }

        # 1. Scoped agent cannot bypass project fence via thread_id with empty session_id.
        st_tid, res_tid = self._api(
            "POST",
            "/api/artifacts/saved",
            body={
                "artifact_key": "bypass_via_thread_id",
                "title": "Bypass attempt",
                "type": "html",
                "session_id": "",
                "thread_id": beta_sid,
                "project_id": self.proj_a_id,
            },
            headers=alpha_hdrs,
        )
        self.assertEqual(st_tid, 403)
        self.assertEqual(res_tid.get("error"), "cross_project_denied")

        # 2. Scoped agent sending unassigned session_id fails closed with 403.
        st_ua, res_ua = self._api(
            "POST",
            "/api/artifacts/saved",
            body={
                "artifact_key": "unassigned_session_attempt",
                "title": "Unassigned attempt",
                "type": "html",
                "session_id": unassigned_sid,
                "project_id": self.proj_a_id,
            },
            headers=alpha_hdrs,
        )
        self.assertEqual(st_ua, 403)
        self.assertEqual(res_ua.get("error"), "cross_project_denied")

        # 2b. Missing/unresolved session_id also fails closed with 403 for scoped agent.
        st_ms, res_ms = self._api(
            "POST",
            "/api/artifacts/saved",
            body={
                "artifact_key": "missing_session_attempt",
                "title": "Missing attempt",
                "type": "html",
                "session_id": "harness:does-not-exist-xyz",
                "project_id": self.proj_a_id,
            },
            headers=alpha_hdrs,
        )
        self.assertEqual(st_ms, 403)
        self.assertEqual(res_ms.get("error"), "cross_project_denied")

        # 3. Mismatched session_id and thread_id returns 400.
        st_mm, res_mm = self._api(
            "POST",
            "/api/artifacts/saved",
            body={
                "artifact_key": "mismatch_ids",
                "title": "Mismatch attempt",
                "type": "html",
                "session_id": alpha_shift_sid,
                "thread_id": beta_sid,
                "project_id": self.proj_a_id,
            },
            headers=alpha_hdrs,
        )
        self.assertEqual(st_mm, 400)
        self.assertEqual(res_mm.get("error"), "session_id and thread_id mismatch")

        # 4. Valid scoped save unifies thread_id and ignores untrusted body.project_root.
        st_ok, res_ok = self._api(
            "POST",
            "/api/artifacts/saved",
            body={
                "artifact_key": "alpha_root_pin",
                "title": "Pinned Root",
                "type": "html",
                "session_id": "",
                "thread_id": alpha_shift_sid,
                "project_id": self.proj_a_id,
                "project_root": str(self.outside_dir),
                "preview_html": "<div>Ok</div>",
            },
            headers=alpha_hdrs,
        )
        self.assertEqual(st_ok, 200)
        art = res_ok["artifact"]
        self.assertEqual(art["session_id"], alpha_shift_sid)
        self.assertEqual(art["thread_id"], alpha_shift_sid)
        self.assertEqual(os.path.normcase(art["project_root"]), os.path.normcase(str(self.alpha_dir)))
        self.assertNotEqual(os.path.normcase(art["project_root"]), os.path.normcase(str(self.outside_dir)))

        # 5. strict_project_fence skips unassigned prior shifts and blocks unassigned GET rehydration.
        strict_arts, _ = _artifacts_lineage._load_lineage_artifacts_for_rehydrate(
            alpha_shift_sid,
            self.proj_a_id,
            _server,
            {},
            strict_project_fence=True,
        )
        strict_blobs = " ".join(str(a.get("html_content") or "") for a in strict_arts)
        self.assertIn("Alpha own preview", strict_blobs)
        self.assertNotIn("Unassigned secret preview", strict_blobs)

        disk = {"version": 1, "reviewed": {}, "saved_artifacts": {
            "legacy_unassigned_rec": {
                "artifact_key": "legacy_unassigned_rec",
                "title": "Legacy Unassigned",
                "type": "html",
                "session_id": unassigned_sid,
                "project_id": self.proj_a_id,
                "meta": {},
                "saved_at": "2026-12-20T04:00:00Z",
            }
        }}
        self.state_file.write_text(json.dumps(disk, indent=2) + "\n", encoding="utf-8", newline="\n")
        st_get, res_get = self._api("GET", f"/api/artifacts/saved?project_id={self.proj_a_id}", headers=alpha_hdrs)
        self.assertEqual(st_get, 200)
        rec = res_get["saved"][0]
        self.assertNotIn("Unassigned secret preview", str(rec.get("preview_html") or ""))
        self.assertEqual(str(rec.get("thread_title") or ""), "")

        # 6. Reject "/\\evil.com" across Python and both JS URL sanitizers.
        self.assertEqual(_visual_inbox._sanitize_saved_url("/\\evil.com"), "")
        self.assertEqual(_visual_inbox._sanitize_saved_url("//evil.com"), "")
        self.assertEqual(_visual_inbox._sanitize_saved_url("/api/local-image?path=x"), "/api/local-image?path=x")
        node_url_res = _run_node(
            f"""
            const fs = require('fs');
            const vm = require('vm');
            const savedMod = require({json.dumps(str(SAVED_JS))});
            const normBad = savedMod.buildSavePayload({{
              artifact_key: 'bad_url',
              title: 'Bad',
              type: 'image',
              preview_url: '/\\\\evil.com',
              url: '/\\\\evil.com',
            }});
            const normBadDouble = savedMod.buildSavePayload({{
              artifact_key: 'bad_url_2',
              title: 'Bad2',
              type: 'image',
              preview_url: '//evil.com',
            }});
            const normGood = savedMod.buildSavePayload({{
              artifact_key: 'good_url',
              title: 'Good',
              type: 'image',
              preview_url: '/api/local-image?path=ok',
            }});
            const inboxSrc = fs.readFileSync({json.dumps(str(INBOX_JS))}, 'utf8');
            const m = inboxSrc.match(/function sanitizeUrl\\([\\s\\S]*?\\n  \\}}/);
            if (!m) throw new Error('sanitizeUrl not found');
            const sandbox = {{}};
            vm.runInNewContext(m[0], sandbox);
            console.log(JSON.stringify({{
              savedBad: normBad.preview_url || '',
              savedBadDouble: normBadDouble.preview_url || '',
              savedGood: normGood.preview_url || '',
              inboxBadBackslash: sandbox.sanitizeUrl('/\\\\evil.com', true),
              inboxBadDoubleSlash: sandbox.sanitizeUrl('//evil.com', true),
              inboxGood: sandbox.sanitizeUrl('/api/local-image?path=ok', true),
            }}));
            """
        )
        self.assertEqual(node_url_res["savedBad"], "")
        self.assertEqual(node_url_res["savedBadDouble"], "")
        self.assertEqual(node_url_res["savedGood"], "/api/local-image?path=ok")
        self.assertEqual(node_url_res["inboxBadBackslash"], "")
        self.assertEqual(node_url_res["inboxBadDoubleSlash"], "")
        self.assertEqual(node_url_res["inboxGood"], "/api/local-image?path=ok")

        # 7. list_inbox_outputs(kind="saved", summary_only=True) skips rehydration.
        with mock.patch.object(_visual_inbox, "list_saved_artifacts", wraps=_visual_inbox.list_saved_artifacts) as spy_ls:
            summary_res = _visual_inbox.list_inbox_outputs(
                _server,
                project_id=self.proj_a_id,
                kind="saved",
                summary_only=True,
            )
            self.assertEqual(summary_res["items"], [])
            self.assertTrue(spy_ls.called)
            self.assertFalse(spy_ls.call_args.kwargs.get("rehydrate"))


if __name__ == "__main__":
    unittest.main()
