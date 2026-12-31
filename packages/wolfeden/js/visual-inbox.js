/* WolfeDen Inbox module (wp-dop.2)
 * UMD module exporting pure helpers for Node.js unit tests (module.exports)
 * and the browser Inbox controller (window.WolfeDenVisualInbox).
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

  /* --- Shared async-UX adapter (wp-fat.7) ------------------------------
   * Prefers window.WolfeDenAsyncUX (/js/async-ux.js) when it is loaded and
   * degrades to plain fetch with the same structured result contract when it
   * is not, so this module keeps working standalone. None of these helpers
   * throw: every failure resolves to a structured result. All are Node-safe
   * (no top-level DOM access) for the UMD unit-test harness.
   * ------------------------------------------------------------------- */
  function asyncUX() {
    const g = (typeof window !== "undefined" && window) ? window : (typeof globalThis !== "undefined" ? globalThis : null);
    return (g && g.WolfeDenAsyncUX) || null;
  }

  function fetchJson(url, opts, timeoutMs) {
    const ux = asyncUX();
    if (ux && typeof ux.apiFetchJson === "function") return ux.apiFetchJson(url, opts, timeoutMs);
    const init = opts && typeof opts === "object" ? opts : {};
    if (typeof fetch !== "function") {
      return Promise.resolve({ ok: false, status: 0, data: null, error: "Network error — unable to reach WolfeDen server.", errorKind: "network", timedOut: false, aborted: false });
    }
    return Promise.resolve().then(function () { return fetch(url, init); }).then(function (res) {
      if (res.status === 204) return { ok: true, status: res.status, data: {}, error: "", errorKind: "", timedOut: false, aborted: false };
      return res.text().then(function (text) {
        let parsed = null;
        const trimmed = String(text || "").trim();
        if (trimmed) { try { parsed = JSON.parse(trimmed); } catch (_) { parsed = null; } }
        if (res.ok) {
          if (!trimmed) return { ok: true, status: res.status, data: {}, error: "", errorKind: "", timedOut: false, aborted: false };
          if (parsed === null) return { ok: false, status: res.status, data: null, error: "Invalid JSON response from server.", errorKind: "parse", timedOut: false, aborted: false };
          return { ok: true, status: res.status, data: parsed, error: "", errorKind: "", timedOut: false, aborted: false };
        }
        return {
          ok: false,
          status: res.status,
          data: parsed,
          error: (parsed && (parsed.error || parsed.message)) || ("HTTP " + res.status),
          errorKind: res.status === 404 ? "not_found" : "http",
          code: (parsed && parsed.code) || "",
          timedOut: false,
          aborted: false,
        };
      }, function () {
        return { ok: false, status: 0, data: null, error: "Network error — unable to reach WolfeDen server.", errorKind: "network", timedOut: false, aborted: false };
      });
    }).catch(function (err) {
      if (init.signal && init.signal.aborted) return { ok: false, status: 0, data: null, error: "Request cancelled", errorKind: "aborted", timedOut: false, aborted: true };
      return { ok: false, status: 0, data: null, error: (err && err.message) || "Network error — unable to reach WolfeDen server.", errorKind: "network", timedOut: false, aborted: false };
    });
  }

  function buttonBusy(el, fn, opts) {
    const ux = asyncUX();
    if (ux && typeof ux.withButtonBusy === "function") return ux.withButtonBusy(el, fn, opts);
    if (!el || typeof fn !== "function") return Promise.resolve({ ok: false, skipped: true });
    if (typeof el.getAttribute === "function" && el.getAttribute("aria-busy") === "true") return Promise.resolve({ ok: false, skipped: true });
    const prevDisabled = Boolean(el.disabled);
    el.disabled = true;
    if (typeof el.setAttribute === "function") el.setAttribute("aria-busy", "true");
    return Promise.resolve().then(function () { return fn(undefined); }).then(function (res) {
      el.disabled = prevDisabled;
      if (typeof el.removeAttribute === "function") el.removeAttribute("aria-busy");
      return res;
    }, function (err) {
      el.disabled = prevDisabled;
      if (typeof el.removeAttribute === "function") el.removeAttribute("aria-busy");
      return { ok: false, error: String((err && err.message) || err || "Action failed"), errorKind: "throw", thrown: true, skipped: false };
    });
  }

  function makeLoader(name) {
    const ux = asyncUX();
    if (ux && typeof ux.createMonotonicLoader === "function") return ux.createMonotonicLoader(name);
    let seq = 0;
    let activeAc = null;
    function safeAbort() {
      if (activeAc) { try { activeAc.abort(); } catch (_) {} }
      activeAc = null;
    }
    return {
      name: String(name == null ? "loader" : name),
      next: function () {
        safeAbort();
        seq += 1;
        const mySeq = seq;
        const ac = (typeof AbortController === "function") ? new AbortController() : null;
        const myAc = ac;
        activeAc = ac;
        return {
          seq: mySeq,
          signal: ac ? ac.signal : undefined,
          isCurrent: function () { return mySeq === seq; },
          finish: function () { if (mySeq === seq && activeAc === myAc) activeAc = null; },
        };
      },
      abort: function () { safeAbort(); seq += 1; },
      isCurrent: function (s) { return s === seq; },
      inFlight: function () { return activeAc !== null; },
      currentSeq: function () { return seq; },
    };
  }

  function makePoller(fn, opts) {
    const ux = asyncUX();
    if (ux && typeof ux.createSingleFlightPoller === "function") return ux.createSingleFlightPoller(fn, opts);
    const o = opts && typeof opts === "object" ? opts : {};
    const pauseWhenHidden = o.pauseWhenHidden !== false;
    let inFlight = false;
    let dirtyWhileHidden = false;
    let runs = 0;
    let skippedInFlight = 0;
    let skippedHidden = 0;
    function docHidden() {
      return typeof document !== "undefined" && document.hidden === true;
    }
    function tick(arg) {
      if (inFlight) {
        skippedInFlight += 1;
        return Promise.resolve({ ok: false, skipped: true, reason: "in-flight" });
      }
      if (pauseWhenHidden && docHidden()) {
        dirtyWhileHidden = true;
        skippedHidden += 1;
        return Promise.resolve({ ok: false, skipped: true, reason: "hidden" });
      }
      inFlight = true;
      runs += 1;
      return Promise.resolve().then(function () { return fn(arg); }).then(function (res) {
        inFlight = false;
        return res;
      }, function (err) {
        inFlight = false;
        return { ok: false, error: String((err && err.message) || err || "Poll tick failed"), errorKind: "throw", thrown: true, skipped: false };
      });
    }
    function resumeIfHidden() {
      if (!dirtyWhileHidden) return Promise.resolve({ ok: false, skipped: true, reason: "clean" });
      if (docHidden()) return Promise.resolve({ ok: false, skipped: true, reason: "hidden" });
      dirtyWhileHidden = false;
      return tick();
    }
    return {
      tick: tick,
      resumeIfHidden: resumeIfHidden,
      stats: function () {
        return { runs: runs, skippedInFlight: skippedInFlight, skippedHidden: skippedHidden, inFlight: inFlight, dirtyWhileHidden: dirtyWhileHidden };
      },
    };
  }

  function showErrToast(msg) {
    const text = String(msg == null ? "" : msg);
    if (!text) return;
    const ux = asyncUX();
    if (ux && typeof ux.showAsyncToast === "function") { ux.showAsyncToast(text, { kind: "error" }); return; }
    if (typeof alert === "function") { try { alert(text); } catch (_) {} return; }
    if (typeof console !== "undefined" && typeof console.warn === "function") console.warn("[wolfeden] " + text);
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
    const savedOnly = Boolean(o.savedOnly) || kind === "saved";
    const savedKeysSet = o.savedKeys instanceof Set
      ? o.savedKeys
      : (Array.isArray(o.savedKeys) ? new Set(o.savedKeys.map(function (k) { return String(k || "").trim(); })) : null);
    const isSavedFn = typeof o.isSaved === "function" ? o.isSaved : null;
    const unreadOnly = Boolean(o.unreadOnly);
    const projectId = String(o.projectId || "").trim();
    const search = String(o.search || "").trim().toLowerCase();

    return list.filter(function (item) {
      if (!item || typeof item !== "object") return false;
      if (savedOnly) {
        let hit = false;
        if (isSavedFn) {
          hit = Boolean(isSavedFn(item));
        } else if (savedKeysSet) {
          const k1 = String(item.artifact_key || item.artifactKey || "").trim();
          const k2 = String(item.id || "").trim();
          hit = Boolean((k1 && savedKeysSet.has(k1)) || (k2 && savedKeysSet.has(k2)));
        } else {
          hit = Boolean(item.saved);
        }
        if (!hit) return false;
      } else if (kind && kind !== "all") {
        const ik = String(item.kind || "").trim().toLowerCase();
        if (ik !== kind) return false;
      }
      if (unreadOnly && !savedOnly && item.reviewed) return false;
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
    if (s.charAt(0) === "/" && s.charAt(1) !== "/" && s.charAt(1) !== "\\") return s;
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

  function formatCuratedBadge(includeAll, filteredOutCount) {
    const n = Number.isFinite(Number(filteredOutCount))
      ? Math.max(0, Math.floor(Number(filteredOutCount)))
      : 0;
    if (Boolean(includeAll)) {
      return n > 0 ? ("All cards · +" + n + " status") : "All cards";
    }
    return n > 0 ? ("Curated · " + n + " hidden") : "Curated";
  }

  function buildEmptyStageHtml(hasFilters, filteredOutCount) {
    const hiddenCount = Number.isFinite(Number(filteredOutCount))
      ? Math.max(0, Math.floor(Number(filteredOutCount)))
      : 0;
    const hasHiddenRoutine = !hasFilters && hiddenCount > 0;
    const heading = hasFilters
      ? "No matching visual outputs"
      : (hasHiddenRoutine ? "Only routine status cards queued" : "No visual outputs queued yet");
    const copy = hasFilters
      ? "Try clearing your search or switching the output type, read-state, or project filters."
      : (hasHiddenRoutine
        ? "Routine status cards are hidden by default to keep this feed high-signal. Show them to inspect Pulse, Beta, Bridge, and Bead rollups."
        : "As Alphas, Betas, and Pups emit reports and visual deliverables, they will collect here so you can inspect them without digging through chat scrollback.");
    const clearBtn = hasFilters
      ? '<button class="btn-ghost" type="button" data-inbox-action="clear-filters">Clear filters</button>'
      : "";
    const routineBtn = hasHiddenRoutine
      ? '<button class="btn-ghost" type="button" data-inbox-action="toggle-include-all">Show routine status (' + hiddenCount + ")</button>"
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
          routineBtn +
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
    let filteredOutCount = 0;
    let includeAll = false;
    let latestUnreadId = "";
    let selectedId = "";
    let pendingOutputId = "";
    let savedStubItems = [];
    let unsubSaved = null;
    function getSavedUI() {
      if (h.savedUI && typeof h.savedUI === "object") return h.savedUI;
      const g = (typeof window !== "undefined" && window) ? window : (typeof globalThis !== "undefined" ? globalThis : null);
      return (g && g.WolfeDenArtifactsSavedUI) || null;
    }
    function isItemSaved(item) {
      if (!item || typeof item !== "object") return false;
      const sui = getSavedUI();
      if (sui && typeof sui.isArtifactSaved === "function") return Boolean(sui.isArtifactSaved(item));
      return Boolean(item.saved);
    }
    function renderStarHtml(item, ctx) {
      const sui = getSavedUI();
      if (sui && typeof sui.renderStarButtonHtml === "function") {
        return sui.renderStarButtonHtml(item, { context: ctx, showLabel: ctx === "inbox-viewer" });
      }
      const saved = isItemSaved(item);
      const key = String((item && (item.artifact_key || item.id)) || "");
      const title = String((item && item.title) || "artifact");
      const cls = ctx === "inbox-viewer" ? " inbox-viewer-star" : " inbox-card-star";
      return (
        '<button type="button" class="artifact-star-btn' + (saved ? " is-saved" : "") + cls + '"' +
          ' data-artifact-action="toggle-save" data-artifact-star-key="' + escapeHtml(key) + '"' +
          ' aria-pressed="' + (saved ? "true" : "false") + '"' +
          ' aria-label="' + escapeHtml((saved ? "Remove from Favorites: " : "Save to Favorites: ") + title) + '"' +
          ' title="' + escapeHtml(saved ? "Remove from Favorites" : "Save to Favorites") + '">' +
          (saved ? "&#9733;" : "&#9734;") +
        "</button>"
      );
    }
    function buildSavedStubItem(rec) {
      if (!rec || typeof rec !== "object") return null;
      const key = String(rec.artifact_key || "").trim();
      if (!key) return null;
      const metaObj = rec.meta && typeof rec.meta === "object" ? rec.meta : {};
      const rawType = String(rec.kind || rec.type || "other").trim().toLowerCase();
      const mappedKind = (rawType === "svg" || rawType === "html")
        ? "html"
        : (rawType === "image" ? "image" : (rawType === "pdf" ? "pdf" : "markdown"));
      const origPath = String(rec.file_path || rec.path || "").trim();
      const resolvedPath = String(rec.resolved_file_path || "").trim();
      const effectivePath = resolvedPath || origPath;
      const previewHtml = String(rec.preview_html || rec.html_content || (mappedKind === "html" ? (rec.content || rec.body || "") : ""));
      const markdownText = String(rec.markdown || rec.markdown_content || (mappedKind === "markdown" ? (rec.content || rec.body || "") : ""));
      const contentText = String(rec.content || rec.body || previewHtml || markdownText || "");
      let previewUrl = String(rec.preview_url || rec.url || rec.image_url || rec.src || metaObj.preview_url || "").trim();
      if (!previewUrl && effectivePath && (mappedKind === "image" || mappedKind === "pdf" || mappedKind === "markdown")) {
        const ep = mappedKind === "pdf" ? "/api/local-pdf" : (mappedKind === "image" ? "/api/local-image" : "/api/local-file");
        previewUrl = ep + "?path=" + encodeURIComponent(effectivePath);
      }
      const hasPreview = Boolean(
        (mappedKind === "html" && previewHtml) ||
        (mappedKind === "markdown" && markdownText) ||
        (mappedKind === "image" && previewUrl) ||
        (mappedKind === "pdf" && previewUrl)
      );
      return {
        id: key,
        artifact_key: key,
        kind: mappedKind,
        lang: rawType === "svg" ? "svg" : String(metaObj.lang || mappedKind),
        saved_raw_type: rawType,
        saved_kind_label: rawType.toUpperCase(),
        title: String(rec.title || key),
        thread_id: String(rec.thread_id || rec.session_id || ""),
        session_id: String(rec.session_id || rec.thread_id || ""),
        project_id: String(rec.project_id || ""),
        project_name: String(rec.project_name || metaObj.project_name || ""),
        thread_title: String(rec.thread_title || metaObj.thread_title || ""),
        agent_name: String(rec.agent_name || ""),
        file_path: origPath,
        resolved_file_path: resolvedPath,
        path_fallback_used: Boolean(rec.path_fallback_used),
        repo_rel_path: String(rec.repo_rel_path || ""),
        file_name: pathBasename(effectivePath),
        mime_type: String(rec.mime_type || ""),
        preview_url: previewUrl,
        html_content: previewHtml,
        preview_html: previewHtml,
        markdown_content: markdownText,
        markdown: markdownText,
        content: contentText,
        summary: String(rec.summary || metaObj.summary || ""),
        created_at: rec.source_ts || rec.saved_at || "",
        saved_at: rec.saved_at || "",
        reviewed: true,
        curated: true,
        saved: true,
        savedOnlyStub: !hasPreview,
        fromSavedSnapshot: hasPreview,
      };
    }
    function countFavoritesForProject(projectId) {
      const pid = String(projectId || "").trim();
      const sui = getSavedUI();
      const seen = new Set();
      for (let i = 0; i < items.length; i += 1) {
        const it = items[i];
        if (!it || !isItemSaved(it)) continue;
        if (pid && String(it.project_id || "").trim() !== pid) continue;
        const k = String(it.artifact_key || it.id || "").trim();
        if (k) seen.add(k);
      }
      if (sui && typeof sui.getSavedRecords === "function") {
        const recs = sui.getSavedRecords({ projectId: pid });
        for (let j = 0; j < recs.length; j += 1) {
          const rk = String((recs[j] && recs[j].artifact_key) || "").trim();
          if (rk) seen.add(rk);
        }
      }
      return seen.size;
    }
    function syncFavoritesCount(st) {
      const stateObj = st && typeof st === "object" ? st : getState();
      const count = countFavoritesForProject(stateObj.inboxProjectId || "");
      const countEl = els.inboxFavoritesCount
        || (els.inboxTypeFilters && typeof els.inboxTypeFilters.querySelector === "function" ? els.inboxTypeFilters.querySelector("#inboxFavoritesCount") : null)
        || (typeof document !== "undefined" && typeof document.getElementById === "function" ? document.getElementById("inboxFavoritesCount") : null);
      if (countEl) {
        countEl.textContent = "(" + count + ")";
      }
      const chipEl = (els.inboxTypeFilters && typeof els.inboxTypeFilters.querySelector === "function" ? els.inboxTypeFilters.querySelector('[data-inbox-type="saved"]') : null)
        || (countEl && countEl.parentElement && typeof countEl.parentElement.setAttribute === "function" ? countEl.parentElement : null);
      if (chipEl && typeof chipEl.setAttribute === "function") {
        chipEl.setAttribute("aria-label", "Favorites (" + count + ")");
      }
      return count;
    }
    function getVisibleItems(st) {
      const stateObj = st && typeof st === "object" ? st : getState();
      const kind = String(stateObj.inboxFilter || "all").trim().toLowerCase();
      if (kind !== "saved") {
        savedStubItems = [];
        return items;
      }
      const sui = getSavedUI();
      const pid = String(stateObj.inboxProjectId || "").trim();
      const matched = filterInboxItems(items, {
        savedOnly: true,
        unreadOnly: false,
        projectId: pid,
        search: String(stateObj.inboxSearch || "").trim(),
        isSaved: function (it) { return isItemSaved(it); },
      });
      const seenKeys = new Set();
      for (let i = 0; i < matched.length; i += 1) {
        const mk = String(matched[i].artifact_key || matched[i].id || "").trim();
        if (mk) seenKeys.add(mk);
      }
      const stubs = [];
      if (sui && typeof sui.getSavedRecords === "function") {
        const recs = sui.getSavedRecords({ projectId: pid });
        for (let j = 0; j < recs.length; j += 1) {
          const stub = buildSavedStubItem(recs[j]);
          if (!stub || seenKeys.has(stub.artifact_key)) continue;
          seenKeys.add(stub.artifact_key);
          stubs.push(stub);
        }
      }
      savedStubItems = stubs.length
        ? filterInboxItems(stubs, {
          savedOnly: false,
          unreadOnly: false,
          projectId: pid,
          search: String(stateObj.inboxSearch || "").trim(),
        })
        : [];
      return matched.concat(savedStubItems);
    }
    // Monotonic loader (wp-fat.7): a newer list fetch supersedes and aborts the
    // previous one, so a slow stale response can never clobber fresher data.
    const inboxLoader = makeLoader("visualInbox");
    // Single-flight + document.hidden guard for the silent background path
    // (window._refreshVisualInbox -> refresh({ silent: true })); created lazily
    // on the first silent refresh, flushed by the visibilitychange handler.
    let inboxPoller = null;
    let visibilityBound = false;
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
      return { inboxFilter: "all", inboxUnreadOnly: false, inboxIncludeAll: false, inboxSearch: "", inboxProjectId: "", view: "threads", projects: [] };
    }

    function hasActiveFilters(st) {
      const kind = String(st.inboxFilter || "all").trim().toLowerCase();
      return (kind && kind !== "all") || Boolean(st.inboxUnreadOnly) || Boolean(String(st.inboxProjectId || "").trim()) || Boolean(String(st.inboxSearch || "").trim());
    }

    function findItemById(id) {
      const key = String(id || "");
      if (!key) return null;
      for (let i = 0; i < items.length; i += 1) {
        if (items[i] && (String(items[i].id || "") === key || String(items[i].artifact_key || "") === key)) return items[i];
      }
      for (let j = 0; j < savedStubItems.length; j += 1) {
        if (savedStubItems[j] && (String(savedStubItems[j].id || "") === key || String(savedStubItems[j].artifact_key || "") === key)) return savedStubItems[j];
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

    function syncCuratedUi(st) {
      const stateObj = st && typeof st === "object" ? st : getState();
      const showAll = Boolean(stateObj.inboxIncludeAll);
      includeAll = showAll;
      if (els.inboxCuratedBadge) {
        els.inboxCuratedBadge.textContent = formatCuratedBadge(showAll, filteredOutCount);
      }
      if (els.inboxIncludeAllToggle) {
        els.inboxIncludeAllToggle.classList.toggle("active", showAll);
        els.inboxIncludeAllToggle.setAttribute("aria-pressed", showAll ? "true" : "false");
      }
    }

    function buildOutputsUrl(st, summaryOnly) {
      const params = [];
      const rawKind = String(st.inboxFilter || "all").trim().toLowerCase() || "all";
      const isSavedView = rawKind === "saved";
      const kind = isSavedView ? "all" : rawKind;
      params.push("kind=" + encodeURIComponent(kind));
      params.push("status=" + encodeURIComponent((st.inboxUnreadOnly && !isSavedView) ? "unread" : "all"));
      const pid = String(st.inboxProjectId || "").trim();
      if (pid) params.push("project_id=" + encodeURIComponent(pid));
      const search = String(st.inboxSearch || "").trim();
      if (search) params.push("search=" + encodeURIComponent(search));
      if (summaryOnly) {
        params.push("summary_only=1");
        params.push("limit=1");
      } else {
        if (Boolean(st.inboxIncludeAll) || isSavedView) {
          params.push("include_all=1");
        }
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
      const fp = item.resolved_file_path || item.file_path;
      if (fp) {
        const k = String(item.kind || "").trim().toLowerCase();
        const ep = k === "pdf" ? "/api/local-pdf" : (k === "image" ? "/api/local-image" : "/api/local-file");
        return ep + "?path=" + encodeURIComponent(String(fp));
      }
      return "";
    }

    function renderSidebarList() {
      const listEl = els.inboxSidebarList;
      if (!listEl) return;
      const st = getState();
      const visibleItems = getVisibleItems(st);
      if (!visibleItems.length) {
        const isSavedView = String(st.inboxFilter || "").trim().toLowerCase() === "saved";
        const filtered = hasActiveFilters(st);
        const hasHiddenRoutine = !filtered && !includeAll && filteredOutCount > 0;
        const title = isSavedView
          ? "No favorite items yet"
          : (filtered
            ? "No matching outputs"
            : (hasHiddenRoutine ? "Only routine status cards" : "Your output queue is calm"));
        const msg = isSavedView
          ? "Star any artifact or document in Inbox or a thread's Artifacts panel to pin it in Favorites across shifts and devices."
          : (filtered
            ? "Adjust or clear your filters to see other deliverables in the Inbox."
            : (hasHiddenRoutine
              ? "Routine status cards are hidden by default (" + filteredOutCount + " hidden). Toggle Show routine status above to inspect them."
              : "HTML report cards, image renders, PDFs, and Markdown specs from your threads will appear here for quick review."));
        listEl.innerHTML =
          '<div class="inbox-sidebar-empty">' +
            "<strong>" + escapeHtml(title) + "</strong>" +
            "<span>" + escapeHtml(msg) + "</span>" +
          "</div>";
        return;
      }

      const html = visibleItems.map(function (item) {
        const id = String(item.id || "");
        const meta = getKindMeta(item.kind);
        const badgeLabel = String(item.saved_kind_label || meta.label);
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
          '<div class="inbox-card-row">' +
            '<button type="button" class="inbox-card' +
              (unread ? " is-unread" : "") +
              (active ? " is-active" : "") +
              '" data-inbox-item-id="' + escapeHtml(id) + '" aria-current="' + (active ? "true" : "false") + '">' +
              '<div class="inbox-card-top">' +
                '<span class="inbox-card-badges">' +
                  '<span class="inbox-kind-badge ' + escapeHtml(meta.cls) + '">' + escapeHtml(badgeLabel) + "</span>" +
                  (item.savedOnlyStub ? '<span class="inbox-saved-origin-pill">Favorite</span>' : "") +
                  (item.curated === false ? '<span class="inbox-status-pill">Status</span>' : "") +
                  (unread ? '<span class="inbox-unread-dot" aria-label="Unread"></span>' : "") +
                "</span>" +
                (timeStr ? '<span class="inbox-card-time">' + escapeHtml(timeStr) + "</span>" : "") +
              "</div>" +
              '<div class="inbox-card-title">' + escapeHtml(item.title || meta.fullLabel) + "</div>" +
              '<div class="inbox-card-meta">' + attribution + "</div>" +
            "</button>" +
            renderStarHtml(item, "inbox-row") +
          "</div>"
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
      const visibleItems = getVisibleItems(st);
      if (!visibleItems.length) {
        stage.innerHTML = buildEmptyStageHtml(hasActiveFilters(st), includeAll ? 0 : filteredOutCount);
        return;
      }
      const selectedMatch = findItemById(selectedId);
      const item = (selectedMatch && visibleItems.indexOf(selectedMatch) >= 0) ? selectedMatch : visibleItems[0];
      if (!item) {
        stage.innerHTML = buildEmptyStageHtml(hasActiveFilters(st), includeAll ? 0 : filteredOutCount);
        return;
      }
      selectedId = String(item.id || "");
      const kind = String(item.kind || "html").trim().toLowerCase();
      const meta = getKindMeta(kind);
      const badgeLabel = String(item.saved_kind_label || meta.label);
      const unread = !item.reviewed;
      const mode = viewModeById.get(selectedId) || "preview";
      const zoom = imageZoomById.get(selectedId) || "fit";
      const timeStr = formatLocalTimestamp(item.created_at);
      const proj = String(item.project_name || item.project_id || "").trim();
      const threadTitle = String(item.thread_title || "").trim();
      const agentInfo = [item.agent_name, item.role].filter(Boolean).join(" / ");
      const effectiveFilePath = String(item.resolved_file_path || item.file_path || "").trim();
      const fileLabel = String(item.file_name || item.filename || pathBasename(effectiveFilePath) || "").trim();
      const hasThread = Boolean(item.thread_id);

      const metaChips = [];
      if (proj) metaChips.push('<span class="inbox-viewer-chip">' + escapeHtml(proj) + "</span>");
      if (threadTitle) metaChips.push('<span class="inbox-viewer-chip is-thread">' + escapeHtml(threadTitle) + "</span>");
      if (agentInfo) metaChips.push('<span class="inbox-viewer-chip">' + escapeHtml(agentInfo) + "</span>");
      if (timeStr) metaChips.push('<span class="inbox-viewer-time">' + escapeHtml(timeStr) + "</span>");

      let segHtml = "";
      if (!item.savedOnlyStub && (kind === "html" || kind === "markdown")) {
        segHtml =
          '<div class="inbox-viewer-seg" role="tablist" aria-label="View mode">' +
            '<button type="button" role="tab" class="inbox-viewer-seg-btn' + (mode === "preview" ? " active" : "") + '" aria-selected="' + (mode === "preview" ? "true" : "false") + '" data-inbox-mode="preview">Preview</button>' +
            '<button type="button" role="tab" class="inbox-viewer-seg-btn' + (mode === "source" ? " active" : "") + '" aria-selected="' + (mode === "source" ? "true" : "false") + '" data-inbox-mode="source">Source</button>' +
          "</div>";
      }

      const starBtn = renderStarHtml(item, "inbox-viewer");
      const reviewLabel = unread ? "Mark Reviewed" : "Mark Unread";
      const reviewBtn = item.savedOnlyStub
        ? ""
        : ('<button type="button" class="inbox-viewer-btn' + (unread ? " is-primary" : "") + '" data-inbox-action="toggle-review" aria-pressed="' + (unread ? "false" : "true") + '">' +
          escapeHtml(reviewLabel) +
        "</button>");
      const jumpBtn =
        '<button type="button" class="inbox-viewer-btn" data-inbox-action="jump-thread"' + (hasThread ? "" : " disabled") + ">Jump to Thread</button>";

      let expandBtn = "";
      if (!item.savedOnlyStub && kind === "html") {
        expandBtn = '<button type="button" class="inbox-viewer-btn" data-inbox-action="expand">Expand</button>';
      } else if (!item.savedOnlyStub && kind === "image") {
        expandBtn = '<button type="button" class="inbox-viewer-btn" data-inbox-action="expand">Expand</button>';
      } else if (kind === "pdf") {
        expandBtn = '<button type="button" class="inbox-viewer-btn" data-inbox-action="expand">Open</button>';
      } else if (effectiveFilePath) {
        expandBtn = '<button type="button" class="inbox-viewer-btn" data-inbox-action="expand">Open</button>';
      }

      let stageBodyHtml = "";
      if (item.savedOnlyStub) {
        stageBodyHtml =
          '<div class="inbox-saved-doc-card">' +
            "<div><strong>" + escapeHtml(item.title || "Favorite Artifact") + "</strong></div>" +
            (item.summary ? ("<p>" + escapeHtml(item.summary) + "</p>") : "<p>Saved to Favorites from a thread's Artifacts panel. Jump to the thread or open the file to inspect the full deliverable.</p>") +
            (effectiveFilePath ? ('<div class="inbox-saved-doc-path">' + escapeHtml(effectiveFilePath) + "</div>") : "") +
          "</div>";
      } else if (kind === "html") {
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
                '<span class="inbox-kind-badge ' + escapeHtml(meta.cls) + '">' + escapeHtml(badgeLabel) + "</span>" +
                '<h2 class="inbox-viewer-title">' + escapeHtml(item.title || meta.fullLabel) + "</h2>" +
                (item.savedOnlyStub ? '<span class="inbox-saved-origin-pill">Favorite</span>' : "") +
                (item.curated === false ? '<span class="inbox-status-pill">Routine status</span>' : "") +
                (unread ? '<span class="inbox-viewer-unread-pill">Unread</span>' : "") +
              "</div>" +
              (metaChips.length ? '<div class="inbox-viewer-meta">' + metaChips.join("") + "</div>" : "") +
            "</div>" +
            '<div class="inbox-viewer-actions">' +
              segHtml +
              starBtn +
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
        // While withButtonBusy owns the button's content (spinner + label), let
        // it finish; the click handler re-syncs the label after it settles.
        const btnBusy = typeof btn.getAttribute === "function" && btn.getAttribute("aria-busy") === "true";
        if (!btnBusy) btn.textContent = unread ? "Mark Reviewed" : "Mark Unread";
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
      if (item.curated !== false) {
        unreadCount = Math.max(0, unreadCount + (target ? -1 : 1));
        if (target && latestUnreadId === String(item.id || "")) {
          const nextUnread = pickLatestUnreadFromItems();
          latestUnreadId = nextUnread ? String(nextUnread.id || "") : "";
        } else if (!target && !latestUnreadId) {
          latestUnreadId = String(item.id || "");
        }
      }
      updateSidebarCardState(item.id, undefined, !target);
      updateViewerReviewUi(item);
      syncChrome();

      if (typeof fetch !== "function") return Promise.resolve();
      const st = getState();
      function rollback() {
        item.reviewed = prevReviewed;
        unreadCount = prevUnreadCount;
        latestUnreadId = prevLatestUnreadId;
        updateSidebarCardState(item.id, undefined, !prevReviewed);
        updateViewerReviewUi(item);
        syncChrome();
      }
      // apiFetchJson never rejects: timeouts and HTTP failures arrive as
      // structured results, and the optimistic update rolls back with a
      // visible error toast instead of failing silently.
      return fetchJson("/api/inbox/outputs/" + encodeURIComponent(String(item.id || "")) + "/review", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ reviewed: target, project_id: String(st.inboxProjectId || "").trim() }),
      })
        .then(function (res) {
          if (!res.ok) {
            rollback();
            if (!res.aborted) showErrToast(res.error || "Could not update review state");
            return;
          }
          const d = res.data && typeof res.data === "object" ? res.data : null;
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
        .catch(function (err) {
          // fetchJson never rejects; defensive guard for render-level failures
          // so the optimistic state still rolls back, visibly.
          rollback();
          showErrToast((err && err.message) || "Could not update review state");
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

    function doRefresh(opts) {
      const o = opts && typeof opts === "object" ? opts : {};
      const st = getState();
      if (typeof fetch !== "function") return Promise.resolve();
      const summaryOnly = Boolean(o.silent && st.view !== "inbox");
      const isSavedView = String(st.inboxFilter || "").trim().toLowerCase() === "saved";
      const sui = getSavedUI();
      if (!summaryOnly && isSavedView && sui && typeof sui.loadSavedArtifacts === "function") {
        sui.loadSavedArtifacts({ force: true });
      }
      const ticket = inboxLoader.next();
      const url = buildOutputsUrl(st, summaryOnly);
      return fetchJson(url, { headers: { Accept: "application/json" }, signal: ticket.signal })
        .then(function (res) {
          ticket.finish();
          if (!ticket.isCurrent()) return;
          if (!res.ok) {
            if (!o.silent && !res.aborted) {
              showErrToast(res.error || "Could not load visual inbox");
            }
            return;
          }
          const data = res.data && typeof res.data === "object" ? res.data : null;
          if (!data) return;
          const peek = buildPeekSummary(data);
          unreadCount = peek.count;
          latestUnreadId = peek.itemId || "";
          if (data.filtered_out_count != null && Number.isFinite(Number(data.filtered_out_count))) {
            filteredOutCount = Math.max(0, Math.floor(Number(data.filtered_out_count)));
          }
          syncCuratedUi(st);
          syncChrome(peek);
          syncFavoritesCount(st);
          if (summaryOnly) return;

          const nextItems = Array.isArray(data.items) ? data.items : [];
          items = nextItems;
          syncFavoritesCount(st);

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
        .catch(function (err) {
          ticket.finish();
          if (!o.silent && ticket.isCurrent()) {
            showErrToast((err && err.message) || "Could not load visual inbox");
          }
        });
    }

    function ensureInboxPoller() {
      if (!inboxPoller) {
        inboxPoller = makePoller(function (arg) {
          return doRefresh(arg && typeof arg === "object" ? arg : { silent: true });
        }, { pauseWhenHidden: true });
      }
      if (!visibilityBound && typeof document !== "undefined" && typeof document.addEventListener === "function") {
        visibilityBound = true;
        document.addEventListener("visibilitychange", function () {
          if (!document.hidden && inboxPoller) {
            inboxPoller.resumeIfHidden();
          }
        });
      }
      return inboxPoller;
    }

    function refresh(opts) {
      const o = opts && typeof opts === "object" ? opts : {};
      if (o.silent) {
        return ensureInboxPoller().tick(o);
      }
      return doRefresh(o);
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
      const body = {
        project_id: String(st.inboxProjectId || "").trim(),
        kind: String(st.inboxFilter || "all").trim().toLowerCase() || "all",
      };
      const run = function (signal) {
        markAllInFlight = true;
        return fetchJson("/api/inbox/outputs/mark-all-read", {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify(body),
          signal: signal,
        })
          .then(function (res) {
            markAllInFlight = false;
            if (!res.ok) {
              syncChrome();
              return res;
            }
            return refresh({ keepSelection: true, silent: false }).then(function () { return res; });
          })
          .catch(function (err) {
            markAllInFlight = false;
            syncChrome();
            return { ok: false, error: (err && err.message) || "Could not mark all read" };
          });
      };
      if (els.inboxMarkAllReadBtn) {
        return buttonBusy(els.inboxMarkAllReadBtn, run, {
          busyLabel: "Marking...",
          toastOnError: true,
        }).then(function (r) {
          syncChrome();
          return r;
        });
      }
      return run().then(function (res) {
        if (res && !res.ok && !res.aborted) showErrToast(res.error || "Could not mark all read");
        return res;
      });
    }

    function clearFilters() {
      if (typeof h.clearInboxFilters === "function") {
        h.clearInboxFilters();
      } else {
        const st = getState();
        st.inboxFilter = "all";
        st.inboxUnreadOnly = false;
        st.inboxIncludeAll = false;
        st.inboxSearch = "";
        st.inboxProjectId = "";
      }
      includeAll = false;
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
      syncCuratedUi({ inboxIncludeAll: false });
      refresh({ keepSelection: false, silent: false });
    }

    if (els.inboxSidebarList) {
      els.inboxSidebarList.addEventListener("click", function (ev) {
        const starBtn = ev.target && ev.target.closest ? ev.target.closest('[data-artifact-action="toggle-save"]') : null;
        if (starBtn) {
          if (typeof ev.stopPropagation === "function") ev.stopPropagation();
          const row = starBtn.closest ? starBtn.closest(".inbox-card-row") : null;
          const cardEl = row && row.querySelector ? row.querySelector("[data-inbox-item-id]") : null;
          const itemId = (cardEl && cardEl.getAttribute("data-inbox-item-id")) || starBtn.getAttribute("data-artifact-star-key") || "";
          const targetItem = findItemById(itemId);
          const sui = getSavedUI();
          if (targetItem && sui && typeof sui.toggleSaveArtifact === "function") {
            const st = getState();
            sui.toggleSaveArtifact(targetItem, starBtn, {
              projectId: targetItem.project_id || String(st.inboxProjectId || "").trim(),
              sessionId: targetItem.thread_id || targetItem.session_id || "",
            });
          }
          return;
        }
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

        const starBtn = target.closest('[data-artifact-action="toggle-save"]');
        if (starBtn) {
          if (typeof ev.stopPropagation === "function") ev.stopPropagation();
          const item = findItemById(selectedId);
          const sui = getSavedUI();
          if (item && sui && typeof sui.toggleSaveArtifact === "function") {
            const st = getState();
            sui.toggleSaveArtifact(item, starBtn, {
              projectId: item.project_id || String(st.inboxProjectId || "").trim(),
              sessionId: item.thread_id || item.session_id || "",
            });
          }
          return;
        }
        const actionEl = target.closest("[data-inbox-action]");
        if (!actionEl) return;
        const action = actionEl.getAttribute("data-inbox-action") || "";
        if (action === "clear-filters") {
          clearFilters();
          return;
        }
        if (action === "toggle-include-all") {
          if (els.inboxIncludeAllToggle && typeof els.inboxIncludeAllToggle.click === "function") {
            els.inboxIncludeAllToggle.click();
          } else {
            const st = getState();
            st.inboxIncludeAll = !Boolean(st.inboxIncludeAll);
            syncCuratedUi(st);
            refresh({ keepSelection: false, silent: false });
          }
          return;
        }
        const item = findItemById(selectedId);
        if (!item) return;
        if (action === "toggle-review") {
          buttonBusy(actionEl, function () {
            return setItemReviewed(item.id, !item.reviewed);
          }, { toastOnError: false }).then(function () {
            const latest = findItemById(item.id);
            if (latest) updateViewerReviewUi(latest);
          });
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
            const targetPath = item.resolved_file_path || item.file_path;
            if (targetPath && typeof h.openLocalFileModal === "function") {
              h.openLocalFileModal(String(targetPath));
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

    if (els.inboxTypeFilters && typeof els.inboxTypeFilters.addEventListener === "function") {
      els.inboxTypeFilters.addEventListener("click", function (ev) {
        const chip = ev.target && ev.target.closest ? ev.target.closest("[data-inbox-type]") : null;
        if (!chip || chip.getAttribute("data-inbox-type") !== "saved") return;
        const st = getState();
        if (st) st.inboxUnreadOnly = false;
        if (els.inboxUnreadToggle && typeof els.inboxUnreadToggle.querySelectorAll === "function") {
          const btns = els.inboxUnreadToggle.querySelectorAll("[data-inbox-read]");
          for (let i = 0; i < btns.length; i += 1) {
            const on = btns[i].getAttribute("data-inbox-read") === "all";
            if (btns[i].classList && typeof btns[i].classList.toggle === "function") btns[i].classList.toggle("active", on);
            if (typeof btns[i].setAttribute === "function") btns[i].setAttribute("aria-pressed", on ? "true" : "false");
          }
        }
      });
    }

    syncCuratedUi(getState());
    syncFavoritesCount(getState());
    const initSavedUI = getSavedUI();
    if (initSavedUI && typeof initSavedUI.onSavedChange === "function") {
      unsubSaved = initSavedUI.onSavedChange(function () {
        const st = getState();
        syncFavoritesCount(st);
        if (st.view === "inbox" || (els.inboxSidebarList && els.inboxSidebarList.innerHTML)) {
          renderSidebarList();
          renderViewer();
        }
      });
      if (typeof initSavedUI.loadSavedArtifacts === "function" && typeof initSavedUI.isLoaded === "function" && !initSavedUI.isLoaded()) {
        initSavedUI.loadSavedArtifacts();
      }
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
      syncFavoritesCount: function () { return syncFavoritesCount(getState()); },
      getFavoritesCount: function () { return countFavoritesForProject(getState().inboxProjectId || ""); },
      dispose: function () { if (unsubSaved) { unsubSaved(); unsubSaved = null; } },
      getLatestUnreadId: function () { return latestUnreadId; },
      getSelectedId: function () { return selectedId; },
      getItems: function () { return items.slice(); },
      getVisibleItems: function () { return getVisibleItems(getState()).slice(); },
      getUnreadCount: function () { return unreadCount; },
    };
  }

  return {
    KIND_META: KIND_META,
    getKindMeta: getKindMeta,
    formatLocalTimestamp: formatLocalTimestamp,
    formatCuratedBadge: formatCuratedBadge,
    buildPeekSummary: buildPeekSummary,
    filterInboxItems: filterInboxItems,
    escapeHtml: escapeHtml,
    init: init,
  };
});
