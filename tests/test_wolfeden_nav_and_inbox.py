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
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, f"visual-inbox.js helper test failed:\n{proc.stderr}\n{proc.stdout}")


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


if __name__ == "__main__":
    unittest.main()
