"""Hermetic UI regression tests for wp-ew5.2 "Attachment Story".

Layers
------
1. Node driver tests — the pure helpers in ``packages/wolfeden/js/bead-attachments.js``
   are ``require``'d in plain Node (no DOM, no network): constants vs the merged
   wp-ew5.1 backend contract, sanitizers, HTML builders, fence wording, upload
   payloads and Node-safety of the UMD wrapper. Skipped when node is absent.
   wp-ew5.4 extends the driver with the Documents & Reports section builders,
   the preview-modal Full-Screen toggle state (element-stub, no DOM) and the
   Escape-key decision table.
2. Static integration tests — the six index.html hook points, the script tag,
   preserved DOM ids/attributes, and a zero-DOM-loss diff audit (every removed
   line must be one of the three known hook-modified lines whose content is
   token-for-token preserved).
3. Responsive audit (static) — desktop / iPad / iOS breakpoints, fluid grid,
   clamped popover/modal widths, touch-target heights, no horizontal overflow.
4. Monolith Freeze gate — ``scripts/check-monolith-freeze.py --strict`` runs on
   the working diff via ``--diff-file`` (hermetic mode; never touches git state).

Hermeticity: file reads under the repo only, git subprocesses in read-only
mode, one node subprocess in a temp dir. No live home state, no :4100.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._isolation import REPO_ROOT as _ISO_ROOT, WOLFEDEN_DIR, install_test_sandbox  # noqa: E402

install_test_sandbox()
assert _ISO_ROOT == REPO_ROOT

INDEX_HTML = WOLFEDEN_DIR / "index.html"
MODULE_JS = WOLFEDEN_DIR / "js" / "bead-attachments.js"
VISUAL_INBOX_JS = WOLFEDEN_DIR / "js" / "visual-inbox.js"
FREEZE_SCRIPT = REPO_ROOT / "scripts" / "check-monolith-freeze.py"

NODE_AVAILABLE = shutil.which("node") is not None

MODULE_SRC = MODULE_JS.read_text(encoding="utf-8") if MODULE_JS.exists() else ""
INDEX_SRC = INDEX_HTML.read_text(encoding="utf-8") if INDEX_HTML.exists() else ""


def _git(args, cwd=REPO_ROOT):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        timeout=120,
    )


# ---------------------------------------------------------------------------
# Node driver: named checks, one subprocess run for the whole module
# ---------------------------------------------------------------------------

_DRIVER_JS = r"""
const ba = require(process.argv[2]);
const results = [];
function check(name, fn) {
  try { fn(); results.push({ name: name, ok: true }); }
  catch (e) { results.push({ name: name, ok: false, msg: String((e && e.message) || e) }); }
}
function assert(c, m) { if (!c) throw new Error(m || "assertion failed"); }
function eq(a, b, m) {
  const x = JSON.stringify(a), y = JSON.stringify(b);
  if (x !== y) throw new Error((m ? m + ": " : "") + "expected " + y + " got " + x);
}
function has(hay, needle, m) {
  if (String(hay).indexOf(needle) === -1) throw new Error((m ? m + ": " : "") + "missing: " + needle);
}

/* --- constants vs the merged wp-ew5.1 backend (beads_attachments.py) --- */
check("version", () => { eq(ba.version, "wp-ew5.2"); });

check("stage_order_matches_backend", () => {
  eq(ba.STAGE_ORDER.slice().sort(),
     ["build", "closed", "design", "review", "scoping", "verification"]);
});

check("kind_meta_matches_backend", () => {
  eq(Object.keys(ba.KIND_META).sort(),
     ["design", "diagram", "diff", "doc", "mockup", "other", "report", "screenshot"]);
});

check("max_snapshot_bytes_10mb", () => { eq(ba.MAX_SNAPSHOT_BYTES, 10 * 1024 * 1024); });

/* --- sanitizers --- */
check("escape_html_blocks_xss", () => {
  const out = ba.escapeHtml('<img src=x onerror="alert(1)">');
  assert(out.indexOf("<") === -1 && out.indexOf(">") === -1, "raw angle brackets survived");
  has(out, "&lt;img", "lt entity missing");
  has(out, "&quot;", "quote entity missing");
  eq(ba.escapeHtml(null), "");
  eq(ba.escapeHtml(undefined), "");
});

check("sanitize_http_url", () => {
  eq(ba.sanitizeHttpUrl("https://example.com/a?b=1"), "https://example.com/a?b=1");
  eq(ba.sanitizeHttpUrl("http://localhost:8080/x"), "http://localhost:8080/x");
  eq(ba.sanitizeHttpUrl("javascript:alert(1)"), "");
  eq(ba.sanitizeHttpUrl("data:text/html;base64,PHNjcmlwdD4="), "");
  eq(ba.sanitizeHttpUrl("file:///etc/passwd"), "");
  eq(ba.sanitizeHttpUrl(null), "");
});

check("story_ref_sanitizes_links", () => {
  const ok = ba.renderStoryRefHtml({ url: "https://github.com/x/y/pull/1", label: "PR #1" }, "wp-1");
  has(ok, 'href="https://github.com/x/y/pull/1"');
  has(ok, 'rel="noopener noreferrer"');
  const evil = ba.renderStoryRefHtml({ url: "javascript:alert(1)", label: "pull #9" }, "wp-1");
  assert(evil.indexOf("href=") === -1, "link produced for non-http URL");
  has(evil, "pull #9");
  const strEvil = ba.renderStoryRefHtml("javascript:alert(1)");
  assert(strEvil.indexOf("<a ") === -1, "anchor produced for javascript: string ref");
});

/* --- classification --- */
check("classify_preview", () => {
  eq(ba.classifyPreview("text/html", "a.html"), "iframe-html");
  eq(ba.classifyPreview("image/svg+xml", "a.svg"), "iframe-html");
  eq(ba.classifyPreview("", "notes.mdx"), "markdown");
  eq(ba.classifyPreview("image/png", ""), "image");
  eq(ba.classifyPreview("application/pdf", ""), "pdf");
  eq(ba.classifyPreview("", "report.pdf"), "pdf");
  eq(ba.classifyPreview("text/plain", "a.txt"), "text");
  eq(ba.classifyPreview("application/json", ""), "text");
  eq(ba.classifyPreview("application/zip", "bundle.zip"), "binary");
});

check("guess_kind", () => {
  eq(ba.guessKind("changes.diff", ""), "diff");
  eq(ba.guessKind("x.patch", "text/x-diff"), "diff");
  eq(ba.guessKind("hero-mockup.png", ""), "mockup");
  eq(ba.guessKind("flow-diagram.svg", ""), "diagram");
  eq(ba.guessKind("screenshot-2024.png", ""), "screenshot");
  eq(ba.guessKind("notes.md", ""), "doc");
  eq(ba.guessKind("paper.pdf", ""), "doc");
  eq(ba.guessKind("blob", "image/svg+xml"), "diagram");
  eq(ba.guessKind("blob", "image/png"), "screenshot");
  eq(ba.guessKind("blob", "text/html"), "report");
  eq(ba.guessKind("index.html", ""), "report");
  eq(ba.guessKind("archive.zip", "application/zip"), "other");
});

check("build_title_from_html", () => {
  eq(ba.buildTitleFromHtml("<html><head><title>Hi &amp; bye</title></head></html>", "fb"), "Hi & bye");
  eq(ba.buildTitleFromHtml("<h1>Head &gt; Line</h1>", "fb"), "Head > Line");
  eq(ba.buildTitleFromHtml('<svg data-title="My Diagram"></svg>', "fb"), "My Diagram");
  eq(ba.buildTitleFromHtml("", "Fallback Name"), "Fallback Name");
  eq(ba.buildTitleFromHtml("<p>no title</p>", ""), "Attachment");
  const long = ba.buildTitleFromHtml("<title>" + "x".repeat(300) + "</title>", "fb");
  assert(long.length <= 120, "title not truncated: " + long.length);
});

check("truncate_and_hash", () => {
  eq(ba.truncateText("  a   b  ", 100), "a b");
  const t = ba.truncateText("alpha beta gamma delta", 10);
  assert(t.length <= 11 && t.slice(-1) === "\u2026", "ellipsis truncation: " + t);
  const h1 = ba.shortHash("stable|input");
  eq(h1, ba.shortHash("stable|input"), "shortHash not deterministic");
  assert(/^[0-9a-z]+$/.test(h1), "shortHash not base36: " + h1);
  assert(typeof ba.shortHash("") === "string", "shortHash('') failed");
});

check("format_bytes", () => {
  eq(ba.formatBytes(0), "0 B");
  eq(ba.formatBytes(2048), "2.0 KB");
  eq(ba.formatBytes(5 * 1024 * 1024), "5.0 MB");
  eq(ba.formatBytes(null), "");
  eq(ba.formatBytes(-3), "");
});

/* --- counts + pills --- */
check("count_pill_and_attachment_count", () => {
  eq(ba.attachmentCount({}), 0);
  eq(ba.attachmentCount(null), 0);
  eq(ba.attachmentCount({ wolfeden: { attachment_count: 3 } }), 3);
  eq(ba.attachmentCount({ wolfeden: { attachments: [{ id: "a" }, { id: "b" }] } }), 2);
  eq(ba.countPillHtml({}), "");
  eq(ba.countPillHtml({ wolfeden: { attachment_count: 0 } }), "");
  const pill = ba.countPillHtml({ wolfeden: { attachment_count: 1 } });
  has(pill, "ba-count-pill");
  has(pill, 'data-ba-count-pill="1"');
  has(pill, ">1<");
  has(pill, "1 attachment");
  const pill3 = ba.countPillHtml({ wolfeden: { attachment_count: 3 } });
  has(pill3, "3 attachments");
});

check("normalize_drops_bad_records", () => {
  eq(ba.normalizeAttachmentList(null), []);
  eq(ba.normalizeAttachmentList([null, 5, { noId: true }, { id: "a1" }]).length, 1);
  eq(ba.normalizeStoryList([null, { id: "e1" }, "junk"]).length, 1);
});

/* --- progression story --- */
check("story_html", () => {
  const empty = ba.buildStoryHtml([], { beadId: "wp-1" });
  has(empty, "ba-empty");
  has(empty, "No progression events yet");
  eq(ba.buildStoryHtml(null, {}), empty);
  const story = ba.buildStoryHtml([
    { id: "e1", event_type: "status", stage: "build", title: "Moved to build",
      ts: "2026-12-22T10:00:00Z", summary: "ok", author: { handle: "torin", kind: "human" } },
    { id: "e2", event_type: "attachment", stage: "review",
      title: '<img src=x onerror=alert(1)>', attachment_id: "att-9" },
  ], { beadId: "wp-2" });
  has(story, '<ol class="ba-story">');
  assert(story.indexOf("reversed") === -1, "ascending story must not carry reversed");
  has(story, "ba-stage-build");
  has(story, "ba-stage-review");
  assert(story.indexOf("<img src=x") === -1, "unescaped title in story");
  has(story, '@torin');
  has(story, 'data-ba-preview="att-9"');
  has(story, 'data-ba-preview-bead="wp-2"');
  const long = ba.buildStoryHtml([{ id: "e3", title: "t", summary: "s".repeat(500) }], { beadId: "wp-2" });
  assert(long.indexOf("s".repeat(401)) === -1, "summary not clamped to 400");
});

/* --- attachment gallery --- */
check("gallery_states", () => {
  const base = { beadId: "wp-3", projectId: "p1", canUpload: true };
  const loading = ba.buildGalleryHtml(Object.assign({}, base, { loading: true, attachments: [] }));
  has(loading, "ba-loading");
  has(loading, 'role="status"');
  const err = ba.buildGalleryHtml(Object.assign({}, base, { error: "boom 500", attachments: [] }));
  has(err, "ba-error");
  has(err, 'role="alert"');
  has(err, 'data-ba-refresh="wp-3"');
  has(err, "Retry");
  const empty = ba.buildGalleryHtml(Object.assign({}, base, { attachments: [] }));
  has(empty, "No attachments yet");
  has(empty, "ba-dropzone-hint");
  const one = { id: "a1", kind: "report", stage: "build", title: "T", size_bytes: 2048,
                created_at: "2026-12-22T09:00:00Z", author: { handle: "torin", kind: "human" } };
  const filled = ba.buildGalleryHtml(Object.assign({}, base, { attachments: [one] }));
  has(filled, "ba-grid");
  has(filled, 'data-ba-att="a1"');
  has(filled, 'data-ba-preview="a1"');
  has(filled, 'data-ba-preview-bead="wp-3"');
  has(filled, "2.0 KB");
  const filteredEmpty = ba.buildGalleryHtml(Object.assign({}, base, { attachments: [one], filterKind: "doc" }));
  has(filteredEmpty, "No attachments match these filters");
  const noUpload = ba.buildGalleryHtml(Object.assign({}, base, { projectId: "", canUpload: false, attachments: [one] }));
  has(noUpload, "disabled");
  const stg = ba.buildGalleryHtml(Object.assign({}, base, { attachments: [one], filterStage: "review" }));
  has(stg, 'data-ba-upload-stage="review"');
  const stgAll = ba.buildGalleryHtml(Object.assign({}, base, { attachments: [one] }));
  has(stgAll, 'data-ba-upload-stage="build"');
});

check("attachment_card_pointer_chip", () => {
  const pointer = { id: "p1", kind: "doc", title: "Linked", storage_mode: "pointer" };
  const embedded = { id: "e1", kind: "doc", title: "Emb" };
  has(ba.buildAttachmentCardHtml(pointer, "wp-4"), "linked");
  assert(ba.buildAttachmentCardHtml(embedded, "wp-4").indexOf("linked") === -1, "linked chip on embedded card");
});

/* --- picker --- */
check("picker_rows", () => {
  const beads = [];
  for (let i = 0; i < 80; i++) {
    beads.push({ id: "wp-" + i, title: "Bead " + i, status: "open", _project_id: "p1" });
  }
  const rows = ba.buildBeadListRowsHtml(beads, "", { fallbackProjectId: "p1" });
  has(rows, 'data-ba-pick="1"');
  has(rows, 'data-ba-pick-bead="wp-0"');
  has(rows, 'data-ba-pick-project="p1"');
  eq((rows.match(/data-ba-pick="1"/g) || []).length, 60, "render cap");
  has(rows, "20 more");
  const q = ba.buildBeadListRowsHtml(beads, "wp-7", {});
  has(q, 'data-ba-pick-bead="wp-7"');
  const none = ba.buildBeadListRowsHtml(beads, "zzz-nothing", {});
  has(none, "ba-pop-empty");
  const noFallback = ba.buildBeadListRowsHtml([{ id: "x", title: "X" }], "", {});
  has(noFallback, 'data-ba-pick-project=""');
});

/* --- attach result wording (backend fences) --- */
check("describe_attach_result_fences", () => {
  eq(ba.describeAttachResult({ ok: true, data: { created: true } }).message, "Attached.");
  const ded = ba.describeAttachResult({ ok: true, data: { created: false, deduped: true } });
  assert(ded.ok && ded.deduped, "dedupe not flagged");
  const pup = ba.describeAttachResult({ ok: false, status: 403, data: { code: "pup_forbidden" } });
  assert(!pup.ok);
  has(pup.message, "Pup");
  has(pup.message, "403");
  assert(pup.message.indexOf("may attach") === -1, "pup_forbidden wording must not contradict the fence");
  const demo = ba.describeAttachResult({ ok: false, status: 403, data: { code: "demo_mode" } });
  assert(!demo.ok);
  has(demo.message, "Demo mode");
  has(demo.message, "403");
  assert(demo.message.indexOf("your session") === -1, "demo_mode must not blame the session");
  const lead = ba.describeAttachResult({ ok: false, status: 403, data: { code: "den_lead_read_only" } });
  has(lead.message, "Den Lead");
  has(lead.message, "read-only");
  has(ba.describeAttachResult({ ok: false, status: 403, data: {} }).message, "403");
  has(ba.describeAttachResult({ ok: false, status: 404, data: {} }).message, "404");
  has(ba.describeAttachResult({ ok: false, status: 400, data: { error: "content_base64 required" } }).message,
      "content_base64 required");
  has(ba.describeAttachResult({ ok: false, timedOut: true }).message, "timed out");
  has(ba.describeAttachResult({ ok: false, errorKind: "network" }).message, "Network error");
  has(ba.describeAttachResult({ ok: false, status: 500 }).message, "HTTP 500");
});

/* --- upload payload --- */
check("upload_payload", () => {
  const p = ba.buildUploadPayload({ name: "C:\\Reports\\weekly.html", mime: "", base64: "QUJD", stage: "", projectId: "p9" });
  eq(p.title, "weekly.html");
  eq(p.mime_type, "text/html");
  eq(p.kind, "report");
  eq(p.stage, "build");
  eq(p.source.origin, "upload");
  eq(p.source.uploaded_by_ui, true);
  eq(p.dedupe, true);
  eq(p.content_base64, "QUJD");
  eq(p.project_id, "p9");
  const p2 = ba.buildUploadPayload({ name: "x.png" });
  assert(!("project_id" in p2), "project_id should be omitted when blank");
  eq(p2.kind, "screenshot");
  eq(ba.fileTooLarge(ba.MAX_SNAPSHOT_BYTES), false);
  eq(ba.fileTooLarge(ba.MAX_SNAPSHOT_BYTES + 1), true);
});

/* --- attach buttons + source registry --- */
check("attach_buttons_and_registry", () => {
  const chat = ba.chatCardAttachHtml("card-1", "<h1>x</h1>", "html", false);
  has(chat, 'data-ba-attach="1"');
  has(chat, 'data-ba-token="chat:card-1"');
  eq(ba.chatCardAttachHtml("card-1", "<h1>x</h1>", "html", true), "", "streaming must suppress");
  eq(ba.chatCardAttachHtml("", "x", "html", false), "");
  const src = ba.resolveSource("chat:card-1");
  assert(src && src.type === "chat" && src.rawCode === "<h1>x</h1>", "chat source not registered");
  const art = ba.artifactAttachHtml({ type: "html", title: "Dash", timestamp: 1, file_path: "" }, 3);
  has(art, 'data-ba-token="artifact:3:');
  const m = art.match(/data-ba-token="([^"]+)"/);
  const artSrc = ba.resolveSource(m[1]);
  assert(artSrc && artSrc.type === "artifact" && artSrc.art.title === "Dash", "artifact source missing");
  eq(ba.artifactAttachHtml(null, 0), "");
  const inbox = ba.inboxAttachButtonHtml("item-77");
  has(inbox, 'data-ba-token="inbox:item-77"');
  eq(ba.inboxAttachButtonHtml(""), "");
  eq(ba.resolveSource("never:registered"), null);
  eq(ba.resolveSource(""), null);
});

/* --- bead-show card shells --- */
check("show_cards_html", () => {
  const html = ba.buildShowCardsHtml("wp-9", {
    attachments: [{ id: "a1", kind: "doc", stage: "build", title: "T" }],
    story: [{ id: "e1", event_type: "note", stage: "build", title: "n" }],
    projectId: "p1",
  });
  has(html, "ba-story-card");
  has(html, "Progression Story");
  has(html, 'data-ba-story-slot="wp-9"');
  has(html, 'data-ba-gallery-slot="wp-9"');
  has(html, 'data-ba-dropzone="1"');
  has(html, 'data-ba-drop-bead="wp-9"');
  has(html, 'data-ba-drop-project="p1"');
  has(html, 'data-ba-head-count="wp-9"');
  has(html, "Attachments");
  const evil = ba.buildShowCardsHtml('wp"onload=alert(1)', { attachments: [], story: [], projectId: "" });
  assert(evil.indexOf('data-ba-story-slot="wp"onload') === -1, "attribute breakout in show cards");
});

check("attachment_file_name", () => {
  eq(ba.attachmentFileName({ title: "a/b:c.txt", mime_type: "text/plain" }), "a_b_c.txt");
  eq(ba.attachmentFileName({ title: "report", mime_type: "application/pdf" }), "report.pdf");
  eq(ba.attachmentFileName({ title: "", mime_type: "" }), "attachment");
});

/* --- Node safety: no DOM, no throw, inert entry points --- */
check("node_safety_no_dom", () => {
  eq(typeof ba.init, "function");
  eq(ba.init(), null, "init() must be inert without DOM");
  eq(ba.isInitialized(), false);
  eq(ba.beadShowHtml({ id: "x" }, {}, "x"), "", "beadShowHtml must be inert without DOM");
});

/* --- wp-ew5.4: Documents & Reports section --- */
check("doc_format_label", () => {
  eq(ba.docFormatLabel({ mime_type: "text/html", file_path: "reports/weekly.html" }), "HTML");
  eq(ba.docFormatLabel({ mime_type: "text/markdown", title: "spec.md" }), "MD");
  eq(ba.docFormatLabel({ mime_type: "image/svg+xml" }), "SVG");
  eq(ba.docFormatLabel({ mime_type: "image/png" }), "IMG");
  eq(ba.docFormatLabel({ title: "paper.pdf" }), "PDF");
  eq(ba.docFormatLabel({ mime_type: "text/plain", file_path: "notes.txt" }), "TXT");
  eq(ba.docFormatLabel({ title: "changes.diff" }), "DIFF");
  eq(ba.docFormatLabel({}), "FILE");
  eq(ba.docFormatLabel(null), "FILE");
});

check("is_document_attachment", () => {
  assert(ba.isDocumentAttachment({ id: "1", mime_type: "text/html" }), "html report is a document");
  assert(ba.isDocumentAttachment({ id: "2", title: "launch-spec.md" }), "markdown doc");
  assert(ba.isDocumentAttachment({ id: "3", kind: "report" }), "report kind");
  assert(ba.isDocumentAttachment({ id: "4", mime_type: "application/pdf" }), "pdf");
  assert(ba.isDocumentAttachment({ id: "5", kind: "mockup", mime_type: "image/png" }), "mockup image");
  assert(ba.isDocumentAttachment({ id: "6", kind: "other", title: "security-audit-2026.html" }), "audit html");
  assert(!ba.isDocumentAttachment({ id: "7", kind: "screenshot", title: "shot.png", mime_type: "image/png" }), "plain screenshot excluded");
  assert(!ba.isDocumentAttachment({ id: "8", kind: "diff", title: "changes.diff" }), "diff excluded");
  assert(!ba.isDocumentAttachment({ id: "9", kind: "other", title: "bundle.zip", mime_type: "application/zip" }), "binary excluded");
  eq(ba.isDocumentAttachment(null), false);
});

check("docs_reports_section", () => {
  const state = { beadId: "wp-5", attachments: [
    { id: "d1", kind: "report", stage: "build", title: "Weekly <b>Report</b>", mime_type: "text/html",
      summary: "All green", size_bytes: 2048, created_at: "2026-12-22T09:00:00Z",
      author: { handle: "torin", kind: "human" }, source: { origin: "chat_card" } },
    { id: "d2", kind: "doc", stage: "review", title: "spec.md", mime_type: "text/markdown" },
    { id: "s1", kind: "screenshot", stage: "build", title: "shot.png", mime_type: "image/png" },
  ] };
  const html = ba.buildDocsReportsHtml(state);
  has(html, "ba-docs-list");
  has(html, 'data-ba-doc-att="d1"');
  has(html, 'data-ba-doc-att="d2"');
  assert(html.indexOf('data-ba-doc-att="s1"') === -1, "screenshot leaked into documents");
  has(html, "ba-format-badge");
  has(html, "ba-fmt-html");
  has(html, "ba-fmt-md");
  has(html, ">HTML<");
  has(html, ">MD<");
  has(html, "ba-kind-report");
  has(html, "ba-stage-build");
  has(html, "Weekly &lt;b&gt;Report&lt;/b&gt;"); // title XSS-escaped
  assert(html.indexOf("<b>Report</b>") === -1, "unescaped title markup");
  has(html, "All green");
  has(html, "via chat_card");
  has(html, 'data-ba-preview="d1"');
  has(html, 'data-ba-preview-bead="wp-5"');
  has(html, 'data-ba-fullscreen="1"');
  has(html, "Full Screen");
  has(html, "Preview");
  const empty = ba.buildDocsReportsHtml({ beadId: "wp-5", attachments: [] });
  has(empty, "ba-empty-docs");
  has(empty, "No documents or reports");
  const loading = ba.buildDocsReportsHtml({ beadId: "wp-5", loading: true, attachments: [] });
  has(loading, "ba-loading");
  const err = ba.buildDocsReportsHtml({ beadId: "wp-5", error: "boom", attachments: [] });
  has(err, "ba-error");
  has(err, "Retry");
});

check("docs_section_in_show_cards", () => {
  const html = ba.buildShowCardsHtml("wp-6", {
    attachments: [
      { id: "r1", kind: "report", stage: "build", title: "Audit report.html", mime_type: "text/html" },
      { id: "p1", kind: "screenshot", stage: "build", title: "shot.png", mime_type: "image/png" },
    ],
    story: [], projectId: "p1",
  });
  has(html, "ba-docs-card");
  has(html, "Documents &amp; Reports");
  has(html, 'data-ba-docs-count="wp-6"');
  has(html, 'data-ba-docs-slot="wp-6"');
  has(html, "1 attached");
  has(html, "/ 2"); // count-of-total hint when documents < all attachments
  // the documents section leads the bead view; existing cards are preserved
  assert(html.indexOf("ba-docs-card") < html.indexOf("ba-story-card"), "docs must lead");
  assert(html.indexOf("ba-story-card") < html.indexOf("ba-gallery-card"), "story before gallery");
  has(html, "Progression Story");
  has(html, "Attachments");
  has(html, 'data-ba-head-count="wp-6"');
  const evil = ba.buildShowCardsHtml('wp"onload=alert(1)', { attachments: [{ id: "a", kind: "doc", title: "x.md" }], story: [], projectId: "" });
  assert(evil.indexOf('data-ba-docs-count="wp"onload') === -1, "attribute breakout in docs section");
  has(evil, 'data-ba-docs-count="wp&quot;onload=alert(1)"');
});

/* --- wp-ew5.4: preview modal Full-Screen toggle --- */
check("modal_fullscreen_button", () => {
  const m = ba.modalHtml();
  has(m, "data-ba-fullscreen-toggle");
  has(m, 'aria-pressed="false"');
  has(m, 'title="Full Screen"');
  has(m, "ba-fullscreen-label");
  has(m, ">Full Screen<");
  // every existing modal marker is preserved
  has(m, "data-ba-modal-title");
  has(m, "data-ba-modal-badges");
  has(m, "data-ba-modal-download");
  has(m, "data-ba-modal-close");
  has(m, "data-ba-modal-body");
  has(m, "data-ba-modal-status");
  const on = ba.fullscreenToggleHtml(true);
  has(on, 'aria-pressed="true"');
  has(on, "Exit Full Screen");
  has(on, 'title="Exit Full Screen"');
  const off = ba.fullscreenToggleHtml(false);
  has(off, 'aria-pressed="false"');
  has(off, ">Full Screen<");
  assert(off.indexOf("Exit Full Screen") === -1, "off state must not say Exit");
});

check("fullscreen_state_toggle", () => {
  const calls = [];
  const stub = {
    classList: { toggle: function (cls, on) { calls.push([cls, Boolean(on)]); } },
    setAttribute: function (k, v) { calls.push([k, String(v)]); },
  };
  eq(ba.applyFullscreenState(stub, true), true);
  eq(calls.length, 2);
  eq(calls[0], ["is-fullscreen", true]);
  eq(calls[1], ["data-fullscreen", "true"]);
  calls.length = 0;
  eq(ba.applyFullscreenState(stub, false), false);
  eq(calls[0], ["is-fullscreen", false]);
  eq(calls[1], ["data-fullscreen", "false"]);
  calls.length = 0;
  eq(ba.applyFullscreenState(null, true), false, "null element is a no-op");
  eq(calls.length, 0);
});

check("escape_action", () => {
  eq(ba.escapeAction({ previewOpen: true, pickerOpen: false, fullscreen: true }), "exit-fullscreen");
  eq(ba.escapeAction({ previewOpen: true, pickerOpen: false, fullscreen: false }), "close-preview");
  eq(ba.escapeAction({ previewOpen: false, pickerOpen: true }), "close-picker");
  eq(ba.escapeAction({}), "none");
  eq(ba.escapeAction(null), "none");
});

for (const r of results) {
  if (r.ok) console.log("CHECK|" + r.name + "|PASS");
  else console.log("CHECK|" + r.name + "|FAIL|" + r.msg.replace(/\r?\n/g, " "));
}
const failed = results.filter((r) => !r.ok).length;
console.log("SUMMARY|" + (results.length - failed) + "|" + results.length);
process.exit(failed ? 1 : 0);
"""


@pytest.fixture(scope="module")
def node_results():
    """Run the whole Node driver once; map check-name -> (ok, message)."""
    if not NODE_AVAILABLE:
        return None
    if not MODULE_JS.exists():
        return None
    with tempfile.TemporaryDirectory(prefix="ba-ui-driver-") as td:
        driver = pathlib.Path(td) / "driver.js"
        driver.write_text(_DRIVER_JS, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [shutil.which("node"), str(driver), str(MODULE_JS)],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=td,
        )
    out = {}
    summary = None
    for line in proc.stdout.splitlines():
        if not line.startswith("CHECK|"):
            if line.startswith("SUMMARY|"):
                parts = line.split("|")
                summary = (int(parts[1]), int(parts[2]))
            continue
        parts = line.split("|", 3)
        name, status = parts[1], parts[2]
        msg = parts[3] if len(parts) > 3 else ""
        out[name] = (status == "PASS", msg)
    if proc.returncode != 0 and not out:
        pytest.fail(
            "node driver produced no results (rc=%s)\nstdout:%s\nstderr:%s"
            % (proc.returncode, proc.stdout[-2000:], proc.stderr[-2000:])
        )
    # Do not assert here: per-check tests below report the exact failure.
    return out


def _need(results):
    if results is None:
        pytest.skip("node unavailable or module missing")


def _assert_check(results, name):
    _need(results)
    entry = results.get(name)
    assert entry is not None, "check %r never ran" % name
    ok, msg = entry
    assert ok, "check %r failed: %s" % (name, msg)


# ---------------------------------------------------------------------------
# 1. Node driver tests
# ---------------------------------------------------------------------------

def test_module_contract_constants(node_results):
    for name in ("version", "stage_order_matches_backend",
                 "kind_meta_matches_backend", "max_snapshot_bytes_10mb"):
        _assert_check(node_results, name)


def test_module_sanitizers(node_results):
    for name in ("escape_html_blocks_xss", "sanitize_http_url", "story_ref_sanitizes_links"):
        _assert_check(node_results, name)


def test_module_classification(node_results):
    for name in ("classify_preview", "guess_kind", "build_title_from_html"):
        _assert_check(node_results, name)


def test_module_text_helpers(node_results):
    for name in ("truncate_and_hash", "format_bytes"):
        _assert_check(node_results, name)


def test_module_count_pill(node_results):
    _assert_check(node_results, "count_pill_and_attachment_count")
    _assert_check(node_results, "normalize_drops_bad_records")


def test_module_story(node_results):
    _assert_check(node_results, "story_html")


def test_module_gallery(node_results):
    _assert_check(node_results, "gallery_states")
    _assert_check(node_results, "attachment_card_pointer_chip")


def test_module_picker(node_results):
    _assert_check(node_results, "picker_rows")


def test_module_fence_wording(node_results):
    _assert_check(node_results, "describe_attach_result_fences")


def test_module_upload_payload(node_results):
    _assert_check(node_results, "upload_payload")


def test_module_attach_registry(node_results):
    _assert_check(node_results, "attach_buttons_and_registry")


def test_module_show_cards(node_results):
    _assert_check(node_results, "show_cards_html")
    _assert_check(node_results, "attachment_file_name")


def test_module_node_safety(node_results):
    _assert_check(node_results, "node_safety_no_dom")


def test_module_documents_reports(node_results):
    for name in ("doc_format_label", "is_document_attachment",
                 "docs_reports_section", "docs_section_in_show_cards"):
        _assert_check(node_results, name)


def test_module_fullscreen_toggle(node_results):
    for name in ("modal_fullscreen_button", "fullscreen_state_toggle",
                 "escape_action"):
        _assert_check(node_results, name)


def test_all_node_checks_passed(node_results):
    _need(node_results)
    failed = sorted(name for name, (ok, msg) in node_results.items() if not ok)
    assert not failed, "failed node checks: %s" % json.dumps(
        {name: node_results[name][1] for name in failed}, indent=1)
    # the driver defines exactly these checks; catch a silently-dropped one
    assert len(node_results) >= 20, "driver ran only %d checks" % len(node_results)


# ---------------------------------------------------------------------------
# 2. Static integration: hooks, preserved DOM, zero DOM loss
# ---------------------------------------------------------------------------

SCRIPT_TAG = '<script src="/js/bead-attachments.js"></script>'


def test_module_file_shape():
    assert MODULE_JS.exists(), "bead-attachments.js missing"
    assert MODULE_SRC.startswith("/*") or "(function" in MODULE_SRC[:2000], "UMD wrapper missing"
    assert "module.exports" in MODULE_SRC
    assert "WolfeDenBeadAttachments" in MODULE_SRC
    # every pure helper the hooks + tests rely on is exported
    for name in ("beadShowHtml", "chatCardAttachHtml", "artifactAttachHtml",
                 "inboxAttachButtonHtml", "countPillHtml", "buildStoryHtml",
                 "buildGalleryHtml", "describeAttachResult", "buildUploadPayload"):
        assert (name + ":") in MODULE_SRC, "export missing: " + name


def test_script_tag_present_and_ordered():
    assert INDEX_SRC.count(SCRIPT_TAG) == 1, "script tag must appear exactly once"
    i_vi = INDEX_SRC.index('<script src="/js/visual-inbox.js"></script>')
    i_ba = INDEX_SRC.index(SCRIPT_TAG)
    i_tl = INDEX_SRC.index('<script src="/js/beads-timeline.js"></script>')
    assert i_vi < i_ba < i_tl, "bead-attachments.js must load after visual-inbox.js"


def test_six_hook_points_present():
    hooks = (
        "window.WolfeDenBeadAttachments.chatCardAttachHtml",   # buildHtmlReportCardHtml
        "window.WolfeDenBeadAttachments.countPillHtml",        # renderPrettyBeadSummaryHtml + buildBeadCard
        "window.WolfeDenBeadAttachments.artifactAttachHtml",   # buildArtifactStageHtml
        "window.WolfeDenBeadAttachments.beadShowHtml",         # renderBeadShowPage
    )
    for h in hooks:
        assert h in INDEX_SRC, "missing hook: " + h
    # both countPillHtml hooks (preview deck summary + kanban bead card)
    assert INDEX_SRC.count("window.WolfeDenBeadAttachments.countPillHtml") >= 2
    # every hook is guarded for Node-extracted IIFE tests (zero ReferenceError)
    guard_count = INDEX_SRC.count('typeof window !== "undefined" && window.WolfeDenBeadAttachments')
    assert guard_count >= 5, "expected >=5 guarded hooks, found %d" % guard_count


def test_preserved_dom_markers():
    markers = (
        'id="beadShowBody"',
        'id="beadsProjectSelect"',
        'id="beadShowIdChip"',
        'data-artifact-action="download"',
        'data-artifact-action="copy"',
        'data-artifact-action="fullscreen"',
        'class="bead-context-row"',
        'html-report-head-right',
        'bead-show-main',
        'bead-pretty-updated',
        'data-focus-bead=',
    )
    for m in markers:
        assert m in INDEX_SRC, "preserved marker lost: " + m
    # visual-inbox.js untouched (sibling beta wp-06a.13 owns it)
    if VISUAL_INBOX_JS.exists():
        vi = VISUAL_INBOX_JS.read_text(encoding="utf-8")
        assert "inbox-viewer-actions" in vi, "inbox viewer actions class missing"


def _diff_lines(args):
    proc = _git(args)
    assert proc.returncode == 0, "git %s failed: %s" % (args, proc.stderr.decode("utf-8", "replace"))
    return proc.stdout.decode("utf-8", "replace")


# The only three index.html lines this feature may remove: each is replaced by
# itself + a guarded hook expression (token-for-token preserved below).
_REPLACED_PAIRS = (
    (
        """+ '</span><span class="html-report-head-right">' + segHtml + panelBtn + expandBtn + copyBtn + '</span></div>'""",
        (
            """+ '</span><span class="html-report-head-right">' + segHtml + panelBtn + expandBtn + copyBtn""",
            """+ (typeof window !== "undefined" && window.WolfeDenBeadAttachments && window.WolfeDenBeadAttachments.chatCardAttachHtml ? window.WolfeDenBeadAttachments.chatCardAttachHtml(cardKey, rawCode, normLang, streaming) : "") + '</span></div>'""",
        ),
    ),
    (
        """const contextHtml = '<div class="bead-context-row">' + renderOwnerChipHtml(bead) + packHtml + renderPrPillHtml(bead) + renderBeadEtaPillHtml(bead, colKey) + "</div>";""",
        (
            """const contextHtml = '<div class="bead-context-row">' + renderOwnerChipHtml(bead) + packHtml + renderPrPillHtml(bead) + renderBeadEtaPillHtml(bead, colKey)""",
            """+ (typeof window !== "undefined" && window.WolfeDenBeadAttachments && window.WolfeDenBeadAttachments.countPillHtml ? window.WolfeDenBeadAttachments.countPillHtml(bead) : "") + "</div>";""",
        ),
    ),
    (
        """+ '<div class="bead-show-main">' + dossierCard + depsCard + timelineCard + "</div>\"""",
        (
            """+ '<div class="bead-show-main">' + dossierCard + depsCard + timelineCard""",
            """+ (typeof window !== "undefined" && window.WolfeDenBeadAttachments && window.WolfeDenBeadAttachments.beadShowHtml ? window.WolfeDenBeadAttachments.beadShowHtml(bead, we, bid) : "") + "</div>\"""",
        ),
    ),
)

_TOKEN_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")


def _tokens(line):
    return set(_TOKEN_RE.findall(line))


def test_zero_dom_loss_in_index_html():
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    numstat = _diff_lines(["diff", "--numstat", "HEAD", "--", "packages/wolfeden/index.html"]).strip()
    if not numstat:
        pytest.skip("no index.html diff (already committed?)")
    added_s, deleted_s, _path = numstat.split("\t")[:3]
    added, deleted = int(added_s), int(deleted_s)
    assert deleted <= 4, "too many deleted lines (%d) — expected <=3 hook replacements" % deleted
    assert added <= 16, "too many added lines (%d) — monolith hooks must stay tiny" % added

    diff_text = _diff_lines(["diff", "--unified=0", "HEAD", "--", "packages/wolfeden/index.html"])
    removed = [l[1:].strip() for l in diff_text.splitlines()
               if l.startswith("-") and not l.startswith("---")]
    added_lines = [l[1:].strip() for l in diff_text.splitlines()
                   if l.startswith("+") and not l.startswith("+++")]

    known_old = {old.strip() for old, _new in _REPLACED_PAIRS}
    for r in removed:
        assert r in known_old, "unexpected removed line (possible DOM loss): " + r
    assert len(removed) == len(known_old), "expected exactly %d hook replacements" % len(known_old)

    # each replacement preserves the old line's tokens and exists verbatim in the file
    for old, new_lines in _REPLACED_PAIRS:
        old_toks = _tokens(old)
        new_toks = set()
        for n in new_lines:
            new_toks |= _tokens(n)
            assert n in INDEX_SRC, "replacement line not found in index.html: " + n[:80]
        lost = old_toks - new_toks
        assert not lost, "tokens lost from replaced line: %s" % sorted(lost)

    # every other added line must be feature-marked (hook guard, script tag, comment,
    # or the tiny pretty-summary pill block)
    replacement_lines = {n.strip() for _old, news in _REPLACED_PAIRS for n in news}
    allowed_fragments = {"}", "if (baPill) metaParts.push(baPill);"}
    for a in added_lines:
        if a in replacement_lines:
            continue
        ok = ("WolfeDenBeadAttachments" in a or "bead-attachments.js" in a
              or "wp-ew5.2" in a or a in allowed_fragments)
        assert ok, "unexplained added line: " + a


def test_sibling_files_untouched():
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    names = _diff_lines(["diff", "--name-only", "HEAD"]).split()
    assert "packages/wolfeden/js/visual-inbox.js" not in names, \
        "visual-inbox.js must stay untouched (sibling beta wp-06a.13 conflict risk)"
    assert "packages/wolfeden/server.py" not in names, "server.py must stay untouched"


# ---------------------------------------------------------------------------
# 3. Responsive + security static audits
# ---------------------------------------------------------------------------

def test_responsive_breakpoints():
    assert "@media" in MODULE_SRC
    for bp in ("max-width:1024px", "max-width:640px", "max-width:480px"):
        assert bp in MODULE_SRC, "missing breakpoint: " + bp


def test_responsive_no_overflow():
    # fluid gallery grid, clamped popover/modal, mobile bottom-sheet
    assert "repeat(auto-fill,minmax(230px,1fr))" in MODULE_SRC
    assert "minmax(190px" in MODULE_SRC, "tablet grid step missing"
    assert "width:min(360px,calc(100vw - 24px))" in MODULE_SRC, "popover must clamp to viewport"
    assert "max-width:min(480px,calc(100vw - 32px))" in MODULE_SRC, "toast must clamp to viewport"
    assert "overflow-wrap:anywhere" in MODULE_SRC
    assert "overflow-x" in MODULE_SRC, "mobile filter rows must scroll, not overflow"
    assert "ba-pop-sheet" in MODULE_SRC, "phone bottom-sheet mode missing"


def test_responsive_touch_targets():
    assert "min-height:30px" in MODULE_SRC, "pill touch target too small on mobile"
    assert "prefers-reduced-motion" in MODULE_SRC


def test_z_index_budget_above_existing_max():
    # the app's existing max z-index is 1400; module layers sit above it
    for z in ("z-index:1450", "z-index:1500", "z-index:1550"):
        assert z in MODULE_SRC, "missing layer: " + z


def test_preview_iframe_hard_sandboxed():
    assert 'setAttribute("sandbox", "allow-scripts")' in MODULE_SRC
    assert "allow-same-origin" not in MODULE_SRC
    assert "allow-top-navigation" not in MODULE_SRC
    assert "referrerpolicy" in MODULE_SRC
    assert ".srcdoc = srcdoc" in MODULE_SRC, "srcdoc must be set as a property, not an attribute"


def test_no_dangerous_sinks():
    assert "eval(" not in MODULE_SRC
    assert "new Function(" not in MODULE_SRC
    assert "document.write" not in MODULE_SRC


# ---------------------------------------------------------------------------
# 3b. wp-ew5.4 static audits: Documents & Reports + Full-Screen preview modal
# ---------------------------------------------------------------------------

def test_documents_reports_section_css():
    assert "ba-docs-card" in MODULE_SRC
    assert "Documents &amp; Reports" in MODULE_SRC
    assert "ba-docs-count" in MODULE_SRC
    assert "attached" in MODULE_SRC
    assert "data-ba-docs-slot" in MODULE_SRC
    assert "data-ba-doc-att" in MODULE_SRC
    assert "ba-format-badge" in MODULE_SRC
    for fmt in ("ba-fmt-html", "ba-fmt-md", "ba-fmt-svg", "ba-fmt-pdf",
                "ba-fmt-img", "ba-fmt-txt"):
        assert fmt in MODULE_SRC, "missing format badge style: " + fmt
    assert "ba-doc-btn" in MODULE_SRC
    assert "ba-doc-fs-btn" in MODULE_SRC
    assert 'data-ba-fullscreen="1"' in MODULE_SRC
    assert "ba-doc-summary" in MODULE_SRC
    assert "ba-doc-meta" in MODULE_SRC


def test_fullscreen_toggle_css_and_markers():
    # toggle button markup + accessible state
    assert "data-ba-fullscreen-toggle" in MODULE_SRC
    assert "aria-pressed" in MODULE_SRC
    assert "Full Screen" in MODULE_SRC
    assert "Exit Full Screen" in MODULE_SRC
    # full-viewport expansion rules
    assert ".ba-modal.is-fullscreen" in MODULE_SRC
    assert "width:100vw" in MODULE_SRC
    assert "height:100vh" in MODULE_SRC
    assert "max-width:100vw" in MODULE_SRC
    assert "max-height:100vh" in MODULE_SRC
    assert "border-radius:0" in MODULE_SRC
    assert "margin:0" in MODULE_SRC
    assert "inset:0" in MODULE_SRC
    # state is mirrored onto data-fullscreen for hooks/tests
    assert 'setAttribute("data-fullscreen"' in MODULE_SRC
    assert '"is-fullscreen"' in MODULE_SRC
    # sandboxed HTML reports fill the screen; markdown gets a reading column
    assert "flex:1 1 auto" in MODULE_SRC
    assert "max-width:960px" in MODULE_SRC
    # safe-area padding on phones/tablets, no horizontal overflow
    assert "env(safe-area-inset-top)" in MODULE_SRC
    assert "env(safe-area-inset-left)" in MODULE_SRC
    assert "env(safe-area-inset-right)" in MODULE_SRC


def test_fullscreen_escape_then_close():
    # ESC wiring: full-screen shrinks first (modal stays open), second ESC
    # closes; the close button works from either state; close resets state.
    assert "escapeAction({" in MODULE_SRC
    assert "exit-fullscreen" in MODULE_SRC
    assert "close-preview" in MODULE_SRC
    assert 'action === "exit-fullscreen"' in MODULE_SRC
    assert 'action === "close-preview"' in MODULE_SRC
    assert "setModalFullscreen(false); // reset" in MODULE_SRC
    # openPreview accepts { fullscreen: true } for direct full-screen opens
    assert "function openPreview(beadId, attId, opts)" in MODULE_SRC
    assert "setModalFullscreen(Boolean(o.fullscreen))" in MODULE_SRC


def test_light_theme_parity_selectors():
    # all three light-theme selectors (themes.js / scaling-charts.js pattern)
    assert ':root[data-theme="light"]' in MODULE_SRC
    assert "body.theme-light" in MODULE_SRC
    assert "body.light" in MODULE_SRC
    # the new surfaces ride the app's theme variables (dark + light parity)
    for var in ("--bg", "--surface", "--text", "--muted", "--border", "--accent"):
        assert ("var(" + var + ",") in MODULE_SRC, "missing theme variable: %s" % var


def test_fullscreen_no_external_resources():
    # zero external CDNs: every asset is inline or app-local
    for cdn in ("cdn.", "unpkg.com", "jsdelivr", "cdnjs."):
        assert cdn not in MODULE_SRC, "external CDN reference: " + cdn
    # no hardcoded PT/PST/PDT timezone literals (Intl local time only)
    for tz in ('"PT"', '"PST"', '"PDT"', "'PT'", "'PST'", "'PDT'"):
        assert tz not in MODULE_SRC, "hardcoded timezone literal: " + tz


# ---------------------------------------------------------------------------
# 4. Monolith Freeze gate on the working diff (hermetic --diff-file mode)
# ---------------------------------------------------------------------------

def test_monolith_freeze_working_diff(tmp_path):
    if not FREEZE_SCRIPT.exists():
        pytest.skip("check-monolith-freeze.py not present")
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    diff_text = _diff_lines([
        "diff", "--unified=3", "HEAD", "--",
        "packages/wolfeden/index.html", "packages/wolfeden/server.py",
    ])
    diff_path = tmp_path / "working.diff"
    diff_path.write_text(diff_text.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
    proc = subprocess.run(
        [sys.executable, str(FREEZE_SCRIPT), "--diff-file", str(diff_path), "--strict", "--json"],
        capture_output=True,
        cwd=str(tmp_path),
        timeout=120,
    )
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace")
    assert proc.returncode == 0, "monolith freeze failed:\n%s\n%s" % (stdout, stderr)
    report = json.loads(stdout)
    assert report["counts"]["violations"] == 0, report