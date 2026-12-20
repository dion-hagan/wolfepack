/* WolfeDen Visual Output Inbox module (wp-dop.2)
 * UMD module exporting pure helpers for Node.js unit tests (module.exports)
 * and the browser Visual Output Inbox controller (window.WolfeDenVisualInbox).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenVisualInbox = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const KIND_META = Object.freeze({
    html: Object.freeze({ label: "HTML", fullLabel: "HTML Report", cls: "kind-html" }),
    image: Object.freeze({ label: "IMG", fullLabel: "Image", cls: "kind-image" }),
    pdf: Object.freeze({ label: "PDF", fullLabel: "PDF Document", cls: "kind-pdf" }),
    markdown: Object.freeze({ label: "MD", fullLabel: "Markdown", cls: "kind-markdown" }),
  });

  function getKindMeta(kind) {
    const key = String(kind || "").trim().toLowerCase();
    if (Object.prototype.hasOwnProperty.call(KIND_META, key)) {
      return KIND_META[key];
    }
    return KIND_META.html;
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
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
        timeZoneName: "short",
      }).format(d);
    } catch (_) {
      return "";
    }
  }

  function buildPeekSummary(payload) {
    const data = payload && typeof payload === "object" ? payload : {};
    const items = Array.isArray(data.items) ? data.items : [];
    let count = 0;
    if (data.unread_count != null && Number.isFinite(Number(data.unread_count))) {
      count = Math.max(0, Math.floor(Number(data.unread_count)));
    } else {
      for (let i = 0; i < items.length; i += 1) {
        if (items[i] && !items[i].reviewed) count += 1;
      }
    }
    if (count <= 0) {
      return { count: 0, title: "", kind: "", itemId: "" };
    }
    let latest = null;
    if (data.latest_unread && typeof data.latest_unread === "object") {
      latest = data.latest_unread;
    } else {
      for (let i = 0; i < items.length; i += 1) {
        if (items[i] && !items[i].reviewed) {
          latest = items[i];
          break;
        }
      }
    }
    return {
      count: count,
      title: latest ? String(latest.title || "") : "",
      kind: latest ? String(latest.kind || "") : "",
      itemId: latest ? String(latest.id || "") : "",
    };
  }

  function filterInboxItems(items, opts) {
    const list = Array.isArray(items) ? items : [];
    const o = opts && typeof opts === "object" ? opts : {};
    const kind = String(o.kind || "all").trim().toLowerCase();
    const unreadOnly = Boolean(o.unreadOnly);
    const projectId = String(o.projectId || "").trim();
    const search = String(o.search || "").trim().toLowerCase();

    return list.filter(function (item) {
      if (!item || typeof item !== "object") return false;
      if (kind && kind !== "all") {
        const ik = String(item.kind || "").trim().toLowerCase();
        if (ik !== kind) return false;
      }
      if (unreadOnly && item.reviewed) return false;
      if (projectId && String(item.project_id || "").trim() !== projectId) return false;
      if (search) {
        const haystack = [
          item.title,
          item.thread_title,
          item.project_name,
          item.project_id,
          item.agent_name,
          item.role,
          item.file_path,
          item.file_name,
          item.filename,
          item.kind,
        ]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (haystack.indexOf(search) < 0) return false;
      }
      return true;
    });
  }

  function sanitizeUrl(rawUrl, allowDataImage) {
    const s = String(rawUrl == null ? "" : rawUrl).trim();
    if (!s) return "";
    if (s.charAt(0) === "/" && s.charAt(1) !== "/") return s;
    const lower = s.toLowerCase();
    if (lower.indexOf("https://") === 0 || lower.indexOf("http://") === 0) return s;
    if (allowDataImage && lower.indexOf("data:image/") === 0) return s;
    return "";
  }

  function pathBasename(filePath) {
    const p = String(filePath == null ? "" : filePath).trim();
    if (!p) return "";
    const parts = p.split(/[\\/]+/);
    return parts[parts.length - 1] || p;
  }

  function buildEmptyStageHtml(hasFilters) {
    const heading = hasFilters ? "No matching visual outputs" : "No visual outputs queued yet";
    const copy = hasFilters
      ? "Try clearing your search or switching the output type, read-state, or project filters."
      : "As Alphas, Betas, and Pups emit reports and visual deliverables, they will collect here so you can inspect them without digging through chat scrollback.";
    const clearBtn = hasFilters
      ? '<button class="btn-ghost" type="button" data-inbox-action="clear-filters">Clear filters</button>'
      : "";
    return (
      '<div class="inbox-empty-card">' +
        '<div class="inbox-empty-icon" aria-hidden="true">' +
          '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' +
            '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/>' +
            '<path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>' +
          "</svg>" +
        "</div>" +
        "<h2>" + escapeHtml(heading) + "</h2>" +
        "<p>" + escapeHtml(copy) + "</p>" +
        '<div class="inbox-empty-types">' +
          '<span class="inbox-type-badge">HTML Report Cards</span>' +
          '<span class="inbox-type-badge">Images &amp; Diagrams</span>' +
          '<span class="inbox-type-badge">PDFs</span>' +
          '<span class="inbox-type-badge">Markdown Specs</span>' +
        "</div>" +
        '<div class="inbox-empty-actions">' +
          clearBtn +
          '<button class="btn-send" type="button" data-inbox-nav="threads">Go to Threads</button>' +
          '<button class="btn-ghost" type="button" data-inbox-nav="tasks">Open Command / Tasks</button>' +
        "</div>" +
      "</div>"
    );
  }

  function init(host) {
    const h = host && typeof host === "object" ? host : {};
    const els = h.el && typeof h.el === "object" ? h.el : {};
    let items = [];
    let unreadCount = 0;
    let latestUnreadId = "";
    let selectedId = "";
    let pendingOutputId = "";
    let reqSeq = 0;
    let markAllInFlight = false;
    const viewModeById = new Map();
    const imageZoomById = new Map();
    let lightboxEl = null;
    let lightboxImgEl = null;
    let lightboxCaptionEl = null;
    let boundKeydown = false;

    function getState() {
      if (typeof h.getState === "function") {
        const st = h.getState();
        if (st && typeof st === "object") return st;
      }
      return { inboxFilter: "all", inboxUnreadOnly: false, inboxSearch: "", inboxProjectId: "", view: "threads", projects: [] };
    }

    function hasActiveFilters(st) {
      const kind = String(st.inboxFilter || "all").trim().toLowerCase();
      return (kind && kind !== "all") || Boolean(st.inboxUnreadOnly) || Boolean(String(st.inboxProjectId || "").trim()) || Boolean(String(st.inboxSearch || "").trim());
    }

    function findItemById(id) {
      const key = String(id || "");
      if (!key) return null;
      for (let i = 0; i < items.length; i += 1) {
        if (items[i] && String(items[i].id || "") === key) return items[i];
      }
      return null;
    }

    function pickLatestUnreadFromItems() {
      for (let i = 0; i < items.length; i += 1) {
        if (items[i] && !items[i].reviewed && items[i].id) {
          return items[i];
        }
      }
      return null;
    }

    function syncChrome(peekOverride) {
      if (typeof h.setInboxBadge === "function") {
        h.setInboxBadge(unreadCount);
      }
      if (els.inboxMarkAllReadBtn) {
        els.inboxMarkAllReadBtn.disabled = markAllInFlight || !(unreadCount > 0);
      }
      if (typeof h.setInboxPeek === "function") {
        if (peekOverride && typeof peekOverride === "object") {
          h.setInboxPeek(peekOverride);
        } else if (unreadCount > 0) {
          const fallback = pickLatestUnreadFromItems();
          h.setInboxPeek({
            count: unreadCount,
            title: fallback ? String(fallback.title || "") : "",
            kind: fallback ? String(fallback.kind || "") : "",
            itemId: latestUnreadId || (fallback ? String(fallback.id || "") : ""),
          });
        } else {
          h.setInboxPeek({ count: 0, title: "", kind: "", itemId: "" });
        }
      }
    }

    function buildOutputsUrl(st, summaryOnly) {
      const params = [];
      const kind = String(st.inboxFilter || "all").trim().toLowerCase() || "all";
      params.push("kind=" + encodeURIComponent(kind));
      params.push("status=" + encodeURIComponent(st.inboxUnreadOnly ? "unread" : "all"));
      const pid = String(st.inboxProjectId || "").trim();
      if (pid) params.push("project_id=" + encodeURIComponent(pid));
      const search = String(st.inboxSearch || "").trim();
      if (search) params.push("search=" + encodeURIComponent(search));
      if (summaryOnly) {
        params.push("summary_only=1");
        params.push("limit=1");
      } else {
        params.push("limit=80");
      }
      return "/api/inbox/outputs?" + params.join("&");
    }

    function highlight(raw, lang) {
      if (typeof h.highlightCode === "function") {
        try {
          return h.highlightCode(String(raw == null ? "" : raw), String(lang || "html"));
        } catch (_) {}
      }
      return escapeHtml(raw);
    }

    function renderMd(raw) {
      if (typeof h.renderMarkdown === "function") {
        try {
          return h.renderMarkdown(String(raw == null ? "" : raw));
        } catch (_) {}
      }
      return "<pre class=\"inbox-source-pre\"><code>" + escapeHtml(raw) + "</code></pre>";
    }

    function buildHtmlSrcdoc(rawCode, lang, cardId) {
      const theme = typeof h.getActiveTheme === "function" ? h.getActiveTheme() : "dark";
      if (typeof h.buildHtmlReportSrcdoc === "function") {
        return h.buildHtmlReportSrcdoc(String(rawCode == null ? "" : rawCode), String(lang || "html"), {
          cardId: cardId,
          theme: theme,
          expanded: true,
        });
      }
      return String(rawCode == null ? "" : rawCode);
    }

    function resolvePreviewUrl(item, allowDataImage) {
      if (!item) return "";
      const direct = sanitizeUrl(item.preview_url || item.url || "", allowDataImage);
      if (direct) return direct;
      if (item.file_path) {
        const k = String(item.kind || "").trim().toLowerCase();
        const ep = k === "pdf" ? "/api/local-pdf" : (k === "image" ? "/api/local-image" : "/api/local-file");
        return ep + "?path=" + encodeURIComponent(String(item.file_path));
      }
      return "";
    }

    function renderSidebarList() {
      const listEl = els.inboxSidebarList;
      if (!listEl) return;
      const st = getState();
      if (!items.length) {
        const filtered = hasActiveFilters(st);
        const title = filtered ? "No matching outputs" : "Your output queue is calm";
        const msg = filtered
          ? "Adjust or clear your filters to see other deliverables in the Inbox."
          : "HTML report cards, image renders, PDFs, and Markdown specs from your threads will appear here for quick review.";
        listEl.innerHTML =
          '<div class="inbox-sidebar-empty">' +
            "<strong>" + escapeHtml(title) + "</strong>" +
            "<span>" + escapeHtml(msg) + "</span>" +
          "</div>";
        return;
      }

      const html = items.map(function (item) {
        const id = String(item.id || "");
        const meta = getKindMeta(item.kind);
        const unread = !item.reviewed;
        const active = id && id === selectedId;
        const timeStr = formatLocalTimestamp(item.created_at);
        const proj = String(item.project_name || item.project_id || "").trim();
        const threadTitle = String(item.thread_title || "").trim();
        const attributionParts = [];
        if (proj) attributionParts.push('<span class="inbox-card-project">' + escapeHtml(proj) + "</span>");
        if (threadTitle) attributionParts.push('<span class="inbox-card-thread">' + escapeHtml(threadTitle) + "</span>");
        const attribution = attributionParts.length
          ? attributionParts.join('<span class="inbox-card-sep" aria-hidden="true">&middot;</span>')
          : '<span class="inbox-card-thread">' + escapeHtml(meta.fullLabel) + "</span>";
        return (
          '<button type="button" class="inbox-card' +
            (unread ? " is-unread" : "") +
            (active ? " is-active" : "") +
            '" data-inbox-item-id="' + escapeHtml(id) + '" aria-current="' + (active ? "true" : "false") + '">' +
            '<div class="inbox-card-top">' +
              '<span class="inbox-card-badges">' +
                '<span class="inbox-kind-badge ' + escapeHtml(meta.cls) + '">' + escapeHtml(meta.label) + "</span>" +
                (unread ? '<span class="inbox-unread-dot" aria-label="Unread"></span>' : "") +
              "</span>" +
              (timeStr ? '<span class="inbox-card-time">' + escapeHtml(timeStr) + "</span>" : "") +
            "</div>" +
            '<div class="inbox-card-title">' + escapeHtml(item.title || meta.fullLabel) + "</div>" +
            '<div class="inbox-card-meta">' + attribution + "</div>" +
          "</button>"
        );
      }).join("");
      listEl.innerHTML = html;
    }

    function updateSidebarCardState(itemId, isActive, isUnread) {
      const listEl = els.inboxSidebarList;
      if (!listEl) return;
      const cards = listEl.querySelectorAll(".inbox-card[data-inbox-item-id]");
      for (let i = 0; i < cards.length; i += 1) {
        const c = cards[i];
        const cid = c.getAttribute("data-inbox-item-id") || "";
        if (isActive !== undefined) {
          const active = cid === String(itemId || "");
          c.classList.toggle("is-active", active);
          c.setAttribute("aria-current", active ? "true" : "false");
        }
        if (isUnread !== undefined && cid === String(itemId || "")) {
          c.classList.toggle("is-unread", Boolean(isUnread));
          const badges = c.querySelector(".inbox-card-badges");
          if (badges) {
            const dot = badges.querySelector(".inbox-unread-dot");
            if (isUnread && !dot) {
              const span = document.createElement("span");
              span.className = "inbox-unread-dot";
              span.setAttribute("aria-label", "Unread");
              badges.appendChild(span);
            } else if (!isUnread && dot) {
              dot.remove();
            }
          }
        }
      }
    }

    function renderViewer() {
      const stage = els.inboxStageBody;
      if (!stage) return;
      const st = getState();
      if (!items.length) {
        stage.innerHTML = buildEmptyStageHtml(hasActiveFilters(st));
        return;
      }
      const item = findItemById(selectedId) || items[0];
      if (!item) {
        stage.innerHTML = buildEmptyStageHtml(hasActiveFilters(st));
        return;
      }
      selectedId = String(item.id || "");
      const kind = String(item.kind || "html").trim().toLowerCase();
      const meta = getKindMeta(kind);
      const unread = !item.reviewed;
      const mode = viewModeById.get(selectedId) || "preview";
      const zoom = imageZoomById.get(selectedId) || "fit";
      const timeStr = formatLocalTimestamp(item.created_at);
      const proj = String(item.project_name || item.project_id || "").trim();
      const threadTitle = String(item.thread_title || "").trim();
      const agentInfo = [item.agent_name, item.role].filter(Boolean).join(" / ");
      const fileLabel = String(item.file_name || item.filename || pathBasename(item.file_path) || "").trim();
      const hasThread = Boolean(item.thread_id);

      const metaChips = [];
      if (proj) metaChips.push('<span class="inbox-viewer-chip">' + escapeHtml(proj) + "</span>");
      if (threadTitle) metaChips.push('<span class="inbox-viewer-chip is-thread">' + escapeHtml(threadTitle) + "</span>");
      if (agentInfo) metaChips.push('<span class="inbox-viewer-chip">' + escapeHtml(agentInfo) + "</span>");
      if (timeStr) metaChips.push('<span class="inbox-viewer-time">' + escapeHtml(timeStr) + "</span>");

      let segHtml = "";
      if (kind === "html" || kind === "markdown") {
        segHtml =
          '<div class="inbox-viewer-seg" role="tablist" aria-label="View mode">' +
            '<button type="button" role="tab" class="inbox-viewer-seg-btn' + (mode === "preview" ? " active" : "") + '" aria-selected="' + (mode === "preview" ? "true" : "false") + '" data-inbox-mode="preview">Preview</button>' +
            '<button type="button" role="tab" class="inbox-viewer-seg-btn' + (mode === "source" ? " active" : "") + '" aria-selected="' + (mode === "source" ? "true" : "false") + '" data-inbox-mode="source">Source</button>' +
          "</div>";
      }

      const reviewLabel = unread ? "Mark Reviewed" : "Mark Unread";
      const reviewBtn =
        '<button type="button" class="inbox-viewer-btn' + (unread ? " is-primary" : "") + '" data-inbox-action="toggle-review" aria-pressed="' + (unread ? "false" : "true") + '">' +
          escapeHtml(reviewLabel) +
        "</button>";
      const jumpBtn =
        '<button type="button" class="inbox-viewer-btn" data-inbox-action="jump-thread"' + (hasThread ? "" : " disabled") + ">Jump to Thread</button>";

      let expandBtn = "";
      if (kind === "html") {
        expandBtn = '<button type="button" class="inbox-viewer-btn" data-inbox-action="expand">Expand</button>';
      } else if (kind === "image") {
        expandBtn = '<button type="button" class="inbox-viewer-btn" data-inbox-action="expand">Expand</button>';
      } else if (kind === "pdf") {
        expandBtn = '<button type="button" class="inbox-viewer-btn" data-inbox-action="expand">Open</button>';
      } else if (kind === "markdown" && item.file_path) {
        expandBtn = '<button type="button" class="inbox-viewer-btn" data-inbox-action="expand">Open</button>';
      }

      let stageBodyHtml = "";
      if (kind === "html") {
        const rawHtml = String(item.html_content || "");
        const lang = String(item.lang || "html");
        if (mode === "source") {
          stageBodyHtml = '<pre class="inbox-source-pre"><code>' + highlight(rawHtml, lang) + "</code></pre>";
        } else {
          const cardId = "inbox-" + selectedId;
          const srcdoc = buildHtmlSrcdoc(rawHtml, lang, cardId);
          stageBodyHtml =
            '<iframe class="html-report-iframe inbox-html-iframe" sandbox="allow-scripts" referrerpolicy="no-referrer"' +
              ' title="' + escapeHtml(item.title || "HTML Report") + '"' +
              ' data-report-card-id="' + escapeHtml(cardId) + '"' +
              ' srcdoc="' + escapeHtml(srcdoc) + '"></iframe>';
        }
      } else if (kind === "image") {
        const imgUrl = resolvePreviewUrl(item, true);
        const caption = fileLabel || String(item.file_path || "");
        stageBodyHtml =
          '<div class="inbox-image-stage">' +
            '<div class="inbox-stage-toolbar">' +
              '<span class="inbox-stage-caption">' + escapeHtml(caption || "Image render") + "</span>" +
              '<div class="inbox-viewer-seg" role="group" aria-label="Image zoom">' +
                '<button type="button" class="inbox-viewer-seg-btn' + (zoom === "fit" ? " active" : "") + '" data-inbox-zoom="fit" aria-pressed="' + (zoom === "fit" ? "true" : "false") + '">Fit</button>' +
                '<button type="button" class="inbox-viewer-seg-btn' + (zoom === "full" ? " active" : "") + '" data-inbox-zoom="full" aria-pressed="' + (zoom === "full" ? "true" : "false") + '">100%</button>' +
              "</div>" +
            "</div>" +
            '<div class="inbox-image-frame' + (zoom === "full" ? " is-zoomed" : "") + '">' +
              (imgUrl
                ? '<img class="inbox-viewer-img' + (zoom === "full" ? " is-zoomed" : "") + '" src="' + escapeHtml(imgUrl) + '" alt="' + escapeHtml(item.title || caption || "Image output") + '" data-inbox-action="open-lightbox">'
                : '<div class="inbox-stage-missing">Image preview URL unavailable.</div>') +
            "</div>" +
          "</div>";
      } else if (kind === "pdf") {
        const pdfUrl = resolvePreviewUrl(item, false);
        const pdfLabel = fileLabel || String(item.file_path || "document.pdf");
        stageBodyHtml =
          '<div class="inbox-pdf-stage">' +
            '<div class="inbox-stage-toolbar">' +
              '<span class="inbox-stage-caption">' + escapeHtml(pdfLabel) + "</span>" +
              (pdfUrl
                ? '<a class="inbox-viewer-btn" href="' + escapeHtml(pdfUrl) + '" target="_blank" rel="noopener noreferrer">Open PDF</a>'
                : "") +
            "</div>" +
            (pdfUrl
              ? '<iframe class="inbox-pdf-iframe" src="' + escapeHtml(pdfUrl) + '" title="' + escapeHtml(item.title || pdfLabel) + '"></iframe>'
              : '<div class="inbox-stage-missing">PDF preview URL unavailable.</div>') +
          "</div>";
      } else {
        const mdText = String(item.markdown_content || "");
        if (mode === "source") {
          stageBodyHtml = '<pre class="inbox-source-pre"><code>' + highlight(mdText, "markdown") + "</code></pre>";
        } else {
          stageBodyHtml = '<div class="inbox-md-stage md">' + renderMd(mdText) + "</div>";
        }
      }

      stage.innerHTML =
        '<article class="inbox-viewer" data-inbox-viewer-id="' + escapeHtml(selectedId) + '">' +
          '<header class="inbox-viewer-header">' +
            '<div class="inbox-viewer-heading">' +
              '<div class="inbox-viewer-title-row">' +
                '<span class="inbox-kind-badge ' + escapeHtml(meta.cls) + '">' + escapeHtml(meta.label) + "</span>" +
                '<h2 class="inbox-viewer-title">' + escapeHtml(item.title || meta.fullLabel) + "</h2>" +
                (unread ? '<span class="inbox-viewer-unread-pill">Unread</span>' : "") +
              "</div>" +
              (metaChips.length ? '<div class="inbox-viewer-meta">' + metaChips.join("") + "</div>" : "") +
            "</div>" +
            '<div class="inbox-viewer-actions">' +
              segHtml +
              reviewBtn +
              jumpBtn +
              expandBtn +
            "</div>" +
          "</header>" +
          '<div class="inbox-viewer-stage">' + stageBodyHtml + "</div>" +
        "</article>";
    }

    function ensureLightbox() {
      if (lightboxEl || typeof document === "undefined" || !document.body) return lightboxEl;
      const overlay = document.createElement("div");
      overlay.className = "inbox-lightbox";
      overlay.setAttribute("role", "dialog");
      overlay.setAttribute("aria-modal", "true");
      overlay.setAttribute("aria-label", "Image preview");
      overlay.innerHTML =
        '<div class="inbox-lightbox-bar">' +
          '<span class="inbox-lightbox-caption"></span>' +
          '<button type="button" class="inbox-lightbox-close" data-inbox-lightbox-close="1" aria-label="Close image preview">Close</button>' +
        "</div>" +
        '<div class="inbox-lightbox-stage"><img class="inbox-lightbox-img" alt=""></div>';
      overlay.addEventListener("click", function (ev) {
        if (ev.target === overlay || ev.target.closest("[data-inbox-lightbox-close]") || ev.target.classList.contains("inbox-lightbox-stage")) {
          closeLightbox();
        }
      });
      document.body.appendChild(overlay);
      lightboxEl = overlay;
      lightboxImgEl = overlay.querySelector(".inbox-lightbox-img");
      lightboxCaptionEl = overlay.querySelector(".inbox-lightbox-caption");
      if (!boundKeydown) {
        boundKeydown = true;
        document.addEventListener("keydown", function (ev) {
          if (ev.key === "Escape" && lightboxEl && lightboxEl.classList.contains("open")) {
            closeLightbox();
          }
        });
      }
      return lightboxEl;
    }

    function openLightbox(item) {
      if (!item) return;
      const url = resolvePreviewUrl(item, true);
      if (!url) return;
      const overlay = ensureLightbox();
      if (!overlay) return;
      if (lightboxImgEl) {
        lightboxImgEl.src = url;
        lightboxImgEl.alt = String(item.title || pathBasename(item.file_path) || "Image output");
      }
      if (lightboxCaptionEl) {
        lightboxCaptionEl.textContent = String(item.title || pathBasename(item.file_path) || "");
      }
      overlay.classList.add("open");
    }

    function closeLightbox() {
      if (!lightboxEl) return;
      lightboxEl.classList.remove("open");
      if (lightboxImgEl) {
        lightboxImgEl.removeAttribute("src");
      }
    }

    function updateViewerReviewUi(item) {
      const stage = els.inboxStageBody;
      if (!stage || !item) return;
      const article = stage.querySelector("[data-inbox-viewer-id]");
      if (!article || article.getAttribute("data-inbox-viewer-id") !== String(item.id || "")) return;
      const unread = !item.reviewed;
      const btn = article.querySelector('[data-inbox-action="toggle-review"]');
      if (btn) {
        btn.textContent = unread ? "Mark Reviewed" : "Mark Unread";
        btn.classList.toggle("is-primary", unread);
        btn.setAttribute("aria-pressed", unread ? "false" : "true");
      }
      const titleRow = article.querySelector(".inbox-viewer-title-row");
      if (titleRow) {
        const pill = titleRow.querySelector(".inbox-viewer-unread-pill");
        if (unread && !pill) {
          const span = document.createElement("span");
          span.className = "inbox-viewer-unread-pill";
          span.textContent = "Unread";
          titleRow.appendChild(span);
        } else if (!unread && pill) {
          pill.remove();
        }
      }
    }

    function setItemReviewed(itemId, reviewed) {
      const item = findItemById(itemId);
      if (!item) return Promise.resolve();
      const target = Boolean(reviewed);
      const prevReviewed = Boolean(item.reviewed);
      const prevUnreadCount = unreadCount;
      const prevLatestUnreadId = latestUnreadId;
      if (prevReviewed === target) return Promise.resolve();

      item.reviewed = target;
      unreadCount = Math.max(0, unreadCount + (target ? -1 : 1));
      if (target && latestUnreadId === String(item.id || "")) {
        const nextUnread = pickLatestUnreadFromItems();
        latestUnreadId = nextUnread ? String(nextUnread.id || "") : "";
      } else if (!target && !latestUnreadId) {
        latestUnreadId = String(item.id || "");
      }
      updateSidebarCardState(item.id, undefined, !target);
      updateViewerReviewUi(item);
      syncChrome();

      if (typeof fetch !== "function") return Promise.resolve();
      const st = getState();
      return fetch("/api/inbox/outputs/" + encodeURIComponent(String(item.id || "")) + "/review", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ reviewed: target, project_id: String(st.inboxProjectId || "").trim() }),
      })
        .then(function (res) {
          return res.json().catch(function () { return null; }).then(function (data) {
            return { ok: res.ok, data: data };
          });
        })
        .then(function (r) {
          if (!r.ok) {
            item.reviewed = prevReviewed;
            unreadCount = prevUnreadCount;
            latestUnreadId = prevLatestUnreadId;
            updateSidebarCardState(item.id, undefined, !prevReviewed);
            updateViewerReviewUi(item);
            syncChrome();
            return;
          }
          const d = r.data && typeof r.data === "object" ? r.data : null;
          if (d) {
            if (d.unread_count != null && Number.isFinite(Number(d.unread_count))) {
              unreadCount = Math.max(0, Math.floor(Number(d.unread_count)));
            }
            if (typeof d.reviewed === "boolean") {
              item.reviewed = d.reviewed;
            } else if (d.item && typeof d.item === "object" && typeof d.item.reviewed === "boolean") {
              item.reviewed = d.item.reviewed;
            }
            if (Object.prototype.hasOwnProperty.call(d, "latest_unread")) {
              latestUnreadId = d.latest_unread && d.latest_unread.id ? String(d.latest_unread.id) : "";
            }
          }
          updateSidebarCardState(item.id, undefined, !item.reviewed);
          updateViewerReviewUi(item);
          syncChrome(d && Object.prototype.hasOwnProperty.call(d, "latest_unread") ? buildPeekSummary(d) : undefined);
        })
        .catch(function () {
          item.reviewed = prevReviewed;
          unreadCount = prevUnreadCount;
          latestUnreadId = prevLatestUnreadId;
          updateSidebarCardState(item.id, undefined, !prevReviewed);
          updateViewerReviewUi(item);
          syncChrome();
        });
    }

    function selectItem(itemId, opts) {
      const o = opts && typeof opts === "object" ? opts : {};
      const item = findItemById(itemId);
      if (!item) return;
      selectedId = String(item.id || "");
      updateSidebarCardState(selectedId, true, undefined);
      renderViewer();
      if (!o.skipAutoReview && !item.reviewed) {
        setItemReviewed(selectedId, true);
      }
    }

    function refresh(opts) {
      const o = opts && typeof opts === "object" ? opts : {};
      const st = getState();
      if (typeof fetch !== "function") return Promise.resolve();
      const summaryOnly = Boolean(o.silent && st.view !== "inbox");
      const mySeq = (reqSeq += 1);
      const url = buildOutputsUrl(st, summaryOnly);
      return fetch(url, { headers: { Accept: "application/json" } })
        .then(function (res) {
          if (!res.ok) return null;
          return res.json().catch(function () { return null; });
        })
        .then(function (data) {
          if (mySeq !== reqSeq) return;
          if (!data || typeof data !== "object") return;
          const peek = buildPeekSummary(data);
          unreadCount = peek.count;
          latestUnreadId = peek.itemId || "";
          syncChrome(peek);
          if (summaryOnly) return;

          const nextItems = Array.isArray(data.items) ? data.items : [];
          items = nextItems;

          let autoReviewTarget = "";
          if (pendingOutputId && findItemById(pendingOutputId)) {
            selectedId = pendingOutputId;
            autoReviewTarget = pendingOutputId;
            pendingOutputId = "";
          } else if (o.keepSelection === false) {
            selectedId = items.length ? String(items[0].id || "") : "";
          } else if (!selectedId || !findItemById(selectedId)) {
            selectedId = items.length ? String(items[0].id || "") : "";
          }

          if (st.view === "inbox" || !o.silent) {
            renderSidebarList();
            renderViewer();
            if (autoReviewTarget && st.view === "inbox") {
              const targetItem = findItemById(autoReviewTarget);
              if (targetItem && !targetItem.reviewed) {
                setItemReviewed(autoReviewTarget, true);
              }
            }
          }
        })
        .catch(function () {
          // Network or server error: fail quietly without breaking shell UI.
        });
    }

    function open(opts) {
      const o = opts && typeof opts === "object" ? opts : {};
      const requestedId = o.outputId ? String(o.outputId) : "";
      if (requestedId) {
        pendingOutputId = requestedId;
        if (findItemById(requestedId)) {
          selectedId = requestedId;
          pendingOutputId = "";
          renderSidebarList();
          renderViewer();
          const hit = findItemById(selectedId);
          if (hit && !hit.reviewed) setItemReviewed(selectedId, true);
        }
      }
      return refresh({ keepSelection: !requestedId, silent: false });
    }

    function openLatestUnread(opts) {
      const o = opts && typeof opts === "object" ? opts : {};
      const targetId = latestUnreadId || (pickLatestUnreadFromItems() || {}).id || "";
      if (typeof h.switchView === "function") {
        const isMobile = typeof o.keepMobileSidebar === "boolean"
          ? o.keepMobileSidebar
          : (typeof window !== "undefined" && window.matchMedia ? window.matchMedia("(max-width: 820px)").matches : false);
        h.switchView("inbox", { outputId: targetId ? String(targetId) : "", keepMobileSidebar: isMobile });
      }
    }

    function markAllRead() {
      if (markAllInFlight || !(unreadCount > 0) || typeof fetch !== "function") return Promise.resolve();
      const st = getState();
      markAllInFlight = true;
      if (els.inboxMarkAllReadBtn) els.inboxMarkAllReadBtn.disabled = true;
      const body = {
        project_id: String(st.inboxProjectId || "").trim(),
        kind: String(st.inboxFilter || "all").trim().toLowerCase() || "all",
      };
      return fetch("/api/inbox/outputs/mark-all-read", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify(body),
      })
        .then(function (res) {
          markAllInFlight = false;
          if (!res.ok) {
            syncChrome();
            return null;
          }
          return refresh({ keepSelection: true, silent: false });
        })
        .catch(function () {
          markAllInFlight = false;
          syncChrome();
        });
    }

    function clearFilters() {
      if (typeof h.clearInboxFilters === "function") {
        h.clearInboxFilters();
      } else {
        const st = getState();
        st.inboxFilter = "all";
        st.inboxUnreadOnly = false;
        st.inboxSearch = "";
        st.inboxProjectId = "";
      }
      if (els.inboxSearchInput) els.inboxSearchInput.value = "";
      if (els.inboxProjectFilter) els.inboxProjectFilter.value = "";
      if (els.inboxTypeFilters) {
        const chips = els.inboxTypeFilters.querySelectorAll("[data-inbox-type]");
        for (let i = 0; i < chips.length; i += 1) {
          const active = chips[i].getAttribute("data-inbox-type") === "all";
          chips[i].classList.toggle("active", active);
          chips[i].setAttribute("aria-pressed", active ? "true" : "false");
        }
      }
      if (els.inboxUnreadToggle) {
        const btns = els.inboxUnreadToggle.querySelectorAll("[data-inbox-read]");
        for (let i = 0; i < btns.length; i += 1) {
          const active = btns[i].getAttribute("data-inbox-read") === "all";
          btns[i].classList.toggle("active", active);
          btns[i].setAttribute("aria-pressed", active ? "true" : "false");
        }
      }
      refresh({ keepSelection: false, silent: false });
    }

    if (els.inboxSidebarList) {
      els.inboxSidebarList.addEventListener("click", function (ev) {
        const card = ev.target && ev.target.closest ? ev.target.closest("[data-inbox-item-id]") : null;
        if (!card) return;
        const cid = card.getAttribute("data-inbox-item-id") || "";
        if (!cid) return;
        selectItem(cid);
      });
    }

    if (els.inboxStageBody) {
      els.inboxStageBody.addEventListener("click", function (ev) {
        const target = ev.target;
        if (!target || !target.closest) return;

        const modeBtn = target.closest("[data-inbox-mode]");
        if (modeBtn) {
          const item = findItemById(selectedId);
          if (!item) return;
          const nextMode = modeBtn.getAttribute("data-inbox-mode") === "source" ? "source" : "preview";
          if (viewModeById.get(selectedId) === nextMode) return;
          viewModeById.set(selectedId, nextMode);
          renderViewer();
          return;
        }

        const zoomBtn = target.closest("[data-inbox-zoom]");
        if (zoomBtn) {
          const item = findItemById(selectedId);
          if (!item) return;
          const nextZoom = zoomBtn.getAttribute("data-inbox-zoom") === "full" ? "full" : "fit";
          if (imageZoomById.get(selectedId) === nextZoom) return;
          imageZoomById.set(selectedId, nextZoom);
          renderViewer();
          return;
        }

        const actionEl = target.closest("[data-inbox-action]");
        if (!actionEl) return;
        const action = actionEl.getAttribute("data-inbox-action") || "";
        if (action === "clear-filters") {
          clearFilters();
          return;
        }
        const item = findItemById(selectedId);
        if (!item) return;
        if (action === "toggle-review") {
          setItemReviewed(item.id, !item.reviewed);
        } else if (action === "jump-thread") {
          if (item.thread_id && typeof h.jumpToThread === "function") {
            h.jumpToThread(String(item.thread_id));
          }
        } else if (action === "open-lightbox") {
          openLightbox(item);
        } else if (action === "expand") {
          const kind = String(item.kind || "html").trim().toLowerCase();
          if (kind === "html") {
            if (typeof h.openHtmlReportModal === "function") {
              h.openHtmlReportModal(String(item.html_content || ""), String(item.lang || "html"), "inbox-" + String(item.id || ""));
            }
          } else if (kind === "image") {
            openLightbox(item);
          } else if (kind === "pdf") {
            const pdfUrl = resolvePreviewUrl(item, false);
            if (pdfUrl && typeof window !== "undefined" && typeof window.open === "function") {
              window.open(pdfUrl, "_blank", "noopener,noreferrer");
            }
          } else if (kind === "markdown") {
            if (item.file_path && typeof h.openLocalFileModal === "function") {
              h.openLocalFileModal(String(item.file_path));
            }
          }
        }
      });
    }

    if (els.inboxMarkAllReadBtn) {
      els.inboxMarkAllReadBtn.addEventListener("click", function () {
        markAllRead();
      });
    }

    return {
      refresh: refresh,
      open: open,
      openLatestUnread: openLatestUnread,
      selectItem: selectItem,
      setItemReviewed: setItemReviewed,
      markAllRead: markAllRead,
      clearFilters: clearFilters,
      closeLightbox: closeLightbox,
      getLatestUnreadId: function () { return latestUnreadId; },
      getSelectedId: function () { return selectedId; },
      getItems: function () { return items.slice(); },
      getUnreadCount: function () { return unreadCount; },
    };
  }

  return {
    KIND_META: KIND_META,
    getKindMeta: getKindMeta,
    formatLocalTimestamp: formatLocalTimestamp,
    buildPeekSummary: buildPeekSummary,
    filterInboxItems: filterInboxItems,
    escapeHtml: escapeHtml,
    init: init,
  };
});
