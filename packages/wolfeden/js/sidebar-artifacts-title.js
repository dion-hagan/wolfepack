/* Sidebar Artifacts Title Parity (wp-06a.8 / brg_93165e11d6).
 *
 * Brings right-sidebar thread Artifacts title extraction and card
 * classification to full parity with packages/wolfeden/visual_inbox.py:508-650.
 *
 * Monolith Freeze (CLAUDE.md section 22): pure, DOM-free UMD module loaded via
 * <script src="/js/sidebar-artifacts-title.js"></script> in index.html and
 * directly require()-able in Node unit tests.
 *
 * Exposes ``globalThis.WolfeDenSidebarArtifactsTitle``:
 *   CARD_LANGS
 *   DEFAULT_MAX_TITLE_LEN
 *   stripHtmlText(snippet, opts)
 *   clipTitle(text, maxLen)
 *   isMeaningfulTitle(text)
 *   extractPrecedingHeading(textBefore)
 *   extractHtmlTitle(code, lang, textBefore, fallbackLabel, opts)
 *   classifyCardLang(lang)
 *   extractCardTitle(lang, rawContent, fallbackLabel, textBefore, opts)
 *   extractJsonOrCodeTitle(lang, rawContent, fallbackLabel, textBefore, opts)
 *   extractTitle(type, lang, rawContent, fallbackLabel, textBefore, opts)
 *   extractFileDocArtifacts(messages, opts)  // wp-06a.33: file:/// doc links
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenSidebarArtifactsTitle = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const DEFAULT_MAX_TITLE_LEN = 60;
  const STYLED_TITLE_WINDOW = 3000;
  const PRECEDING_NON_EMPTY_LIMIT = 3;
  const JSON_KEY_PREVIEW_LIMIT = 2;

  const CARD_FALLBACK_LABELS = {
    "dispatch-card": "Dispatch Card",
    "action-card": "Action Card",
    "decision-card": "Decision Card",
    "bead-cards": "Bead Cards",
    "bead-card": "Bead Cards"
  };
  const CARD_LANGS = Object.keys(CARD_FALLBACK_LABELS);

  const STYLE_SCRIPT_BLOCK_RE = /<(style|script)\b[^>]*>[\s\S]*?<\/\1>/gi;
  const UNCLOSED_STYLE_SCRIPT_RE = /<(style|script)\b[^>]*>[\s\S]*$/i;
  const HTML_TAG_RE = /<[^>]+>/g;
  const WS_RE = /\s+/g;

  const HTML_TITLE_RE = /<title[^>]*>([\s\S]*?)<\/title>/i;
  const HTML_HEADING_RE = /<h([1-4])[^>]*>([\s\S]*?)<\/h\1>/i;
  const HTML_ROLE_HEADING_RE = /<[^>]*\srole\s*=\s*["']?heading["']?[^>]*>([^<]{3,120})/i;
  const HTML_CLASS_TITLE_LEAF_RE = /<(?:div|span|p|header|strong|caption|figcaption)(?=[^>]*\sclass\s*=\s*["'][^"']*(?:title|heading|hdr)[^"']*["'])[^>]*>([^<]{3,120})</i;
  const HTML_CLASS_TITLE_OPEN_RE = /<(div|span|p|header|strong|caption|figcaption)(?=[^>]*\sclass\s*=\s*["'][^"']*(?:title|heading|hdr)[^"']*["'])[^>]*>/gi;
  const HTML_STYLE_EL_RE = /<(div|span|p|strong|header)\b([^>]*)>([^<]{3,120})</gi;
  const STYLE_ATTR_RE = /\sstyle\s*=\s*(?:"([^"]*)"|'([^']*)')/i;
  const HTML_ARIA_LABEL_RE = /<(?:svg|section|article|div)\b[^>]*\saria-label\s*=\s*(?:"([^"]{3,120})"|'([^']{3,120})')/i;
  const FONT_SIZE_RE = /font-size\s*:\s*([\d.]+)\s*(px|rem|em)\b/i;
  const FONT_WEIGHT_RE = /font-weight\s*:\s*(bold|[6-9]00)\b/i;
  const SVG_TEXT_RE = /<text\b[^>]*>([^<]{3,120})/i;

  const MD_HEADING_LINE_RE = /^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$/;
  const MD_BOLD_LINE_RE = /^(?:[>*+-]+\s+|\d+\.\s+)?(?:\*\*([^*\r\n]{2,120}?)\*\*|__([^_\r\n]{2,120}?)__)\s*:?\s*$/;
  const FENCE_LINE_RE = /^ {0,3}(?:`{3,}|~{3,})/;

  const DECL_RES = [
    /^\s*export\s+function\s+\S.*$/,
    /^\s*(?:async\s+)?function\s+\S.*$/,
    /^\s*def\s+\S.*$/,
    /^\s*class\s+\S.*$/,
    /^\s*func\s+(?:\([^)]*\)\s*)?\S.*$/,
    /^\s*(?:pub\s+)?fn\s+\S.*$/
  ];

  const COMMENT_LINE_RE = /^(\/\/|\/\*|\*|#|--|;|<!--|%)/;
  const GENERIC_HTML_TITLES = { document: true, untitled: true };

  const NAMED_ENTITIES = {
    amp: "&",
    lt: "<",
    gt: ">",
    quot: "\"",
    apos: "'",
    nbsp: " ",
    mdash: "\u2014",
    ndash: "\u2013",
    hellip: "\u2026",
    lsquo: "\u2018",
    rsquo: "\u2019",
    ldquo: "\u201C",
    rdquo: "\u201D"
  };

  function decodeHtmlEntitiesOnce(text) {
    return String(text || "").replace(/&(#x[0-9a-fA-F]+|#[0-9]+|[a-zA-Z]+);/g, function (match, ent) {
      if (ent[0] === "#") {
        const isHex = ent[1] === "x" || ent[1] === "X";
        const code = parseInt(ent.slice(isHex ? 2 : 1), isHex ? 16 : 10);
        if (isFinite(code) && code >= 0 && code <= 0x10ffff) {
          try {
            return String.fromCodePoint(code);
          } catch (err) {
            return match;
          }
        }
        return match;
      }
      const key = ent.toLowerCase();
      return Object.prototype.hasOwnProperty.call(NAMED_ENTITIES, key) ? NAMED_ENTITIES[key] : match;
    });
  }

  function stripHtmlText(snippet, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const dropCodeBlocks = o.dropCodeBlocks !== false;
    let txt = String(snippet == null ? "" : snippet);
    if (dropCodeBlocks) {
      txt = txt.replace(STYLE_SCRIPT_BLOCK_RE, " ");
      if (o.dropUnclosedCodeBlocks === true) {
        txt = txt.replace(UNCLOSED_STYLE_SCRIPT_RE, " ");
      }
    }
    txt = txt.replace(HTML_TAG_RE, " ");
    txt = decodeHtmlEntitiesOnce(txt);
    return txt.replace(WS_RE, " ").trim();
  }

  function countLines(text) {
    const s = String(text == null ? "" : text);
    if (!s.trim()) return 0;
    const lines = s.split(/\r?\n/);
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    return lines.length;
  }

  function pluralLines(n) {
    return n + (n === 1 ? " line" : " lines");
  }

  function maxLenFromOpts(opts) {
    if (typeof opts === "number" && opts > 0) return Math.floor(opts);
    if (opts && typeof opts === "object" && typeof opts.maxLen === "number" && opts.maxLen > 0) {
      return Math.floor(opts.maxLen);
    }
    return DEFAULT_MAX_TITLE_LEN;
  }

  function collapseAndClip(text, maxLen) {
    const limit = typeof maxLen === "number" && maxLen > 0 ? Math.floor(maxLen) : DEFAULT_MAX_TITLE_LEN;
    const cleaned = String(text == null ? "" : text).replace(WS_RE, " ").trim();
    if (!cleaned) return "";
    if (cleaned.length <= limit) return cleaned;
    return cleaned.slice(0, Math.max(0, limit - 1)).trim() + "\u2026";
  }

  function clipTitle(text, maxLen) {
    const cleaned = stripHtmlText(text, { dropCodeBlocks: true, dropUnclosedCodeBlocks: true });
    return collapseAndClip(cleaned, maxLen);
  }

  function isMeaningfulTitle(text) {
    const s = String(text == null ? "" : text).trim();
    if (!s) return false;
    // Require at least one letter or digit so bare "{", "[", "}", "---", etc. never pass.
    try {
      return /[\p{L}\p{N}]/u.test(s);
    } catch (err) {
      return /[A-Za-z0-9]/.test(s);
    }
  }

  function cleanTitleCandidate(raw, maxLen, alreadyStripped) {
    const clipped = alreadyStripped ? collapseAndClip(raw, maxLen) : clipTitle(raw, maxLen);
    if (!clipped || !isMeaningfulTitle(clipped)) return "";
    return clipped;
  }

  function cleanMarkdownInline(raw) {
    return String(raw == null ? "" : raw)
      .replace(/`([^`]*)`/g, "$1")
      .replace(/\*\*([^*]+)\*\*/g, "$1")
      .replace(/__([^_]+)__/g, "$1")
      .replace(/\*([^*]+)\*/g, "$1")
      .replace(/~~([^~]+)~~/g, "$1")
      .trim();
  }

  function extractPrecedingHeading(textBefore) {
    if (!textBefore) return "";
    const lines = String(textBefore).split(/\r?\n/);
    let nonEmptySeen = 0;
    let boldFallback = "";
    for (let i = lines.length - 1; i >= 0; i--) {
      const stripped = lines[i].trim();
      if (!stripped) continue;
      if (FENCE_LINE_RE.test(stripped)) break;
      const hm = MD_HEADING_LINE_RE.exec(stripped);
      if (hm) {
        const heading = stripHtmlText(cleanMarkdownInline(hm[1]), { dropCodeBlocks: false });
        if (heading && isMeaningfulTitle(heading)) return heading;
      }
      if (!boldFallback) {
        const bm = MD_BOLD_LINE_RE.exec(stripped);
        if (bm) {
          const boldText = stripHtmlText(cleanMarkdownInline(bm[1] || bm[2] || ""), { dropCodeBlocks: false })
            .replace(/\s*[:\uFF1A]\s*$/, "")
            .trim();
          if (boldText && isMeaningfulTitle(boldText)) boldFallback = boldText;
        }
      }
      nonEmptySeen++;
      if (nonEmptySeen >= PRECEDING_NON_EMPTY_LIMIT) break;
    }
    return boldFallback;
  }

  function styleIsProminent(style) {
    const s = String(style || "");
    if (!s) return false;
    const fm = FONT_SIZE_RE.exec(s);
    if (fm) {
      const value = parseFloat(fm[1]);
      const unit = String(fm[2] || "").toLowerCase();
      const threshold = unit === "px" ? 15.0 : 1.05;
      if (isFinite(value) && value >= threshold) return true;
    }
    return FONT_WEIGHT_RE.test(s);
  }

  function extractStyleProminentTitle(windowText) {
    const candidates = [];
    HTML_STYLE_EL_RE.lastIndex = 0;
    let m;
    while ((m = HTML_STYLE_EL_RE.exec(windowText)) !== null) {
      const attrs = m[2] || "";
      const sm = STYLE_ATTR_RE.exec(attrs);
      const styleVal = sm ? (sm[1] || sm[2] || "") : "";
      if (!styleIsProminent(styleVal)) continue;
      const text = stripHtmlText(m[3], { dropCodeBlocks: false });
      if (text.length < 3 || text.length > 120 || !isMeaningfulTitle(text)) continue;
      const words = text.split(/\s+/);
      const isBadge = text === text.toUpperCase() && /[A-Z]/.test(text) && words.length === 1 && text.length <= 10;
      candidates.push({ text: text, isBadge: isBadge });
    }
    for (let i = 0; i < candidates.length; i++) {
      if (!candidates[i].isBadge) return candidates[i].text;
    }
    for (let i = 0; i < candidates.length; i++) {
      if (candidates[i].text.length >= 4) return candidates[i].text;
    }
    return "";
  }

  function extractClassTitleFallback(windowText) {
    HTML_CLASS_TITLE_OPEN_RE.lastIndex = 0;
    let m;
    while ((m = HTML_CLASS_TITLE_OPEN_RE.exec(windowText)) !== null) {
      const tag = m[1].toLowerCase();
      const start = m.index + m[0].length;
      const slice = windowText.slice(start, start + 240);
      const closeRe = new RegExp("</" + tag + "\\s*>", "i");
      const cm = closeRe.exec(slice);
      if (!cm) continue;
      const inner = slice.slice(0, cm.index);
      const text = stripHtmlText(inner, { dropCodeBlocks: false });
      if (text.length >= 3 && text.length <= 120 && isMeaningfulTitle(text)) {
        return text;
      }
    }
    return "";
  }

  function extractStyledTitle(windowText) {
    const rm = HTML_ROLE_HEADING_RE.exec(windowText);
    if (rm) {
      const cand = stripHtmlText(rm[1], { dropCodeBlocks: false });
      if (cand.length >= 3 && cand.length <= 120 && isMeaningfulTitle(cand)) return cand;
    }
    const cm = HTML_CLASS_TITLE_LEAF_RE.exec(windowText);
    if (cm) {
      const cand = stripHtmlText(cm[1], { dropCodeBlocks: false });
      if (cand.length >= 3 && cand.length <= 120 && isMeaningfulTitle(cand)) return cand;
    }
    const nestedClass = extractClassTitleFallback(windowText);
    if (nestedClass) return nestedClass;
    const styled = extractStyleProminentTitle(windowText);
    if (styled) return styled;
    const am = HTML_ARIA_LABEL_RE.exec(windowText);
    if (am) {
      const cand = stripHtmlText(am[1] || am[2] || "", { dropCodeBlocks: false });
      if (cand.length >= 3 && cand.length <= 120 && isMeaningfulTitle(cand)) return cand;
    }
    return "";
  }

  function extractHtmlTitle(code, lang, textBefore, fallbackLabel, opts) {
    const raw = String(code == null ? "" : code);
    const l = String(lang == null ? "" : lang).toLowerCase();
    const limit = maxLenFromOpts(opts);
    const cleanCode = raw.replace(STYLE_SCRIPT_BLOCK_RE, " ");
    const win = cleanCode.slice(0, STYLED_TITLE_WINDOW);
    let title = "";

    const tm = HTML_TITLE_RE.exec(cleanCode);
    if (tm) {
      const cand = stripHtmlText(tm[1], { dropCodeBlocks: true, dropUnclosedCodeBlocks: true });
      if (cand && !Object.prototype.hasOwnProperty.call(GENERIC_HTML_TITLES, cand.toLowerCase()) && isMeaningfulTitle(cand)) {
        title = cand;
      }
    }
    if (!title) {
      const hm = HTML_HEADING_RE.exec(cleanCode);
      if (hm) {
        const cand = stripHtmlText(hm[2], { dropCodeBlocks: true, dropUnclosedCodeBlocks: true });
        if (cand && isMeaningfulTitle(cand)) title = cand;
      }
    }
    if (!title) {
      title = extractStyledTitle(win);
    }
    if (!title) {
      title = extractPrecedingHeading(textBefore);
    }
    if (!title && l === "svg") {
      const sm = SVG_TEXT_RE.exec(cleanCode);
      if (sm) {
        const cand = stripHtmlText(sm[1], { dropCodeBlocks: false });
        if (cand.length >= 3 && isMeaningfulTitle(cand)) title = cand;
      }
    }
    if (!title) {
      return fallbackLabel || (l === "svg" ? "SVG Diagram" : "HTML Report");
    }
    return cleanTitleCandidate(title, limit, true) || fallbackLabel || (l === "svg" ? "SVG Diagram" : "HTML Report");
  }

  function classifyCardLang(lang) {
    const l = String(lang == null ? "" : lang).trim().toLowerCase();
    if (!Object.prototype.hasOwnProperty.call(CARD_FALLBACK_LABELS, l)) return null;
    return {
      type: "card",
      filterGroup: "cards",
      artLang: l,
      fallbackLabel: CARD_FALLBACK_LABELS[l]
    };
  }

  function summarizeBeadList(list, maxLen) {
    if (!Array.isArray(list) || list.length === 0) return "";
    const ids = [];
    let firstTitle = "";
    for (let i = 0; i < list.length; i++) {
      const entry = list[i];
      if (typeof entry === "string") {
        const id = entry.trim();
        if (id && isMeaningfulTitle(id)) ids.push(id);
      } else if (entry && typeof entry === "object") {
        const id = String(entry.id != null ? entry.id : (entry.bead_id != null ? entry.bead_id : (entry.ref != null ? entry.ref : ""))).trim();
        if (id && isMeaningfulTitle(id)) ids.push(id);
        if (!firstTitle && typeof entry.title === "string" && isMeaningfulTitle(entry.title)) {
          firstTitle = stripHtmlText(entry.title, { dropCodeBlocks: true, dropUnclosedCodeBlocks: true });
        }
      }
    }
    if (ids.length === 1) {
      const raw = firstTitle ? (ids[0] + " \u2014 " + firstTitle) : ("Bead: " + ids[0]);
      return cleanTitleCandidate(raw, maxLen, true);
    }
    if (ids.length > 1) {
      const shown = ids.slice(0, JSON_KEY_PREVIEW_LIMIT);
      const extra = ids.length - shown.length;
      const suffix = extra > 0 ? " (+" + extra + ")" : "";
      const raw = ids.length + " Beads: " + shown.join(", ") + suffix;
      return cleanTitleCandidate(raw, maxLen, true);
    }
    if (firstTitle) {
      const extra = list.length - 1;
      const raw = extra > 0 ? (firstTitle + " (+" + extra + ")") : firstTitle;
      return cleanTitleCandidate(raw, maxLen, true);
    }
    return list.length === 1 ? "1 Bead Card" : (list.length + " Bead Cards");
  }

  function firstObjectTitleField(obj) {
    if (!obj || typeof obj !== "object" || Array.isArray(obj)) return "";
    const keys = ["title", "subject", "summary", "label", "heading", "name", "question"];
    for (let i = 0; i < keys.length; i++) {
      const v = obj[keys[i]];
      if (typeof v === "string" && isMeaningfulTitle(v)) return v;
    }
    if (obj.payload && typeof obj.payload === "object" && !Array.isArray(obj.payload)) {
      const pKeys = ["subject", "title", "summary"];
      for (let i = 0; i < pKeys.length; i++) {
        const v = obj.payload[pKeys[i]];
        if (typeof v === "string" && isMeaningfulTitle(v)) return v;
      }
    }
    return "";
  }

  function summarizeJsonObjectKeys(obj, rawContent, maxLen) {
    const keys = Object.keys(obj || {}).filter(function (k) { return isMeaningfulTitle(k); });
    if (keys.length === 0) {
      return "JSON (" + pluralLines(Math.max(1, countLines(rawContent))) + ")";
    }
    const shown = keys.slice(0, JSON_KEY_PREVIEW_LIMIT);
    const extra = keys.length - shown.length;
    const summary = "JSON: " + shown.join(", ") + (extra > 0 ? " (+" + extra + ")" : "");
    return cleanTitleCandidate(summary, maxLen) || ("JSON (" + pluralLines(Math.max(1, countLines(rawContent))) + ")");
  }

  function extractCardTitle(lang, rawContent, fallbackLabel, textBefore, opts) {
    const l = String(lang == null ? "" : lang).trim().toLowerCase();
    const raw = String(rawContent == null ? "" : rawContent);
    const limit = maxLenFromOpts(opts);
    const fb = fallbackLabel || CARD_FALLBACK_LABELS[l] || "Card";

    try {
      const obj = JSON.parse(raw);
      if (Array.isArray(obj)) {
        const beadSummary = summarizeBeadList(obj, limit);
        if (beadSummary) return beadSummary;
      } else if (obj && typeof obj === "object") {
        const direct = firstObjectTitleField(obj);
        if (direct) {
          const cleaned = cleanTitleCandidate(direct, limit);
          if (cleaned) return cleaned;
        }
        const beadArr = Array.isArray(obj.beads) ? obj.beads : (Array.isArray(obj.items) ? obj.items : (Array.isArray(obj.refs) ? obj.refs : null));
        if (beadArr && (l === "bead-cards" || l === "bead-card" || beadArr.length > 0)) {
          const beadSummary = summarizeBeadList(beadArr, limit);
          if (beadSummary) return beadSummary;
        }
      }
    } catch (err) {
      // Partial or malformed card JSON: try a safe string probe for title/subject below.
      const pm = /"(?:title|subject|summary)"\s*:\s*"([^"\\\r\n]{2,120})"/i.exec(raw);
      if (pm) {
        const recovered = cleanTitleCandidate(pm[1], limit);
        if (recovered) return recovered;
      }
    }

    const fromHeading = cleanTitleCandidate(extractPrecedingHeading(textBefore), limit, true);
    if (fromHeading) return fromHeading;
    return fb;
  }

  function looksLikeJson(raw) {
    const trimmed = String(raw == null ? "" : raw).trim();
    if (!trimmed) return false;
    const first = trimmed[0];
    return first === "{" || first === "[";
  }

  function extractJsonOrCodeTitle(lang, rawContent, fallbackLabel, textBefore, opts) {
    const l = String(lang == null ? "" : lang).trim().toLowerCase();
    const raw = String(rawContent == null ? "" : rawContent);
    const limit = maxLenFromOpts(opts);
    const linesCount = countLines(raw);
    const isJson = l === "json" || l === "jsonc" || ((l === "" || l === "code" || l === "text" || l === "txt") && looksLikeJson(raw));

    if (isJson) {
      try {
        const obj = JSON.parse(raw);
        if (Array.isArray(obj)) {
          return "JSON array (" + obj.length + (obj.length === 1 ? " item)" : " items)");
        }
        if (obj && typeof obj === "object") {
          const direct = firstObjectTitleField(obj);
          if (direct) {
            const cleaned = cleanTitleCandidate(direct, limit);
            if (cleaned) return cleaned;
          }
          return summarizeJsonObjectKeys(obj, raw, limit);
        }
      } catch (err) {
        const fromHeading = cleanTitleCandidate(extractPrecedingHeading(textBefore), limit, true);
        if (fromHeading) return fromHeading;
        return "JSON (" + pluralLines(Math.max(1, linesCount)) + ")";
      }
      return "JSON (" + pluralLines(Math.max(1, linesCount)) + ")";
    }

    const lines = raw.split(/\r?\n/);
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      for (let j = 0; j < DECL_RES.length; j++) {
        if (DECL_RES[j].test(line)) {
          const cleaned = cleanTitleCandidate(line, limit);
          if (cleaned) return cleaned;
        }
      }
    }
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line) continue;
      if (COMMENT_LINE_RE.test(line)) continue;
      const cleaned = cleanTitleCandidate(line, limit);
      if (cleaned) return cleaned;
    }
    if (fallbackLabel && isMeaningfulTitle(fallbackLabel)) {
      return cleanTitleCandidate(fallbackLabel, limit) || fallbackLabel;
    }
    const label = l || "code";
    return label + " snippet (" + linesCount + " lines)";
  }

  function extractTitle(type, lang, rawContent, fallbackLabel, textBefore, opts) {
    const t = String(type == null ? "" : type).toLowerCase();
    const l = String(lang == null ? "" : lang).toLowerCase();
    if (t === "svg" || l === "svg") {
      return extractHtmlTitle(rawContent, "svg", textBefore, fallbackLabel || "SVG Diagram", opts);
    }
    if (t === "html" || l === "html" || l === "htm") {
      return extractHtmlTitle(rawContent, "html", textBefore, fallbackLabel || "HTML Report", opts);
    }
    if (t === "card" || Object.prototype.hasOwnProperty.call(CARD_FALLBACK_LABELS, l)) {
      return extractCardTitle(l, rawContent, fallbackLabel, textBefore, opts);
    }
    if (t === "doc" || l === "markdown" || l === "md" || l === "mdx" || l === "rst" || l === "mermaid") {
      // Let index.html keep its existing mermaid/markdown doc extractor.
      return "";
    }
    return extractJsonOrCodeTitle(l, rawContent, fallbackLabel, textBefore, opts);
  }

  // --- file:/// doc link extraction (wp-06a.33) ---
  //
  // Pure, DOM-free mirror of visual_inbox.py's file-link extraction for the
  // right-sidebar Artifacts panel: non-image Markdown links and bare file://
  // URLs pointing at .md/.markdown/.mdx/.rst/.pdf files become "doc" artifacts
  // in the "docs" filter group. localFilePath carries the full percent-encoded
  // file:/// URI (same convention as index.html's resolveLocalFileHref) so the
  // panel can open the existing lazy read-only /api/local-file preview modal.

  const FILE_DOC_EXT_LANGS = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".mdx": "mdx",
    ".rst": "rst",
    ".pdf": "pdf"
  };
  // Mirrors visual_inbox.py: _MD_LINK_RE (non-image only) and _BARE_FILE_URL_RE.
  // The image "!" prefix is matched-and-skipped here instead of using a
  // lookbehind, for maximum browser compatibility.
  const FILE_DOC_MD_LINK_RE = /(!?)\[([^\]\n]*)\]\(\s*(file:\/\/[^)\n]+?)\s*\)/gi;
  const FILE_DOC_BARE_URL_RE = /file:\/\/[^\s<>()\[\]"'`]+/gi;
  const FILE_DOC_CONTROL_RE = /[\x00-\x1f\x7f]/;
  const FILE_DOC_BLOCKED_DIRS = [".ssh", ".aws", ".gnupg", ".kube", ".docker", ".vault-token"];
  const FILE_DOC_SAFE_FILENAME_RE = /[^A-Za-z0-9._-]+/g;
  const FILE_DOC_LINE_ANCHOR_RE = /^L(\d+)(?:-L?(\d+))?$/i;
  const FILE_DOC_FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`]*)/;
  const FILE_DOC_FENCE_CLOSE_RE = /^ {0,3}(`{3,}|~{3,})\s*$/;

  // Drops fenced code blocks (mirrors _panelScanTextForArtifacts' fence
  // tracking) so example links inside code never become artifacts.
  function _fileDocOutsideFences(text) {
    const lines = String(text == null ? "" : text).split(/\r?\n/);
    const kept = [];
    let open = null;
    for (let li = 0; li < lines.length; li++) {
      const line = lines[li];
      if (open) {
        const close = FILE_DOC_FENCE_CLOSE_RE.exec(line);
        if (close && close[1][0] === open.fenceChar && close[1].length >= open.fenceLen) open = null;
        continue;
      }
      const fm = FILE_DOC_FENCE_OPEN_RE.exec(line);
      if (fm) {
        open = { fenceChar: fm[1][0], fenceLen: fm[1].length };
        continue;
      }
      kept.push(line);
    }
    return kept.join("\n");
  }

  // Mirrors server.py _is_sensitive_local_file for doc-extension targets:
  // blocked directories (.ssh/.aws/.gnupg/.kube/.docker/.vault-token), .git
  // parents, .env* names (except .env.example/.env.sample), identity files
  // (id_rsa*/id_dsa*/id_ecdsa*/id_ed25519*, authorized_keys, known_hosts) and
  // secret/credential/private-key name substrings.
  function _fileDocIsSensitivePathname(pathname) {
    const parts = String(pathname == null ? "" : pathname).split(/[\\/]+/).filter(Boolean);
    if (!parts.length) return true;
    const name = parts[parts.length - 1].toLowerCase();
    for (let i = 0; i < parts.length; i++) {
      const seg = parts[i].toLowerCase();
      if (FILE_DOC_BLOCKED_DIRS.indexOf(seg) >= 0) return true;
      if (i < parts.length - 1 && seg === ".git") return true;
    }
    if (name === ".env.example" || name === ".env.sample") return false;
    if (name === ".env" || name.indexOf(".env.") === 0 || (name.length > 4 && name.slice(-4) === ".env")) return true;
    if (/^id_(rsa|dsa|ecdsa|ed25519)/.test(name)) return true;
    if (name === "authorized_keys" || name === "known_hosts") return true;
    if (name.indexOf("secret") >= 0 || name.indexOf("credential") >= 0
      || name.indexOf("private_key") >= 0 || name.indexOf("privatekey") >= 0) return true;
    return false;
  }

  function _fileDocBasename(pathname) {
    const parts = String(pathname == null ? "" : pathname).split(/[\\/]+/).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : "";
  }

  // Mirrors index.html resolveLocalFileHref (wp-duh): file:// scheme only,
  // empty authority / localhost / drive letter, no UNC, no NUL or control
  // chars, no ".." segment (raw or percent-decoded), plus the doc-extension
  // gate and the sensitive-path rejection above. Returns {path, lang, ext,
  // linesAttr, dedupeKey} or null. path stays percent-encoded exactly as
  // written, matching what data-local-file-path carries in chat.
  function _resolveFileDocCandidate(rawTarget) {
    let uri = decodeHtmlEntitiesOnce(String(rawTarget == null ? "" : rawTarget).trim());
    uri = String(uri || "").trim();
    if (!uri) return null;
    if (uri.length >= 2 && uri.charAt(0) === "<" && uri.charAt(uri.length - 1) === ">") {
      uri = uri.slice(1, -1).trim();
    }
    if (!uri || FILE_DOC_CONTROL_RE.test(uri) || /%00/i.test(uri)) return null;
    if (!/^file:\/\//i.test(uri)) return null;
    let frag = "";
    let base = uri;
    const hashIdx = uri.indexOf("#");
    if (hashIdx !== -1) { frag = uri.slice(hashIdx + 1); base = uri.slice(0, hashIdx); }
    const qIdx = base.indexOf("?");
    if (qIdx !== -1) base = base.slice(0, qIdx);
    const rest = base.slice(7); // "file://".length
    const am = rest.match(/^([^/?#]*)/);
    const authority = am ? am[1] : rest;
    const pathPart = rest.slice(authority.length);
    const lowAuth = authority.toLowerCase();
    if (authority && lowAuth !== "localhost" && !/^[A-Za-z]:$/.test(authority)) return null;
    if (!pathPart || pathPart.indexOf("//") === 0 || /^\/\\/.test(pathPart) || pathPart.indexOf("\\\\") === 0) return null;
    const cleanPath = base;
    if (/(^|[\\/])\.\.(?:$|[\\/])/.test(cleanPath)) return null;
    let decodedCheck = cleanPath;
    try { decodedCheck = decodeURIComponent(cleanPath); } catch (err) { decodedCheck = cleanPath; }
    if (/(^|[\\/])\.\.(?:$|[\\/])/.test(decodedCheck)) return null;
    if (/^file:\/\/[^/]*(\/\/|\/\\|\\\\)/i.test(decodedCheck)) return null;
    // Extension gate on the raw (still percent-encoded) path segment: encoded
    // tricks like %2Emd never yield a literal doc suffix here.
    const lastSlash = Math.max(pathPart.lastIndexOf("/"), pathPart.lastIndexOf("\\"));
    const fileSeg = pathPart.slice(lastSlash + 1);
    const dotIdx = fileSeg.lastIndexOf(".");
    const ext = dotIdx > 0 ? fileSeg.slice(dotIdx).toLowerCase() : "";
    if (!Object.prototype.hasOwnProperty.call(FILE_DOC_EXT_LANGS, ext)) return null;
    if (_fileDocIsSensitivePathname(pathPart) || _fileDocIsSensitivePathname(decodedCheck)) return null;
    let linesAttr = "";
    if (frag) {
      const fm = FILE_DOC_LINE_ANCHOR_RE.exec(frag);
      if (fm) {
        const start = parseInt(fm[1], 10);
        const end = fm[2] ? parseInt(fm[2], 10) : start;
        if (start >= 1 && end >= start) linesAttr = end > start ? start + "-" + end : String(start);
      }
    }
    return {
      path: cleanPath,
      lang: FILE_DOC_EXT_LANGS[ext],
      ext: ext,
      linesAttr: linesAttr,
      dedupeKey: cleanPath.toLowerCase()
    };
  }

  // Default scanner mirrors index.html _panelMessageText/_panelMessageKind/
  // _panelShouldScanMessage; index.html passes its own via opts.scanMessage.
  function _defaultFileDocScanMessage(msg) {
    if (!msg || typeof msg !== "object") return null;
    let text = null;
    if (typeof msg.text === "string") text = msg.text;
    else if (typeof msg.content === "string") text = msg.content;
    if (text == null) return null;
    const kind = msg.kind != null ? String(msg.kind).trim().toLowerCase() : "";
    if (!kind) return { text: text, kind: "" };
    if (kind === "tool_use" || kind === "tool_result" || kind === "thinking" || kind === "compaction") return null;
    if (kind === "assistant" || kind === "user" || kind === "system_result" || kind === "council_turn") {
      return { text: text, kind: kind };
    }
    return null;
  }

  // Extracts file:/// doc links from thread messages into panel artifacts:
  //   { id: "filedoc-<msgIndex>-<seq>", type: "doc", filterGroup: "docs",
  //     lang, title, content: <file URI>, localFilePath, localFileLines,
  //     filename, msgIndex, role, sender, timestamp, ... }
  // Dedupes by lowercased path across the whole call; Markdown link labels win
  // as titles over the file basename. Pure and DOM-free (Monolith Freeze).
  function extractFileDocArtifacts(messages, opts) {
    const list = Array.isArray(messages) ? messages : [];
    const o = opts && typeof opts === "object" ? opts : {};
    const maxLen = maxLenFromOpts(o);
    const scanMessage = typeof o.scanMessage === "function" ? o.scanMessage : _defaultFileDocScanMessage;
    const artifacts = [];
    const seenPaths = {};
    for (let i = 0; i < list.length; i++) {
      const msg = list[i];
      if (!msg || typeof msg !== "object") continue;
      const scanned = scanMessage(msg);
      if (!scanned || typeof scanned.text !== "string" || !scanned.text) continue;
      const kind = String(scanned.kind || "");
      const msgIndex = (typeof msg.msgIndex === "number" && isFinite(msg.msgIndex)) ? Math.floor(msg.msgIndex) : i;
      const role = (kind === "user" || msg.speaker_type === "user" || msg.role === "user") ? "user" : "assistant";
      const sender = msg.sender != null ? String(msg.sender) : (msg.author != null ? String(msg.author) : "");
      const timestamp = msg.timestamp != null ? msg.timestamp : null;
      const text = _fileDocOutsideFences(scanned.text);
      const candidates = [];
      let m = null;
      FILE_DOC_MD_LINK_RE.lastIndex = 0;
      while ((m = FILE_DOC_MD_LINK_RE.exec(text)) !== null) {
        if (m[1] === "!") continue; // ![alt](file://...) is image syntax, not a doc link.
        candidates.push({ label: m[2] || "", target: m[3] || "" });
      }
      FILE_DOC_BARE_URL_RE.lastIndex = 0;
      while ((m = FILE_DOC_BARE_URL_RE.exec(text)) !== null) {
        candidates.push({ label: "", target: String(m[0] || "").replace(/[.,;:!?]+$/, "") });
      }
      let localSeq = 0;
      for (let k = 0; k < candidates.length; k++) {
        const resolved = _resolveFileDocCandidate(candidates[k].target);
        if (!resolved || seenPaths[resolved.dedupeKey]) continue;
        seenPaths[resolved.dedupeKey] = true;
        let decodedPath = resolved.path;
        try { decodedPath = decodeURIComponent(resolved.path); } catch (err) { decodedPath = resolved.path; }
        const basename = _fileDocBasename(decodedPath);
        const safeFilename = basename.replace(FILE_DOC_SAFE_FILENAME_RE, "_");
        const title = cleanTitleCandidate(cleanMarkdownInline(String(candidates[k].label || "")), maxLen)
          || cleanTitleCandidate(basename, maxLen)
          || "Document";
        artifacts.push({
          id: "filedoc-" + msgIndex + "-" + localSeq,
          type: "doc",
          filterGroup: "docs",
          lang: resolved.lang,
          title: title,
          content: resolved.path,
          previewSrc: "",
          alt: "",
          lineCount: 1,
          msgIndex: msgIndex,
          role: role,
          sender: sender,
          timestamp: timestamp,
          cardKey: "",
          isClosed: true,
          filename: safeFilename && isMeaningfulTitle(safeFilename) ? safeFilename : "document" + resolved.ext,
          localFilePath: resolved.path,
          localFileLines: resolved.linesAttr
        });
        localSeq++;
      }
    }
    return artifacts;
  }

  return {
    CARD_LANGS: CARD_LANGS,
    DEFAULT_MAX_TITLE_LEN: DEFAULT_MAX_TITLE_LEN,
    stripHtmlText: stripHtmlText,
    clipTitle: clipTitle,
    isMeaningfulTitle: isMeaningfulTitle,
    extractPrecedingHeading: extractPrecedingHeading,
    extractHtmlTitle: extractHtmlTitle,
    classifyCardLang: classifyCardLang,
    extractCardTitle: extractCardTitle,
    extractJsonOrCodeTitle: extractJsonOrCodeTitle,
    extractTitle: extractTitle,
    extractFileDocArtifacts: extractFileDocArtifacts
  };
});
