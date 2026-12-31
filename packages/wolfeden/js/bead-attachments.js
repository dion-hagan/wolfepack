/* WolfeDen Bead Attachments & Progression Story module (wp-ew5.2)
 * UMD module exporting pure helpers for Node.js unit tests (module.exports)
 * and the browser controller (window.WolfeDenBeadAttachments).
 *
 * Surfaces, per the wp-ew5.2 brief:
 *  - Stage-badged chronological Progression Story (from bead.wolfeden.story)
 *  - Prominent Documents & Reports section at the top of the bead detail
 *    view (wp-ew5.4): every attached HTML/MD/SVG/PDF report, spec, audit,
 *    mockup or retro as a card with format badge, kind/stage pills, summary
 *    and one-click Preview + Full-Screen actions
 *  - Preview modal with a Full-Screen / Maximize toggle (wp-ew5.4):
 *    100vw x 100vh reading area for sandboxed HTML reports and Markdown
 *    docs; Escape exits Full-Screen first, then closes the modal
 *  - Filterable Attachment Gallery with API-backed safe previews
 *    (HTML/SVG in a sandboxed iframe, image, markdown, PDF, text, binary)
 *  - Drag/drop + file-picker upload (10 MB snapshot cap; backend fences kept)
 *  - One-click "Attach to Bead" from chat HTML report cards, Visual Output
 *    Inbox viewers and the right-sidebar Artifacts panel (bead picker popover)
 *  - Attachment count pill on bead cards and the inline Preview Deck
 *
 * Integration style: index.html carries only tiny guarded one-line hooks that
 * call into this module (script tag, count-pill, chat-card button, artifact
 * button, bead-show section). Every hook degrades to "" when this module is
 * absent, and every helper here is Node-safe (no top-level DOM access).
 *
 * Backend contract (packages/wolfeden/beads_attachments.py + _routes.py):
 *  - GET  /api/beads/<id>?project_id=   -> bead.wolfeden.{attachments,story,attachment_count}
 *  - GET  /api/beads/<id>/attachments/<att_id>/content?project_id=
 *                                       -> raw bytes; sandbox CSP for HTML/SVG/XML
 *  - POST /api/beads/<id>/attachments   -> 201 created / 200 deduped / 403 fence / 400 invalid
 *  - Kinds:  mockup|design|report|screenshot|diff|diagram|doc|other
 *  - Stages: scoping|design|build|review|verification|closed
 *  - Source origins: upload|chat_card|visual_inbox|artifact|cli|auto_capture
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenBeadAttachments = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const VERSION = "wp-ew5.2";
  const STYLE_ID = "wdBeadAttachmentsStyles";
  const MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024; // mirrors beads_attachments.MAX_SNAPSHOT_BYTES
  const LAST_TARGET_KEY = "wolfeden_ba_last_target_v1";
  const SOURCE_CAP = 240; // registered chat/artifact sources kept for attach clicks
  const MAX_FILES_PER_DROP = 10;
  const PICKER_LIST_CAP = 500;
  const PICKER_RENDER_CAP = 60;

  const STAGE_ORDER = Object.freeze(["scoping", "design", "build", "review", "verification", "closed"]);
  const STAGE_META = Object.freeze({
    scoping: Object.freeze({ label: "Scoping", cls: "ba-stage-scoping" }),
    design: Object.freeze({ label: "Design", cls: "ba-stage-design" }),
    build: Object.freeze({ label: "Build", cls: "ba-stage-build" }),
    review: Object.freeze({ label: "Review", cls: "ba-stage-review" }),
    verification: Object.freeze({ label: "Verification", cls: "ba-stage-verification" }),
    closed: Object.freeze({ label: "Closed", cls: "ba-stage-closed" }),
  });
  const KIND_META = Object.freeze({
    mockup: Object.freeze({ label: "Mockup", cls: "ba-kind-mockup", icon: "mockup" }),
    design: Object.freeze({ label: "Design", cls: "ba-kind-design", icon: "design" }),
    report: Object.freeze({ label: "Report", cls: "ba-kind-report", icon: "report" }),
    screenshot: Object.freeze({ label: "Screenshot", cls: "ba-kind-screenshot", icon: "image" }),
    diff: Object.freeze({ label: "Diff", cls: "ba-kind-diff", icon: "diff" }),
    diagram: Object.freeze({ label: "Diagram", cls: "ba-kind-diagram", icon: "diagram" }),
    doc: Object.freeze({ label: "Doc", cls: "ba-kind-doc", icon: "doc" }),
    other: Object.freeze({ label: "Other", cls: "ba-kind-other", icon: "other" }),
  });
  const EVENT_META = Object.freeze({
    created: Object.freeze({ label: "Created", cls: "ba-ev-created" }),
    status: Object.freeze({ label: "Status", cls: "ba-ev-status" }),
    note: Object.freeze({ label: "Note", cls: "ba-ev-note" }),
    pr: Object.freeze({ label: "Pull request", cls: "ba-ev-pr" }),
    ci: Object.freeze({ label: "CI", cls: "ba-ev-ci" }),
    attachment: Object.freeze({ label: "Attachment", cls: "ba-ev-attachment" }),
    closed: Object.freeze({ label: "Closed", cls: "ba-ev-closed" }),
  });
  const AUTHOR_META = Object.freeze({
    human: Object.freeze({ label: "Human", cls: "ba-author-human" }),
    agent: Object.freeze({ label: "Agent", cls: "ba-author-agent" }),
    system: Object.freeze({ label: "System", cls: "ba-author-system" }),
  });

  // Small stroke-only glyphs (currentColor, 16x16 viewBox). Decorative only.
  const ICON = Object.freeze({
    paperclip: '<svg class="ba-ic" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.6 5.2 5.9 9.9a1.7 1.7 0 0 0 2.4 2.4l5.2-5.2a3.5 3.5 0 1 0-5-5L3.6 7a5.3 5.3 0 0 0 7.5 7.5l3.3-3.3"/></svg>',
    image: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="12" height="10" rx="1.5"/><circle cx="6" cy="6.4" r="1.2"/><path d="M3 11.5 6.4 8l2.4 2.4L11 8.2l2 2.1"/></svg>',
    code: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4 3 8l3 4M10 4l3 4-3 4"/></svg>',
    report: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 1.8h5.5L13 5.3V14.2H4z"/><path d="M9.5 1.8v3.5H13"/><path d="M6 8.6h4M6 11.2h4"/></svg>',
    doc: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 1.8h5.5L13 5.3V14.2H4z"/><path d="M9.5 1.8v3.5H13"/></svg>',
    diff: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="5" height="10" rx="1"/><rect x="9" y="3" width="5" height="10" rx="1"/><path d="M4.5 8h-1M11.5 8h1"/></svg>',
    diagram: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="4" cy="4" r="1.7"/><circle cx="12" cy="4" r="1.7"/><circle cx="8" cy="12" r="1.7"/><path d="M5.4 5.2 7 10.4M10.6 5.2 9 10.4M5.7 4h4.6"/></svg>',
    mockup: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.4" y="2.4" width="11.2" height="11.2" rx="1.6"/><path d="M2.4 6h11.2M6 6v7.6"/></svg>',
    design: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.4" y="2.4" width="11.2" height="11.2" rx="1.6"/><circle cx="8" cy="8" r="2.6"/></svg>',
    screenshot: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="12" height="10" rx="1.5"/><circle cx="6" cy="6.4" r="1.2"/><path d="M3 11.5 6.4 8l2.4 2.4L11 8.2l2 2.1"/></svg>',
    other: '<svg class="ba-ic" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.4" y="2.4" width="11.2" height="11.2" rx="2"/><path d="M8 5.6v4.8M5.6 8h4.8"/></svg>',
    refresh: '<svg class="ba-ic" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.2 8a5.2 5.2 0 1 1-1.7-3.9"/><path d="M13.4 2.4v3.2h-3.2"/></svg>',
    upload: '<svg class="ba-ic" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 12.5V4M4.8 7.2 8 4l3.2 3.2"/><path d="M3.5 13.8h9"/></svg>',
    download: '<svg class="ba-ic" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 3.5v8M4.8 8.3 8 11.5l3.2-3.2"/><path d="M3.5 13.8h9"/></svg>',
    close: '<svg class="ba-ic" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>',
    expand: '<svg class="ba-ic" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 2H2v4M10 2h4v4M6 14H2v-4M10 14h4v-4"/></svg>',
    collapse: '<svg class="ba-ic" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 6h4V2M14 6h-4V2M2 10h4v4M14 10h-4v4"/></svg>',
    eye: '<svg class="ba-ic" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1.8 8S4 4.2 8 4.2 14.2 8 14.2 8 12 11.8 8 11.8 1.8 8 1.8 8z"/><circle cx="8" cy="8" r="1.7"/></svg>',
    docs: '<svg class="ba-ic" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.2" y="3.6" width="8.2" height="10.2" rx="1.2"/><path d="M5.6 3.6V2.6a1.2 1.2 0 0 1 1.2-1.2h5.6a1.2 1.2 0 0 1 1.2 1.2v8.2a1.2 1.2 0 0 1-1.2 1.2h-1"/><path d="M4.6 7.2h3.4M4.6 10h3.4"/></svg>',
  });

  /* ------------------------------------------------------------------
   * Pure text / value helpers (Node-safe, no DOM)
   * ------------------------------------------------------------------ */

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Only http(s) URLs may become links; everything else degrades to text.
  function sanitizeHttpUrl(url) {
    const raw = String(url == null ? "" : url).trim();
    if (!raw) return "";
    if (/^https?:\/\//i.test(raw)) return raw;
    return "";
  }

  function formatLocalTimestamp(isoUtc) {
    if (isoUtc == null || isoUtc === "") return "";
    const d = new Date(isoUtc);
    if (!Number.isFinite(d.getTime())) return "";
    try {
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
      }).format(d);
    } catch (_) {
      return "";
    }
  }

  function formatBytes(n) {
    if (n == null || n === "") return "";
    const num = Number(n);
    if (!Number.isFinite(num) || num < 0) return "";
    if (num < 1024) return num + " B";
    if (num < 1024 * 1024) return (num / 1024).toFixed(1) + " KB";
    return (num / (1024 * 1024)).toFixed(1) + " MB";
  }

  function pathBasename(filePath) {
    const p = String(filePath == null ? "" : filePath).trim();
    if (!p) return "";
    const parts = p.split(/[\\/]+/);
    return parts[parts.length - 1] || p;
  }

  function truncateText(str, max) {
    const s = String(str == null ? "" : str).replace(/\s+/g, " ").trim();
    const n = Number(max) > 0 ? Number(max) : 200;
    if (s.length <= n) return s;
    return s.slice(0, n - 1).replace(/\s+\S*$/, "") + "…";
  }

  // Deterministic djb2 -> base36, for stable source tokens in tests/Node.
  function shortHash(str) {
    const s = String(str == null ? "" : str);
    let h = 5381;
    for (let i = 0; i < s.length; i++) {
      h = ((h << 5) + h + s.charCodeAt(i)) >>> 0;
    }
    return h.toString(36);
  }

  function stageMeta(stage) {
    const key = String(stage == null ? "" : stage).trim().toLowerCase();
    if (Object.prototype.hasOwnProperty.call(STAGE_META, key)) return STAGE_META[key];
    return { label: key ? truncateText(key, 24) : "Unknown", cls: "ba-stage-unknown" };
  }

  function kindMeta(kind) {
    const key = String(kind == null ? "" : kind).trim().toLowerCase();
    if (Object.prototype.hasOwnProperty.call(KIND_META, key)) return KIND_META[key];
    return KIND_META.other;
  }

  function eventMeta(eventType) {
    const key = String(eventType == null ? "" : eventType).trim().toLowerCase();
    if (Object.prototype.hasOwnProperty.call(EVENT_META, key)) return EVENT_META[key];
    return { label: key ? truncateText(key, 24) : "Event", cls: "ba-ev-unknown" };
  }

  function authorMeta(authorKind) {
    const key = String(authorKind == null ? "" : authorKind).trim().toLowerCase();
    if (Object.prototype.hasOwnProperty.call(AUTHOR_META, key)) return AUTHOR_META[key];
    return { label: "Unknown", cls: "ba-author-system" };
  }

  function authorLabel(author) {
    const a = author && typeof author === "object" ? author : {};
    const handle = String(a.handle || a.display_name || a.displayName || "").trim();
    if (handle) return handle.charAt(0) === "@" ? handle : "@" + handle;
    const meta = authorMeta(a.kind);
    return meta.label.toLowerCase();
  }

  /* ------------------------------------------------------------------
   * Record normalization — older records may miss fields entirely
   * ------------------------------------------------------------------ */

  function normalizeAttachmentList(list) {
    if (!Array.isArray(list)) return [];
    const out = [];
    for (const item of list) {
      if (!item || typeof item !== "object") continue;
      const id = String(item.id || "").trim();
      if (!id) continue;
      out.push(item);
    }
    return out;
  }

  function normalizeStoryList(list) {
    if (!Array.isArray(list)) return [];
    const out = [];
    for (const item of list) {
      if (!item || typeof item !== "object") continue;
      out.push(item);
    }
    return out;
  }

  function attachmentCount(bead) {
    const we = bead && typeof bead === "object" && bead.wolfeden && typeof bead.wolfeden === "object"
      ? bead.wolfeden
      : null;
    if (!we) return 0;
    const n = Number(we.attachment_count);
    if (Number.isFinite(n) && n > 0) return Math.floor(n);
    if (Array.isArray(we.attachments)) return we.attachments.length;
    return 0;
  }

  /* ------------------------------------------------------------------
   * MIME / kind classification (preview routing + upload guessing)
   * ------------------------------------------------------------------ */

  // "iframe-html" | "image" | "pdf" | "markdown" | "text" | "binary"
  function classifyPreview(mime, fileName) {
    const m = String(mime == null ? "" : mime).trim().toLowerCase();
    const name = String(fileName == null ? "" : fileName).trim().toLowerCase();
    if (m === "text/html" || m === "application/xhtml+xml" || m === "image/svg+xml" || /\.x?html?$/.test(name)) return "iframe-html";
    if (m.indexOf("image/") === 0) return "image";
    if (m === "application/pdf" || /\.pdf$/.test(name)) return "pdf";
    if (m === "text/markdown" || m === "text/x-markdown" || /\.mdx?$/.test(name)) return "markdown";
    if (m.indexOf("text/") === 0 || m === "application/json" || m === "application/javascript"
      || m === "application/x-httpd-php" || /\.(txt|csv|log|json|ya?ml|py|js|ts|jsx|tsx|sh|ps1|css|sql|go|rs|rb|java|c|cpp|h|diff|patch)$/.test(name)) return "text";
    return "binary";
  }

  function guessMime(fileName) {
    const name = String(fileName == null ? "" : fileName).trim().toLowerCase();
    const base = pathBasename(name);
    const table = {
      html: "text/html", htm: "text/html", xhtml: "application/xhtml+xml",
      svg: "image/svg+xml", png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg",
      gif: "image/gif", webp: "image/webp", avif: "image/avif", bmp: "image/bmp",
      ico: "image/x-icon", pdf: "application/pdf",
      md: "text/markdown", markdown: "text/markdown",
      txt: "text/plain", csv: "text/csv", log: "text/plain", json: "application/json",
      yaml: "text/yaml", yml: "text/yaml", xml: "text/xml",
      diff: "text/x-diff", patch: "text/x-diff",
      py: "text/x-python", js: "text/javascript", ts: "text/typescript",
      sh: "text/x-shellscript", ps1: "text/x-powershell", css: "text/css",
      sql: "text/x-sql", go: "text/x-go", rs: "text/x-rust", rb: "text/x-ruby",
      java: "text/x-java", c: "text/x-c", cpp: "text/x-c++", h: "text/x-c",
      zip: "application/zip",
    };
    return table[base.split(".").pop() || ""] || "";
  }

  // Upload/attach kind guess: filename hints first, then MIME.
  function guessKind(fileName, mime) {
    const name = String(fileName == null ? "" : fileName).trim().toLowerCase();
    const m = String(mime == null ? "" : mime).trim().toLowerCase();
    if (/\.(diff|patch)$/.test(name) || m === "text/x-diff") return "diff";
    if (/mockup/.test(name)) return "mockup";
    if (/diagram/.test(name) || /\.(drawio|excalidraw)$/.test(name)) return "diagram";
    if (/screenshot/.test(name)) return "screenshot";
    if (/\.(md|mdx)$/.test(name) || m === "text/markdown") return "doc";
    if (/\.pdf$/.test(name) || m === "application/pdf") return "doc";
    if (m === "image/svg+xml") return "diagram";
    if (m.indexOf("image/") === 0) return "screenshot";
    if (m === "text/html" || m === "application/xhtml+xml") return "report";
    if (/\.x?html?$/.test(name)) return "report";
    if (/\.(svg)$/.test(name)) return "diagram";
    if (m.indexOf("text/") === 0) return "doc";
    return "other";
  }

  function extForMime(mime) {
    const m = String(mime == null ? "" : mime).trim().toLowerCase();
    const table = {
      "text/html": ".html", "application/xhtml+xml": ".xhtml", "image/svg+xml": ".svg",
      "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
      "application/pdf": ".pdf", "text/markdown": ".md", "text/plain": ".txt",
      "application/json": ".json", "text/x-diff": ".diff", "text/csv": ".csv",
    };
    if (Object.prototype.hasOwnProperty.call(table, m)) return table[m];
    const sub = m.split("/")[1] || "";
    return sub ? "." + sub.replace(/[^a-z0-9]+/g, "") : "";
  }

  // First <title>/<h1> text from an HTML/SVG fragment, for attachment titles.
  function buildTitleFromHtml(raw, fallback) {
    const s = String(raw == null ? "" : raw);
    const fb = String(fallback == null ? "" : fallback).trim() || "Attachment";
    let m = /<title[^>]*>([\s\S]*?)<\/title>/i.exec(s);
    if (!m) m = /<h1[^>]*>([\s\S]*?)<\/h1>/i.exec(s);
    if (m) {
      const text = String(m[1] || "")
        .replace(/<[^>]+>/g, " ")
        .replace(/&amp;/gi, "&").replace(/&lt;/gi, "<").replace(/&gt;/gi, ">")
        .replace(/&quot;/gi, '"').replace(/&#39;/gi, "'").replace(/&nbsp;/gi, " ")
        .replace(/\s+/g, " ").trim();
      if (text) return truncateText(text, 120);
    }
    // SVG documents often carry <svg><desc> or a data-title attribute.
    m = /<svg[^>]*(?:data-title|aria-label)="([^"]+)"/i.exec(s);
    if (m && String(m[1]).trim()) return truncateText(String(m[1]).trim(), 120);
    return truncateText(fb, 120);
  }

  /* ------------------------------------------------------------------
   * Pure HTML builders — attachment count pill
   * ------------------------------------------------------------------ */

  function countPillHtml(bead) {
    const n = attachmentCount(bead);
    if (n <= 0) return "";
    const label = n + (n === 1 ? " attachment" : " attachments");
    return '<span class="ba-count-pill" data-ba-count-pill="1" title="' + escapeHtml(label) + '">'
      + ICON.paperclip
      + '<span class="ba-count-n">' + n + "</span></span>";
  }

  function stageBadgeHtml(stage) {
    const meta = stageMeta(stage);
    return '<span class="ba-stage-badge ' + escapeHtml(meta.cls) + '">' + escapeHtml(meta.label) + "</span>";
  }

  function kindBadgeHtml(kind) {
    const meta = kindMeta(kind);
    return '<span class="ba-kind-badge ' + escapeHtml(meta.cls) + '">' + escapeHtml(meta.label) + "</span>";
  }

  function iconForKind(kind) {
    const meta = kindMeta(kind);
    return ICON[meta.icon] || ICON.other;
  }

  /* ------------------------------------------------------------------
   * Pure HTML builders — Progression Story
   * ------------------------------------------------------------------ */

  function renderStoryRefHtml(ref, beadId) {
    if (ref == null || ref === "") return "";
    if (typeof ref === "string") {
      const url = sanitizeHttpUrl(ref);
      if (url) {
        return '<a class="ba-story-ref" href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">' + escapeHtml(truncateText(ref, 60)) + "</a>";
      }
      return '<span class="ba-story-ref" title="' + escapeHtml(ref) + '">' + escapeHtml(truncateText(ref, 60)) + "</span>";
    }
    if (typeof ref !== "object") return "";
    const url = sanitizeHttpUrl(ref.url || ref.href || "");
    const labelRaw = String(ref.label || ref.title || ref.number || ref.ref || "").trim();
    const kind = String(ref.kind || ref.type || "").trim().toLowerCase();
    let label = labelRaw;
    if (!label && kind) label = kind;
    if (!label) return "";
    label = truncateText(label, 60);
    if (url) {
      return '<a class="ba-story-ref" href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">' + escapeHtml(label) + "</a>";
    }
    return '<span class="ba-story-ref" title="' + escapeHtml(kind || "reference") + '">' + escapeHtml(label) + "</span>";
  }

  function buildStoryItemHtml(item, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const beadId = String(o.beadId || "").trim();
    const it = item && typeof item === "object" ? item : {};
    const stage = stageMeta(it.stage);
    const ev = eventMeta(it.event_type);
    const when = formatLocalTimestamp(it.ts);
    const title = truncateText(String(it.title || "").trim(), 160);
    const summary = String(it.summary || "").trim();
    const authorHtml = (function () {
      const a = it.author && typeof it.author === "object" ? it.author : null;
      if (!a) return "";
      const am = authorMeta(a.kind);
      const label = authorLabel(a);
      return '<span class="ba-story-author ' + escapeHtml(am.cls) + '" title="' + escapeHtml(am.label) + '">' + escapeHtml(label) + "</span>";
    })();
    const refHtml = renderStoryRefHtml(it.ref, beadId);
    let previewBtn = "";
    const attId = String(it.attachment_id || "").trim();
    if (attId && beadId) {
      previewBtn = '<button type="button" class="ba-story-view-btn" data-ba-preview="' + escapeHtml(attId)
        + '" data-ba-preview-bead="' + escapeHtml(beadId) + '" title="Preview this attachment">View</button>';
    }
    let html = '<li class="ba-story-item" data-ba-story-item="' + escapeHtml(String(it.id || "")) + '">';
    html += '<span class="ba-story-stage-col">' + stageBadgeHtml(it.stage) + "</span>";
    html += '<div class="ba-story-main">';
    html += '<div class="ba-story-line1">'
      + '<span class="ba-event-dot ' + escapeHtml(ev.cls) + '" aria-hidden="true"></span>'
      + '<span class="ba-event-label ' + escapeHtml(ev.cls) + '">' + escapeHtml(ev.label) + "</span>"
      + (title ? '<span class="ba-story-title" title="' + escapeHtml(title) + '">' + escapeHtml(title) + "</span>" : "")
      + (when ? '<span class="ba-story-time">' + escapeHtml(when) + "</span>" : "")
      + "</div>";
    if (summary) {
      html += '<div class="ba-story-summary" title="' + escapeHtml(truncateText(summary, 400)) + '">' + escapeHtml(truncateText(summary, 400)) + "</div>";
    }
    const footBits = [authorHtml, refHtml, previewBtn].filter(Boolean);
    if (footBits.length) {
      html += '<div class="ba-story-foot">' + footBits.join("") + "</div>";
    }
    html += "</div></li>";
    return html;
  }

  function buildStoryHtml(items, opts) {
    const list = normalizeStoryList(items);
    if (!list.length) {
      return '<div class="ba-empty">No progression events yet — status changes, notes, pull requests and attachments appear here in order.</div>';
    }
    // The story list is strictly chronological (oldest first), so the <ol>
    // numbers 1..n top-down; `reversed` would number the oldest event last.
    let html = '<ol class="ba-story">';
    for (const item of list) {
      html += buildStoryItemHtml(item, opts);
    }
    html += "</ol>";
    return html;
  }

  /* ------------------------------------------------------------------
   * Pure HTML builders — Attachment Gallery
   * ------------------------------------------------------------------ */

  function buildFilterPillsHtml(list, attrName, activeValue, metaFn, allLabel) {
    let html = '<button type="button" class="ba-pill' + (activeValue === "all" ? " active" : "")
      + '" data-' + attrName + '="all" aria-pressed="' + (activeValue === "all" ? "true" : "false") + '">All</button>';
    for (const key of list) {
      const active = activeValue === key;
      const meta = metaFn(key);
      html += '<button type="button" class="ba-pill' + (active ? " active" : "")
        + '" data-' + attrName + '="' + escapeHtml(key) + '" aria-pressed="' + (active ? "true" : "false") + '" title="' + escapeHtml(meta.label) + '">'
        + escapeHtml(meta.label) + "</button>";
    }
    return html;
  }

  function distinctStages(attachments) {
    const seen = [];
    for (const att of attachments) {
      const st = String(att.stage || "").trim().toLowerCase();
      if (st && Object.prototype.hasOwnProperty.call(STAGE_META, st) && seen.indexOf(st) === -1) seen.push(st);
    }
    seen.sort(function (a, b) { return STAGE_ORDER.indexOf(a) - STAGE_ORDER.indexOf(b); });
    return seen;
  }

  function distinctKinds(attachments) {
    const seen = [];
    const order = Object.keys(KIND_META);
    for (const att of attachments) {
      const k = String(att.kind || "").trim().toLowerCase();
      if (k && Object.prototype.hasOwnProperty.call(KIND_META, k) && seen.indexOf(k) === -1) seen.push(k);
    }
    seen.sort(function (a, b) { return order.indexOf(a) - order.indexOf(b); });
    return seen;
  }

  function filterAttachments(attachments, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const kind = String(o.kind || "all").trim().toLowerCase();
    const stage = String(o.stage || "all").trim().toLowerCase();
    return normalizeAttachmentList(attachments).filter(function (att) {
      if (kind !== "all" && String(att.kind || "").trim().toLowerCase() !== kind) return false;
      if (stage !== "all" && String(att.stage || "").trim().toLowerCase() !== stage) return false;
      return true;
    });
  }

  function buildAttachmentCardHtml(att, beadId) {
    const a = att && typeof att === "object" ? att : {};
    const id = String(a.id || "").trim();
    const title = truncateText(String(a.title || pathBasename(a.file_path) || "Attachment").trim(), 120) || "Attachment";
    const meta = kindMeta(a.kind);
    const size = formatBytes(a.size_bytes);
    const when = formatLocalTimestamp(a.created_at);
    const author = authorLabel(a.author);
    const bits = [meta.label, size, when, author].filter(Boolean).join(" · ");
    const pointerChip = String(a.storage_mode || "").trim().toLowerCase() === "pointer"
      ? '<span class="ba-card-chip" title="Linked file — content served from its original path">linked</span>'
      : "";
    return '<article class="ba-card" data-ba-att="' + escapeHtml(id) + '">'
      + '<button type="button" class="ba-card-main" data-ba-preview="' + escapeHtml(id)
      + '" data-ba-preview-bead="' + escapeHtml(String(beadId || "").trim())
      + '" title="' + escapeHtml("Preview " + title) + '" aria-label="' + escapeHtml("Preview " + title) + '">'
      + '<span class="ba-card-thumb ba-thumb-' + escapeHtml(meta.cls.replace("ba-kind-", "")) + '">' + iconForKind(a.kind) + "</span>"
      + '<span class="ba-card-text">'
      + '<span class="ba-card-title">' + escapeHtml(title) + "</span>"
      + '<span class="ba-card-badges">' + stageBadgeHtml(a.stage) + pointerChip + "</span>"
      + '<span class="ba-card-meta">' + escapeHtml(bits) + "</span>"
      + "</span></button></article>";
  }

  function buildUploadRowsHtml(rows) {
    if (!Array.isArray(rows) || !rows.length) return "";
    let html = '<div class="ba-uploads" role="status">';
    for (const row of rows) {
      const r = row && typeof row === "object" ? row : {};
      const state = String(r.state || "pending");
      const glyph = state === "done" ? "✓" : state === "deduped" ? "=" : state === "error" ? "✕" : "…";
      html += '<div class="ba-upload-row ba-upload-' + escapeHtml(state) + '">'
        + '<span class="ba-upload-glyph" aria-hidden="true">' + glyph + "</span>"
        + '<span class="ba-upload-name" title="' + escapeHtml(String(r.name || "")) + '">' + escapeHtml(truncateText(String(r.name || ""), 60)) + "</span>"
        + '<span class="ba-upload-msg">' + escapeHtml(truncateText(String(r.message || state), 120)) + "</span>"
        + "</div>";
    }
    html += "</div>";
    return html;
  }

  // state: {beadId, projectId, attachments, loading, error, filterKind, filterStage, uploads, canUpload}
  function buildGalleryHtml(state) {
    const st = state && typeof state === "object" ? state : {};
    const beadId = String(st.beadId || "").trim();
    const all = normalizeAttachmentList(st.attachments);
    const filterKind = String(st.filterKind || "all").trim().toLowerCase() || "all";
    const filterStage = String(st.filterStage || "all").trim().toLowerCase() || "all";
    const visible = filterAttachments(all, { kind: filterKind, stage: filterStage });

    let head = '<div class="ba-gallery-head">';
    head += '<span class="ba-gallery-count">' + all.length + (all.length === 1 ? " attachment" : " attachments") + "</span>";
    if (all.length && visible.length !== all.length) {
      head += '<span class="ba-gallery-count is-filtered">showing ' + visible.length + "</span>";
    }
    head += '<span class="ba-gallery-spacer"></span>';
    head += '<button type="button" class="ba-ghost-btn" data-ba-refresh="' + escapeHtml(beadId) + '" title="Reload attachments and story from the server">' + ICON.refresh + "<span>Refresh</span></button>";
    const canUpload = st.canUpload !== false && Boolean(beadId);
    head += '<button type="button" class="ba-primary-btn" data-ba-upload-btn="1" data-ba-upload-bead="' + escapeHtml(beadId)
      + '" data-ba-upload-project="' + escapeHtml(String(st.projectId || "").trim())
      + '" data-ba-upload-stage="' + escapeHtml(filterStage === "all" ? "build" : filterStage)
      + '"' + (canUpload ? "" : " disabled")
      + ' title="' + escapeHtml(canUpload ? "Upload files as attachments (10 MB max each)" : "Select a project first") + '">'
      + ICON.upload + "<span>Upload</span></button>";
    head += "</div>";

    let filters = "";
    if (all.length) {
      const kinds = distinctKinds(all);
      const stages = distinctStages(all);
      filters = '<div class="ba-filters">';
      if (kinds.length > 1) {
        filters += '<div class="ba-filter-row" role="group" aria-label="Filter by kind">'
          + buildFilterPillsHtml(kinds, "ba-filter-kind", filterKind, kindMeta, "All kinds") + "</div>";
      }
      if (stages.length > 1) {
        filters += '<div class="ba-filter-row" role="group" aria-label="Filter by stage">'
          + buildFilterPillsHtml(stages, "ba-filter-stage", filterStage, stageMeta, "All stages") + "</div>";
      }
      filters += "</div>";
    }

    let body = "";
    if (st.loading) {
      body = '<div class="ba-loading" role="status"><span class="ba-shimmer-line"></span><span class="ba-shimmer-line short"></span><span class="ba-loading-note">Loading attachments…</span></div>';
    } else if (st.error) {
      body = '<div class="ba-error" role="alert"><span class="ba-error-msg">' + escapeHtml(truncateText(String(st.error), 200)) + "</span>"
        + '<button type="button" class="ba-ghost-btn" data-ba-refresh="' + escapeHtml(beadId) + '">Retry</button></div>';
    } else if (!all.length) {
      body = '<div class="ba-empty ba-empty-gallery">No attachments yet. Drop files anywhere on this card, or use Upload. '
        + "Reports, screenshots, diagrams, diffs and docs attached here show up in the bead's Progression Story.</div>";
    } else if (!visible.length) {
      body = '<div class="ba-empty">No attachments match these filters.</div>';
    } else {
      let grid = '<div class="ba-grid">';
      for (const att of visible) {
        grid += buildAttachmentCardHtml(att, beadId);
      }
      grid += "</div>";
      body = grid;
    }

    const uploads = buildUploadRowsHtml(st.uploads);
    const dropHint = '<div class="ba-dropzone-hint">' + ICON.paperclip + "<span>Drop files here to attach (10 MB max each)</span></div>";
    return head + filters + uploads + body + dropHint;
  }

  /* ------------------------------------------------------------------
   * Pure HTML builders — Documents & Reports (wp-ew5.4)
   * A prominent top-of-view section on the bead detail page that surfaces
   * every document-like attachment (HTML reports, Markdown specs, audits,
   * retros, mockups, PDFs, docs) with format badge, kind/stage pills and
   * one-click Preview + Full-Screen actions. The gallery and story keep
   * their own cards; this section is a curated, always-visible summary.
   * ------------------------------------------------------------------ */

  // Short format label for a document card badge: HTML | SVG | MD | PDF |
  // IMG | TXT | DIFF | <EXT> | FILE.
  function docFormatLabel(att) {
    const a = att && typeof att === "object" ? att : {};
    const mime = String(a.mime_type || "").trim().toLowerCase();
    const name = String(pathBasename(a.file_path) || a.title || "").trim().toLowerCase();
    const ext = name.indexOf(".") !== -1 ? name.split(".").pop() : "";
    if (mime === "text/html" || mime === "application/xhtml+xml" || ext === "html" || ext === "htm" || ext === "xhtml") return "HTML";
    if (mime === "image/svg+xml" || ext === "svg") return "SVG";
    if (mime === "text/markdown" || mime === "text/x-markdown" || ext === "md" || ext === "mdx") return "MD";
    if (mime === "application/pdf" || ext === "pdf") return "PDF";
    if (mime.indexOf("image/") === 0 || ["png", "jpg", "jpeg", "gif", "webp", "avif", "bmp"].indexOf(ext) !== -1) return "IMG";
    if (ext === "diff" || ext === "patch") return "DIFF";
    if (mime.indexOf("text/") === 0 || ["txt", "log", "csv", "json", "yaml", "yml", "xml"].indexOf(ext) !== -1) return "TXT";
    return ext ? ext.toUpperCase() : "FILE";
  }

  // Document-like attachments belong in the Documents & Reports section:
  // HTML/SVG/markdown/PDF previews, report/doc/mockup kinds, or names that
  // read as a spec, audit, retro, report, design doc or mockup. Plain
  // screenshots, diffs and binaries stay gallery-only.
  function isDocumentAttachment(att) {
    const a = att && typeof att === "object" ? att : {};
    const preview = classifyPreview(a.mime_type, attachmentFileName(a));
    if (preview === "iframe-html" || preview === "markdown" || preview === "pdf") return true;
    const kind = String(a.kind || "").trim().toLowerCase();
    if (kind === "report" || kind === "doc" || kind === "mockup") return true;
    const name = String(pathBasename(a.file_path) || a.title || "").trim().toLowerCase();
    if (/(spec|audit|retro|report|design|mockup|proposal|summary|notes|docs?)/.test(name)) return true;
    return false;
  }

  function buildDocCardHtml(att, beadId) {
    const a = att && typeof att === "object" ? att : {};
    const id = String(a.id || "").trim();
    const title = truncateText(String(a.title || pathBasename(a.file_path) || "Document").trim(), 120) || "Document";
    const fmt = docFormatLabel(a);
    const meta = kindMeta(a.kind);
    const size = formatBytes(a.size_bytes);
    const when = formatLocalTimestamp(a.created_at);
    const summary = truncateText(String(a.summary || "").trim(), 220);
    const origin = a.source && typeof a.source === "object" ? String(a.source.origin || "").trim() : "";
    const bits = [meta.label, size, when, authorLabel(a.author), origin ? "via " + origin : ""].filter(Boolean).join(" · ");
    const escId = escapeHtml(id);
    const escBead = escapeHtml(String(beadId || "").trim());
    const escTitle = escapeHtml(title);
    return '<article class="ba-doc-card" data-ba-doc-att="' + escId + '">'
      + '<div class="ba-doc-main">'
      + '<span class="ba-doc-thumb ba-thumb-' + escapeHtml(meta.cls.replace("ba-kind-", "")) + '" aria-hidden="true">' + iconForKind(a.kind) + "</span>"
      + '<div class="ba-doc-text">'
      + '<div class="ba-doc-line1">'
      + '<span class="ba-format-badge ba-fmt-' + escapeHtml(fmt.toLowerCase()) + '" title="' + escTitle + '">' + escapeHtml(fmt) + "</span>"
      + kindBadgeHtml(a.kind)
      + stageBadgeHtml(a.stage)
      + '<span class="ba-doc-title" title="' + escTitle + '">' + escTitle + "</span>"
      + "</div>"
      + (summary ? '<div class="ba-doc-summary" title="' + escTitle + '">' + escapeHtml(summary) + "</div>" : "")
      + (bits ? '<div class="ba-doc-meta">' + escapeHtml(bits) + "</div>" : "")
      + "</div></div>"
      + '<div class="ba-doc-actions">'
      + '<button type="button" class="ba-doc-btn" data-ba-preview="' + escId
      + '" data-ba-preview-bead="' + escBead
      + '" title="' + escTitle + '" aria-label="' + escTitle + ' — Preview">' + ICON.eye + "<span>Preview</span></button>"
      + '<button type="button" class="ba-doc-btn ba-doc-fs-btn" data-ba-preview="' + escId
      + '" data-ba-preview-bead="' + escBead + '" data-ba-fullscreen="1"'
      + ' title="' + escTitle + ' — open full screen" aria-label="' + escTitle + ' — Full Screen">' + ICON.expand + "<span>Full Screen</span></button>"
      + "</div>"
      + "</article>";
  }

  // state: {beadId, attachments, loading, error} — same shape as the gallery.
  function buildDocsReportsHtml(state) {
    const st = state && typeof state === "object" ? state : {};
    const beadId = String(st.beadId || "").trim();
    const all = normalizeAttachmentList(st.attachments);
    if (st.loading && !all.length) {
      return '<div class="ba-loading" role="status"><span class="ba-shimmer-line"></span><span class="ba-loading-note">Loading documents…</span></div>';
    }
    if (st.error && !all.length) {
      return '<div class="ba-error" role="alert"><span class="ba-error-msg">' + escapeHtml(truncateText(String(st.error), 200)) + "</span>"
        + '<button type="button" class="ba-ghost-btn" data-ba-refresh="' + escapeHtml(beadId) + '">Retry</button></div>';
    }
    const docs = all.filter(isDocumentAttachment);
    if (!docs.length) {
      return '<div class="ba-empty ba-empty-docs">No documents or reports attached yet. HTML reports, Markdown specs, audits, mockups and retros '
        + "attached to this bead surface here with one-click Preview and Full Screen.</div>";
    }
    let html = '<div class="ba-docs-list">';
    for (const att of docs) {
      html += buildDocCardHtml(att, beadId);
    }
    html += "</div>";
    return html;
  }

  // The whole card shell, including the live count badge ("N attached").
  function buildDocsSectionHtml(beadId, rec) {
    const id = escapeHtml(String(beadId || "").trim());
    const r = rec && typeof rec === "object" ? rec : {};
    const all = normalizeAttachmentList(r.attachments);
    const docs = all.filter(isDocumentAttachment);
    const count = docs.length;
    const countLabel = count + " attached";
    let countExtra = "";
    if (all.length && count < all.length) {
      countExtra = '<span class="ba-docs-count-of" title="' + escapeHtml(count + " of " + all.length + " attachments are documents & reports") + '">/ ' + all.length + "</span>";
    }
    return '<div class="bead-show-card ba-docs-card" data-ba-docs-card="' + id + '">'
      + '<div class="bead-show-card-head ba-docs-head">'
      + '<span class="ba-docs-head-icon" aria-hidden="true">' + ICON.docs + "</span>"
      + "<span>Documents &amp; Reports</span>"
      + '<span class="ba-docs-count" data-ba-docs-count="' + id + '" title="' + escapeHtml(countLabel) + '">' + escapeHtml(countLabel) + "</span>"
      + countExtra
      + "</div>"
      + '<div class="ba-docs-slot" data-ba-docs-slot="' + id + '">' + buildDocsReportsHtml(r) + "</div>"
      + "</div>";
  }

  /* ------------------------------------------------------------------
   * Pure helpers — preview modal Full-Screen state (wp-ew5.4)
   * applyFullscreenState works on any element-like object (stub-testable
   * in Node); escapeAction maps the ESC key to the next UX step: while the
   * preview is Full-Screen it shrinks back to the windowed modal first.
   * ------------------------------------------------------------------ */

  function applyFullscreenState(el, on) {
    if (!el || typeof el !== "object") return false;
    const next = Boolean(on);
    if (el.classList && typeof el.classList.toggle === "function") {
      el.classList.toggle("is-fullscreen", next);
    }
    if (typeof el.setAttribute === "function") {
      el.setAttribute("data-fullscreen", next ? "true" : "false");
    }
    return next;
  }

  function escapeAction(state) {
    const s = state && typeof state === "object" ? state : {};
    if (s.previewOpen) return s.fullscreen ? "exit-fullscreen" : "close-preview";
    if (s.pickerOpen) return "close-picker";
    return "none";
  }

  function fullscreenBtnInner(active) {
    const label = active ? "Exit Full Screen" : "Full Screen";
    return (active ? ICON.collapse : ICON.expand)
      + '<span class="ba-fullscreen-label">' + escapeHtml(label) + "</span>";
  }

  function fullscreenToggleHtml(active) {
    const on = Boolean(active);
    const label = on ? "Exit Full Screen" : "Full Screen";
    return '<button type="button" class="ba-ghost-btn ba-fullscreen-btn" data-ba-fullscreen-toggle="1"'
      + ' aria-pressed="' + (on ? "true" : "false") + '"'
      + ' title="' + escapeHtml(label) + '"'
      + ' aria-label="' + escapeHtml(label) + '">'
      + fullscreenBtnInner(on)
      + "</button>";
  }

  /* ------------------------------------------------------------------
   * "Attach to Bead" buttons + source registry
   * The index.html hooks call these builders; they register the source
   * content (chat card raw code / artifact object) under a stable token so
   * the click handler can resolve it without the page passing data around.
   * ------------------------------------------------------------------ */

  const sources = new Map(); // token -> {type, ...}

  function registerSource(token, descriptor) {
    const key = String(token || "").trim();
    if (!key || !descriptor || typeof descriptor !== "object") return "";
    if (sources.has(key)) sources.delete(key); // refresh LRU position
    sources.set(key, descriptor);
    while (sources.size > SOURCE_CAP) {
      const oldest = sources.keys().next();
      if (oldest.done) break;
      sources.delete(oldest.value);
    }
    return key;
  }

  function resolveSource(token) {
    const key = String(token || "").trim();
    if (!key) return null;
    const hit = sources.get(key);
    if (!hit) return null;
    // LRU refresh
    sources.delete(key);
    sources.set(key, hit);
    return hit;
  }

  function buildAttachButtonHtml(token, label, title) {
    const t = escapeHtml(token);
    const lbl = escapeHtml(label || "Attach");
    const tip = escapeHtml(title || "Attach this output to a Bead");
    return '<button type="button" class="ba-attach-btn" data-ba-attach="1" data-ba-token="' + t
      + '" aria-label="' + tip + '" title="' + tip + '">' + ICON.paperclip
      + '<span class="ba-attach-label">' + lbl + "</span></button>";
  }

  // Chat HTML report card (index.html hook: buildHtmlReportCardHtml).
  function chatCardAttachHtml(cardKey, rawCode, normLang, streaming) {
    if (streaming) return "";
    const key = String(cardKey == null ? "" : cardKey).trim();
    if (!key) return "";
    const token = "chat:" + key;
    const lang = String(normLang || "html").trim().toLowerCase() || "html";
    const raw = String(rawCode == null ? "" : rawCode);
    registerSource(token, { type: "chat", lang: lang, rawCode: raw });
    const title = lang === "svg" ? "Attach this SVG to a Bead" : "Attach this HTML report to a Bead";
    return buildAttachButtonHtml(token, "Attach", title);
  }

  function artifactToken(art, idx) {
    const a = art && typeof art === "object" ? art : {};
    return "artifact:" + Number(idx || 0) + ":" + shortHash([a.type, a.title, a.timestamp, a.file_path || ""].join("|"));
  }

  // Right-sidebar Artifacts stage (index.html hook: buildArtifactStageHtml).
  function artifactAttachHtml(art, idx) {
    if (!art || typeof art !== "object") return "";
    const token = artifactToken(art, idx);
    registerSource(token, { type: "artifact", art: art });
    const title = truncateText(String(art.title || "artifact"), 80);
    return buildAttachButtonHtml(token, "Attach", "Attach this " + title + " to a Bead");
  }

  // Inbox viewer (decorated module-side via MutationObserver;
  // no edit to visual-inbox.js, which a sibling beta may be touching).
  function inboxAttachButtonHtml(itemId) {
    const id = String(itemId == null ? "" : itemId).trim();
    if (!id) return "";
    const token = "inbox:" + id;
    registerSource(token, { type: "inbox", itemId: id });
    return buildAttachButtonHtml(token, "Attach", "Attach this output to a Bead");
  }

  /* ------------------------------------------------------------------
   * Bead Show Page section (index.html hook: renderBeadShowPage)
   * ------------------------------------------------------------------ */

  function buildShowCardsHtml(beadId, rec) {
    const id = escapeHtml(String(beadId || "").trim());
    const r = rec && typeof rec === "object" ? rec : {};
    const storyHtml = r.loading
      ? '<div class="ba-loading" role="status"><span class="ba-shimmer-line"></span><span class="ba-loading-note">Loading story…</span></div>'
      : (r.error && !Array.isArray(r.story)
        ? '<div class="ba-error" role="alert"><span class="ba-error-msg">' + escapeHtml(truncateText(String(r.error), 200)) + "</span>"
          + '<button type="button" class="ba-ghost-btn" data-ba-refresh="' + id + '">Retry</button></div>'
        : buildStoryHtml(r.story, { beadId: beadId }));
    const count = Array.isArray(r.attachments) ? r.attachments.length : 0;
    const galleryHtml = buildGalleryHtml({
      beadId: beadId,
      projectId: r.projectId || "",
      attachments: r.attachments,
      loading: Boolean(r.loading),
      error: r.error || "",
      filterKind: r.filterKind || "all",
      filterStage: r.filterStage || "all",
      uploads: r.uploads,
      canUpload: Boolean(String(r.projectId || "").trim()) || Boolean(r.allowUploadWithoutProject),
    });
    // wp-ew5.4: Documents & Reports leads the bead detail view; the story
    // and gallery cards below keep their exact existing markup.
    return buildDocsSectionHtml(beadId, rec)
      + '<div class="bead-show-card ba-story-card">'
      + '<div class="bead-show-card-head">Progression Story</div>'
      + '<div class="ba-story-slot" data-ba-story-slot="' + id + '">' + storyHtml + "</div>"
      + "</div>"
      + '<div class="bead-show-card ba-gallery-card" data-ba-dropzone="1" data-ba-drop-bead="' + id + '" data-ba-drop-project="' + escapeHtml(String(r.projectId || "").trim()) + '">'
      + '<div class="bead-show-card-head">Attachments <span class="ba-head-count" data-ba-head-count="' + id + '">' + count + "</span></div>"
      + '<div class="ba-gallery-slot" data-ba-gallery-slot="' + id + '">' + galleryHtml + "</div>"
      + "</div>";
  }

  /* ------------------------------------------------------------------
   * Result wording (pure; shared by attach + upload flows)
   * ------------------------------------------------------------------ */

  function describeAttachResult(res) {
    const r = res && typeof res === "object" ? res : {};
    if (r.ok) {
      const data = r.data && typeof r.data === "object" ? r.data : {};
      if (data.deduped || data.created === false) return { ok: true, deduped: true, message: "Already attached — kept one copy (deduplicated)." };
      return { ok: true, deduped: false, message: "Attached." };
    }
    const data = r.data && typeof r.data === "object" ? r.data : {};
    const code = String(data.code || data.error || "").trim();
    let message;
    if (r.status === 403) {
      if (code === "demo_mode") message = "Demo mode: this WolfeDen instance is read-only — attachments are disabled (403).";
      else if (code === "pup_forbidden") message = "Fence: Pup sessions are not allowed to attach in this context (403).";
      else if (code === "den_lead_read_only") message = "Fence: Den Lead is read-only — it cannot attach files (403).";
      else message = "Fence: your session is not allowed to attach here (403).";
    } else if (r.status === 404) {
      message = "Bead or attachment not found (404). It may have been closed or removed.";
    } else if (r.status === 400 || code === "attachment_error" || code === "invalid_attachment") {
      message = String(data.error || "Invalid attachment (400).");
    } else if (r.timedOut) {
      message = "Request timed out — the server may be busy.";
    } else if (r.errorKind === "network") {
      message = "Network error — unable to reach the WolfeDen server.";
    } else {
      message = "Attach failed (HTTP " + (r.status || 0) + ").";
    }
    return { ok: false, deduped: false, message: message };
  }

  /* ------------------------------------------------------------------
   * Picker popover + preview modal shells (built once, module-owned)
   * ------------------------------------------------------------------ */

  function stageOptionsHtml(selected) {
    let html = "";
    for (const st of STAGE_ORDER) {
      const meta = STAGE_META[st];
      html += '<option value="' + st + '"' + (st === selected ? " selected" : "") + ">" + escapeHtml(meta.label) + "</option>";
    }
    return html;
  }

  function kindOptionsHtml(selected) {
    let html = '<option value=""' + (!selected ? " selected" : "") + ">Auto</option>";
    for (const k of Object.keys(KIND_META)) {
      html += '<option value="' + k + '"' + (k === selected ? " selected" : "") + ">" + escapeHtml(KIND_META[k].label) + "</option>";
    }
    return html;
  }

  function popoverHtml() {
    return '<div class="ba-pop-head">'
      + '<span class="ba-pop-title">' + ICON.paperclip + "Attach to Bead</span>"
      + '<button type="button" class="ba-pop-close" data-ba-pop-close="1" aria-label="Close">' + ICON.close + "</button>"
      + "</div>"
      + '<div class="ba-pop-quick" data-ba-pop-quick hidden></div>'
      + '<input type="search" class="ba-pop-search" data-ba-pop-search="1" placeholder="Search bead ID or title…" aria-label="Search beads" autocomplete="off">'
      + '<div class="ba-pop-opts">'
      + '<label class="ba-pop-opt"><span>Stage</span><select class="ba-pop-stage" data-ba-pop-stage="1">' + stageOptionsHtml("build") + "</select></label>"
      + '<label class="ba-pop-opt"><span>Kind</span><select class="ba-pop-kind" data-ba-pop-kind="1">' + kindOptionsHtml("") + "</select></label>"
      + "</div>"
      + '<div class="ba-pop-list" data-ba-pop-list role="listbox" aria-label="Beads"></div>'
      + '<div class="ba-pop-status" data-ba-pop-status role="status" hidden></div>';
  }

  function modalHtml() {
    return '<div class="ba-modal-backdrop" data-ba-modal-close="1"></div>'
      + '<div class="ba-modal-panel" role="document">'
      + '<div class="ba-modal-head">'
      + '<span class="ba-modal-title" data-ba-modal-title></span>'
      + '<span class="ba-modal-badges" data-ba-modal-badges></span>'
      + '<span class="ba-modal-spacer"></span>'
      + fullscreenToggleHtml(false)
      + '<button type="button" class="ba-ghost-btn" data-ba-modal-download="1" hidden>' + ICON.download + "<span>Download</span></button>"
      + '<button type="button" class="ba-ghost-btn" data-ba-modal-close="1" aria-label="Close preview">' + ICON.close + "<span>Close</span></button>"
      + "</div>"
      + '<div class="ba-modal-meta" data-ba-modal-meta></div>'
      + '<div class="ba-modal-body" data-ba-modal-body></div>'
      + '<div class="ba-modal-status" data-ba-modal-status role="status" hidden></div>'
      + "</div>";
  }

  function toastHtml() {
    return '<div class="ba-toast" data-ba-toast hidden></div>';
  }

  function buildBeadListRowsHtml(beads, query, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const q = String(query == null ? "" : query).trim().toLowerCase();
    const all = Array.isArray(beads) ? beads : [];
    let matches = all;
    if (q) {
      matches = all.filter(function (b) {
        const id = String((b && b.id) || "").toLowerCase();
        const title = String((b && b.title) || "").toLowerCase();
        return id.indexOf(q) !== -1 || title.indexOf(q) !== -1;
      });
    }
    const shown = matches.slice(0, PICKER_RENDER_CAP);
    if (!shown.length) {
      return '<div class="ba-pop-empty">' + (all.length ? "No beads match “" + escapeHtml(truncateText(q, 40)) + "”." : "No beads loaded — pick a project or refresh.") + "</div>";
    }
    let html = "";
    for (const b of shown) {
      const bead = b && typeof b === "object" ? b : {};
      const id = String(bead.id || "").trim();
      if (!id) continue;
      const title = truncateText(String(bead.title || "(untitled)"), 70);
      const status = String(bead.status || "").trim();
      const pid = String(bead._project_id || o.fallbackProjectId || "").trim();
      const cls = "ba-pop-row" + (o.selectedId && o.selectedId === id ? " is-selected" : "");
      html += '<button type="button" role="option" class="' + cls + '" data-ba-pick="1" data-ba-pick-bead="' + escapeHtml(id)
        + '" data-ba-pick-project="' + escapeHtml(pid) + '" aria-selected="' + (o.selectedId === id ? "true" : "false") + '">'
        + '<span class="ba-pop-row-id" title="' + escapeHtml(id) + '">' + escapeHtml(id) + "</span>"
        + '<span class="ba-pop-row-title">' + escapeHtml(title) + "</span>"
        + (status ? '<span class="ba-pop-row-status">' + escapeHtml(status) + "</span>" : "")
        + "</button>";
    }
    if (matches.length > shown.length) {
      html += '<div class="ba-pop-more">' + (matches.length - shown.length) + " more — keep typing to narrow down.</div>";
    }
    return html;
  }

  /* ------------------------------------------------------------------
   * Upload payload assembly (pure; base64 supplied by the controller)
   * ------------------------------------------------------------------ */

  function buildUploadPayload(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const name = String(o.name || "").trim() || "attachment";
    const mime = String(o.mime || "").trim() || guessMime(name) || "application/octet-stream";
    const kind = String(o.kind || "").trim() || guessKind(name, mime);
    const payload = {
      title: truncateText(String(o.title || pathBasename(name) || name), 200),
      kind: kind,
      stage: String(o.stage || "build").trim() || "build",
      summary: truncateText(String(o.summary || "Uploaded from the WolfeDen bead gallery."), 400),
      mime_type: mime,
      content_base64: String(o.base64 || ""),
      source: { origin: "upload", uploaded_by_ui: true },
      dedupe: true,
    };
    if (String(o.projectId || "").trim()) payload.project_id = String(o.projectId).trim();
    return payload;
  }

  function fileTooLarge(sizeBytes) {
    const n = Number(sizeBytes);
    return Number.isFinite(n) && n > MAX_SNAPSHOT_BYTES;
  }

  /* ------------------------------------------------------------------
   * Styles — runtime-injected once (chart-lightbox.js pattern). Theme-aware
   * via the app's custom properties; no inline <style> in index.html.
   * ------------------------------------------------------------------ */

  function ensureStyles(doc) {
    const d = doc || (typeof document !== "undefined" ? document : null);
    if (!d || typeof d.getElementById !== "function" || !d.body) return;
    if (d.getElementById(STYLE_ID)) return;
    const style = d.createElement("style");
    style.id = STYLE_ID;
    style.textContent = [
      /* --- count pill (bead cards / preview deck) --- */
      ".ba-count-pill{display:inline-flex;align-items:center;gap:3px;font-size:11px;line-height:1.5;color:var(--muted,#9aa0a6);border:1px solid var(--border,rgba(127,127,127,.35));border-radius:999px;padding:1px 7px;background:var(--surface,transparent);white-space:nowrap;vertical-align:middle}",
      ".ba-count-pill .ba-ic{display:block}",
      ".ba-count-pill .ba-count-n{font-weight:600}",
      ".bead-card:hover .ba-count-pill,.ba-count-pill:hover{color:var(--accent,#60a5fa);border-color:var(--accent,#60a5fa)}",
      /* --- attach buttons (chat cards / artifacts / inbox) --- */
      ".ba-attach-btn{display:inline-flex;align-items:center;gap:4px;border:1px solid var(--border,rgba(127,127,127,.35));border-radius:6px;padding:2px 8px;font-size:11.5px;line-height:1.5;background:transparent;color:var(--muted,#9aa0a6);cursor:pointer;white-space:nowrap}",
      ".ba-attach-btn:hover{color:var(--accent,#60a5fa);border-color:var(--accent,#60a5fa)}",
      ".ba-attach-btn .ba-ic{display:block;flex:0 0 auto}",
      /* --- stage badges + event dots --- */
      ".ba-stage-badge{display:inline-block;font-size:10.5px;font-weight:600;line-height:1.5;border-radius:999px;padding:1px 8px;border:1px solid transparent;white-space:nowrap}",
      ".ba-stage-scoping{background:rgba(154,160,166,.16);color:#9aa0a6;border-color:rgba(154,160,166,.5)}",
      ".ba-stage-design{background:rgba(192,132,252,.14);color:#c084fc;border-color:rgba(192,132,252,.5)}",
      ".ba-stage-build{background:rgba(96,165,250,.14);color:#60a5fa;border-color:rgba(96,165,250,.5)}",
      ".ba-stage-review{background:rgba(251,191,36,.14);color:#eab308;border-color:rgba(251,191,36,.5)}",
      ".ba-stage-verification{background:rgba(45,212,191,.14);color:#2dd4bf;border-color:rgba(45,212,191,.5)}",
      ".ba-stage-closed{background:rgba(74,222,128,.14);color:#4ade80;border-color:rgba(74,222,128,.5)}",
      ".ba-stage-unknown{background:rgba(127,127,127,.14);color:var(--muted,#9aa0a6);border-color:rgba(127,127,127,.4)}",
      ".ba-kind-badge{display:inline-block;font-size:10.5px;line-height:1.5;border-radius:999px;padding:1px 7px;border:1px solid var(--border,rgba(127,127,127,.35));color:var(--muted,#9aa0a6);white-space:nowrap}",
      ".ba-event-dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--dim,#8b8b8b);flex:0 0 auto}",
      ".ba-ev-created .ba-event-dot,.ba-event-dot.ba-ev-created{background:#9aa0a6}",
      ".ba-event-dot.ba-ev-status{background:#60a5fa}",
      ".ba-event-dot.ba-ev-note{background:#c084fc}",
      ".ba-event-dot.ba-ev-pr{background:#eab308}",
      ".ba-event-dot.ba-ev-ci{background:#2dd4bf}",
      ".ba-event-dot.ba-ev-attachment{background:#fb923c}",
      ".ba-event-dot.ba-ev-closed{background:#4ade80}",
      ".ba-event-dot.ba-ev-unknown{background:var(--dim,#8b8b8b)}",
      /* --- progression story --- */
      ".ba-story{list-style:none;margin:0;padding:0}",
      ".ba-story-item{display:flex;gap:10px;padding:8px 2px;align-items:flex-start}",
      ".ba-story-item+.ba-story-item{border-top:1px dashed var(--border,rgba(127,127,127,.25))}",
      ".ba-story-stage-col{flex:0 0 auto;padding-top:1px}",
      ".ba-story-main{flex:1 1 auto;min-width:0}",
      ".ba-story-line1{display:flex;align-items:center;gap:6px;flex-wrap:wrap}",
      ".ba-event-label{font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:var(--muted,#9aa0a6)}",
      ".ba-story-title{font-size:12.5px;font-weight:600;color:var(--text,#e6e6e6);overflow-wrap:anywhere;min-width:0}",
      ".ba-story-time{margin-left:auto;font-size:11px;color:var(--dim,#8b8b8b);white-space:nowrap}",
      ".ba-story-summary{margin-top:3px;font-size:12px;line-height:1.5;color:var(--muted,#9aa0a6);overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}",
      ".ba-story-foot{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:5px}",
      ".ba-story-author{font-size:11px;color:var(--muted,#9aa0a6);border:1px solid var(--border,rgba(127,127,127,.35));border-radius:999px;padding:0 7px;line-height:1.6}",
      ".ba-story-ref{font-size:11.5px;color:var(--accent,#60a5fa);overflow-wrap:anywhere}",
      "a.ba-story-ref{text-decoration:none}",
      "a.ba-story-ref:hover{text-decoration:underline}",
      ".ba-story-view-btn{font-size:11px;border:1px solid var(--border,rgba(127,127,127,.35));border-radius:6px;padding:1px 8px;background:transparent;color:var(--muted,#9aa0a6);cursor:pointer;line-height:1.6}",
      ".ba-story-view-btn:hover{color:var(--accent,#60a5fa);border-color:var(--accent,#60a5fa)}",
      /* --- gallery --- */
      ".ba-gallery-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px}",
      ".ba-gallery-count{font-size:12.5px;font-weight:600;color:var(--text,#e6e6e6)}",
      ".ba-gallery-count.is-filtered{font-weight:400;color:var(--muted,#9aa0a6)}",
      ".ba-gallery-spacer{flex:1 1 auto}",
      ".ba-head-count{display:inline-block;font-size:11px;color:var(--dim,#8b8b8b);border:1px solid var(--border,rgba(127,127,127,.35));border-radius:999px;padding:0 7px;margin-left:6px;line-height:1.6}",
      ".ba-ghost-btn,.ba-primary-btn{display:inline-flex;align-items:center;gap:5px;border:1px solid var(--border,rgba(127,127,127,.35));border-radius:8px;padding:4px 10px;font-size:12px;line-height:1.5;background:transparent;color:var(--muted,#9aa0a6);cursor:pointer;white-space:nowrap}",
      ".ba-ghost-btn:hover,.ba-primary-btn:hover{color:var(--accent,#60a5fa);border-color:var(--accent,#60a5fa)}",
      ".ba-primary-btn{color:var(--accent,#60a5fa);font-weight:600}",
      ".ba-ghost-btn:disabled,.ba-primary-btn:disabled{opacity:.45;cursor:not-allowed}",
      ".ba-ghost-btn .ba-ic,.ba-primary-btn .ba-ic{display:block}",
      ".ba-filters{display:flex;flex-direction:column;gap:6px;margin-bottom:8px}",
      ".ba-filter-row{display:flex;gap:6px;flex-wrap:wrap}",
      ".ba-pill{border:1px solid var(--border,rgba(127,127,127,.35));border-radius:999px;padding:2px 10px;font-size:11.5px;line-height:1.6;background:transparent;color:var(--muted,#9aa0a6);cursor:pointer;white-space:nowrap}",
      ".ba-pill:hover{color:var(--text,#e6e6e6)}",
      ".ba-pill.active{color:var(--accent,#60a5fa);border-color:var(--accent,#60a5fa);font-weight:600}",
      ".ba-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:10px}",
      ".ba-card{border:1px solid var(--border,rgba(127,127,127,.35));border-radius:10px;background:var(--surface,rgba(127,127,127,.05));overflow:hidden;min-width:0}",
      ".ba-card-main{display:flex;gap:10px;width:100%;padding:10px;background:transparent;border:0;cursor:pointer;text-align:left;color:var(--text,#e6e6e6);align-items:flex-start;font:inherit}",
      ".ba-card:hover .ba-card-main,.ba-card-main:focus-visible{background:rgba(127,127,127,.08)}",
      ".ba-card-thumb{flex:0 0 34px;width:34px;height:34px;border-radius:8px;display:grid;place-items:center;background:rgba(127,127,127,.10);color:var(--muted,#9aa0a6);border:1px solid var(--border,rgba(127,127,127,.3))}",
      ".ba-card-text{min-width:0;flex:1 1 auto;display:flex;flex-direction:column;gap:4px}",
      ".ba-card-title{font-weight:600;font-size:12.5px;line-height:1.4;overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}",
      ".ba-card-badges{display:flex;gap:5px;align-items:center;flex-wrap:wrap}",
      ".ba-card-chip{font-size:10px;border:1px solid var(--border,rgba(127,127,127,.35));border-radius:999px;padding:0 6px;color:var(--dim,#8b8b8b);line-height:1.6}",
      ".ba-card-meta{font-size:11px;color:var(--dim,#8b8b8b);overflow-wrap:anywhere;line-height:1.5}",
      ".ba-empty{padding:14px;color:var(--muted,#9aa0a6);font-size:12.5px;line-height:1.55;border:1px dashed var(--border,rgba(127,127,127,.35));border-radius:10px;overflow-wrap:anywhere}",
      ".ba-loading{padding:10px 2px;display:flex;flex-direction:column;gap:7px}",
      ".ba-loading-note{font-size:11.5px;color:var(--dim,#8b8b8b)}",
      ".ba-shimmer-line{height:10px;border-radius:6px;background:linear-gradient(90deg,rgba(127,127,127,.12),rgba(127,127,127,.26),rgba(127,127,127,.12));background-size:200% 100%;animation:baShimmer 1.3s ease-in-out infinite}",
      ".ba-shimmer-line.short{width:42%}",
      "@keyframes baShimmer{0%{background-position:200% 0}100%{background-position:-200% 0}}",
      ".ba-error{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px;border:1px solid rgba(248,113,113,.45);border-radius:10px;background:rgba(248,113,113,.07)}",
      ".ba-error-msg{font-size:12px;color:var(--warn,#f87171);overflow-wrap:anywhere;min-width:0}",
      ".ba-uploads{display:flex;flex-direction:column;gap:4px;margin-bottom:8px}",
      ".ba-upload-row{display:flex;gap:8px;align-items:baseline;font-size:11.5px;min-width:0}",
      ".ba-upload-glyph{flex:0 0 auto;width:14px;text-align:center;color:var(--dim,#8b8b8b)}",
      ".ba-upload-done .ba-upload-glyph{color:#4ade80}",
      ".ba-upload-deduped .ba-upload-glyph{color:#60a5fa}",
      ".ba-upload-error .ba-upload-glyph{color:#f87171}",
      ".ba-upload-name{flex:0 1 auto;max-width:45%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text,#e6e6e6)}",
      ".ba-upload-msg{color:var(--dim,#8b8b8b);overflow-wrap:anywhere;min-width:0}",
      ".ba-dropzone-hint{margin-top:10px;padding:8px;border:1px dashed var(--border,rgba(127,127,127,.35));border-radius:8px;color:var(--dim,#8b8b8b);font-size:11.5px;display:flex;gap:6px;align-items:center;justify-content:center;text-align:center}",
      "[data-ba-dropzone].ba-dragover{outline:2px dashed var(--accent,#60a5fa);outline-offset:2px;background:rgba(96,165,250,.06);border-radius:12px}",
      /* --- documents & reports section (wp-ew5.4) --- */
      ".ba-docs-card{border-left:3px solid var(--accent,#60a5fa)}",
      ".ba-docs-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap}",
      ".ba-docs-head-icon{display:inline-flex;align-items:center;color:var(--accent,#60a5fa)}",
      ".ba-docs-count{display:inline-block;font-size:11px;font-weight:600;color:var(--accent,#60a5fa);border:1px solid var(--accent,#60a5fa);border-radius:999px;padding:0 8px;margin-left:6px;line-height:1.7;white-space:nowrap}",
      ".ba-docs-count-of{font-size:11px;color:var(--dim,#8b8b8b);white-space:nowrap}",
      ".ba-docs-list{display:flex;flex-direction:column;gap:8px}",
      ".ba-doc-card{display:flex;gap:10px;align-items:flex-start;justify-content:space-between;flex-wrap:wrap;border:1px solid var(--border,rgba(127,127,127,.35));border-radius:10px;background:var(--surface,rgba(127,127,127,.05));padding:10px;min-width:0}",
      ".ba-doc-main{display:flex;gap:10px;align-items:flex-start;flex:1 1 260px;min-width:0}",
      ".ba-doc-thumb{flex:0 0 34px;width:34px;height:34px;border-radius:8px;display:grid;place-items:center;background:rgba(127,127,127,.10);color:var(--muted,#9aa0a6);border:1px solid var(--border,rgba(127,127,127,.3))}",
      ".ba-doc-text{min-width:0;flex:1 1 auto;display:flex;flex-direction:column;gap:4px}",
      ".ba-doc-line1{display:flex;gap:6px;align-items:center;flex-wrap:wrap;min-width:0}",
      ".ba-format-badge{display:inline-block;font-size:10px;font-weight:700;letter-spacing:.04em;line-height:1.6;border-radius:5px;padding:1px 6px;border:1px solid;white-space:nowrap}",
      ".ba-fmt-html{color:#fb923c;border-color:rgba(251,146,60,.5);background:rgba(251,146,60,.12)}",
      ".ba-fmt-svg{color:#c084fc;border-color:rgba(192,132,252,.5);background:rgba(192,132,252,.12)}",
      ".ba-fmt-md{color:#60a5fa;border-color:rgba(96,165,250,.5);background:rgba(96,165,250,.12)}",
      ".ba-fmt-pdf{color:#f87171;border-color:rgba(248,113,113,.5);background:rgba(248,113,113,.12)}",
      ".ba-fmt-img{color:#2dd4bf;border-color:rgba(45,212,191,.5);background:rgba(45,212,191,.12)}",
      ".ba-fmt-diff{color:#eab308;border-color:rgba(251,191,36,.5);background:rgba(251,191,36,.12)}",
      ".ba-fmt-txt{color:#9aa0a6;border-color:rgba(154,160,166,.5);background:rgba(154,160,166,.12)}",
      ".ba-fmt-file{color:var(--muted,#9aa0a6);border-color:var(--border,rgba(127,127,127,.35));background:rgba(127,127,127,.08)}",
      ".ba-doc-title{font-weight:600;font-size:13px;line-height:1.4;color:var(--text,#e6e6e6);overflow-wrap:anywhere;min-width:0}",
      ".ba-doc-summary{font-size:11.5px;line-height:1.5;color:var(--muted,#9aa0a6);overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}",
      ".ba-doc-meta{font-size:11px;color:var(--dim,#8b8b8b);overflow-wrap:anywhere;line-height:1.5}",
      ".ba-doc-actions{display:flex;gap:6px;align-items:center;flex-wrap:wrap}",
      ".ba-doc-btn{display:inline-flex;align-items:center;gap:5px;border:1px solid var(--border,rgba(127,127,127,.35));border-radius:8px;padding:4px 10px;font-size:12px;line-height:1.5;background:transparent;color:var(--muted,#9aa0a6);cursor:pointer;white-space:nowrap;min-height:32px}",
      ".ba-doc-btn:hover{color:var(--accent,#60a5fa);border-color:var(--accent,#60a5fa)}",
      ".ba-doc-fs-btn{color:var(--accent,#60a5fa);font-weight:600}",
      ".ba-doc-btn .ba-ic{display:block}",
      /* --- picker popover --- */
      ".ba-popover{position:fixed;z-index:1450;width:min(360px,calc(100vw - 24px));max-height:min(480px,calc(100vh - 32px));display:flex;flex-direction:column;gap:8px;background:var(--surface,#17171c);border:1px solid var(--border-strong,var(--border,rgba(127,127,127,.45)));border-radius:12px;box-shadow:0 14px 38px rgba(0,0,0,.4);padding:10px;font-family:var(--font-sans,inherit);color:var(--text,#e6e6e6)}",
      ".ba-popover[hidden]{display:none}",
      ".ba-pop-head{display:flex;align-items:center;gap:6px}",
      ".ba-pop-title{display:inline-flex;align-items:center;gap:6px;font-size:13px;font-weight:600}",
      ".ba-pop-close{margin-left:auto;display:inline-flex;align-items:center;border:1px solid var(--border,rgba(127,127,127,.35));border-radius:6px;background:transparent;color:var(--muted,#9aa0a6);cursor:pointer;padding:3px 5px}",
      ".ba-pop-close:hover{color:var(--accent,#60a5fa);border-color:var(--accent,#60a5fa)}",
      ".ba-pop-quick{display:flex;flex-direction:column;gap:4px}",
      ".ba-pop-quick[hidden]{display:none}",
      ".ba-pop-quick-btn{display:flex;gap:6px;align-items:center;width:100%;text-align:left;border:1px dashed var(--accent,#60a5fa);border-radius:8px;background:transparent;color:var(--text,#e6e6e6);cursor:pointer;padding:5px 8px;font-size:12px;line-height:1.4}",
      ".ba-pop-quick-btn .ba-pop-row-id{color:var(--accent,#60a5fa)}",
      ".ba-pop-search{width:100%;box-sizing:border-box;padding:6px 9px;border-radius:8px;border:1px solid var(--border,rgba(127,127,127,.35));background:rgba(127,127,127,.08);color:var(--text,#e6e6e6);font-size:12.5px}",
      ".ba-pop-opts{display:flex;gap:8px}",
      ".ba-pop-opt{flex:1 1 0;display:flex;flex-direction:column;gap:3px;font-size:10.5px;color:var(--muted,#9aa0a6);min-width:0}",
      ".ba-pop-opt select{width:100%;box-sizing:border-box;padding:4px 6px;border-radius:6px;border:1px solid var(--border,rgba(127,127,127,.35));background:var(--bg,rgba(0,0,0,.2));color:var(--text,#e6e6e6);font-size:12px}",
      ".ba-pop-list{flex:1 1 auto;min-height:56px;max-height:42vh;overflow-y:auto;display:flex;flex-direction:column;gap:2px;border-top:1px solid var(--border,rgba(127,127,127,.25));padding-top:6px}",
      ".ba-pop-row{display:flex;gap:8px;align-items:baseline;width:100%;text-align:left;border:0;border-radius:7px;background:transparent;color:var(--text,#e6e6e6);cursor:pointer;padding:5px 7px;font-size:12px;line-height:1.4}",
      ".ba-pop-row:hover,.ba-pop-row.is-selected{background:rgba(127,127,127,.14)}",
      ".ba-pop-row-id{flex:0 0 auto;font-family:var(--font-mono,monospace);font-size:11px;color:var(--accent,#60a5fa);max-width:110px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}",
      ".ba-pop-row-title{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}",
      ".ba-pop-row-status{flex:0 0 auto;font-size:10px;color:var(--dim,#8b8b8b);white-space:nowrap}",
      ".ba-pop-empty,.ba-pop-more{font-size:11.5px;color:var(--dim,#8b8b8b);padding:6px;line-height:1.5}",
      ".ba-pop-status{font-size:11.5px;padding:6px 8px;border-radius:7px;line-height:1.5;border:1px solid transparent}",
      ".ba-pop-status[hidden]{display:none}",
      ".ba-pop-status.is-ok{color:#4ade80;border-color:rgba(74,222,128,.45);background:rgba(74,222,128,.08)}",
      ".ba-pop-status.is-err{color:#f87171;border-color:rgba(248,113,113,.45);background:rgba(248,113,113,.08)}",
      /* --- preview modal --- */
      ".ba-modal{position:fixed;inset:0;z-index:1500;display:flex;align-items:center;justify-content:center;padding:16px}",
      ".ba-modal[hidden]{display:none}",
      ".ba-modal-backdrop{position:absolute;inset:0;background:rgba(0,0,0,.55)}",
      ".ba-modal-panel{position:relative;display:flex;flex-direction:column;width:min(980px,96vw);height:min(88vh,920px);background:var(--bg,#101014);border:1px solid var(--border-strong,var(--border,rgba(127,127,127,.45)));border-radius:14px;box-shadow:0 18px 50px rgba(0,0,0,.5);overflow:hidden}",
      ".ba-modal-head{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 12px;border-bottom:1px solid var(--border,rgba(127,127,127,.3))}",
      ".ba-modal-title{font-size:13.5px;font-weight:600;color:var(--text,#e6e6e6);overflow-wrap:anywhere;min-width:0;flex:0 1 auto}",
      ".ba-modal-badges{display:flex;gap:5px;align-items:center;flex-wrap:wrap}",
      ".ba-modal-spacer{flex:1 1 auto}",
      ".ba-modal-meta{padding:6px 12px;font-size:11px;color:var(--dim,#8b8b8b);border-bottom:1px solid var(--border,rgba(127,127,127,.25));overflow-wrap:anywhere;line-height:1.5}",
      ".ba-modal-body{flex:1 1 auto;min-height:0;overflow:auto;position:relative;background:var(--bg,#0d0d10)}",
      ".ba-modal-body iframe{display:block;width:100%;height:100%;border:0;background:#fff}",
      ".ba-modal-imgwrap{height:100%;display:flex;align-items:center;justify-content:center;padding:8px}",
      ".ba-modal-imgwrap img{max-width:100%;max-height:100%;object-fit:contain;display:block}",
      ".ba-modal-md{padding:14px 16px;font-size:13px;line-height:1.55;overflow-wrap:anywhere}",
      ".ba-modal-pre{margin:0;padding:12px;font-family:var(--font-mono,monospace);font-size:12px;line-height:1.5;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--text,#e6e6e6)}",
      ".ba-modal-note{padding:24px 16px;text-align:center;color:var(--muted,#9aa0a6);font-size:12.5px;line-height:1.6}",
      ".ba-modal-status{padding:8px 12px;font-size:11.5px;border-top:1px solid var(--border,rgba(127,127,127,.25));line-height:1.5}",
      ".ba-modal-status[hidden]{display:none}",
      ".ba-modal-status.is-ok{color:#4ade80}",
      ".ba-modal-status.is-err{color:#f87171}",
      /* --- preview modal full-screen mode (wp-ew5.4) --- */
      ".ba-fullscreen-btn .ba-ic{display:block}",
      ".ba-modal.is-fullscreen{padding:0}",
      ".ba-modal.is-fullscreen .ba-modal-panel{width:100vw;height:100vh;max-width:100vw;max-height:100vh;border-radius:0;margin:0;inset:0;border:0;box-shadow:none}",
      ".ba-modal.is-fullscreen .ba-modal-head{padding-top:max(10px,env(safe-area-inset-top));padding-left:max(12px,env(safe-area-inset-left));padding-right:max(12px,env(safe-area-inset-right))}",
      ".ba-modal.is-fullscreen .ba-modal-body{overflow:auto}",
      ".ba-modal.is-fullscreen .ba-modal-body iframe{width:100%;height:100%;flex:1 1 auto}",
      ".ba-modal.is-fullscreen .ba-modal-imgwrap{height:100%}",
      ".ba-modal.is-fullscreen .ba-modal-md{max-width:960px;margin:0 auto}",
      /* --- light theme parity (three selectors, scaling-charts.js pattern) --- */
      ':root[data-theme="light"] .ba-docs-card,body.theme-light .ba-docs-card,body.light .ba-docs-card{background:var(--surface,#fffdfa);border-color:var(--border,rgba(32,24,16,.18))}',
      ':root[data-theme="light"] .ba-doc-card,body.theme-light .ba-doc-card,body.light .ba-doc-card{background:var(--bg,#fff)}',
      ':root[data-theme="light"] .ba-docs-count,body.theme-light .ba-docs-count,body.light .ba-docs-count{color:var(--accent,#2563eb);border-color:var(--accent,#2563eb)}',
      ':root[data-theme="light"] .ba-modal.is-fullscreen .ba-modal-panel,body.theme-light .ba-modal.is-fullscreen .ba-modal-panel,body.light .ba-modal.is-fullscreen .ba-modal-panel{background:var(--bg,#fff)}',
      /* --- toast --- */
      ".ba-toast{position:fixed;left:50%;transform:translateX(-50%);bottom:22px;z-index:1550;max-width:min(480px,calc(100vw - 32px));padding:8px 14px;border-radius:999px;font-size:12.5px;line-height:1.5;background:rgba(18,18,22,.94);border:1px solid var(--border-strong,var(--border,rgba(127,127,127,.45)));color:var(--text,#e6e6e6);box-shadow:0 10px 28px rgba(0,0,0,.4);overflow-wrap:anywhere}",
      ".ba-toast[hidden]{display:none}",
      ".ba-toast.is-ok{border-color:rgba(74,222,128,.55)}",
      ".ba-toast.is-err{border-color:rgba(248,113,113,.55)}",
      /* --- focus + responsive --- */
      ".ba-popover button:focus-visible,.ba-modal button:focus-visible,.ba-card-main:focus-visible,.ba-attach-btn:focus-visible,.ba-count-pill:focus-visible{outline:2px solid var(--accent,#60a5fa);outline-offset:1px}",
      "@media (max-width:1024px){.ba-grid{grid-template-columns:repeat(auto-fill,minmax(190px,1fr))}.ba-modal-panel{width:96vw;height:86vh}}",
      "@media (max-width:640px){.ba-attach-label{display:none}.ba-attach-btn{padding:4px 6px}.ba-filter-row{flex-wrap:nowrap;overflow-x:auto;-webkit-overflow-scrolling:touch;padding-bottom:2px}.ba-pill{min-height:30px;display:inline-flex;align-items:center}.ba-ghost-btn,.ba-primary-btn,.ba-story-view-btn{min-height:32px}.ba-card-main{padding:9px}.ba-story-time{margin-left:0}.ba-modal{padding:6px}.ba-modal-panel{width:96vw;height:92vh}.ba-doc-card{padding:9px}.ba-doc-actions{width:100%;justify-content:flex-end}.ba-popover.ba-pop-sheet{top:auto;bottom:8px;left:8px;right:8px;width:auto;max-height:70vh}}",
      "@media (max-width:480px){.ba-grid{grid-template-columns:1fr}.ba-pop-opts{flex-direction:column}}",
      "@media (prefers-reduced-motion:reduce){.ba-shimmer-line{animation:none}.ba-toast{transition:none}}",
    ].join("\n");
    d.head ? d.head.appendChild(style) : d.body.appendChild(style);
  }

  /* ------------------------------------------------------------------
   * Browser controller state (all DOM work happens below init(); Node is
   * safe because nothing here runs at module load).
   * ------------------------------------------------------------------ */

  const ui = {
    initialized: false,
    handle: null,
    doc: null,
    popoverEl: null,
    modalEl: null,
    toastEl: null,
    fileInputEl: null,
    observer: null,
    beadStore: Object.create(null), // beadId -> {attachments, story, fetchedAt, lastPaint, projectId, loading, error, filterKind, filterStage, uploads}
    filters: Object.create(null),   // beadId -> {kind, stage, uploads:[]}
    picker: { open: false, anchor: null, token: "", beads: [], query: "", loaderSeq: 0, projectId: "" },
    preview: { open: false, beadId: "", attId: "", blobUrls: [], lastFocus: null, seq: 0, fullscreen: false },
    uploadTarget: null,
    dragDepth: 0,
    toastTimer: 0,
  };

  function hasDom() {
    return typeof document !== "undefined" && typeof window !== "undefined" && !!document.createElement;
  }

  function hostObj() {
    if (typeof window === "undefined" || !window._wolfedenInboxHost) return {};
    return window._wolfedenInboxHost;
  }

  function uxAdapter() {
    if (typeof window === "undefined" || !window.WolfeDenAsyncUX) return null;
    return window.WolfeDenAsyncUX;
  }

  function apiFetchJson(url, opts, timeoutMs) {
    const ux = uxAdapter();
    if (ux && typeof ux.apiFetchJson === "function") return ux.apiFetchJson(url, opts, timeoutMs);
    const init = opts && typeof opts === "object" ? opts : {};
    if (typeof fetch !== "function") {
      return Promise.resolve({ ok: false, status: 0, data: null, error: "Network unavailable.", errorKind: "network", timedOut: false, aborted: false });
    }
    const controller = (typeof AbortController === "function") ? new AbortController() : null;
    const timer = controller && timeoutMs
      ? setTimeout(function () { try { controller.abort(); } catch (_) {} }, Number(timeoutMs))
      : null;
    const finalInit = controller ? Object.assign({}, init, { signal: controller.signal }) : init;
    return Promise.resolve()
      .then(function () { return fetch(url, finalInit); })
      .then(function (res) {
        if (timer) clearTimeout(timer);
        if (res.status === 204) return { ok: true, status: res.status, data: {}, error: "", errorKind: "", timedOut: false, aborted: false };
        return res.text().then(function (text) {
          let parsed = null;
          const trimmed = String(text || "").trim();
          if (trimmed) { try { parsed = JSON.parse(trimmed); } catch (_) { parsed = null; } }
          return {
            ok: res.ok,
            status: res.status,
            data: parsed,
            error: res.ok ? "" : ("HTTP " + res.status),
            errorKind: res.ok ? "" : "http",
            timedOut: false,
            aborted: false,
          };
        });
      })
      .catch(function (err) {
        if (timer) clearTimeout(timer);
        const aborted = !!(controller && controller.signal && controller.signal.aborted);
        return { ok: false, status: 0, data: null, error: String((err && err.message) || err), errorKind: aborted ? "timeout" : "network", timedOut: aborted && !!timeoutMs, aborted: aborted };
      });
  }

  function fetchBytes(url, timeoutMs) {
    if (typeof fetch !== "function") {
      return Promise.resolve({ ok: false, status: 0, bytes: null, error: "Network unavailable." });
    }
    const controller = (typeof AbortController === "function") ? new AbortController() : null;
    const timer = controller && timeoutMs
      ? setTimeout(function () { try { controller.abort(); } catch (_) {} }, Number(timeoutMs))
      : null;
    const init = controller ? { signal: controller.signal, cache: "no-store" } : { cache: "no-store" };
    return Promise.resolve()
      .then(function () { return fetch(url, init); })
      .then(function (res) {
        if (timer) clearTimeout(timer);
        if (!res.ok) return { ok: false, status: res.status, bytes: null, error: "HTTP " + res.status };
        return res.arrayBuffer().then(function (buf) {
          return { ok: true, status: res.status, bytes: new Uint8Array(buf), error: "" };
        });
      })
      .catch(function (err) {
        if (timer) clearTimeout(timer);
        return { ok: false, status: 0, bytes: null, error: String((err && err.message) || err) };
      });
  }

  function postJson(url, body, timeoutMs) {
    return apiFetchJson(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body || {}),
      cache: "no-store",
    }, timeoutMs || 20000);
  }

  function currentProjectId() {
    if (!hasDom()) return "";
    const sel = document.getElementById("beadsProjectSelect");
    if (!sel) return "";
    const val = String(sel.value || "").trim();
    if (!val || val === "__all__") return "";
    return val;
  }

  function projectIdOptions() {
    if (!hasDom()) return [];
    const sel = document.getElementById("beadsProjectSelect");
    if (!sel || !sel.options) return [];
    const out = [];
    for (let i = 0; i < sel.options.length; i++) {
      const v = String(sel.options[i].value || "").trim();
      if (v && v !== "__all__" && out.indexOf(v) === -1) out.push(v);
    }
    return out;
  }

  /* --- bead store: freshest data per bead --------------------------- */

  function getRec(beadId) {
    const id = String(beadId || "").trim();
    if (!id) return null;
    if (!ui.beadStore[id]) {
      ui.beadStore[id] = {
        attachments: null, story: null, fetchedAt: 0, lastPaint: 0,
        projectId: "", loading: false, error: "",
      };
    }
    const rec = ui.beadStore[id];
    const f = ui.filters[id] || (ui.filters[id] = { kind: "all", stage: "all", uploads: [] });
    rec.filterKind = f.kind;
    rec.filterStage = f.stage;
    rec.uploads = f.uploads;
    return rec;
  }

  // Hook entry: index.html renderBeadShowPage calls this with the enriched bead.
  function beadShowHtml(bead, we, beadId) {
    if (!hasDom()) return "";
    const id = String(beadId || (bead && bead.id) || "").trim();
    if (!id) return "";
    ensureStyles();
    const rec = getRec(id);
    if (!rec) return "";
    const now = Date.now();
    const pagePid = String((bead && bead._project_id) || "").trim();
    if (pagePid) rec.projectId = pagePid;
    if (!(rec.fetchedAt > rec.lastPaint)) {
      // Page data (fetched on open) is fresher than any user-driven refresh.
      rec.attachments = normalizeAttachmentList(we && we.attachments);
      rec.story = normalizeStoryList(we && we.story);
      rec.fetchedAt = now;
      rec.error = "";
    }
    rec.lastPaint = now;
    return '<div class="ba-show-section" data-ba-show="' + escapeHtml(id) + '" data-ba-show-project="' + escapeHtml(rec.projectId || "") + '">'
      + buildShowCardsHtml(id, rec) + "</div>";
  }

  function slotEl(beadId) {
    if (!hasDom()) return null;
    return document.querySelector('[data-ba-show="' + (window.CSS && typeof window.CSS.escape === "function" ? window.CSS.escape(String(beadId)) : String(beadId).replace(/"/g, '\\"')) + '"]');
  }

  function renderSlot(beadId) {
    const id = String(beadId || "").trim();
    if (!id) return;
    const section = slotEl(id);
    if (!section) return;
    const rec = getRec(id);
    if (!rec) return;
    section.setAttribute("data-ba-show-project", rec.projectId || "");
    section.innerHTML = buildShowCardsHtml(id, rec);
  }

  function attachmentsUrl(beadId, projectId) {
    const qs = projectId ? "?project_id=" + encodeURIComponent(projectId) : "";
    return "/api/beads/" + encodeURIComponent(beadId) + "/attachments" + qs;
  }

  function beadUrl(beadId, projectId) {
    const qs = projectId ? "?project_id=" + encodeURIComponent(projectId) : "";
    return "/api/beads/" + encodeURIComponent(beadId) + qs;
  }

  function contentUrl(beadId, attId, projectId) {
    const qs = projectId ? "?project_id=" + encodeURIComponent(projectId) : "";
    return "/api/beads/" + encodeURIComponent(beadId) + "/attachments/" + encodeURIComponent(attId) + "/content" + qs;
  }

  // Full refresh: bead payload carries both wolfeden.attachments and wolfeden.story.
  function refreshBead(beadId, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const id = String(beadId || "").trim();
    if (!id) return Promise.resolve(null);
    const rec = getRec(id);
    if (!rec) return Promise.resolve(null);
    if (rec.loading) return Promise.resolve(rec);
    const pid = String(o.projectId || rec.projectId || currentProjectId() || "").trim();
    if (pid) rec.projectId = pid;
    rec.loading = true;
    rec.error = "";
    renderSlot(id);
    return apiFetchJson(beadUrl(id, rec.projectId), { cache: "no-store" }, 15000).then(function (res) {
      rec.loading = false;
      const data = res && res.data && typeof res.data === "object" ? res.data : null;
      const bead = data && data.bead && typeof data.bead === "object" ? data.bead : null;
      const we = (bead && bead.wolfeden && typeof bead.wolfeden === "object") ? bead.wolfeden : null;
      if (!res.ok || !bead) {
        rec.error = (res && res.error) || "Could not load attachments.";
        rec.fetchedAt = Date.now();
      } else {
        rec.attachments = normalizeAttachmentList(we && we.attachments);
        rec.story = normalizeStoryList(we && we.story);
        rec.fetchedAt = Date.now();
        rec.error = "";
        const resPid = String((data.project_id) || (bead._project_id) || rec.projectId || "").trim();
        if (resPid) rec.projectId = resPid;
      }
      renderSlot(id);
      updateCardPill(id, rec);
      return rec;
    }).catch(function () {
      rec.loading = false;
      rec.error = "Could not load attachments.";
      renderSlot(id);
      return rec;
    });
  }

  // Keep the bead-card / deck pill in sync after an attach or upload.
  function updateCardPill(beadId, rec) {
    if (!hasDom()) return;
    const id = String(beadId || "").trim();
    if (!id) return;
    const n = rec && Array.isArray(rec.attachments) ? rec.attachments.length : -1;
    const cards = document.querySelectorAll('.bead-card[data-bead-id="' + id.replace(/"/g, '\\"') + '"], [data-bead-deck-open="' + id.replace(/"/g, '\\"') + '"]');
    for (let i = 0; i < cards.length; i++) {
      const host = cards[i];
      let row = null;
      if (host.hasAttribute && host.hasAttribute("data-bead-deck-open") && host.closest) {
        // Deck open buttons live in .bead-pretty-actions; the pill row
        // (.bead-pretty-meta) is a sibling, not a descendant — walk up to the
        // closest .bead-pretty card and query the meta row from there.
        const pretty = host.closest(".bead-pretty");
        if (pretty && pretty.querySelector) row = pretty.querySelector(".bead-pretty-meta");
      }
      if (!row && host.querySelector) {
        row = host.querySelector(".bead-context-row") || host.querySelector(".bead-pretty-meta");
      }
      if (!row) continue;
      let pill = row.querySelector ? row.querySelector(".ba-count-pill") : null;
      if (n <= 0) {
        if (pill && pill.parentNode) pill.parentNode.removeChild(pill);
        continue;
      }
      const html = countPillHtml({ wolfeden: { attachment_count: n } });
      if (pill) {
        pill.outerHTML = html; // replaces in place, keeps row order
      } else {
        row.insertAdjacentHTML("beforeend", html);
      }
    }
    const headCount = document.querySelector('[data-ba-head-count="' + id.replace(/"/g, '\\"') + '"]');
    if (headCount && n >= 0) headCount.textContent = String(n);
    // Documents & Reports live count badge (wp-ew5.4).
    const docsCount = document.querySelector('[data-ba-docs-count="' + id.replace(/"/g, '\\"') + '"]');
    if (docsCount && n >= 0 && rec && Array.isArray(rec.attachments)) {
      const docsN = rec.attachments.filter(isDocumentAttachment).length;
      docsCount.textContent = docsN + " attached";
    }
  }

  /* ------------------------------------------------------------------
   * Toast (module-owned; feedback after the popover closes)
   * ------------------------------------------------------------------ */

  function ensureToast() {
    if (ui.toastEl || !hasDom()) return ui.toastEl;
    const el = document.createElement("div");
    el.innerHTML = toastHtml();
    ui.toastEl = el.firstElementChild;
    document.body.appendChild(ui.toastEl);
    return ui.toastEl;
  }

  function showToast(message, kind) {
    const el = ensureToast();
    if (!el) return;
    el.textContent = String(message == null ? "" : message);
    el.classList.toggle("is-ok", kind === "ok");
    el.classList.toggle("is-err", kind === "err");
    el.hidden = false;
    if (ui.toastTimer) clearTimeout(ui.toastTimer);
    ui.toastTimer = setTimeout(function () {
      if (ui.toastEl) ui.toastEl.hidden = true;
      ui.toastTimer = 0;
    }, 4200);
  }

  /* ------------------------------------------------------------------
   * Bead picker popover
   * ------------------------------------------------------------------ */

  function ensurePopover() {
    if (ui.popoverEl || !hasDom()) return ui.popoverEl;
    const el = document.createElement("div");
    el.className = "ba-popover";
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-label", "Attach to Bead");
    el.hidden = true;
    el.innerHTML = popoverHtml();
    document.body.appendChild(el);
    ui.popoverEl = el;
    return el;
  }

  function popQuery() {
    return ui.popoverEl ? ui.popoverEl.querySelector("[data-ba-pop-search]") : null;
  }

  function popList() {
    return ui.popoverEl ? ui.popoverEl.querySelector("[data-ba-pop-list]") : null;
  }

  function popStatus() {
    return ui.popoverEl ? ui.popoverEl.querySelector("[data-ba-pop-status]") : null;
  }

  function popQuick() {
    return ui.popoverEl ? ui.popoverEl.querySelector("[data-ba-pop-quick]") : null;
  }

  function setPopStatus(message, kind) {
    const el = popStatus();
    if (!el) return;
    if (!message) { el.hidden = true; el.textContent = ""; return; }
    el.hidden = false;
    el.textContent = String(message);
    el.classList.toggle("is-ok", kind === "ok");
    el.classList.toggle("is-err", kind === "err");
  }

  function loadLastTarget() {
    try {
      if (typeof localStorage === "undefined") return null;
      const raw = localStorage.getItem(LAST_TARGET_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object" && String(parsed.beadId || "").trim()) {
        return {
          beadId: String(parsed.beadId).trim(),
          projectId: String(parsed.projectId || "").trim(),
          title: String(parsed.title || "").trim(),
        };
      }
    } catch (_) {}
    return null;
  }

  function saveLastTarget(target) {
    try {
      if (typeof localStorage === "undefined") return;
      localStorage.setItem(LAST_TARGET_KEY, JSON.stringify({
        beadId: String((target && target.beadId) || "").trim(),
        projectId: String((target && target.projectId) || "").trim(),
        title: String((target && target.title) || "").trim(),
        at: Date.now(),
      }));
    } catch (_) {}
  }

  function currentShowBeadId() {
    // The bead-show page is open? Its section slot carries the id.
    if (!hasDom()) return "";
    const chip = document.getElementById("beadShowIdChip");
    const view = document.getElementById("beadShowView");
    if (!view || view.hidden) return "";
    if (view.classList && view.classList.contains("hidden")) return "";
    const id = chip ? String(chip.textContent || "").trim() : "";
    return id && slotEl(id) ? id : (id || "");
  }

  function renderPickerQuick() {
    const wrap = popQuick();
    if (!wrap) return;
    const bits = [];
    const showId = currentShowBeadId();
    const last = loadLastTarget();
    if (showId) {
      bits.push('<button type="button" class="ba-pop-quick-btn" data-ba-pick="1" data-ba-pick-bead="' + escapeHtml(showId)
        + '" data-ba-pick-project="' + escapeHtml((slotEl(showId) || { getAttribute: function () { return ""; } }).getAttribute("data-ba-show-project") || currentProjectId())
        + '"><span class="ba-pop-row-id">' + escapeHtml(showId) + "</span><span>current bead</span></button>");
    }
    if (last && last.beadId !== showId) {
      bits.push('<button type="button" class="ba-pop-quick-btn" data-ba-pick="1" data-ba-pick-bead="' + escapeHtml(last.beadId)
        + '" data-ba-pick-project="' + escapeHtml(last.projectId)
        + '"><span class="ba-pop-row-id">' + escapeHtml(last.beadId) + "</span><span>last used" + (last.title ? " · " + escapeHtml(truncateText(last.title, 40)) : "") + "</span></button>");
    }
    wrap.innerHTML = bits.join("");
    wrap.hidden = !bits.length;
  }

  function renderPickerList() {
    const list = popList();
    if (!list) return;
    list.innerHTML = buildBeadListRowsHtml(ui.picker.beads, ui.picker.query, {
      fallbackProjectId: ui.picker.projectId || currentProjectId(),
    });
  }

  function fetchPickerBeads(force) {
    if (!hasDom()) return Promise.resolve([]);
    const seq = ++ui.picker.loaderSeq;
    const pids = projectIdOptions();
    const targets = pids.length ? pids : (currentProjectId() ? [currentProjectId()] : []);
    if (!targets.length) {
      ui.picker.beads = [];
      renderPickerList();
      return Promise.resolve([]);
    }
    if (!force && ui.picker.beads.length) return Promise.resolve(ui.picker.beads);
    setPopStatus("Loading beads…", "");
    return Promise.all(targets.slice(0, 8).map(function (pid) {
      return apiFetchJson("/api/beads?project_id=" + encodeURIComponent(pid) + "&enriched=1", { cache: "no-store" }, 15000)
        .then(function (res) {
          const data = res && res.data && typeof res.data === "object" ? res.data : null;
          const rows = data && Array.isArray(data.beads) ? data.beads : [];
          return rows.map(function (b) {
            const copy = Object.assign({}, b);
            if (!copy._project_id) copy._project_id = pid;
            return copy;
          });
        })
        .catch(function () { return []; });
    })).then(function (results) {
      if (seq !== ui.picker.loaderSeq) return ui.picker.beads;
      const merged = [];
      for (const rows of results) {
        for (const b of rows) {
          if (merged.length >= PICKER_LIST_CAP) break;
          if (b && String(b.id || "").trim()) merged.push(b);
        }
      }
      ui.picker.beads = merged;
      renderPickerList();
      setPopStatus("", "");
      return merged;
    });
  }

  function isSheetMode() {
    try {
      return typeof window.matchMedia === "function" && window.matchMedia("(max-width: 640px)").matches;
    } catch (_) {
      return false;
    }
  }

  function positionPopover(anchor) {
    const el = ensurePopover();
    if (!el) return;
    if (isSheetMode()) {
      el.classList.add("ba-pop-sheet");
      el.style.left = "";
      el.style.top = "";
      return;
    }
    el.classList.remove("ba-pop-sheet");
    const rect = anchor && typeof anchor.getBoundingClientRect === "function" ? anchor.getBoundingClientRect() : null;
    el.style.left = "";
    el.style.top = "";
    const vw = window.innerWidth || 1024;
    const vh = window.innerHeight || 768;
    const w = el.offsetWidth || 360;
    const h = el.offsetHeight || 380;
    let left = rect ? rect.left : vw / 2 - w / 2;
    let top = rect ? rect.bottom + 6 : vh / 2 - h / 2;
    if (left + w > vw - 8) left = vw - w - 8;
    if (left < 8) left = 8;
    if (top + h > vh - 8) top = rect ? Math.max(8, rect.top - h - 6) : Math.max(8, vh - h - 8);
    el.style.left = Math.round(left) + "px";
    el.style.top = Math.round(top) + "px";
  }

  function openPicker(anchorEl, token) {
    const el = ensurePopover();
    if (!el) return;
    ui.picker.open = true;
    ui.picker.anchor = anchorEl || null;
    ui.picker.token = String(token || "").trim();
    ui.picker.query = "";
    const search = popQuery();
    if (search) search.value = "";
    const stageSel = el.querySelector("[data-ba-pop-stage]");
    if (stageSel) stageSel.value = "build";
    const kindSel = el.querySelector("[data-ba-pop-kind]");
    if (kindSel) kindSel.value = "";
    setPopStatus("", "");
    renderPickerQuick();
    renderPickerList();
    el.hidden = false;
    positionPopover(anchorEl);
    if (search) { try { search.focus(); } catch (_) {} }
    fetchPickerBeads(false);
  }

  function closePicker(restoreFocus) {
    ui.picker.open = false;
    if (ui.popoverEl) ui.popoverEl.hidden = true;
    if (restoreFocus !== false && ui.picker.anchor && typeof ui.picker.anchor.focus === "function") {
      try { ui.picker.anchor.focus(); } catch (_) {}
    }
    ui.picker.anchor = null;
  }

  function pickerOptions() {
    const el = ui.popoverEl;
    const stage = el && el.querySelector("[data-ba-pop-stage]") ? String(el.querySelector("[data-ba-pop-stage]").value || "build") : "build";
    const kind = el && el.querySelector("[data-ba-pop-kind]") ? String(el.querySelector("[data-ba-pop-kind]").value || "") : "";
    return { stage: stage, kind: kind };
  }

  /* ------------------------------------------------------------------
   * Attach-from source resolution (chat card / artifact / inbox)
   * ------------------------------------------------------------------ */

  function fileToBase64(file) {
    return new Promise(function (resolve, reject) {
      if (typeof FileReader !== "function") { reject(new Error("FileReader unavailable")); return; }
      const fr = new FileReader();
      fr.onload = function () {
        const s = String(fr.result || "");
        const i = s.indexOf(",");
        resolve(i >= 0 ? s.slice(i + 1) : s);
      };
      fr.onerror = function () { reject(fr.error || new Error("File read failed")); };
      fr.readAsDataURL(file);
    });
  }

  function bytesToBase64(bytes) {
    if (typeof btoa !== "function") return "";
    let bin = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return btoa(bin);
  }

  function dataUriToParts(uri) {
    const s = String(uri || "");
    const m = /^data:([^;,]+)?(;base64)?,(.*)$/is.exec(s);
    if (!m) return null;
    return { mime: String(m[1] || "").trim(), base64: Boolean(m[2]), data: String(m[3] || "") };
  }

  function basePayloadBase(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    return {
      title: truncateText(String(o.title || "Attachment"), 200),
      kind: String(o.kind || "").trim() || "other",
      stage: String(o.stage || "build").trim() || "build",
      summary: truncateText(String(o.summary || ""), 1000),
      mime_type: String(o.mime || "application/octet-stream"),
      dedupe: true,
    };
  }

  function resolveChatPayload(desc, opts) {
    const d = desc && typeof desc === "object" ? desc : {};
    const raw = String(d.rawCode || "");
    if (!raw.trim()) return Promise.resolve({ error: "This card has no content to attach." });
    const lang = String(d.lang || "html").trim().toLowerCase() || "html";
    const isSvg = lang === "svg";
    const base = basePayloadBase({
      title: opts.kind && !String(opts.kind || "") ? "" : buildTitleFromHtml(raw, isSvg ? "SVG diagram" : "HTML report"),
      kind: (opts && opts.kind) || (isSvg ? "diagram" : "report"),
      stage: opts && opts.stage,
      summary: "Attached from a chat report card.",
      mime: isSvg ? "image/svg+xml" : "text/html",
    });
    base.content = raw;
    base.source = { origin: "chat_card", lang: lang };
    return Promise.resolve({ payload: base });
  }

  function resolveArtifactPayload(desc, opts) {
    const d = desc && typeof desc === "object" ? desc : {};
    const art = d.art && typeof d.art === "object" ? d.art : {};
    const type = String(art.type || "").trim().toLowerCase();
    const content = art.content == null ? "" : String(art.content);
    const baseTitle = String(art.title || "").trim() || "Artifact";
    const summary = "Attached from the Artifacts panel.";
    const stage = opts && opts.stage;
    const kindOverride = opts && opts.kind;

    if (type === "image") {
      const url = String(art.previewSrc || content || "").trim();
      if (!url) return Promise.resolve({ error: "This image has no resolvable source to attach." });
      const dataParts = dataUriToParts(url);
      if (dataParts && dataParts.base64) {
        const base = basePayloadBase({
          title: kindOverride ? baseTitle : truncateText(baseTitle, 120),
          kind: kindOverride || "screenshot",
          stage: stage, summary: summary,
          mime: dataParts.mime || guessMime(url) || "image/png",
        });
        base.content_base64 = dataParts.data;
        base.source = { origin: "artifact", artifact_type: "image" };
        return Promise.resolve({ payload: base });
      }
      return fetchBytes(url, 20000).then(function (res) {
        if (!res.ok || !res.bytes) return { error: "Could not fetch the image bytes (HTTP " + res.status + ")." };
        const base = basePayloadBase({
          title: truncateText(baseTitle, 120),
          kind: kindOverride || "screenshot",
          stage: stage, summary: summary,
          mime: guessMime(url) || "image/png",
        });
        base.content_base64 = bytesToBase64(res.bytes);
        base.source = { origin: "artifact", artifact_type: "image" };
        return { payload: base };
      });
    }

    if (!content.trim()) return Promise.resolve({ error: "This artifact has no content to attach." });
    let mime = "text/plain";
    let autoKind = "doc";
    let titleFallback = baseTitle;
    if (type === "html" || (type !== "markdown" && type !== "md" && type !== "code" && type !== "card" && type !== "image" && /\.html?$/i.test(String(art.lang || "")))) {
      const isSvg = String(art.lang || "").trim().toLowerCase() === "svg";
      mime = isSvg ? "image/svg+xml" : "text/html";
      autoKind = isSvg ? "diagram" : "report";
      titleFallback = buildTitleFromHtml(content, isSvg ? "SVG diagram" : "HTML report");
    } else if (type === "markdown" || type === "md") {
      mime = "text/markdown"; autoKind = "doc";
    } else if (type === "code") {
      mime = "text/plain"; autoKind = "doc";
    } else if (type === "card") {
      mime = "text/plain"; autoKind = "doc"; titleFallback = truncateText(baseTitle, 120) || "Dispatch card";
    } else {
      mime = guessMime(baseTitle) || "text/plain";
    }
    const base = basePayloadBase({
      title: kindOverride ? truncateText(baseTitle, 120) : truncateText(titleFallback, 120),
      kind: kindOverride || autoKind,
      stage: stage, summary: summary, mime: mime,
    });
    base.content = content;
    base.source = { origin: "artifact", artifact_type: type || "other" };
    return Promise.resolve({ payload: base });
  }

  function inboxPreviewUrl(item, kind) {
    const direct = String(item.preview_url || item.url || "").trim();
    if (direct) return direct;
    const fp = String(item.file_path || "").trim();
    if (!fp) return "";
    if (kind === "pdf") return "/api/local-pdf?path=" + encodeURIComponent(fp);
    if (kind === "image") return "/api/local-image?path=" + encodeURIComponent(fp);
    return "/api/local-file?path=" + encodeURIComponent(fp);
  }

  function resolveInboxPayload(desc, opts) {
    const d = desc && typeof desc === "object" ? desc : {};
    const itemId = String(d.itemId || "").trim();
    if (!itemId) return Promise.resolve({ error: "Inbox item id missing." });
    const stage = opts && opts.stage;
    const kindOverride = opts && opts.kind;
    return apiFetchJson("/api/inbox/outputs", { cache: "no-store" }, 15000).then(function (res) {
      let data = res && res.data && typeof res.data === "object" ? res.data : null;
      let items = data && Array.isArray(data.items) ? data.items : (Array.isArray(data) ? data : []);
      let item = null;
      for (const it of items) {
        if (it && String(it.id || "").trim() === itemId) { item = it; break; }
      }
      if (!item && (!items.length || (res.ok && !items.length))) {
        // Routine (uncurated) outputs are hidden by default — retry with include_all.
        return apiFetchJson("/api/inbox/outputs?include_all=1", { cache: "no-store" }, 15000).then(function (res2) {
          const data2 = res2 && res2.data && typeof res2.data === "object" ? res2.data : null;
          const items2 = data2 && Array.isArray(data2.items) ? data2.items : (Array.isArray(res2.data) ? res2.data : []);
          for (const it of items2) {
            if (it && String(it.id || "").trim() === itemId) { item = it; break; }
          }
          return item ? buildInboxPayload(item, stage, kindOverride) : { error: "Inbox item not found (it may have been rotated out)." };
        });
      }
      if (!item) return { error: "Inbox item not found (it may have been rotated out)." };
      return buildInboxPayload(item, stage, kindOverride);
    }).catch(function () {
      return { error: "Could not reach the Inbox." };
    });
  }

  function buildInboxPayload(item, stage, kindOverride) {
    const it = item && typeof item === "object" ? item : {};
    const kind = String(it.kind || "html").trim().toLowerCase();
    const title = truncateText(String(it.title || it.file_name || it.filename || "Inbox output").trim(), 120) || "Inbox output";
    const summary = "Attached from the Inbox.";
    const base = basePayloadBase({
      title: kindOverride ? title : title,
      kind: kindOverride || "",
      stage: stage, summary: summary,
      mime: "",
    });
    base.source = { origin: "visual_inbox", item_id: String(it.id || "") };
    if (kind === "html") {
      const raw = String(it.html_content || "");
      if (!raw.trim()) return { error: "This inbox item has no HTML content to attach." };
      const isSvg = String(it.lang || "").trim().toLowerCase() === "svg";
      base.mime_type = isSvg ? "image/svg+xml" : "text/html";
      if (!kindOverride) base.kind = isSvg ? "diagram" : "report";
      base.content = raw;
      return { payload: base };
    }
    if (kind === "markdown") {
      const md = String(it.markdown_content || "");
      if (!md.trim()) return { error: "This inbox item has no markdown content to attach." };
      base.mime_type = "text/markdown";
      if (!kindOverride) base.kind = "doc";
      base.content = md;
      return { payload: base };
    }
    const filePath = String(it.file_path || "").trim();
    if (filePath && (kind === "image" || kind === "pdf")) {
      base.mime_type = kind === "pdf" ? "application/pdf" : (guessMime(it.file_name || it.filename || filePath) || "image/png");
      if (!kindOverride) base.kind = kind === "pdf" ? "doc" : "screenshot";
      base.file_path = filePath;
      base.snapshot_from_file = true;
      return { payload: base };
    }
    const url = inboxPreviewUrl(it, kind);
    if (!url) return { error: "This inbox item has no file to attach." };
    return fetchBytes(url, 20000).then(function (res) {
      if (!res.ok || !res.bytes) return { error: "Could not fetch the file bytes (HTTP " + res.status + ")." };
      base.mime_type = kind === "pdf" ? "application/pdf" : (guessMime(it.file_name || it.filename || url) || "image/png");
      if (!kindOverride) base.kind = kind === "pdf" ? "doc" : "screenshot";
      base.content_base64 = bytesToBase64(res.bytes);
      return { payload: base };
    });
  }

  function resolveAttachPayload(desc, opts) {
    const d = desc && typeof desc === "object" ? desc : {};
    if (d.type === "chat") return resolveChatPayload(d, opts);
    if (d.type === "artifact") return resolveArtifactPayload(d, opts);
    if (d.type === "inbox") return resolveInboxPayload(d, opts);
    return Promise.resolve({ error: "Unknown attach source." });
  }

  /* ------------------------------------------------------------------
   * doAttach — POST the resolved payload, update caches + UI
   * ------------------------------------------------------------------ */

  function doAttach(pick, opts) {
    const p = pick && typeof pick === "object" ? pick : {};
    const beadId = String(p.beadId || "").trim();
    const pid = String(p.projectId || currentProjectId() || "").trim();
    if (!beadId) { setPopStatus("Pick a bead first.", "err"); return Promise.resolve(null); }
    if (!pid) { setPopStatus("Select a project first (the bead list needs one).", "err"); return Promise.resolve(null); }
    const token = ui.picker.token;
    const desc = resolveSource(token);
    if (!desc) {
      setPopStatus("Source content expired — reopen the card or panel and try again.", "err");
      return Promise.resolve(null);
    }
    setPopStatus("Attaching…", "");
    const o = opts && typeof opts === "object" ? opts : {};
    return resolveAttachPayload(desc, { stage: o.stage, kind: o.kind }).then(function (resolved) {
      if (!resolved || resolved.error) {
        setPopStatus((resolved && resolved.error) || "Could not prepare the attachment.", "err");
        return null;
      }
      const payload = resolved.payload;
      payload.project_id = pid;
      return postJson("/api/beads/" + encodeURIComponent(beadId) + "/attachments", payload, 25000).then(function (res) {
        const described = describeAttachResult(res);
        if (!described.ok) {
          setPopStatus(described.message, "err");
          return null;
        }
        const data = res && res.data && typeof res.data === "object" ? res.data : {};
        const att = data.attachment && typeof data.attachment === "object" ? data.attachment : null;
        const rec = getRec(beadId);
        if (rec && att && att.id) {
          if (!Array.isArray(rec.attachments)) rec.attachments = [];
          const exists = rec.attachments.some(function (a) { return a && a.id === att.id; });
          if (!exists) rec.attachments.unshift(att);
          rec.fetchedAt = Date.now();
          renderSlot(beadId);
        }
        updateCardPill(beadId, rec);
        saveLastTarget({ beadId: beadId, projectId: pid, title: att && att.title ? att.title : "" });
        showToast(described.message + " " + beadId, "ok");
        setPopStatus(described.message, "ok");
        setTimeout(function () { closePicker(false); }, described.deduped ? 500 : 700);
        return described;
      });
    }).catch(function (err) {
      setPopStatus(String((err && err.message) || err) || "Attach failed.", "err");
      return null;
    });
  }

  /* ------------------------------------------------------------------
   * Upload (drag/drop + file picker)
   * ------------------------------------------------------------------ */

  function uploadRowsFor(beadId) {
    const id = String(beadId || "").trim();
    if (!ui.filters[id]) ui.filters[id] = { kind: "all", stage: "all", uploads: [] };
    return ui.filters[id].uploads;
  }

  function setUploadRow(beadId, index, patch) {
    const rows = uploadRowsFor(beadId);
    if (index >= 0 && index < rows.length) {
      rows[index] = Object.assign({}, rows[index], patch);
      renderSlot(beadId);
    }
  }

  function handleFiles(fileList, beadId, pid, stage) {
    const id = String(beadId || "").trim();
    if (!id || !hasDom()) return Promise.resolve();
    const project = String(pid || currentProjectId() || "").trim();
    if (!project) { showToast("Select a project first — attachments are scoped to one.", "err"); return Promise.resolve(); }
    const files = Array.prototype.slice.call(fileList || []);
    if (!files.length) return Promise.resolve();
    const rows = uploadRowsFor(id);
    rows.length = 0;
    const accepted = files.slice(0, MAX_FILES_PER_DROP);
    for (const f of accepted) {
      rows.push({ name: f.name || "file", state: "pending", message: "" });
    }
    if (files.length > accepted.length) {
      rows.push({ name: files.length - accepted.length + " more files", state: "error", message: "Skipped — max " + MAX_FILES_PER_DROP + " files per batch." });
    }
    renderSlot(id);
    let chain = Promise.resolve();
    accepted.forEach(function (file, idx) {
      chain = chain.then(function () {
        if (fileTooLarge(file.size)) {
          setUploadRow(id, idx, { state: "error", message: "Too large — " + formatBytes(file.size) + " exceeds the 10 MB snapshot cap." });
          return null;
        }
        setUploadRow(id, idx, { state: "uploading", message: "Uploading…" });
        return fileToBase64(file).then(function (b64) {
          const payload = buildUploadPayload({
            name: file.name, mime: file.type, title: file.name,
            base64: b64, stage: stage || "build", projectId: project,
          });
          return postJson("/api/beads/" + encodeURIComponent(id) + "/attachments", payload, 30000).then(function (res) {
            const described = describeAttachResult(res);
            setUploadRow(id, idx, {
              state: described.ok ? (described.deduped ? "deduped" : "done") : "error",
              message: described.message,
            });
            return described;
          });
        }).catch(function (err) {
          setUploadRow(id, idx, { state: "error", message: String((err && err.message) || err) || "Upload failed." });
          return null;
        });
      });
    });
    return chain.then(function () {
      // Pull the authoritative story + list back from the server.
      return refreshBead(id, { projectId: project });
    }).then(function () {
      const okCount = uploadRowsFor(id).filter(function (r) { return r.state === "done" || r.state === "deduped"; }).length;
      if (okCount) showToast(okCount + (okCount === 1 ? " file attached." : " files attached."), "ok");
    });
  }

  /* ------------------------------------------------------------------
   * Preview modal — module-owned (deliberately does NOT reuse the page's
   * #htmlReportModal / #imgLightboxModal / #localFileModal elements, which a
   * sibling beta may be editing; same overlay pattern as visual-inbox.js).
   * ------------------------------------------------------------------ */

  function ensureModal() {
    if (ui.modalEl || !hasDom()) return ui.modalEl;
    const el = document.createElement("div");
    el.className = "ba-modal";
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-modal", "true");
    el.setAttribute("aria-label", "Attachment preview");
    el.hidden = true;
    el.innerHTML = modalHtml();
    document.body.appendChild(el);
    ui.modalEl = el;
    return el;
  }

  function revokeBlobUrls() {
    for (const u of ui.preview.blobUrls) {
      try { URL.revokeObjectURL(u); } catch (_) {}
    }
    ui.preview.blobUrls = [];
  }

  // Full-Screen / Maximize toggle on the preview modal (wp-ew5.4). The
  // element-level state is applied by the pure applyFullscreenState; the
  // toggle button's icon, label, title and aria-pressed follow the state.
  function setModalFullscreen(on) {
    const next = applyFullscreenState(ui.modalEl, on);
    ui.preview.fullscreen = next;
    const btn = ui.modalEl && typeof ui.modalEl.querySelector === "function"
      ? ui.modalEl.querySelector("[data-ba-fullscreen-toggle]")
      : null;
    if (!btn) return next;
    const label = next ? "Exit Full Screen" : "Full Screen";
    btn.setAttribute("aria-pressed", next ? "true" : "false");
    btn.setAttribute("title", label);
    btn.setAttribute("aria-label", label);
    if (typeof btn.innerHTML === "string") btn.innerHTML = fullscreenBtnInner(next);
    return next;
  }

  function closePreview() {
    if (!ui.preview.open) return;
    ui.preview.open = false;
    setModalFullscreen(false); // reset: the next open starts windowed (or per opts)
    ui.preview.seq++;
    revokeBlobUrls();
    if (ui.modalEl) ui.modalEl.hidden = true;
    if (ui.preview.lastFocus && typeof ui.preview.lastFocus.focus === "function") {
      try { ui.preview.lastFocus.focus(); } catch (_) {}
    }
    ui.preview.lastFocus = null;
  }

  function modalPart(sel) {
    return ui.modalEl ? ui.modalEl.querySelector(sel) : null;
  }

  function setModalStatus(message, kind) {
    const el = modalPart("[data-ba-modal-status]");
    if (!el) return;
    if (!message) { el.hidden = true; el.textContent = ""; return; }
    el.hidden = false;
    el.textContent = String(message);
    el.classList.toggle("is-ok", kind === "ok");
    el.classList.toggle("is-err", kind === "err");
  }

  function decodeText(bytes) {
    try {
      if (typeof TextDecoder === "function") return new TextDecoder("utf-8").decode(bytes);
    } catch (_) {}
    let s = "";
    for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return s;
  }

  function wrapHtmlFallback(raw, lang) {
    const isSvg = String(lang || "").toLowerCase() === "svg";
    return "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
      + "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
      + "<style>html,body{margin:0;padding:0;background:#fff}</style></head><body>"
      + (isSvg ? raw : raw) + "</body></html>";
  }

  function attachmentFileName(att) {
    const title = String((att && att.title) || "attachment").replace(/[\\/:*?"<>|]+/g, "_").trim() || "attachment";
    const mime = String((att && att.mime_type) || "");
    let ext = extForMime(mime);
    if (!ext) {
      const m = /\.([A-Za-z0-9]{1,6})$/.exec(title);
      ext = m ? "." + m[1].toLowerCase() : "";
    }
    return /\.(html?|svg|pdf|md|txt|json|ya?ml|csv|diff|patch|png|jpe?g|gif|webp|zip)$/i.test(title) ? title : title + ext;
  }

  // opts (optional): { fullscreen: true } opens straight into Full-Screen
  // (used by the Documents & Reports card's Full Screen button, wp-ew5.4).
  function openPreview(beadId, attId, opts) {
    if (!hasDom()) return Promise.resolve();
    const bid = String(beadId || "").trim();
    const aid = String(attId || "").trim();
    if (!bid || !aid) return Promise.resolve();
    const o = opts && typeof opts === "object" ? opts : {};
    ensureModal();
    closePicker(false);
    const rec = getRec(bid);
    let att = null;
    if (rec && Array.isArray(rec.attachments)) {
      for (const a of rec.attachments) {
        if (a && String(a.id || "") === aid) { att = a; break; }
      }
    }
    const seq = ++ui.preview.seq;
    ui.preview.open = true;
    ui.preview.beadId = bid;
    ui.preview.attId = aid;
    ui.preview.lastFocus = (typeof document !== "undefined" && document.activeElement) || null;
    ui.preview.blobUrls = [];
    revokeBlobUrls();
    const modal = ui.modalEl;
    if (!modal) return Promise.resolve();
    modal.hidden = false;
    setModalFullscreen(Boolean(o.fullscreen));
    setModalStatus("", "");
    const titleEl = modalPart("[data-ba-modal-title]");
    const badgesEl = modalPart("[data-ba-modal-badges]");
    const metaEl = modalPart("[data-ba-modal-meta]");
    const bodyEl = modalPart("[data-ba-modal-body]");
    const dlBtn = modalPart("[data-ba-modal-download]");
    if (titleEl) titleEl.textContent = att ? String(att.title || aid) : aid;
    if (badgesEl) {
      badgesEl.innerHTML = att ? (stageBadgeHtml(att.stage) + kindBadgeHtml(att.kind)) : "";
    }
    if (metaEl) {
      if (att) {
        const bits = [];
        const size = formatBytes(att.size_bytes);
        if (size) bits.push(size);
        if (att.mime_type) bits.push(String(att.mime_type));
        if (att.sha256) bits.push("sha256 " + String(att.sha256).slice(0, 12));
        bits.push(authorLabel(att.author));
        const when = formatLocalTimestamp(att.created_at);
        if (when) bits.push(when);
        if (att.source && att.source.origin) bits.push("via " + String(att.source.origin));
        metaEl.textContent = bits.filter(Boolean).join(" · ");
      } else {
        metaEl.textContent = "";
      }
    }
    if (dlBtn) dlBtn.hidden = true;
    if (bodyEl) bodyEl.innerHTML = '<div class="ba-modal-note">Loading preview…</div>';

    const pid = (rec && rec.projectId) || (slotEl(bid) ? slotEl(bid).getAttribute("data-ba-show-project") : "") || currentProjectId();
    if (!att) {
      // Not in cache (older record or stale slot): load the bead once, then retry.
      return refreshBead(bid, { projectId: pid || "" }).then(function () {
        if (seq !== ui.preview.seq) return;
        const r2 = getRec(bid);
        if (r2 && Array.isArray(r2.attachments)) {
          for (const a of r2.attachments) {
            if (a && String(a.id || "") === aid) { att = a; break; }
          }
        }
        if (!att) {
          if (bodyEl) bodyEl.innerHTML = '<div class="ba-modal-note">Attachment not found — it may have been removed.</div>';
          setModalStatus("This attachment is no longer on the bead.", "err");
          return;
        }
        return loadPreviewContent(bid, aid, att, pid, seq);
      });
    }
    return loadPreviewContent(bid, aid, att, pid, seq);
  }

  function loadPreviewContent(bid, aid, att, pid, seq) {
    const bodyEl = modalPart("[data-ba-modal-body]");
    const dlBtn = modalPart("[data-ba-modal-download]");
    return fetchBytes(contentUrl(bid, aid, pid), 25000).then(function (res) {
      if (seq !== ui.preview.seq || !ui.preview.open) return;
      if (!res.ok || !res.bytes) {
        if (bodyEl) bodyEl.innerHTML = '<div class="ba-modal-note">Could not load the file (HTTP ' + res.status + ").</div>";
        setModalStatus("Preview failed — the server refused or the file is missing.", "err");
        return;
      }
      const bytes = res.bytes;
      const fileName = attachmentFileName(att);
      const preview = classifyPreview(att.mime_type, fileName);
      if (dlBtn) {
        dlBtn.hidden = false;
        dlBtn.onclick = function () {
          try {
            const blob = new Blob([bytes], { type: String(att.mime_type || "application/octet-stream") });
            const url = URL.createObjectURL(blob);
            ui.preview.blobUrls.push(url);
            const a = document.createElement("a");
            a.href = url;
            a.download = fileName;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
          } catch (_) {}
        };
      }
      if (!bodyEl) return;
      if (preview === "iframe-html") {
        const text = decodeText(bytes);
        const lang = String(att.mime_type || "").indexOf("svg") !== -1 ? "svg" : "html";
        const host = hostObj();
        let srcdoc;
        if (host && typeof host.buildHtmlReportSrcdoc === "function") {
          try {
            srcdoc = host.buildHtmlReportSrcdoc(text, lang, {
              cardId: "ba-preview-" + aid,
              theme: typeof host.getActiveTheme === "function" ? host.getActiveTheme() : "",
            });
          } catch (_) { srcdoc = ""; }
        }
        if (!srcdoc) srcdoc = wrapHtmlFallback(text, lang);
        bodyEl.innerHTML = "";
        const iframe = document.createElement("iframe");
        iframe.setAttribute("sandbox", "allow-scripts"); // hard sandbox: scripts only, no same-origin, no top navigation
        iframe.setAttribute("referrerpolicy", "no-referrer");
        iframe.setAttribute("title", "Attachment preview");
        iframe.srcdoc = srcdoc; // property assignment: no attribute-escaping risk
        bodyEl.appendChild(iframe);
        setModalStatus("Rendered in a sandboxed iframe — scripts cannot reach the app.", "");
        return;
      }
      if (preview === "image") {
        const blob = new Blob([bytes], { type: String(att.mime_type || "image/png") });
        const url = URL.createObjectURL(blob);
        ui.preview.blobUrls.push(url);
        bodyEl.innerHTML = '<div class="ba-modal-imgwrap"><img alt="' + escapeHtml(String(att.title || "Attachment")) + '" src="' + escapeHtml(url) + '"></div>';
        return;
      }
      if (preview === "pdf") {
        const blob = new Blob([bytes], { type: "application/pdf" });
        const url = URL.createObjectURL(blob);
        ui.preview.blobUrls.push(url);
        bodyEl.innerHTML = '<iframe title="' + escapeHtml(String(att.title || "PDF")) + '" src="' + escapeHtml(url) + '"></iframe>';
        return;
      }
      const text = decodeText(bytes);
      if (preview === "markdown") {
        const host = hostObj();
        let rendered = "";
        if (host && typeof host.renderMarkdown === "function") {
          try { rendered = String(host.renderMarkdown(text) || ""); } catch (_) { rendered = ""; }
        }
        bodyEl.innerHTML = '<div class="md ba-modal-md">' + (rendered || '<pre class="ba-modal-pre">' + escapeHtml(text) + "</pre>") + "</div>";
        return;
      }
      if (preview === "text") {
        bodyEl.innerHTML = '<pre class="ba-modal-pre">' + escapeHtml(truncateText(text, 400000)) + "</pre>";
        return;
      }
      bodyEl.innerHTML = '<div class="ba-modal-note">No inline preview for this file type ('
        + escapeHtml(String(att.mime_type || "unknown")) + "). Use Download to open it locally.</div>";
    }).catch(function (err) {
      if (seq !== ui.preview.seq) return;
      if (bodyEl) bodyEl.innerHTML = '<div class="ba-modal-note">Preview failed: ' + escapeHtml(String((err && err.message) || err)) + "</div>";
      setModalStatus("Preview failed.", "err");
    });
  }

  /* ------------------------------------------------------------------
   * Inbox decoration (module-side; visual-inbox.js untouched)
   * ------------------------------------------------------------------ */

  function decorateInboxViewer(node) {
    if (!node || node.nodeType !== 1) return;
    if (node.closest && node.closest(".ba-popover, .ba-modal, .ba-toast, [data-ba-show]")) return;
    const viewers = node.matches && node.matches(".inbox-viewer")
      ? [node]
      : (node.querySelectorAll ? Array.prototype.slice.call(node.querySelectorAll(".inbox-viewer")) : []);
    for (const viewer of viewers) {
      const actions = viewer.querySelector(".inbox-viewer-actions");
      if (!actions) continue;
      if (actions.querySelector("[data-ba-injected='1']")) continue;
      const id = String(viewer.getAttribute("data-inbox-viewer-id") || "").trim();
      if (!id) continue;
      const holder = document.createElement("span");
      holder.setAttribute("data-ba-injected", "1");
      holder.style.display = "inline-flex";
      holder.style.gap = "6px";
      holder.innerHTML = inboxAttachButtonHtml(id);
      actions.appendChild(holder);
    }
  }

  function startInboxObserver() {
    if (!hasDom() || ui.observer || typeof MutationObserver !== "function") return;
    ui.observer = new MutationObserver(function (mutations) {
      for (const m of mutations) {
        if (!m.addedNodes) continue;
        for (let i = 0; i < m.addedNodes.length; i++) {
          decorateInboxViewer(m.addedNodes[i]);
        }
      }
    });
    ui.observer.observe(document.body, { childList: true, subtree: true });
  }

  /* ------------------------------------------------------------------
   * Event delegation (one set of document listeners; no index.html wiring)
   * ------------------------------------------------------------------ */

  function closestEl(target, sel) {
    if (!target || typeof target.closest !== "function") return null;
    try { return target.closest(sel); } catch (_) { return null; }
  }

  function beadIdFromSlot(el) {
    const section = closestEl(el, "[data-ba-show]");
    return section ? String(section.getAttribute("data-ba-show") || "") : "";
  }

  function bindDocumentEvents() {
    document.addEventListener("click", function (ev) {
      const target = ev.target;
      if (!target) return;

      const popClose = closestEl(target, "[data-ba-pop-close]");
      if (popClose) { closePicker(); return; }

      const modalClose = closestEl(target, "[data-ba-modal-close]");
      if (modalClose) { closePreview(); return; } // works from windowed OR full-screen

      const fsToggle = closestEl(target, "[data-ba-fullscreen-toggle]");
      if (fsToggle && ui.preview.open) {
        ev.preventDefault();
        setModalFullscreen(!ui.preview.fullscreen);
        return;
      }

      const pick = closestEl(target, "[data-ba-pick]");
      if (pick && ui.picker.open) {
        ev.preventDefault();
        const opts = pickerOptions();
        doAttach(
          { beadId: pick.getAttribute("data-ba-pick-bead"), projectId: pick.getAttribute("data-ba-pick-project") },
          opts
        );
        return;
      }

      const attach = closestEl(target, "[data-ba-attach]");
      if (attach) {
        ev.preventDefault();
        if (ui.picker.open && ui.picker.anchor === attach) { closePicker(); return; }
        openPicker(attach, attach.getAttribute("data-ba-token"));
        return;
      }

      const preview = closestEl(target, "[data-ba-preview]");
      if (preview) {
        ev.preventDefault();
        const aid = preview.getAttribute("data-ba-preview");
        let bid = String(preview.getAttribute("data-ba-preview-bead") || "").trim() || beadIdFromSlot(preview);
        if (!bid) bid = currentShowBeadId();
        // The Documents & Reports card's Full Screen button carries
        // data-ba-fullscreen="1" alongside data-ba-preview (wp-ew5.4).
        const wantFullscreen = preview.getAttribute("data-ba-fullscreen") === "1";
        openPreview(bid, aid, wantFullscreen ? { fullscreen: true } : null);
        return;
      }

      const refresh = closestEl(target, "[data-ba-refresh]");
      if (refresh) {
        ev.preventDefault();
        const bid = String(refresh.getAttribute("data-ba-refresh") || "").trim() || beadIdFromSlot(refresh);
        if (bid) {
          const f = ui.filters[bid];
          if (f) f.uploads = [];
          refreshBead(bid);
        }
        return;
      }

      const uploadBtn = closestEl(target, "[data-ba-upload-btn]");
      if (uploadBtn && !uploadBtn.disabled) {
        ev.preventDefault();
        ui.uploadTarget = {
          beadId: String(uploadBtn.getAttribute("data-ba-upload-bead") || "") || beadIdFromSlot(uploadBtn),
          projectId: String(uploadBtn.getAttribute("data-ba-upload-project") || ""),
          stage: String(uploadBtn.getAttribute("data-ba-upload-stage") || "build"),
        };
        if (ui.fileInputEl) { try { ui.fileInputEl.click(); } catch (_) {} }
        return;
      }

      const kindPill = closestEl(target, "[data-ba-filter-kind]");
      if (kindPill) {
        ev.preventDefault();
        const bid = beadIdFromSlot(kindPill);
        if (bid) {
          if (!ui.filters[bid]) ui.filters[bid] = { kind: "all", stage: "all", uploads: [] };
          ui.filters[bid].kind = String(kindPill.getAttribute("data-ba-filter-kind") || "all");
          renderSlot(bid);
        }
        return;
      }

      const stagePill = closestEl(target, "[data-ba-filter-stage]");
      if (stagePill) {
        ev.preventDefault();
        const bid = beadIdFromSlot(stagePill);
        if (bid) {
          if (!ui.filters[bid]) ui.filters[bid] = { kind: "all", stage: "all", uploads: [] };
          ui.filters[bid].stage = String(stagePill.getAttribute("data-ba-filter-stage") || "all");
          renderSlot(bid);
        }
        return;
      }

      // Outside click closes the picker (but not the attach button that opened it).
      if (ui.picker.open && ui.popoverEl) {
        const insidePop = ui.popoverEl.contains(target);
        const insideTrigger = closestEl(target, "[data-ba-attach]");
        if (!insidePop && !insideTrigger) closePicker(false);
      }
    });

    document.addEventListener("input", function (ev) {
      const target = ev.target;
      if (target && target.matches && target.matches("[data-ba-pop-search]")) {
        ui.picker.query = String(target.value || "");
        renderPickerList();
      }
    });

    document.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape" && ev.key !== "Esc") return;
      // Full-Screen first: Escape shrinks back to the windowed modal before
      // it ever closes the preview (wp-ew5.4).
      const action = escapeAction({
        previewOpen: ui.preview.open,
        pickerOpen: ui.picker.open,
        fullscreen: ui.preview.fullscreen,
      });
      if (action === "exit-fullscreen") { setModalFullscreen(false); return; }
      if (action === "close-preview") { closePreview(); return; }
      if (action === "close-picker") { closePicker(); return; }
    });

    document.addEventListener("dragover", function (ev) {
      const dz = closestEl(ev.target, "[data-ba-dropzone]");
      if (!dz) return;
      ev.preventDefault();
      if (ev.dataTransfer) {
        try { ev.dataTransfer.dropEffect = "copy"; } catch (_) {}
      }
      ui.dragDepth++;
      dz.classList.add("ba-dragover");
    });

    document.addEventListener("dragleave", function (ev) {
      const dz = closestEl(ev.target, "[data-ba-dropzone]");
      if (!dz) return;
      ui.dragDepth = Math.max(0, ui.dragDepth - 1);
      if (ui.dragDepth === 0) dz.classList.remove("ba-dragover");
    });

    document.addEventListener("drop", function (ev) {
      const dz = closestEl(ev.target, "[data-ba-dropzone]");
      if (!dz) return;
      ev.preventDefault();
      ui.dragDepth = 0;
      dz.classList.remove("ba-dragover");
      const files = ev.dataTransfer && ev.dataTransfer.files ? ev.dataTransfer.files : null;
      if (!files || !files.length) return;
      const bid = String(dz.getAttribute("data-ba-drop-bead") || "") || beadIdFromSlot(dz);
      const pid = String(dz.getAttribute("data-ba-drop-project") || "");
      handleFiles(files, bid, pid, "build");
    });
  }

  function ensureFileInput() {
    if (ui.fileInputEl || !hasDom()) return ui.fileInputEl;
    const input = document.createElement("input");
    input.type = "file";
    input.multiple = true;
    input.hidden = true;
    input.setAttribute("aria-hidden", "true");
    input.tabIndex = -1;
    input.addEventListener("change", function () {
      const files = input.files;
      const t = ui.uploadTarget || {};
      input.value = ""; // allow re-picking the same file
      if (files && files.length) {
        handleFiles(files, t.beadId, t.projectId, t.stage || "build");
      }
      ui.uploadTarget = null;
    });
    document.body.appendChild(input);
    ui.fileInputEl = input;
    return input;
  }

  /* ------------------------------------------------------------------
   * init + public API
   * ------------------------------------------------------------------ */

  function init(_host) {
    if (!hasDom()) return null;
    if (ui.initialized) return ui.handle;
    ui.doc = document;
    ensureStyles(document);
    ensurePopover();
    ensureModal();
    ensureToast();
    ensureFileInput();
    bindDocumentEvents();
    startInboxObserver();
    ui.initialized = true;
    ui.handle = {
      version: VERSION,
      refreshBead: refreshBead,
      openPreview: openPreview,
      closePreview: closePreview,
      closePicker: closePicker,
      beadShowHtml: beadShowHtml,
      handleFiles: handleFiles,
    };
    return ui.handle;
  }

  // Self-init when loaded as a classic script at the end of <body>.
  if (hasDom()) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () { init(); });
    } else {
      init();
    }
  }

  return {
    version: VERSION,
    // constants
    STAGE_ORDER: STAGE_ORDER,
    STAGE_META: STAGE_META,
    KIND_META: KIND_META,
    EVENT_META: EVENT_META,
    AUTHOR_META: AUTHOR_META,
    MAX_SNAPSHOT_BYTES: MAX_SNAPSHOT_BYTES,
    LAST_TARGET_KEY: LAST_TARGET_KEY,
    STYLE_ID: STYLE_ID,
    // pure helpers (Node-testable)
    escapeHtml: escapeHtml,
    sanitizeHttpUrl: sanitizeHttpUrl,
    formatLocalTimestamp: formatLocalTimestamp,
    formatBytes: formatBytes,
    pathBasename: pathBasename,
    truncateText: truncateText,
    shortHash: shortHash,
    stageMeta: stageMeta,
    kindMeta: kindMeta,
    eventMeta: eventMeta,
    authorMeta: authorMeta,
    authorLabel: authorLabel,
    attachmentCount: attachmentCount,
    normalizeAttachmentList: normalizeAttachmentList,
    normalizeStoryList: normalizeStoryList,
    classifyPreview: classifyPreview,
    guessMime: guessMime,
    guessKind: guessKind,
    extForMime: extForMime,
    buildTitleFromHtml: buildTitleFromHtml,
    filterAttachments: filterAttachments,
    distinctKinds: distinctKinds,
    distinctStages: distinctStages,
    countPillHtml: countPillHtml,
    stageBadgeHtml: stageBadgeHtml,
    kindBadgeHtml: kindBadgeHtml,
    renderStoryRefHtml: renderStoryRefHtml,
    buildStoryItemHtml: buildStoryItemHtml,
    buildStoryHtml: buildStoryHtml,
    buildFilterPillsHtml: buildFilterPillsHtml,
    buildAttachmentCardHtml: buildAttachmentCardHtml,
    buildUploadRowsHtml: buildUploadRowsHtml,
    buildGalleryHtml: buildGalleryHtml,
    buildShowCardsHtml: buildShowCardsHtml,
    // wp-ew5.4: Documents & Reports + Full-Screen preview helpers
    docFormatLabel: docFormatLabel,
    isDocumentAttachment: isDocumentAttachment,
    buildDocCardHtml: buildDocCardHtml,
    buildDocsReportsHtml: buildDocsReportsHtml,
    buildDocsSectionHtml: buildDocsSectionHtml,
    applyFullscreenState: applyFullscreenState,
    escapeAction: escapeAction,
    fullscreenToggleHtml: fullscreenToggleHtml,
    chatCardAttachHtml: chatCardAttachHtml,
    artifactAttachHtml: artifactAttachHtml,
    artifactToken: artifactToken,
    inboxAttachButtonHtml: inboxAttachButtonHtml,
    resolveSource: resolveSource,
    popoverHtml: popoverHtml,
    modalHtml: modalHtml,
    buildBeadListRowsHtml: buildBeadListRowsHtml,
    buildUploadPayload: buildUploadPayload,
    fileTooLarge: fileTooLarge,
    describeAttachResult: describeAttachResult,
    attachmentFileName: attachmentFileName,
    // browser controller
    init: init,
    isInitialized: function () { return ui.initialized; },
    beadShowHtml: beadShowHtml,
    refreshBead: refreshBead,
    openPreview: openPreview,
    closePreview: closePreview,
    closePicker: closePicker,
  };
});