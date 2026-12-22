"""Hermetic verification suite for wp-dop.2: Visual Output Inbox & Peek Strip.

Covers:
1. Static hygiene (UTF-8 no BOM, LF line endings), ``node --check`` across
   ``packages/wolfeden/js/visual-inbox.js`` and inline ``<script>`` blocks in
   ``packages/wolfeden/index.html``, and pure Node.js helper unit tests.
2. Hermetic backend unit & ephemeral HTTP API tests covering all 4 deliverable
   kinds (HTML/SVG, image, PDF, Markdown), newest-first sorting, workspace path
   fencing, sensitive-file rejection, filters, ``/api/local-pdf`` security,
   atomic review-state persistence inside the test sandbox, and mtime cache hits.
3. Hermetic Chromium Playwright E2E tests in both Dark and Light themes:
   Threads sidebar peek strip, nav unread pill, Inbox filter pills, sandboxed
   HTML iframe (no ``allow-same-origin``), image lightbox + Escape, PDF iframe,
   Markdown preview, live theme sync, Mark Unread/Reviewed + reload persistence,
   WCAG AA (>= 4.5:1) contrast checks, Jump to Thread, and Mark all read.
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox, is_under_live_home_state

install_test_sandbox()

import projects as _projects  # noqa: E402
import server as _server  # noqa: E402
import visual_inbox as _visual_inbox  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_EVALUATE,
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

INDEX_HTML = WOLFEDEN_DIR / "index.html"
VISUAL_INBOX_PY = WOLFEDEN_DIR / "visual_inbox.py"
VISUAL_INBOX_JS = WOLFEDEN_DIR / "js" / "visual-inbox.js"
SERVER_PY = WOLFEDEN_DIR / "server.py"
NODE_AVAILABLE = shutil.which("node") is not None

PNG_1X1_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)
MINIMAL_PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

CONTRAST_CHECK_JS = """(selectors) => {
  const parseRgba = (s) => {
    if (!s || s === 'transparent') return [0, 0, 0, 0];
    const m = s.match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
    if (!m) return null;
    return [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]];
  };
  const blend = (fg, bg) => {
    const a = fg[3];
    return [fg[0] * a + bg[0] * (1 - a), fg[1] * a + bg[1] * (1 - a), fg[2] * a + bg[2] * (1 - a), 1];
  };
  const isLight = document.documentElement.getAttribute('data-theme') === 'light';
  const baseBg = isLight ? [244, 238, 227, 1] : [22, 19, 17, 1];
  const effectiveBg = (el) => {
    const chain = [];
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const cs = getComputedStyle(cur);
      const c = parseRgba(cs.backgroundColor);
      if (c && c[3] > 0) chain.push(c);
      cur = cur.parentElement;
    }
    let bg = baseBg;
    for (let i = chain.length - 1; i >= 0; i--) bg = blend(chain[i], bg);
    return bg;
  };
  const lum = (rgb) => {
    const [r, g, b] = rgb.slice(0, 3).map(v => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const ratio = (c1, c2) => {
    const l1 = lum(c1), l2 = lum(c2);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const out = {};
  for (const sel of selectors) {
    const el = document.querySelector(sel);
    if (!el) continue;
    const cs = getComputedStyle(el);
    const fg = parseRgba(cs.color);
    if (!fg) continue;
    const bg = effectiveBg(el);
    const effFg = fg[3] < 1 ? blend(fg, bg) : fg;
    out[sel] = +ratio(effFg, bg).toFixed(2);
  }
  return out;
}"""


def _extract_inline_scripts(html_text: str) -> str:
    blocks = [
        m.group(1)
        for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html_text, re.S)
    ]
    return "\n;\n".join(blocks)


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return exc.code, payload


def _http_bytes(url: str) -> tuple[int, str, bytes]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read()


class _VisualInboxHermeticMixin(_HermeticE2EServerMixin):
    """Extends ``_HermeticE2EServerMixin`` with two workspace projects and seeded deliverables."""

    def _seed_visual_inbox_fixtures(self):
        # Keep workspace and outside directories separate from self.root because
        # WOLFEDEN_CONFIG_PATH.parent (self.root) is automatically an allowed root.
        self._ws_tmp = tempfile.TemporaryDirectory(prefix="wolfeden-inbox-ws-", ignore_cleanup_errors=True)
        self._out_tmp = tempfile.TemporaryDirectory(prefix="wolfeden-inbox-out-", ignore_cleanup_errors=True)
        self.ws_root = pathlib.Path(self._ws_tmp.name).resolve()
        self.outside_dir = pathlib.Path(self._out_tmp.name).resolve()

        self.alpha_dir = self.ws_root / "alpha"
        self.beta_dir = self.ws_root / "beta"
        self.alpha_dir.mkdir(parents=True, exist_ok=True)
        self.beta_dir.mkdir(parents=True, exist_ok=True)

        # Real deliverables inside ws/alpha + sensitive .env that must be denied.
        self.diagram_png = self.alpha_dir / "diagram.png"
        self.diagram_png.write_bytes(PNG_1X1_BYTES)

        self.brief_pdf = self.alpha_dir / "brief.pdf"
        self.brief_pdf.write_bytes(MINIMAL_PDF_BYTES)

        self.arch_md = self.alpha_dir / "architecture.md"
        self.arch_md.write_text(
            "# Visual Inbox Spec\n\nConcise architecture overview for review.\n",
            encoding="utf-8",
            newline="\n",
        )

        self.env_file = self.alpha_dir / ".env"
        self.env_file.write_text("SECRET_KEY=super-secret-value\n", encoding="utf-8", newline="\n")

        # Out-of-workspace files that must always be rejected.
        self.outside_md = self.outside_dir / "secret-outside.md"
        self.outside_md.write_text("# Outside Secret\n\nMust never leak.\n", encoding="utf-8", newline="\n")

        self.outside_pdf = self.outside_dir / "outside.pdf"
        self.outside_pdf.write_bytes(MINIMAL_PDF_BYTES)

        # Register two projects via projects.create_project against the isolated store.
        self.proj_a, _ = _projects.create_project(
            {"name": "Alpha Project", "slug": "alpha-proj", "root_cwd": str(self.alpha_dir), "cwd": str(self.alpha_dir)},
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.proj_b, _ = _projects.create_project(
            {"name": "Beta Project", "slug": "beta-proj", "root_cwd": str(self.beta_dir), "cwd": str(self.beta_dir)},
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.proj_a_id = self.proj_a["id"]
        self.proj_b_id = self.proj_b["id"]

        # Remove the default smoke run so counts reflect only our seeded visual inbox runs.
        for smoke_file in (
            self.runs_dir / "smoke-beta-1.meta.json",
            self.runs_dir / "smoke-beta-1.events.jsonl",
        ):
            smoke_file.unlink(missing_ok=True)

        # Traversal URI built cleanly without resolving away the ".." segments.
        traversal_uri = self.alpha_dir.as_uri() + "/../../outside.md"

        run1_text = "\n\n".join(
            [
                "Here are the visual deliverables for Alpha:",
                "```html\n<section><h2>Q4 Latency Report</h2><p>P99 dropped 42%.</p></section>\n```",
                '```svg\n<svg width="120" height="40"><title>Throughput Sparkline</title><rect width="120" height="40"/></svg>\n```',
                f"![System Diagram]({self.diagram_png.as_uri()})",
                f"[Executive Brief]({self.brief_pdf.as_uri()})",
                f"[Architecture Spec]({self.arch_md.as_uri()})",
                f"[Env]({self.env_file.as_uri()})",
                f"[Traversal]({traversal_uri})",
                f"[Outside]({self.outside_md.as_uri()})",
                f"[OutsidePDF]({self.outside_pdf.as_uri()})",
            ]
        )

        self.run1_id = "inbox-alpha-run-1"
        self._write_json(
            self.runs_dir / f"{self.run1_id}.meta.json",
            {
                "session_id": self.run1_id,
                "agent_title": "Alpha Visual Run",
                "role": "alpha",
                "status": "done",
                "model": "claude-sonnet-5-5",
                "cwd": str(self.alpha_dir),
                "started_at": "2026-12-20T22:45:00Z",
                "ended_at": "2026-12-20T22:50:00Z",
            },
        )
        self._write_jsonl(
            self.runs_dir / f"{self.run1_id}.events.jsonl",
            [
                {"type": "system", "subtype": "init", "session_id": self.run1_id},
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T22:50:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": run1_text}],
                    },
                },
                {"type": "result", "subtype": "success"},
            ],
        )

        self.run2_id = "inbox-beta-run-2"
        run2_text = "```html\n<div><h2>Beta Release Summary</h2><p>All beta checks green.</p></div>\n```"
        self._write_json(
            self.runs_dir / f"{self.run2_id}.meta.json",
            {
                "session_id": self.run2_id,
                "agent_title": "Beta Release Run",
                "role": "beta",
                "status": "done",
                "model": "claude-sonnet-5-5",
                "cwd": str(self.beta_dir),
                "started_at": "2026-12-20T22:05:00Z",
                "ended_at": "2026-12-20T22:10:00Z",
            },
        )
        self._write_jsonl(
            self.runs_dir / f"{self.run2_id}.events.jsonl",
            [
                {"type": "system", "subtype": "init", "session_id": self.run2_id},
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T22:10:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": run2_text}],
                    },
                },
                {"type": "result", "subtype": "success"},
            ],
        )

    def _reset_inbox_caches_and_state(self):
        if getattr(self, "inbox_state_path", None) is not None:
            pathlib.Path(self.inbox_state_path).unlink(missing_ok=True)
        _server._invalidate_sessions_cache()
        _visual_inbox.clear_inbox_cache()

    def setUp(self):
        self._setup_hermetic_server()
        self.inbox_state_path = self.root / "visual-inbox-state.json"
        self._patch(_visual_inbox, "DEFAULT_INBOX_STATE_PATH", self.inbox_state_path)
        old_env = os.environ.get("WOLFEPACK_VISUAL_INBOX_STATE_FILE")

        def _restore_inbox_env():
            if old_env is None:
                os.environ.pop("WOLFEPACK_VISUAL_INBOX_STATE_FILE", None)
            else:
                os.environ["WOLFEPACK_VISUAL_INBOX_STATE_FILE"] = old_env

        self._stack.callback(_restore_inbox_env)
        os.environ["WOLFEPACK_VISUAL_INBOX_STATE_FILE"] = str(self.inbox_state_path)

        self._seed_visual_inbox_fixtures()
        self.addCleanup(self._out_tmp.cleanup)
        self.addCleanup(self._ws_tmp.cleanup)
        self._reset_inbox_caches_and_state()

    def tearDown(self):
        for pid in (getattr(self, "proj_a_id", None), getattr(self, "proj_b_id", None)):
            if not pid:
                continue
            try:
                _projects.delete_project(pid, path=self.projects_path, projects_dir=self.projects_dir)
            except Exception:
                pass
        _server._invalidate_sessions_cache()
        _visual_inbox.clear_inbox_cache()
        super().tearDown()


@unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
class TestVisualInboxJSAndHygiene(unittest.TestCase):
    """Static hygiene, syntax validation, and pure Node.js helper unit tests."""

    def test_utf8_no_bom_lf_and_node_check(self):
        for path in (VISUAL_INBOX_PY, VISUAL_INBOX_JS, INDEX_HTML, SERVER_PY):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

        proc_mod = subprocess.run(
            ["node", "--check", str(VISUAL_INBOX_JS)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(
            proc_mod.returncode,
            0,
            f"node --check failed on {VISUAL_INBOX_JS.name}:\n{proc_mod.stderr}",
        )

        inline_js = _extract_inline_scripts(INDEX_HTML.read_text(encoding="utf-8"))
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", newline="\n", delete=False) as tf:
            tf.write(inline_js)
            tmp_path = pathlib.Path(tf.name)
        try:
            proc_idx = subprocess.run(
                ["node", "--check", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(
                proc_idx.returncode,
                0,
                f"node --check failed on index.html inline scripts:\n{proc_idx.stderr}",
            )
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_visual_inbox_js_pure_helpers(self):
        script = f"""
const assert = require("assert");
const inbox = require({json.dumps(str(VISUAL_INBOX_JS))});

// getKindMeta
assert.strictEqual(inbox.getKindMeta("html").label, "HTML");
assert.strictEqual(inbox.getKindMeta("image").label, "IMG");
assert.strictEqual(inbox.getKindMeta("pdf").label, "PDF");
assert.strictEqual(inbox.getKindMeta("markdown").label, "MD");
assert.strictEqual(inbox.getKindMeta("unknown").label, "HTML");

// formatLocalTimestamp
const ts = inbox.formatLocalTimestamp("2026-12-20T23:15:00Z");
assert.ok(typeof ts === "string" && ts.length > 0, "expected non-empty formatted timestamp");
assert.ok(/dec/i.test(ts), "expected month abbreviation in timestamp: " + ts);
assert.ok(/\\d{{1,2}}:\\d{{2}}/.test(ts), "expected HH:MM in timestamp: " + ts);
assert.strictEqual(inbox.formatLocalTimestamp("not-a-date"), "");
assert.strictEqual(inbox.formatLocalTimestamp(""), "");
assert.strictEqual(inbox.formatLocalTimestamp(null), "");

// buildPeekSummary
const sampleItems = [
  {{ id: "a", kind: "html", title: "Alpha Report", reviewed: true }},
  {{ id: "b", kind: "image", title: "System Diagram", reviewed: false }},
  {{ id: "c", kind: "pdf", title: "Executive Brief", reviewed: false }},
];
const peekUnread = inbox.buildPeekSummary({{
  items: sampleItems,
  unread_count: 2,
  latest_unread: {{ id: "b", kind: "image", title: "System Diagram" }},
}});
assert.deepStrictEqual(peekUnread, {{ count: 2, title: "System Diagram", kind: "image", itemId: "b" }});

const peekFallback = inbox.buildPeekSummary({{ items: sampleItems }});
assert.deepStrictEqual(peekFallback, {{ count: 2, title: "System Diagram", kind: "image", itemId: "b" }});

const peekEmpty = inbox.buildPeekSummary({{
  items: [{{ id: "a", kind: "html", title: "Alpha Report", reviewed: true }}],
  unread_count: 0,
}});
assert.deepStrictEqual(peekEmpty, {{ count: 0, title: "", kind: "", itemId: "" }});

// filterInboxItems
const filterPool = [
  {{ id: "1", kind: "html", title: "Q4 Latency Report", project_id: "projA", reviewed: false, thread_title: "Alpha Run" }},
  {{ id: "2", kind: "image", title: "System Diagram", project_id: "projA", reviewed: true, thread_title: "Alpha Run" }},
  {{ id: "3", kind: "pdf", title: "Executive Brief", project_id: "projB", reviewed: false, thread_title: "Beta Run" }},
  {{ id: "4", kind: "markdown", title: "Visual Inbox Spec", project_id: "projA", reviewed: false, file_name: "architecture.md" }},
];
assert.deepStrictEqual(inbox.filterInboxItems(filterPool, {{ kind: "image" }}).map(x => x.id), ["2"]);
assert.deepStrictEqual(inbox.filterInboxItems(filterPool, {{ unreadOnly: true }}).map(x => x.id), ["1", "3", "4"]);
assert.deepStrictEqual(inbox.filterInboxItems(filterPool, {{ projectId: "projB" }}).map(x => x.id), ["3"]);
assert.deepStrictEqual(inbox.filterInboxItems(filterPool, {{ search: "latency" }}).map(x => x.id), ["1"]);
assert.deepStrictEqual(
  inbox.filterInboxItems(filterPool, {{ kind: "markdown", unreadOnly: true, projectId: "projA", search: "arch" }}).map(x => x.id),
  ["4"]
);

// escapeHtml
assert.strictEqual(inbox.escapeHtml("<script>&\\\"'"), "&lt;script&gt;&amp;&quot;&#39;");

// formatCuratedBadge
assert.strictEqual(inbox.formatCuratedBadge(false, 0), "Curated");
assert.strictEqual(inbox.formatCuratedBadge(false, 5), "Curated \u00b7 5 hidden");
assert.strictEqual(inbox.formatCuratedBadge(true, 0), "All cards");
assert.strictEqual(inbox.formatCuratedBadge(true, 5), "All cards \u00b7 +5 status");
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, f"visual-inbox.js helper test failed:\n{proc.stderr}\n{proc.stdout}")


class TestVisualInboxCuratedFilter(unittest.TestCase):
    """Pure hermetic unit tests for wp-e3l.19 curated inbox filter heuristics and title probes."""

    TS = "2026-12-21T01:00:00Z"

    def _extract_single(
        self,
        assistant_text: str,
        prev_user: dict | None = None,
        *,
        thread_id: str = "harness:curated-unit",
    ) -> dict:
        items: list[dict] = []
        if prev_user is not None:
            items.append(prev_user)
        items.append({"kind": "assistant", "text": assistant_text, "timestamp": self.TS})
        extracted = _visual_inbox._extract_deliverables_from_items(items, thread_id, "", self.TS, _server)
        self.assertEqual(len(extracted), 1, f"expected 1 extracted card, got {len(extracted)}: {extracted}")
        return extracted[0]

    def test_explicit_opt_in_and_opt_out_markers(self):
        auto_user = {
            "kind": "user",
            "sender_type": "beta_callback",
            "explicit_human": False,
            "text": "[Beta Completed] wave finished",
            "timestamp": self.TS,
        }
        human_deliverable_user = {
            "kind": "user",
            "sender_type": "user",
            "explicit_human": True,
            "text": "Show me a detailed architecture comparison mockup",
            "timestamp": self.TS,
        }

        opt_in_cases = [
            ("comment", "html", "<div><h2>Auto Card Comment</h2><p>Automated turn opted in via comment.</p><!-- inbox:include --></div>"),
            ("attr", "html", '<div data-inbox="include"><h2>Auto Card Attr</h2><p>Automated turn opted in via attr.</p></div>'),
            ("info-inbox", "html inbox", "<div><h2>Auto Card Info Inbox</h2><p>Opted in via fence info.</p></div>"),
            ("info-mockup", "html mockup", "<div><h2>Auto Card Info Mockup</h2><p>Opted in via mockup tag.</p></div>"),
            ("info-design", "html design", "<div><h2>Auto Card Info Design</h2><p>Opted in via design tag.</p></div>"),
            ("info-summary", "html summary", "<div><h2>Auto Card Info Summary</h2><p>Opted in via summary tag.</p></div>"),
            ("info-audit", "html audit", "<div><h2>Auto Card Info Audit</h2><p>Opted in via audit tag.</p></div>"),
            ("info-decision", "html decision", "<div><h2>Auto Card Info Decision</h2><p>Opted in via decision tag.</p></div>"),
        ]
        for label, fence_header, body in opt_in_cases:
            with self.subTest(opt_in=label):
                card = self._extract_single(f"```{fence_header}\n{body}\n```", auto_user)
                self.assertTrue(card["curated"], f"opt-in {label} should be curated")
                self.assertEqual(card["filter_reason"], "explicit_include")

        opt_out_cases = [
            ("comment", "html", "<div><h2>Mockup Excluded Comment</h2><p>Human request opted out.</p><!-- inbox:exclude --></div>"),
            ("attr", "html", '<div data-inbox="exclude"><h2>Mockup Excluded Attr</h2><p>Human request opted out.</p></div>'),
            ("info-status", "html status", "<div><h2>Mockup Excluded Status</h2><p>Opted out via status tag.</p></div>"),
            ("info-no-inbox", "html no-inbox", "<div><h2>Mockup Excluded NoInbox</h2><p>Opted out via no-inbox tag.</p></div>"),
            ("info-bead", "html bead", "<div><h2>Mockup Excluded Bead</h2><p>Opted out via bead tag.</p></div>"),
        ]
        for label, fence_header, body in opt_out_cases:
            with self.subTest(opt_out=label):
                card = self._extract_single(f"```{fence_header}\n{body}\n```", human_deliverable_user)
                self.assertFalse(card["curated"], f"opt-out {label} should be excluded")
                self.assertEqual(card["filter_reason"], "explicit_exclude")

        conflict_cases = [
            ("comments", "html", "<div><!-- inbox:include --><!-- inbox:exclude --><p>Opt-out wins over opt-in comment.</p></div>"),
            ("attrs", "html", '<div data-inbox="include"><span data-inbox="exclude">Opt-out wins over opt-in attr.</span></div>'),
            ("info-vs-body", "html inbox", "<div><!-- inbox:exclude --><p>Body exclude wins over info include.</p></div>"),
            ("info-vs-info", "html mockup no-inbox", "<div><h2>Conflict Info Tags</h2><p>no-inbox wins over mockup.</p></div>"),
        ]
        for label, fence_header, body in conflict_cases:
            with self.subTest(conflict=label):
                card = self._extract_single(f"```{fence_header}\n{body}\n```", human_deliverable_user)
                self.assertFalse(card["curated"], f"opt-out must win in {label}")
                self.assertEqual(card["filter_reason"], "explicit_exclude")

    def test_curated_heuristic_excludes_routine_and_beads_includes_deliverables_and_actions(self):
        human_deliverable = {
            "kind": "user",
            "sender_type": "user",
            "explicit_human": True,
            "text": "Give me an explainer mockup and summary for this feature",
            "timestamp": self.TS,
        }
        human_ack = {
            "kind": "user",
            "sender_type": "user",
            "explicit_human": True,
            "text": "ok go ahead",
            "timestamp": self.TS,
        }

        # Bead status cards excluded; design/explainer card exempt and included.
        bead_cases = [
            ("title-filed", "<div><h2>Beads Filed Today</h2><p>Created 3 follow-up items.</p></div>"),
            ("title-closed-epic", "<div><h2>Closed Epic Rollup</h2><p>Completed milestones listed below.</p></div>"),
            (
                "body-3-ids",
                "<div><h2>Worklog Snapshot</h2><p>wp-e3l.1 open, wp-e3l.2 closed, wp-e3l.3 ready for pickup.</p></div>",
            ),
        ]
        for label, body in bead_cases:
            with self.subTest(bead=label):
                card = self._extract_single(f"```html\n{body}\n```", human_deliverable)
                self.assertFalse(card["curated"])
                self.assertEqual(card["filter_reason"], "bead_status")

        bead_explainer = self._extract_single(
            "```html\n<div><h2>Bead Previews Explainer</h2><p>Examples: wp-e3l.1 open, wp-e3l.2 closed, wp-e3l.3 ready.</p></div>\n```",
            human_deliverable,
        )
        self.assertTrue(bead_explainer["curated"])
        self.assertEqual(bead_explainer["filter_reason"], "human_requested")

        # Routine Pulse / Beta / Bridge / scale-up / queue-drained status cards excluded.
        routine_cases = [
            ("pulse-sprint", "<div><h2>Pulse Sprint Checkpoint</h2><p>Window opens in 5 minutes.</p></div>"),
            ("pulse-wind-down", "<div><h2>Pulse Wind-Down Status</h2><p>Committing WIP before lock.</p></div>"),
            ("pulse-lock", "<div><h2>Pulse Lock Drain</h2><p>Draining active turns cleanly.</p></div>"),
            ("beta-wave", "<div><h2>Wave 3 Completed</h2><p>All pups finished green.</p></div>"),
            ("beta-landed", "<div><h2>Beta Landed Summary</h2><p>PR merged cleanly to main.</p></div>"),
            ("queue-drained", "<div><h2>Ready Queue Drained</h2><p>Zero pending tasks remain.</p></div>"),
            ("bridge-ack", "<div><h2>Bridge Ack</h2><p>Memo recorded in target inbox.</p></div>"),
            ("bridge-dispatch", "<div><h2>Bridge Dispatch Sent</h2><p>Lead notified asynchronously.</p></div>"),
            ("scale-up", "<div><h2>Scale-Up Heartbeat</h2><p>Pack running within guardrails.</p></div>"),
            ("trivial-ack", "<div><h2>Task Update</h2><p>Queued and standing by for the next instruction.</p></div>"),
            ("untitled-trivial-ack", "<div><p>Queued and standing by for the next instruction.</p></div>"),
            ("negated-action-ack", "<div><p>Merged cleanly; no action required and standing by.</p></div>"),
        ]
        for label, body in routine_cases:
            with self.subTest(routine=label):
                card = self._extract_single(f"```html\n{body}\n```", human_deliverable)
                self.assertFalse(card["curated"], f"routine card {label} should be excluded")
                self.assertEqual(card["filter_reason"], "routine_status")

        # Automated turns (sender_type, explicit_human=False, and envelope prefixes) excluded.
        untagged_html = (
            "```html\n<div><h2>Worker Output Snapshot</h2>"
            "<p>Detailed narrative paragraph about module observations from the latest pass in the repository.</p>"
            "</div>\n```"
        )
        auto_triggers = [
            ("explicit-false", {"kind": "user", "sender_type": "user", "explicit_human": False, "text": "Run check", "timestamp": self.TS}),
            ("beta_callback", {"kind": "user", "sender_type": "beta_callback", "explicit_human": False, "text": "child finished", "timestamp": self.TS}),
            ("bridge_reply", {"kind": "user", "sender_type": "bridge_reply", "explicit_human": False, "text": "memo reply", "timestamp": self.TS}),
            ("bridge_dispatch", {"kind": "user", "sender_type": "bridge_dispatch", "explicit_human": False, "text": "cross project task", "timestamp": self.TS}),
            ("pulse_resume", {"kind": "user", "sender_type": "pulse_resume", "explicit_human": False, "text": "resume work", "timestamp": self.TS}),
            ("cron", {"kind": "user", "sender_type": "cron", "explicit_human": False, "text": "nightly job", "timestamp": self.TS}),
            ("system", {"kind": "user", "sender_type": "system", "explicit_human": False, "text": "notice", "timestamp": self.TS}),
            ("env-pulse-lock", {"kind": "user", "sender_type": "user", "text": "[Pulse: LOCK DRAIN | window closing]", "timestamp": self.TS}),
            ("env-pulse-resume", {"kind": "user", "sender_type": "user", "text": "[Pulse Auto-Resume] continuing", "timestamp": self.TS}),
            ("env-beta-completed", {"kind": "user", "sender_type": "user", "text": "[Beta Completed] task done", "timestamp": self.TS}),
            ("env-queue-wake", {"kind": "user", "sender_type": "user", "text": "[Ready Queue Auto-Wake] next item", "timestamp": self.TS}),
            ("env-bridge", {"kind": "user", "sender_type": "user", "text": "[Cross-Project Bridge] from #core", "timestamp": self.TS}),
        ]
        for label, trigger in auto_triggers:
            with self.subTest(automated=label):
                card = self._extract_single(untagged_html, trigger)
                self.assertFalse(card["curated"], f"automated trigger {label} should be excluded")
                self.assertEqual(card["filter_reason"], "automated_turn")

        # Automated turn paired with action-card / decision-card / dispatch-card -> included (action_required).
        auto_sender = {"kind": "user", "sender_type": "beta_callback", "explicit_human": False, "text": "[Beta Completed] needs call", "timestamp": self.TS}
        for fence_lang in ("action-card", "decision-card", "dispatch-card"):
            with self.subTest(action_fence=fence_lang):
                msg = (
                    "```html\n<div><h2>Rollout Scope Decision</h2><p>Pick whether to enable in staging first.</p></div>\n```\n\n"
                    f"```{fence_lang}\n{{\"title\":\"Approve rollout\"}}\n```"
                )
                card = self._extract_single(msg, auto_sender)
                self.assertTrue(card["curated"])
                self.assertEqual(card["filter_reason"], "action_required")

        # Direct human prompt requesting deliverable -> included (human_requested).
        for prompt in (
            "Can you build a mockup for the inbox header?",
            "Show me a comparison of the two caching strategies",
            "Please run an audit of the auth flow",
            "Give me a concise summary of the rollout",
            "Write an explainer for the KV thrash metric",
        ):
            with self.subTest(prompt=prompt):
                card = self._extract_single(
                    "```html\n<div><h2>Requested Deliverable</h2><p>Here are the details you asked for.</p></div>\n```",
                    {"kind": "user", "sender_type": "user", "explicit_human": True, "text": prompt, "timestamp": self.TS},
                )
                self.assertTrue(card["curated"])
                self.assertEqual(card["filter_reason"], "human_requested")

        # Direct human "ok go ahead" followed by untagged non-deliverable "Done" status card -> excluded.
        done_card = self._extract_single(
            "```html\n<div><h2>Done</h2><p>All requested edits were applied and verified cleanly in this workspace without further follow-ups needed today.</p></div>\n```",
            human_ack,
        )
        self.assertFalse(done_card["curated"])
        self.assertIn(done_card["filter_reason"], ("unrequested_status", "routine_status"))

    def test_review_hardening_negation_prompt_narrowing_action_window_and_fence_scoping(self):
        auto_sender = {
            "kind": "user",
            "sender_type": "beta_callback",
            "explicit_human": False,
            "text": "[Beta Completed] wave finished",
            "timestamp": self.TS,
        }

        # Must-Fix 1: broadened action-required negation (prefix & suffix phrasings).
        negated_bodies = [
            ("without-action", "<div><h2>Deploy Note</h2><p>Shipped without action required on the staging cluster.</p></div>"),
            ("by-nobody", "<div><h2>Weekly Digest Note</h2><p>Action required by nobody this week after automation landed.</p></div>"),
            ("colon-none", "<div><h2>Rollout Check</h2><p>Action required: none. Everything stayed within baseline.</p></div>"),
            ("no-further", "<div><h2>Check Complete</h2><p>No further action needed after the cache warmup finished.</p></div>"),
        ]
        for label, body in negated_bodies:
            with self.subTest(negated_action=label):
                card = self._extract_single(f"```html\n{body}\n```", auto_sender)
                self.assertFalse(card["curated"], f"negated action phrase {label} must not be curated")
                self.assertNotEqual(card["filter_reason"], "action_required")

        # Must-Fix 5: action cue after >300 chars of preamble (even after an earlier negated phrase).
        long_preamble = "No action required on the preliminary lint pass. " + ("Routine check output line. " * 22)
        late_action_body = f"<div><h2>Release Gate</h2><p>{long_preamble}Your decision needed: approve production rollout.</p></div>"
        late_card = self._extract_single(f"```html\n{late_action_body}\n```", auto_sender)
        self.assertTrue(late_card["curated"])
        self.assertEqual(late_card["filter_reason"], "action_required")

        # Must-Fix 2 & Should-Fix 4: everyday coding prompts must not promote plain Done/status cards.
        ordinary_prompts = [
            "review this PR please",
            "plan the work for tomorrow",
            "show me the error",
            "draw up a list of remaining items",
            "can you audit this function",
        ]
        plain_done_short = "```html\n<div><h2>Done — applied the edit</h2><p>Applied the requested edit cleanly.</p></div>\n```"
        plain_done_long = (
            "```html\n<div><h2>Done — applied the edit</h2>"
            "<p>Applied the requested edit across the module and verified local imports, formatting, and syntax checks cleanly with zero regressions observed in the workspace.</p>"
            "</div>\n```"
        )
        for prompt in ordinary_prompts:
            for length_label, snippet in (("short", plain_done_short), ("long", plain_done_long)):
                with self.subTest(prompt=prompt, length=length_label):
                    card = self._extract_single(
                        snippet,
                        {"kind": "user", "sender_type": "user", "explicit_human": True, "text": prompt, "timestamp": self.TS},
                    )
                    self.assertFalse(card["curated"], f"plain done card should stay hidden for prompt {prompt!r}")

        # Must-Fix 3: action-card flag is scoped per adjacent HTML fence, not message-wide.
        multi_fence_msg = (
            "```html\n<div><h2>Worker Output Snapshot</h2>"
            "<p>Unrelated background notes from the previous pass in the repository.</p></div>\n```\n\n"
            "```html\n<div><h2>Rollout Scope Preview</h2>"
            "<p>Staging preview paired directly with the approval card below.</p></div>\n```\n\n"
            '```action-card\n{"title":"Approve rollout"}\n```'
        )
        extracted = _visual_inbox._extract_deliverables_from_items(
            [auto_sender, {"kind": "assistant", "text": multi_fence_msg, "timestamp": self.TS}],
            "harness:fence-scope",
            "",
            self.TS,
            _server,
        )
        by_title = {c["title"]: c for c in extracted}
        self.assertEqual(len(by_title), 2)
        self.assertFalse(by_title["Worker Output Snapshot"]["curated"])
        self.assertEqual(by_title["Worker Output Snapshot"]["filter_reason"], "automated_turn")
        self.assertTrue(by_title["Rollout Scope Preview"]["curated"])
        self.assertEqual(by_title["Rollout Scope Preview"]["filter_reason"], "action_required")

        # Should-Fix 2 & 3: quoted info attributes & <script> string literals must not misfire explicit markers.
        deliverable_user = {
            "kind": "user",
            "sender_type": "user",
            "explicit_human": True,
            "text": "Give me a comparison mockup",
            "timestamp": self.TS,
        }
        quoted_attr_card = self._extract_single(
            '```html title="Status of build"\n<div><h2>Architecture Comparison</h2><p>Quoted title attr has word status.</p></div>\n```',
            deliverable_user,
        )
        self.assertTrue(quoted_attr_card["curated"])
        self.assertNotEqual(quoted_attr_card["filter_reason"], "explicit_exclude")

        script_marker_card = self._extract_single(
            '```html\n<div><h2>Architecture Comparison</h2><script>const s = "<!-- inbox:exclude -->";</script><p>Marker inside script literal.</p></div>\n```',
            deliverable_user,
        )
        self.assertTrue(script_marker_card["curated"])
        self.assertNotEqual(script_marker_card["filter_reason"], "explicit_exclude")

    def test_real_card_title_extraction(self):
        cases = [
            (
                "inline-style",
                "html",
                '<div style="font-size:18px;font-weight:700">GPU Engine Comparison</div><p>Details...</p>',
                "GPU Engine Comparison",
            ),
            (
                "class-title",
                "html",
                '<div class="card-title">KV Thrash Audit</div><p>Body</p>',
                "KV Thrash Audit",
            ),
            (
                "role-heading",
                "html",
                '<div role="heading">Autocompact Math</div><p>Body</p>',
                "Autocompact Math",
            ),
            (
                "h4-heading",
                "html",
                "<div><h4>Saved Views Spec</h4><p>Body</p></div>",
                "Saved Views Spec",
            ),
            (
                "svg-aria-label",
                "svg",
                '<svg aria-label="Latency Distribution"><rect width="10" height="10"/></svg>',
                "Latency Distribution",
            ),
            (
                "svg-text",
                "svg",
                '<svg width="120" height="40"><text x="10" y="20">Burn Rate Curve</text></svg>',
                "Burn Rate Curve",
            ),
            (
                "skip-generic-title",
                "html",
                '<html><head><title>Document</title></head><body><div style="font-size:20px;font-weight:700">Release Readiness</div><p>All green.</p></body></html>',
                "Release Readiness",
            ),
        ]
        for label, lang, code, expected in cases:
            with self.subTest(case=label):
                title, _summary = _visual_inbox._extract_html_title_and_summary(code, lang, "")
                self.assertEqual(title, expected)
                self.assertNotIn(title, ("HTML Report Card", "SVG Visual"))


class TestVisualInboxBackendAPI(_VisualInboxHermeticMixin, unittest.TestCase):
    """Hermetic unit and live ephemeral HTTP tests for visual_inbox.py and server routes."""

    def test_extract_all_kinds_sorting_and_workspace_fencing(self):
        status_out, payload = _http_json(f"{self.base_url}/api/inbox/outputs")
        self.assertEqual(status_out, 200)
        self.assertTrue(payload.get("ok"))

        status_alias, alias_payload = _http_json(f"{self.base_url}/api/inbox/artifacts")
        self.assertEqual(status_alias, 200)
        self.assertTrue(alias_payload.get("ok"))
        self.assertEqual(len(alias_payload["items"]), len(payload["items"]))

        status_sum, sum_payload = _http_json(f"{self.base_url}/api/inbox/outputs?summary_only=1&limit=1")
        self.assertEqual(status_sum, 200)
        self.assertTrue(sum_payload.get("ok"))
        self.assertEqual(sum_payload["items"], [])
        self.assertEqual(sum_payload["unread_count"], payload["unread_count"])
        self.assertIsNotNone(sum_payload["latest_unread"])

        items = payload["items"]
        counts = payload["counts_by_type"]
        self.assertGreaterEqual(counts["html"], 3)
        self.assertEqual(counts["image"], 1)
        self.assertEqual(counts["pdf"], 1)
        self.assertEqual(counts["markdown"], 1)
        self.assertEqual(payload["unread_count"], payload["total_count"])
        self.assertEqual(payload["total_count"], len(items))

        kinds_seen = {item["kind"] for item in items}
        self.assertEqual(kinds_seen, {"html", "image", "pdf", "markdown"})

        # Strictly newest-first ordering and canonical ISO-8601 UTC timestamps.
        timestamps = [item["created_at"] for item in items]
        for ts in timestamps:
            self.assertRegex(ts, ISO_UTC_RE)
        self.assertEqual(timestamps, sorted(timestamps, reverse=True))

        # Hostile paths must never appear in any extracted item.
        outside_norm = str(self.outside_dir).replace("\\", "/").lower()
        for item in items:
            blob = json.dumps(item).lower()
            self.assertNotIn("super-secret-value", blob)
            self.assertNotIn("secret-outside.md", blob)
            self.assertNotIn("outside.pdf", blob)
            self.assertNotIn("/.env", blob.replace("\\", "/"))
            self.assertNotIn(outside_norm, blob.replace("\\", "/"))
            fp = str(item.get("file_path") or "")
            if fp:
                self.assertNotIn("..", re.split(r"[\\/]", fp))

        latest = payload["latest_unread"]
        self.assertIsNotNone(latest)
        self.assertEqual(latest["id"], items[0]["id"])

    def test_filters_project_kind_status_and_search(self):
        # project_id filter returns only Beta Release Summary.
        st, beta = _http_json(f"{self.base_url}/api/inbox/outputs?project_id={urllib.parse.quote(self.proj_b_id)}")
        self.assertEqual(st, 200)
        self.assertEqual(len(beta["items"]), 1)
        self.assertIn("Beta Release Summary", beta["items"][0]["title"])

        # kind= and type= alias filters.
        for kind in ("image", "pdf", "markdown", "html"):
            st_k, by_kind = _http_json(f"{self.base_url}/api/inbox/outputs?kind={kind}")
            self.assertEqual(st_k, 200)
            self.assertGreaterEqual(len(by_kind["items"]), 1)
            self.assertTrue(all(it["kind"] == kind for it in by_kind["items"]))

            st_t, by_type = _http_json(f"{self.base_url}/api/inbox/outputs?type={kind}")
            self.assertEqual(st_t, 200)
            self.assertEqual([it["id"] for it in by_type["items"]], [it["id"] for it in by_kind["items"]])

        # search= filter.
        st_s, searched = _http_json(f"{self.base_url}/api/inbox/outputs?search=Latency")
        self.assertEqual(st_s, 200)
        self.assertEqual(len(searched["items"]), 1)
        self.assertIn("Q4 Latency Report", searched["items"][0]["title"])

        # status=unread and unread_only=1 exclude reviewed items.
        reviewed_id = searched["items"][0]["id"]
        st_rev, _ = _http_json(
            f"{self.base_url}/api/inbox/outputs/{reviewed_id}/review",
            method="POST",
            body={"reviewed": True},
        )
        self.assertEqual(st_rev, 200)

        st_u1, unread_status = _http_json(f"{self.base_url}/api/inbox/outputs?status=unread")
        self.assertEqual(st_u1, 200)
        self.assertNotIn(reviewed_id, [it["id"] for it in unread_status["items"]])

        st_u2, unread_flag = _http_json(f"{self.base_url}/api/inbox/outputs?unread_only=1")
        self.assertEqual(st_u2, 200)
        self.assertNotIn(reviewed_id, [it["id"] for it in unread_flag["items"]])
        self.assertEqual(len(unread_flag["items"]), len(unread_status["items"]))

    def test_local_pdf_endpoint_security_and_serving(self):
        # Allowed workspace PDF serves inline with application/pdf.
        q_ok = urllib.parse.quote(str(self.brief_pdf), safe="")
        code, ctype, body = _http_bytes(f"{self.base_url}/api/local-pdf?path={q_ok}")
        self.assertEqual(code, 200)
        self.assertIn("application/pdf", ctype)
        self.assertTrue(body.startswith(b"%PDF-1.4"))

        # Outside PDF, traversal, .env, and non-PDF markdown must all be 403.
        forbidden_paths = [
            str(self.outside_pdf),
            f"{self.alpha_dir}{os.sep}..{os.sep}outside.pdf",
            str(self.env_file),
            str(self.arch_md),
        ]
        for bad in forbidden_paths:
            q_bad = urllib.parse.quote(bad, safe="")
            bad_code, _, _ = _http_bytes(f"{self.base_url}/api/local-pdf?path={q_bad}")
            self.assertEqual(bad_code, 403, f"expected 403 for {bad}, got {bad_code}")

    def test_review_toggle_and_mark_all_read_atomic_persistence(self):
        _, initial = _http_json(f"{self.base_url}/api/inbox/outputs")
        initial_total = initial["total_count"]
        target_id = initial["items"][0]["id"]

        # Mark single item reviewed.
        st_rev, rev_res = _http_json(
            f"{self.base_url}/api/inbox/outputs/{target_id}/review",
            method="POST",
            body={"reviewed": True},
        )
        self.assertEqual(st_rev, 200)
        self.assertTrue(rev_res["reviewed"])
        self.assertEqual(rev_res["unread_count"], initial_total - 1)
        self.assertIsNotNone(rev_res["latest_unread"])
        self.assertNotEqual(rev_res["latest_unread"]["id"], target_id)

        # Persisted state file must live strictly inside the sandbox, never live home state.
        self.assertTrue(self.inbox_state_path.is_file())
        self.assertFalse(is_under_live_home_state(self.inbox_state_path))

        # Clearing cache and re-querying preserves reviewed=True from disk.
        _visual_inbox.clear_inbox_cache()
        _, after_clear = _http_json(f"{self.base_url}/api/inbox/outputs")
        hit = next(it for it in after_clear["items"] if it["id"] == target_id)
        self.assertTrue(hit["reviewed"])

        # Mark unread again through /api/inbox/artifacts/<id>/read alias.
        st_un, un_res = _http_json(
            f"{self.base_url}/api/inbox/artifacts/{target_id}/read",
            method="POST",
            body={"read": False},
        )
        self.assertEqual(st_un, 200)
        self.assertFalse(un_res["reviewed"])
        self.assertEqual(un_res["unread_count"], initial_total)

        # Project-scoped mark-all-read marks only projB items.
        st_pb, pb_res = _http_json(
            f"{self.base_url}/api/inbox/outputs/mark-all-read",
            method="POST",
            body={"project_id": self.proj_b_id},
        )
        self.assertEqual(st_pb, 200)
        self.assertEqual(pb_res["unread_count"], 0)  # scoped unread count for projB

        _, check_all = _http_json(f"{self.base_url}/api/inbox/outputs")
        self.assertEqual(check_all["unread_count"], initial_total - 1)
        for it in check_all["items"]:
            if it["project_id"] == self.proj_b_id:
                self.assertTrue(it["reviewed"])
            else:
                self.assertFalse(it["reviewed"])

        # Global mark-all-read zeroes remaining unread items.
        st_all, all_res = _http_json(
            f"{self.base_url}/api/inbox/outputs/mark-all-read",
            method="POST",
            body={},
        )
        self.assertEqual(st_all, 200)
        self.assertEqual(all_res["unread_count"], 0)
        self.assertIsNone(all_res["latest_unread"])

    def test_mtime_cache_avoids_reparsing(self):
        first = _visual_inbox.list_inbox_outputs(_server)
        self.assertTrue(first["ok"])
        self.assertGreater(first["total_count"], 0)

        with unittest.mock.patch.object(
            _visual_inbox,
            "_extract_deliverables_from_items",
            wraps=_visual_inbox._extract_deliverables_from_items,
        ) as spy:
            second = _visual_inbox.list_inbox_outputs(_server)
            self.assertEqual(spy.call_count, 0, "expected mtime/size cache hit on unchanged harness files")
        self.assertEqual(second["total_count"], first["total_count"])

    def test_include_all_escape_hatch_and_curated_badge_parity(self):
        # Seed a run mixing one curated human-requested deliverable with 3 routine/excluded cards.
        mixed_id = "inbox-mixed-curated-run-3"
        self._write_json(
            self.runs_dir / f"{mixed_id}.meta.json",
            {
                "session_id": mixed_id,
                "agent_title": "Mixed Curated Run",
                "role": "alpha",
                "status": "done",
                "model": "claude-sonnet-5-5",
                "cwd": str(self.alpha_dir),
                "started_at": "2026-12-20T23:00:00Z",
                "ended_at": "2026-12-20T23:06:00Z",
            },
        )
        self._write_jsonl(
            self.runs_dir / f"{mixed_id}.events.jsonl",
            [
                {"type": "system", "subtype": "init", "session_id": mixed_id},
                {
                    "type": "harness_user",
                    "sender": "user",
                    "text": "Give me a comparison mockup and summary",
                    "timestamp": "2026-12-20T23:01:00Z",
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T23:02:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "```html\n<div><h2>Curated Cache Comparison</h2>"
                                    "<p>Human-requested architecture tradeoff card.</p></div>\n```\n\n"
                                    "```html\n<div><h2>Pulse Sprint Checkpoint</h2>"
                                    "<p>Routine checkpoint before lock window.</p></div>\n```\n\n"
                                    "```html\n<div><!-- inbox:exclude --><h2>Opted Out Mockup</h2>"
                                    "<p>Explicitly hidden from default inbox.</p></div>\n```"
                                ),
                            }
                        ],
                    },
                },
                {
                    "type": "harness_user",
                    "sender": "beta_callback",
                    "text": "[Beta Completed] wave finished",
                    "timestamp": "2026-12-20T23:04:00Z",
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T23:05:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "```html\n<div><h2>Automated Worker Snapshot</h2>"
                                    "<p>Triggered by a background callback after the nightly pass finished.</p></div>\n```"
                                ),
                            }
                        ],
                    },
                },
                {"type": "result", "subtype": "success"},
            ],
        )
        self._reset_inbox_caches_and_state()

        st_def, default_payload = _http_json(f"{self.base_url}/api/inbox/outputs")
        self.assertEqual(st_def, 200)
        self.assertFalse(default_payload["include_all"])
        self.assertGreaterEqual(default_payload["filtered_out_count"], 3)
        self.assertEqual(
            default_payload["all_total_count"],
            default_payload["curated_count"] + default_payload["filtered_out_count"],
        )
        default_titles = {it["title"] for it in default_payload["items"]}
        self.assertIn("Curated Cache Comparison", default_titles)
        for hidden_title in ("Pulse Sprint Checkpoint", "Opted Out Mockup", "Automated Worker Snapshot"):
            self.assertNotIn(hidden_title, default_titles)
        self.assertTrue(all(it.get("curated") is True for it in default_payload["items"]))
        self.assertEqual(default_payload["unread_count"], default_payload["curated_count"])

        # Non-HTML deliverables must always be curated.
        for it in default_payload["items"]:
            if it["kind"] != "html":
                self.assertTrue(it["curated"])

        # Escape hatch on both /api/inbox/outputs and /api/inbox/artifacts preserves strict badge parity.
        for endpoint in ("/api/inbox/outputs?include_all=1", "/api/inbox/artifacts?include_all=1"):
            with self.subTest(endpoint=endpoint):
                st_all, all_payload = _http_json(f"{self.base_url}{endpoint}")
                self.assertEqual(st_all, 200)
                self.assertTrue(all_payload["include_all"])
                self.assertEqual(all_payload["unread_count"], default_payload["unread_count"])
                self.assertEqual(all_payload["counts_by_type"], default_payload["counts_by_type"])
                self.assertEqual(all_payload["counts_by_kind"], default_payload["counts_by_kind"])
                self.assertEqual(all_payload["latest_unread"], default_payload["latest_unread"])

                by_title = {it["title"]: it for it in all_payload["items"]}
                self.assertTrue(by_title["Curated Cache Comparison"]["curated"])
                self.assertFalse(by_title["Pulse Sprint Checkpoint"]["curated"])
                self.assertEqual(by_title["Pulse Sprint Checkpoint"]["filter_reason"], "routine_status")
                self.assertFalse(by_title["Opted Out Mockup"]["curated"])
                self.assertEqual(by_title["Opted Out Mockup"]["filter_reason"], "explicit_exclude")
                self.assertFalse(by_title["Automated Worker Snapshot"]["curated"])
                self.assertEqual(by_title["Automated Worker Snapshot"]["filter_reason"], "automated_turn")

        # Must-Fix 4: mark-all-read stays strictly curated even when include_all=True is sent,
        # so routine status cards are never silently consumed and counts remain consistent.
        expected_curated_unread = default_payload["unread_count"]
        st_mar, mar_res = _http_json(
            f"{self.base_url}/api/inbox/outputs/mark-all-read",
            method="POST",
            body={"include_all": True},
        )
        self.assertEqual(st_mar, 200)
        self.assertEqual(mar_res["marked_count"], expected_curated_unread)
        self.assertEqual(mar_res["unread_count"], 0)
        self.assertIsNone(mar_res["latest_unread"])

        st_after, after_all = _http_json(f"{self.base_url}/api/inbox/outputs?include_all=1")
        self.assertEqual(st_after, 200)
        self.assertEqual(after_all["unread_count"], 0)
        after_by_title = {it["title"]: it for it in after_all["items"]}
        self.assertTrue(after_by_title["Curated Cache Comparison"]["reviewed"])
        self.assertFalse(after_by_title["Pulse Sprint Checkpoint"]["reviewed"])
        self.assertFalse(after_by_title["Opted Out Mockup"]["reviewed"])
        self.assertFalse(after_by_title["Automated Worker Snapshot"]["reviewed"])


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestVisualInboxPlaywrightE2E(_VisualInboxHermeticMixin, unittest.TestCase):
    """Full-stack Chromium Dark & Light E2E verification for Visual Output Inbox."""

    def test_inbox_peek_strip_filters_viewer_review_and_jump_dark_and_light(self):
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for theme in ("dark", "light"):
                    # Start each theme pass with fresh unread state.
                    self._reset_inbox_caches_and_state()
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                    if theme == "light":
                        ctx.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                    page = ctx.new_page()
                    console_errors: list[str] = []
                    page_errors: list[str] = []
                    failed_requests: list[str] = []

                    page.on(
                        "console",
                        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                    )
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on(
                        "response",
                        lambda resp: failed_requests.append(f"{resp.status} {resp.url}") if resp.status >= 400 else None,
                    )

                    try:
                        page.goto(self.base_url + "/", wait_until="domcontentloaded")
                        if theme == "light":
                            page.evaluate(LIGHT_THEME_EVALUATE)

                        # 1. Threads sidebar peek strip & #inboxUnreadPill match.
                        page.wait_for_selector("#threadsInboxPeekStrip", state="visible", timeout=20000)
                        badge_text = page.locator("#threadsInboxPeekStrip").inner_text()
                        self.assertIn("Inbox", badge_text)
                        self.assertIn("new", badge_text)

                        pill = page.locator("#navTabs #inboxUnreadPill")
                        self.assertTrue(pill.is_visible(), f"[{theme}] #inboxUnreadPill must be visible")
                        pill_count = int(pill.inner_text().strip())
                        self.assertGreaterEqual(pill_count, 6)
                        self.assertIn(str(pill_count), badge_text)

                        # 2. Click peek strip -> Inbox opens cleanly.
                        page.click("#threadsInboxPeekStrip")
                        page.wait_for_selector("#inboxView.open", state="visible", timeout=10000)
                        page.wait_for_selector("#inboxSidebarPane", state="visible", timeout=10000)
                        page.wait_for_selector(".inbox-viewer", state="visible", timeout=10000)

                        # 3. Filter pill: HTML report card (sandboxed iframe, NO allow-same-origin).
                        page.click('[data-inbox-type="html"]')
                        page.wait_for_selector('.inbox-card', state="visible", timeout=10000)
                        html_cards = page.locator(".inbox-card")
                        self.assertGreaterEqual(html_cards.count(), 3)
                        for idx in range(html_cards.count()):
                            kind_label = html_cards.nth(idx).locator(".inbox-kind-badge").inner_text().strip()
                            self.assertEqual(kind_label, "HTML")
                        html_cards.first.click()
                        page.wait_for_selector("iframe.html-report-iframe.inbox-html-iframe", state="visible", timeout=10000)
                        sandbox_attr = page.locator("iframe.html-report-iframe.inbox-html-iframe").get_attribute("sandbox") or ""
                        self.assertIn("allow-scripts", sandbox_attr)
                        self.assertNotIn("allow-same-origin", sandbox_attr)

                        # 4. Theme live sync while an HTML card is selected.
                        theme_before = page.evaluate("() => document.documentElement.getAttribute('data-theme') || 'dark'")
                        page.click("#sidebarThemeToggle")
                        page.wait_for_function(
                            "(prev) => (document.documentElement.getAttribute('data-theme') || 'dark') !== prev",
                            arg=theme_before,
                            timeout=5000,
                        )
                        self.assertTrue(page.locator("iframe.html-report-iframe.inbox-html-iframe").is_visible())
                        page.click("#sidebarThemeToggle")
                        page.wait_for_function(
                            "(prev) => (document.documentElement.getAttribute('data-theme') || 'dark') === prev",
                            arg=theme_before,
                            timeout=5000,
                        )
                        if theme == "light":
                            page.evaluate(LIGHT_THEME_EVALUATE)

                        # 5. Filter pill: Image + Lightbox + Escape.
                        page.click('[data-inbox-type="image"]')
                        page.wait_for_selector("img.inbox-viewer-img", state="visible", timeout=10000)
                        page.wait_for_function(
                            "() => { const img = document.querySelector('img.inbox-viewer-img'); return !!img && img.complete && img.naturalWidth > 0; }",
                            timeout=10000,
                        )
                        page.click('[data-inbox-action="expand"]')
                        page.wait_for_selector(".inbox-lightbox.open", state="visible", timeout=5000)
                        page.keyboard.press("Escape")
                        page.wait_for_selector(".inbox-lightbox.open", state="hidden", timeout=5000)

                        # 6. Filter pill: PDF iframe.
                        page.click('[data-inbox-type="pdf"]')
                        page.wait_for_selector("iframe.inbox-pdf-iframe", state="visible", timeout=10000)
                        pdf_src = page.locator("iframe.inbox-pdf-iframe").get_attribute("src") or ""
                        self.assertIn("/api/local-pdf?path=", pdf_src)

                        # 7. Filter pill: Markdown preview.
                        page.click('[data-inbox-type="markdown"]')
                        page.wait_for_selector(".inbox-md-stage h1", state="visible", timeout=10000)
                        h1_text = page.locator(".inbox-md-stage h1").inner_text().strip()
                        self.assertEqual(h1_text, "Visual Inbox Spec")

                        # 8. Reset to All.
                        page.click('[data-inbox-type="all"]')
                        page.wait_for_selector(".inbox-viewer", state="visible", timeout=10000)

                        # 9. Mark Unread -> verify pill -> reload persistence -> Mark Reviewed -> pill disappears.
                        review_btn = page.locator('[data-inbox-action="toggle-review"]')
                        btn_text = review_btn.inner_text().strip()
                        if btn_text == "Mark Reviewed":
                            review_btn.click()
                            page.wait_for_selector(".inbox-viewer-unread-pill", state="hidden", timeout=5000)
                        page.click('[data-inbox-action="toggle-review"]')
                        page.wait_for_selector(".inbox-viewer-unread-pill", state="visible", timeout=5000)

                        page.reload(wait_until="domcontentloaded")
                        if theme == "light":
                            page.evaluate(LIGHT_THEME_EVALUATE)
                        page.click('#navTabs .nav-tab[data-page="inbox"]')
                        page.wait_for_selector("#inboxView.open", state="visible", timeout=10000)
                        page.wait_for_selector(".inbox-viewer-unread-pill", state="visible", timeout=10000)

                        page.click('[data-inbox-action="toggle-review"]')
                        page.wait_for_selector(".inbox-viewer-unread-pill", state="hidden", timeout=5000)

                        # 10. WCAG AA contrast check (>= 4.5:1) on inbox chrome.
                        ratios = page.evaluate(
                            CONTRAST_CHECK_JS,
                            [
                                ".inbox-card-title",
                                ".inbox-viewer-title",
                                ".inbox-kind-badge",
                                ".inbox-viewer-btn",
                            ],
                        )
                        for sel, ratio in ratios.items():
                            self.assertGreaterEqual(
                                ratio,
                                4.5,
                                f"[{theme}] WCAG AA contrast failed for {sel}: {ratio}:1",
                            )

                        # 11. Jump to Thread.
                        page.click('[data-inbox-action="jump-thread"]')
                        page.wait_for_selector("#threadsSidebarPane", state="visible", timeout=10000)
                        inbox_open = page.evaluate(
                            "() => { const el = document.getElementById('inboxView'); return !!el && el.classList.contains('open'); }"
                        )
                        self.assertFalse(inbox_open, f"[{theme}] #inboxView.open should be absent after Jump to Thread")

                        # 12. Mark all read -> pill and peek strip hide cleanly.
                        page.click('#navTabs .nav-tab[data-page="inbox"]')
                        page.wait_for_selector("#inboxView.open", state="visible", timeout=10000)
                        page.wait_for_selector("#inboxMarkAllReadBtn:not([disabled])", timeout=10000)
                        page.click("#inboxMarkAllReadBtn")
                        page.wait_for_selector("#inboxUnreadPill", state="hidden", timeout=10000)

                        page.click('#navTabs .nav-tab[data-page="threads"]')
                        page.wait_for_selector("#threadsSidebarPane", state="visible", timeout=10000)
                        page.wait_for_selector("#threadsInboxPeekStrip", state="hidden", timeout=10000)

                        self.assertEqual(console_errors, [], f"[{theme}] console errors: {console_errors}")
                        self.assertEqual(page_errors, [], f"[{theme}] page errors: {page_errors}")
                        self.assertEqual(failed_requests, [], f"[{theme}] failed requests: {failed_requests}")
                    finally:
                        ctx.close()
            finally:
                browser.close()

    def test_curated_toggle_and_contrast_dark_and_light(self):
        routine_id = "inbox-routine-status-run-3"
        self._write_json(
            self.runs_dir / f"{routine_id}.meta.json",
            {
                "session_id": routine_id,
                "agent_title": "Routine Status Run",
                "role": "alpha",
                "status": "done",
                "model": "claude-sonnet-5-5",
                "cwd": str(self.alpha_dir),
                "started_at": "2026-12-20T23:00:00Z",
                "ended_at": "2026-12-20T23:05:00Z",
            },
        )
        self._write_jsonl(
            self.runs_dir / f"{routine_id}.events.jsonl",
            [
                {"type": "system", "subtype": "init", "session_id": routine_id},
                {
                    "type": "harness_user",
                    "sender": "beta_callback",
                    "text": "[Beta Completed] wave finished",
                    "timestamp": "2026-12-20T23:01:00Z",
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T23:02:00Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "```html\n<div><h2>Pulse Sprint Checkpoint</h2>"
                                    "<p>Routine checkpoint before lock window.</p></div>\n```\n\n"
                                    "```html\n<div><h2>Automated Worker Snapshot</h2>"
                                    "<p>Triggered by a background callback after the nightly pass finished.</p></div>\n```\n\n"
                                    "```html\n<div><!-- inbox:exclude --><h2>Opted Out Card</h2>"
                                    "<p>Explicitly excluded from the curated inbox.</p></div>\n```"
                                ),
                            }
                        ],
                    },
                },
                {"type": "result", "subtype": "success"},
            ],
        )
        self._reset_inbox_caches_and_state()

        _, baseline = _http_json(f"{self.base_url}/api/inbox/outputs")
        expected_curated = baseline["unread_count"]
        expected_hidden = baseline["filtered_out_count"]
        self.assertGreaterEqual(expected_hidden, 3)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for theme in ("dark", "light"):
                    self._reset_inbox_caches_and_state()
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                    if theme == "light":
                        ctx.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                    page = ctx.new_page()
                    console_errors: list[str] = []
                    page_errors: list[str] = []
                    failed_requests: list[str] = []

                    page.on(
                        "console",
                        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                    )
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on(
                        "response",
                        lambda resp: failed_requests.append(f"{resp.status} {resp.url}") if resp.status >= 400 else None,
                    )

                    try:
                        page.goto(self.base_url + "/", wait_until="domcontentloaded")
                        if theme == "light":
                            page.evaluate(LIGHT_THEME_EVALUATE)

                        # wp-06a.22: #inboxIncludeAllToggle is a Power-tier control
                        # (hidden under the Standard default); switch this curated-
                        # toggle walkthrough to Power User so it stays visible.
                        page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")

                        page.wait_for_selector("#navTabs #inboxUnreadPill", state="visible", timeout=20000)
                        pill = page.locator("#navTabs #inboxUnreadPill")
                        self.assertEqual(int(pill.inner_text().strip()), expected_curated)

                        # Open Inbox and verify curated default badge & toggle state.
                        page.click('#navTabs .nav-tab[data-page="inbox"]')
                        page.wait_for_selector("#inboxView.open", state="visible", timeout=10000)
                        page.wait_for_selector("#inboxCuratedBadge", state="visible", timeout=10000)
                        curated_badge = page.locator("#inboxCuratedBadge")
                        self.assertEqual(curated_badge.get_attribute("role"), "status")
                        self.assertEqual(curated_badge.get_attribute("aria-live"), "polite")
                        self.assertEqual(curated_badge.inner_text().strip(), f"Curated \u00b7 {expected_hidden} hidden")

                        toggle = page.locator("#inboxIncludeAllToggle")
                        self.assertEqual(toggle.get_attribute("aria-pressed"), "false")
                        self.assertNotIn("active", (toggle.get_attribute("class") or "").split())
                        self.assertEqual(page.locator(".inbox-card .inbox-status-pill").count(), 0)
                        self.assertEqual(int(pill.inner_text().strip()), expected_curated)

                        # Turn on Show routine status -> routine cards appear with .inbox-status-pill, pill unchanged.
                        toggle.click()
                        page.wait_for_selector('#inboxIncludeAllToggle[aria-pressed="true"]', state="visible", timeout=10000)
                        page.wait_for_selector(".inbox-card .inbox-status-pill", state="visible", timeout=10000)
                        self.assertIn("active", (toggle.get_attribute("class") or "").split())
                        self.assertEqual(
                            curated_badge.inner_text().strip(),
                            f"All cards \u00b7 +{expected_hidden} status",
                        )
                        self.assertGreaterEqual(page.locator(".inbox-card .inbox-status-pill").count(), 3)
                        self.assertEqual(
                            page.locator(".inbox-card .inbox-status-pill").first.inner_text().strip(),
                            "Status",
                        )
                        self.assertEqual(int(pill.inner_text().strip()), expected_curated)

                        # Select a routine card and confirm viewer shows "Routine status".
                        page.locator(".inbox-card", has=page.locator(".inbox-status-pill")).first.click()
                        page.wait_for_selector(".inbox-viewer .inbox-status-pill", state="visible", timeout=10000)
                        self.assertEqual(
                            page.locator(".inbox-viewer .inbox-status-pill").first.inner_text().strip(),
                            "Routine status",
                        )

                        # WCAG AA contrast (>= 4.5:1) on curated badge, toggle, and status pill.
                        ratios = page.evaluate(
                            CONTRAST_CHECK_JS,
                            [
                                "#inboxCuratedBadge",
                                "#inboxIncludeAllToggle",
                                ".inbox-status-pill",
                            ],
                        )
                        for sel in ("#inboxCuratedBadge", "#inboxIncludeAllToggle", ".inbox-status-pill"):
                            self.assertIn(sel, ratios, f"[{theme}] missing contrast ratio for {sel}")
                            self.assertGreaterEqual(
                                ratios[sel],
                                4.5,
                                f"[{theme}] WCAG AA contrast failed for {sel}: {ratios[sel]}:1",
                            )

                        # Toggle off -> curated default restored with zero status pills.
                        toggle.click()
                        page.wait_for_selector('#inboxIncludeAllToggle[aria-pressed="false"]', state="visible", timeout=10000)
                        page.wait_for_function(
                            "() => document.querySelectorAll('.inbox-card .inbox-status-pill').length === 0",
                            timeout=10000,
                        )
                        self.assertEqual(curated_badge.inner_text().strip(), f"Curated \u00b7 {expected_hidden} hidden")
                        self.assertEqual(int(pill.inner_text().strip()), expected_curated)

                        self.assertEqual(console_errors, [], f"[{theme}] console errors: {console_errors}")
                        self.assertEqual(page_errors, [], f"[{theme}] page errors: {page_errors}")
                        self.assertEqual(failed_requests, [], f"[{theme}] failed requests: {failed_requests}")
                    finally:
                        ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
