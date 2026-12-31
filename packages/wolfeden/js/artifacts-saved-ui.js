/* Unified Saved/Favorites & Shift-Lineage Artifacts UI (wp-06a.33 Slice C).
 *
 * UMD module loaded via <script src="/js/artifacts-saved-ui.js"></script> in
 * packages/wolfeden/index.html (before visual-inbox.js) and directly
 * require()-able in Node.js unit tests.
 *
 * Connects Right-Sidebar Artifacts and Inbox to the wp-06a.33B backend APIs:
 *   GET    /api/sessions/<id>/artifacts?include_prior=1
 *   GET    /api/artifacts/saved
 *   POST   /api/artifacts/saved
 *   DELETE /api/artifacts/saved/<artifact_key>
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenArtifactsSavedUI = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const ARTIFACT_KEY_RE = /^[A-Za-z0-9._:@=-]{1,160}$/;
  const VALID_SAVED_TYPES = Object.freeze({
    html: true,
    svg: true,
    card: true,
    code: true,
    image: true,
    pdf: true,
    markdown: true,
    doc: true,
    other: true,
  });

  const STAR_SVG =
    '<svg class="artifact-star-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' +
      '<polygon points="12 2.5 14.95 8.48 21.55 9.44 16.77 14.09 17.9 20.66 12 17.56 6.1 20.66 7.23 14.09 2.45 9.44 9.05 8.48 12 2.5"/>' +
    "</svg>";

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function cleanStr(val) {
    return String(val == null ? "" : val).trim();
  }

  function isValidArtifactKey(key) {
    if (typeof key !== "string") return false;
    if (!key || key.trim() !== key) return false;
    if (key.indexOf("..") >= 0 || key.indexOf("/") >= 0 || key.indexOf("\\") >= 0) return false;
    return ARTIFACT_KEY_RE.test(key);
  }

  function fnv1aHex(input) {
    const str = String(input == null ? "" : input);
    let h1 = 0x811c9dc5;
    let h2 = 0x9e3779b9;
    for (let i = 0; i < str.length; i += 1) {
      const ch = str.charCodeAt(i);
      h1 ^= ch;
      h1 = Math.imul(h1, 0x01000193);
      h2 ^= (ch + (i & 0xff));
      h2 = Math.imul(h2, 0x85ebca6b);
    }
    const hex1 = (h1 >>> 0).toString(16).padStart(8, "0");
    const hex2 = (h2 >>> 0).toString(16).padStart(8, "0");
    return hex1 + hex2;
  }

  function resolveArtifactKey(art) {
    if (!art || typeof art !== "object") return "";
    const directCandidates = [art.artifact_key, art.artifactKey, art.sourceId];
    for (let i = 0; i < directCandidates.length; i += 1) {
      const c = cleanStr(directCandidates[i]);
      if (c && isValidArtifactKey(c)) return c;
    }
    const idCand = cleanStr(art.id);
    if (idCand && isValidArtifactKey(idCand) && idCand.indexOf("prior-") !== 0 && idCand.indexOf("art-") !== 0) {
      return idCand;
    }
    const ck = cleanStr(art.cardKey);
    if (ck && isValidArtifactKey(ck)) return ck;

    const sid = cleanStr(art.originSessionId || art.session_id || art.thread_id);
    const kind = cleanStr(art.type || art.kind || "other").toLowerCase();
    const lang = cleanStr(art.lang).toLowerCase();
    const title = cleanStr(art.title).slice(0, 120);
    const fp = cleanStr(art.localFilePath || art.file_path || art.previewSrc || art.preview_url).slice(0, 200);
    const body = String(art.content || art.html_content || art.markdown_content || "").slice(0, 256);
    const sig = sid + "|" + kind + "|" + lang + "|" + title + "|" + fp + "|" + body;
    return "art:" + fnv1aHex(sig);
  }

  function normalizeSavedType(rawType, rawLang) {
    const t = cleanStr(rawType).toLowerCase();
    const l = cleanStr(rawLang).toLowerCase();
    if (t === "html" && l === "svg") return "svg";
    if (Object.prototype.hasOwnProperty.call(VALID_SAVED_TYPES, t)) return t;
    if (t === "cards") return "card";
    if (t === "docs") return "doc";
    if (t === "images") return "image";
    return "other";
  }

  function hasDotDotSegment(rawPath) {
    const parts = String(rawPath == null ? "" : rawPath).replace(/\\/g, "/").split("/");
    for (let i = 0; i < parts.length; i += 1) {
      if (parts[i] === "..") return true;
    }
    return false;
  }

  const MAX_CLIENT_SNAPSHOT_CHARS = 256 * 1024;

  function truncateUtf8Safe(raw, maxBytes) {
    const str = String(raw == null ? "" : raw);
    if (!str) return { text: "", truncated: false };
    if (str.length * 3 <= maxBytes) return { text: str, truncated: false };
    let bytes = 0;
    let out = "";
    for (let i = 0; i < str.length; i += 1) {
      const code = str.codePointAt(i);
      const ch = code > 0xffff ? str.slice(i, i + 2) : str.charAt(i);
      const chBytes = code <= 0x7f ? 1 : (code <= 0x7ff ? 2 : (code <= 0xffff ? 3 : 4));
      if (bytes + chBytes > maxBytes) {
        return { text: out, truncated: true };
      }
      out += ch;
      bytes += chBytes;
      if (code > 0xffff) i += 1;
    }
    return { text: out, truncated: false };
  }

  function sanitizePreviewUrl(rawUrl) {
    const u = cleanStr(rawUrl);
    if (!u) return "";
    if (u.charAt(0) === "/" && u.charAt(1) !== "/" && u.charAt(1) !== "\\") return u.slice(0, 1024);
    const low = u.toLowerCase();
    if (low.indexOf("https://") === 0 || low.indexOf("http://") === 0 || low.indexOf("data:image/") === 0) {
      return u.slice(0, 1024);
    }
    return "";
  }

  function buildSavePayload(art, ctx) {
    const a = art && typeof art === "object" ? art : {};
    const c = ctx && typeof ctx === "object" ? ctx : {};
    const key = cleanStr(c.artifactKey) || resolveArtifactKey(a);
    const title = cleanStr(a.title || a.file_name || a.filename || key).slice(0, 160);
    const type = normalizeSavedType(a.type || a.kind, a.lang);
    const sessionId = cleanStr(a.originSessionId || a.session_id || a.thread_id || c.sessionId).slice(0, 256);
    const projectId = cleanStr(a.projectId || a.project_id || c.projectId).slice(0, 128);
    const rawPath = cleanStr(a.resolved_file_path || a.localFilePath || a.file_path || a.path);
    const payload = {
      artifact_key: key,
      title: title || key,
      type: type,
      kind: type,
      session_id: sessionId,
      thread_id: sessionId,
      project_id: projectId,
    };
    if (rawPath && !hasDotDotSegment(rawPath) && rawPath.length <= 1024) {
      payload.path = rawPath;
      payload.file_path = rawPath;
    }
    const repoRel = cleanStr(a.repo_rel_path || a.repoRelPath);
    if (repoRel && !hasDotDotSegment(repoRel) && repoRel.length <= 1024) {
      payload.repo_rel_path = repoRel;
    }
    if (cleanStr(a.summary)) {
      payload.summary = cleanStr(a.summary).slice(0, 240);
    }
    if (cleanStr(a.mime_type || a.mimeType)) {
      payload.mime_type = cleanStr(a.mime_type || a.mimeType).slice(0, 128);
    }
    if (cleanStr(a.created_at || a.source_ts || a.timestamp)) {
      payload.source_ts = cleanStr(a.created_at || a.source_ts || a.timestamp).slice(0, 64);
    }
    let truncated = false;
    const htmlRaw = String(a.preview_html || a.html_content || (type === "html" || type === "svg" ? (a.content || "") : ""));
    if (htmlRaw) {
      const h = truncateUtf8Safe(htmlRaw, MAX_CLIENT_SNAPSHOT_CHARS);
      payload.preview_html = h.text;
      if (h.truncated) truncated = true;
    }
    const mdRaw = String(a.markdown || a.markdown_content || (type === "markdown" || type === "doc" ? (a.content || "") : ""));
    if (mdRaw) {
      const m = truncateUtf8Safe(mdRaw, MAX_CLIENT_SNAPSHOT_CHARS);
      payload.markdown = m.text;
      if (m.truncated) truncated = true;
    }
    if (!htmlRaw && !mdRaw && typeof a.content === "string" && a.content) {
      const ct = truncateUtf8Safe(a.content, MAX_CLIENT_SNAPSHOT_CHARS);
      payload.content = ct.text;
      if (ct.truncated) truncated = true;
    }
    if (truncated) payload.snapshot_truncated = true;

    const previewUrl = sanitizePreviewUrl(a.preview_url || a.previewSrc || a.url || a.src || a.image_url);
    if (previewUrl) {
      payload.preview_url = previewUrl;
      payload.url = previewUrl;
      if (type === "image") {
        payload.image_url = previewUrl;
        payload.src = previewUrl;
      }
    }

    const meta = {};
    if (cleanStr(a.lang)) meta.lang = cleanStr(a.lang).slice(0, 32);
    if (a.shiftNumber != null && Number(a.shiftNumber) > 0) meta.shift_number = Math.floor(Number(a.shiftNumber));
    else if (a.shift_number != null && Number(a.shift_number) > 0) meta.shift_number = Math.floor(Number(a.shift_number));
    if (cleanStr(a.thread_title)) meta.thread_title = cleanStr(a.thread_title).slice(0, 120);
    if (cleanStr(a.project_name)) meta.project_name = cleanStr(a.project_name).slice(0, 120);
    if (cleanStr(a.summary)) meta.summary = cleanStr(a.summary).slice(0, 240);
    if (previewUrl && previewUrl.charAt(0) === "/") {
      meta.preview_url = previewUrl.slice(0, 512);
    }
    if (Object.keys(meta).length > 0) payload.meta = meta;
    return payload;
  }

  function countLines(text) {
    const s = String(text == null ? "" : text);
    if (!s.trim()) return 0;
    const lines = s.replace(/\r\n/g, "\n").split("\n");
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    return lines.length;
  }

  function mapBackendKindToSidebar(rawKind, rawLang) {
    const k = cleanStr(rawKind).toLowerCase();
    const l = cleanStr(rawLang).toLowerCase();
    if (k === "svg" || (k === "html" && l === "svg")) {
      return { type: "html", filterGroup: "html", lang: "svg" };
    }
    if (k === "html") return { type: "html", filterGroup: "html", lang: l || "html" };
    if (k === "card") return { type: "card", filterGroup: "cards", lang: l || "dispatch-card" };
    if (k === "code") return { type: "code", filterGroup: "code", lang: l || "text" };
    if (k === "image") return { type: "image", filterGroup: "images", lang: l || "image" };
    if (k === "pdf") return { type: "doc", filterGroup: "docs", lang: "pdf" };
    if (k === "markdown" || k === "doc") return { type: "doc", filterGroup: "docs", lang: l || "markdown" };
    return { type: "doc", filterGroup: "docs", lang: l || k || "text" };
  }

  function normalizeBackendArtifact(raw, opts) {
    if (!raw || typeof raw !== "object") return null;
    const o = opts && typeof opts === "object" ? opts : {};
    const curSessionId = cleanStr(o.currentSessionId);
    const savedSet = o.savedKeys instanceof Set ? o.savedKeys : null;
    const originSessionId = cleanStr(raw.session_id || raw.originSessionId);
    const mapped = mapBackendKindToSidebar(raw.type || raw.kind, raw.lang);
    const artKey = cleanStr(raw.artifact_key || raw.artifactKey || raw.id);
    const shiftRaw = raw.shift_number != null ? raw.shift_number : raw.shiftNumber;
    const shiftNum = (shiftRaw != null && isFinite(Number(shiftRaw)) && Number(shiftRaw) > 0)
      ? Math.floor(Number(shiftRaw))
      : null;
    const fromPrior = Boolean(
      o.forcePrior ||
      raw.fromPriorShift ||
      (originSessionId && curSessionId && originSessionId !== curSessionId)
    );
    const content = String(
      raw.content != null && raw.content !== ""
        ? raw.content
        : (raw.html_content != null && raw.html_content !== ""
          ? raw.html_content
          : (raw.markdown_content || ""))
    );
    const origFilePath = cleanStr(raw.file_path || raw.localFilePath || raw.path);
    const resolvedFilePath = cleanStr(raw.resolved_file_path || raw.resolvedFilePath);
    const filePath = resolvedFilePath || origFilePath;
    const previewUrl = cleanStr(raw.preview_url || raw.previewSrc || raw.image_url || raw.src || raw.url);
    const title = cleanStr(raw.title || raw.file_name || raw.filename || mapped.type.toUpperCase()) || "Artifact";
    const isSaved = Boolean(raw.saved || (savedSet && artKey && savedSet.has(artKey)));

    return {
      id: fromPrior && originSessionId && artKey ? ("prior-" + originSessionId + "-" + artKey) : (artKey || cleanStr(raw.id)),
      artifactKey: artKey,
      sourceId: cleanStr(raw.id || artKey),
      type: mapped.type,
      filterGroup: mapped.filterGroup,
      lang: mapped.lang,
      title: title,
      content: content,
      previewSrc: previewUrl,
      localFilePath: filePath,
      resolvedFilePath: resolvedFilePath,
      pathFallbackUsed: Boolean(raw.path_fallback_used || raw.pathFallbackUsed),
      repoRelPath: cleanStr(raw.repo_rel_path || raw.repoRelPath),
      alt: cleanStr(raw.alt || (mapped.type === "image" ? title : "")),
      lineCount: Number(raw.lineCount) > 0 ? Math.floor(Number(raw.lineCount)) : countLines(content),
      msgIndex: (typeof raw.msgIndex === "number" && isFinite(raw.msgIndex)) ? raw.msgIndex : -1,
      role: "assistant",
      sender: "",
      timestamp: raw.created_at || raw.timestamp || null,
      cardKey: "",
      isClosed: true,
      filename: cleanStr(raw.file_name || raw.filename),
      originSessionId: originSessionId,
      projectId: cleanStr(raw.project_id || raw.projectId),
      shiftNumber: shiftNum,
      fromPriorShift: fromPrior,
      pinned: Boolean(raw.pinned),
      saved: isSaved,
      summary: cleanStr(raw.summary),
    };
  }

  function artifactMatchFingerprint(art) {
    if (!art || typeof art !== "object") return "";
    const sid = cleanStr(art.originSessionId || art.session_id);
    const fg = cleanStr(art.filterGroup || mapBackendKindToSidebar(art.type || art.kind, art.lang).filterGroup);
    const fp = cleanStr(art.localFilePath || art.file_path).toLowerCase();
    if (fp) return sid + "|" + fg + "|fp:" + fp;
    const bodyHead = String(art.content || art.html_content || art.markdown_content || "")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 160);
    if (bodyHead) return sid + "|" + fg + "|body:" + fnv1aHex(bodyHead);
    const title = cleanStr(art.title).toLowerCase();
    return sid + "|" + fg + "|title:" + title;
  }

  function mergeLineageArtifacts(currentArtifacts, backendArtifacts, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const curSessionId = cleanStr(o.currentSessionId);
    const carriedPriors = Array.isArray(o.carriedPriors) ? o.carriedPriors : [];
    const savedSet = o.savedKeys instanceof Set ? o.savedKeys : null;
    const curList = Array.isArray(currentArtifacts) ? currentArtifacts : [];
    const backendList = Array.isArray(backendArtifacts) ? backendArtifacts : [];

    const out = [];
    const seenKeys = new Set();
    const seenFps = new Set();
    const currentByFp = new Map();
    const currentByTitleFg = new Map();

    for (let i = 0; i < curList.length; i += 1) {
      const item = curList[i];
      if (!item || typeof item !== "object") continue;
      const copy = Object.assign({}, item);
      if (!copy.originSessionId && curSessionId) copy.originSessionId = curSessionId;
      const fp = artifactMatchFingerprint(copy);
      const tfg = cleanStr(copy.originSessionId) + "|" + cleanStr(copy.filterGroup) + "|" + cleanStr(copy.title).toLowerCase();
      if (fp) {
        seenFps.add(fp);
        currentByFp.set(fp, copy);
      }
      if (tfg && !currentByTitleFg.has(tfg)) {
        currentByTitleFg.set(tfg, copy);
      }
      const key = cleanStr(copy.artifactKey || copy.artifact_key);
      if (key) seenKeys.add(key);
      if (savedSet) {
        const rk = resolveArtifactKey(copy);
        copy.saved = Boolean(copy.saved || (rk && savedSet.has(rk)));
      }
      out.push(copy);
    }

    const priors = [];
    for (let j = 0; j < backendList.length; j += 1) {
      const raw = backendList[j];
      if (!raw || typeof raw !== "object") continue;
      const norm = normalizeBackendArtifact(raw, {
        currentSessionId: curSessionId,
        savedKeys: savedSet,
      });
      if (!norm) continue;
      const key = cleanStr(norm.artifactKey || norm.id);
      const fp = artifactMatchFingerprint(norm);
      const tfg = cleanStr(norm.originSessionId) + "|" + cleanStr(norm.filterGroup) + "|" + cleanStr(norm.title).toLowerCase();

      // Match backend current-shift entries onto existing client-extracted entries
      // to attach the canonical backend artifact_key without duplicating.
      if (!norm.fromPriorShift) {
        const matched = (fp && currentByFp.get(fp)) || (tfg && currentByTitleFg.get(tfg)) || null;
        if (matched) {
          if (norm.artifactKey) matched.artifactKey = norm.artifactKey;
          if (norm.projectId && !matched.projectId) matched.projectId = norm.projectId;
          if (norm.shiftNumber != null && matched.shiftNumber == null) matched.shiftNumber = norm.shiftNumber;
          if (norm.saved || (savedSet && norm.artifactKey && savedSet.has(norm.artifactKey))) {
            matched.saved = true;
          }
          if (key) seenKeys.add(key);
          continue;
        }
      }

      if (key && seenKeys.has(key)) continue;
      if (fp && seenFps.has(fp)) continue;
      if (key) seenKeys.add(key);
      if (fp) seenFps.add(fp);
      priors.push(norm);
    }

    // Preserve carried priors from a live shift rotation if not already represented.
    for (let k = 0; k < carriedPriors.length; k += 1) {
      const cp = carriedPriors[k];
      if (!cp || typeof cp !== "object") continue;
      const copy = Object.assign({}, cp, { fromPriorShift: true });
      const key = cleanStr(copy.artifactKey || copy.artifact_key || copy.sourceId || copy.id);
      const fp = artifactMatchFingerprint(copy);
      if (key && seenKeys.has(key)) continue;
      if (fp && seenFps.has(fp)) continue;
      if (key) seenKeys.add(key);
      if (fp) seenFps.add(fp);
      if (savedSet) {
        const rk = resolveArtifactKey(copy);
        copy.saved = Boolean(copy.saved || (rk && savedSet.has(rk)));
      }
      priors.push(copy);
    }

    // Order prior-shift entries newest shift first, then timestamp descending.
    priors.sort(function (a, b) {
      const sa = Number(a.shiftNumber) || 0;
      const sb = Number(b.shiftNumber) || 0;
      if (sa !== sb) return sb - sa;
      const ta = String(a.timestamp || "");
      const tb = String(b.timestamp || "");
      if (ta !== tb) return ta < tb ? 1 : -1;
      return 0;
    });

    return {
      artifacts: out.concat(priors),
      priors: priors,
    };
  }

  function defaultFetchJson(url, opts) {
    const g = (typeof window !== "undefined" && window) ? window : (typeof globalThis !== "undefined" ? globalThis : null);
    const ux = g && g.WolfeDenAsyncUX;
    const init = opts && typeof opts === "object" ? opts : {};
    if (ux && typeof ux.apiFetchJson === "function") {
      return ux.apiFetchJson(url, init);
    }
    const fetchFn = (g && typeof g.fetch === "function") ? g.fetch : (typeof fetch === "function" ? fetch : null);
    if (!fetchFn) {
      return Promise.resolve({ ok: false, status: 0, data: null, error: "Network unavailable" });
    }
    return Promise.resolve().then(function () { return fetchFn(url, init); }).then(function (res) {
      if (!res) return { ok: false, status: 0, data: null, error: "Empty response" };
      if (res.status === 204) return { ok: true, status: 204, data: {}, error: "" };
      return res.text().then(function (txt) {
        let parsed = null;
        const trimmed = String(txt || "").trim();
        if (trimmed) {
          try { parsed = JSON.parse(trimmed); } catch (_) { parsed = null; }
        }
        if (res.ok) {
          return { ok: true, status: res.status, data: parsed || {}, error: "" };
        }
        return {
          ok: false,
          status: res.status,
          data: parsed,
          error: (parsed && (parsed.error || parsed.message)) || ("HTTP " + res.status),
        };
      }, function () {
        return { ok: false, status: res.status || 0, data: null, error: "Failed to read response" };
      });
    }).catch(function (err) {
      return { ok: false, status: 0, data: null, error: (err && err.message) || "Network error" };
    });
  }

  function defaultToast(msg) {
    const text = cleanStr(msg);
    if (!text) return;
    const g = (typeof window !== "undefined" && window) ? window : (typeof globalThis !== "undefined" ? globalThis : null);
    const ux = g && g.WolfeDenAsyncUX;
    if (ux && typeof ux.showAsyncToast === "function") {
      ux.showAsyncToast(text, { kind: "error" });
      return;
    }
    if (typeof console !== "undefined" && typeof console.warn === "function") {
      console.warn("[artifacts-saved-ui] " + text);
    }
  }

  function createSavedArtifactsController(opts) {
    const cfg = opts && typeof opts === "object" ? opts : {};
    const fetchJson = typeof cfg.fetchJson === "function" ? cfg.fetchJson : defaultFetchJson;
    const notifyError = typeof cfg.onError === "function" ? cfg.onError : defaultToast;

    const savedKeys = new Set();
    const savedMeta = new Map();
    const inFlightKeys = new Set();
    const listeners = new Set();
    const backendCurrentBySession = new Map();
    let loaded = false;
    let loadPromise = null;

    function emitChange(info) {
      const payload = Object.assign({
        savedKeys: Array.from(savedKeys).sort(),
        count: savedKeys.size,
      }, info || {});
      listeners.forEach(function (fn) {
        try { fn(payload); } catch (_) {}
      });
    }

    function onSavedChange(fn) {
      if (typeof fn !== "function") return function () {};
      listeners.add(fn);
      return function () { listeners.delete(fn); };
    }

    function getSavedKeys() {
      return Array.from(savedKeys).sort();
    }

    function hasSavedKey(key) {
      const k = cleanStr(key);
      return Boolean(k && savedKeys.has(k));
    }

    function isArtifactSaved(art) {
      if (!art || typeof art !== "object") return false;
      const directKey = cleanStr(art.artifact_key || art.artifactKey);
      if (directKey && savedKeys.has(directKey)) return true;
      const sourceId = cleanStr(art.sourceId);
      if (sourceId && savedKeys.has(sourceId)) return true;
      const id = cleanStr(art.id);
      if (id && savedKeys.has(id)) return true;
      const resolved = resolveArtifactKey(art);
      return Boolean(resolved && savedKeys.has(resolved));
    }

    function syncSavedKeys(nextKeys, opts2) {
      const o2 = opts2 && typeof opts2 === "object" ? opts2 : {};
      const arr = Array.isArray(nextKeys) ? nextKeys : [];
      const preserveInFlight = o2.preserveInFlight !== false;
      const before = Array.from(savedKeys).sort().join("\n");
      const nextSet = new Set();
      for (let i = 0; i < arr.length; i += 1) {
        const k = cleanStr(arr[i]);
        if (k) nextSet.add(k);
      }
      if (preserveInFlight) {
        inFlightKeys.forEach(function (fk) {
          if (savedKeys.has(fk)) nextSet.add(fk);
        });
      }
      savedKeys.clear();
      nextSet.forEach(function (k) { savedKeys.add(k); });
      const after = Array.from(savedKeys).sort().join("\n");
      if (before !== after) {
        emitChange({ source: o2.source || "sync" });
      }
      return getSavedKeys();
    }

    function getSavedRecords(opts2) {
      const o2 = opts2 && typeof opts2 === "object" ? opts2 : {};
      const pid = cleanStr(o2.projectId);
      const list = [];
      savedMeta.forEach(function (rec, key) {
        if (!savedKeys.has(key)) return;
        if (pid && cleanStr(rec.project_id) !== pid) return;
        list.push(Object.assign({}, rec));
      });
      list.sort(function (a, b) {
        const ta = String(a.saved_at || "");
        const tb = String(b.saved_at || "");
        return ta < tb ? 1 : (ta > tb ? -1 : 0);
      });
      return list;
    }

    function loadSavedArtifacts(opts2) {
      const o2 = opts2 && typeof opts2 === "object" ? opts2 : {};
      if (loadPromise && !o2.force) return loadPromise;
      const pid = cleanStr(o2.projectId);
      const url = pid ? ("/api/artifacts/saved?project_id=" + encodeURIComponent(pid)) : "/api/artifacts/saved";
      loadPromise = fetchJson(url, { headers: { Accept: "application/json" } }).then(function (res) {
        loadPromise = null;
        if (!res || !res.ok || !res.data || typeof res.data !== "object") {
          return { ok: false, error: (res && res.error) || "Could not load saved artifacts", savedKeys: getSavedKeys() };
        }
        const data = res.data;
        const rows = Array.isArray(data.saved) ? data.saved : (Array.isArray(data.artifacts) ? data.artifacts : []);
        const nextMeta = new Map();
        const derivedKeys = [];
        for (let i = 0; i < rows.length; i += 1) {
          const r = rows[i];
          if (!r || typeof r !== "object") continue;
          const k = cleanStr(r.artifact_key || r.id);
          if (!k) continue;
          nextMeta.set(k, Object.assign({}, r, { artifact_key: k }));
          derivedKeys.push(k);
        }
        if (!pid) {
          savedMeta.clear();
        }
        nextMeta.forEach(function (v, k) { savedMeta.set(k, v); });
        const keysFromApi = Array.isArray(data.saved_keys) ? data.saved_keys : derivedKeys;
        loaded = true;
        syncSavedKeys(keysFromApi, { source: "load" });
        return { ok: true, saved: getSavedRecords({ projectId: pid }), savedKeys: getSavedKeys() };
      }, function (err) {
        loadPromise = null;
        return { ok: false, error: (err && err.message) || "Could not load saved artifacts", savedKeys: getSavedKeys() };
      });
      return loadPromise;
    }

    function applyStarButtonVisual(btnEl, isSaved, title) {
      if (!btnEl || typeof btnEl !== "object") return;
      if (btnEl.classList && typeof btnEl.classList.toggle === "function") {
        btnEl.classList.toggle("is-saved", Boolean(isSaved));
      }
      if (typeof btnEl.setAttribute === "function") {
        btnEl.setAttribute("aria-pressed", isSaved ? "true" : "false");
        const cleanTitle = cleanStr(title) || "artifact";
        btnEl.setAttribute("aria-label", (isSaved ? "Remove from Favorites: " : "Save to Favorites: ") + cleanTitle);
        btnEl.setAttribute("title", isSaved ? "Remove from Favorites" : "Save to Favorites");
      }
    }

    function toggleSaveArtifact(art, btnEl, opts2) {
      const o2 = opts2 && typeof opts2 === "object" ? opts2 : {};
      if (!art || typeof art !== "object") {
        return Promise.resolve({ ok: false, error: "Missing artifact" });
      }
      const key = cleanStr(o2.artifactKey) || resolveArtifactKey(art);
      if (!isValidArtifactKey(key)) {
        return Promise.resolve({ ok: false, error: "Invalid artifact key" });
      }
      if (inFlightKeys.has(key)) {
        return Promise.resolve({ ok: false, skipped: true, artifact_key: key, saved: isArtifactSaved(art) });
      }

      const prevSaved = isArtifactSaved(art);
      const targetSaved = !prevSaved;
      const prevMeta = savedMeta.has(key) ? Object.assign({}, savedMeta.get(key)) : null;
      const prevArtSaved = art.saved;
      const payload = buildSavePayload(art, Object.assign({}, o2, { artifactKey: key }));

      inFlightKeys.add(key);
      // Optimistic update synchronized immediately across both views.
      if (targetSaved) {
        savedKeys.add(key);
        savedMeta.set(key, Object.assign({}, payload, { saved_at: new Date().toISOString() }));
      } else {
        savedKeys.delete(key);
        savedMeta.delete(key);
      }
      art.saved = targetSaved;
      art.artifactKey = key;
      applyStarButtonVisual(btnEl, targetSaved, payload.title);
      emitChange({ source: "optimistic", artifactKey: key, saved: targetSaved });

      function rollback(errMsg) {
        if (prevSaved) {
          savedKeys.add(key);
          if (prevMeta) savedMeta.set(key, prevMeta);
        } else {
          savedKeys.delete(key);
          savedMeta.delete(key);
        }
        art.saved = prevArtSaved;
        applyStarButtonVisual(btnEl, prevSaved, payload.title);
        emitChange({ source: "rollback", artifactKey: key, saved: prevSaved });
        if (errMsg) notifyError(errMsg);
      }

      const reqPromise = targetSaved
        ? fetchJson("/api/artifacts/saved", {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify(payload),
        })
        : fetchJson("/api/artifacts/saved/" + encodeURIComponent(key), {
          method: "DELETE",
          headers: { Accept: "application/json" },
        });

      return reqPromise.then(function (res) {
        inFlightKeys.delete(key);
        if (!res || !res.ok || (res.data && res.data.ok === false)) {
          const msg = (res && res.error) || (targetSaved ? "Could not save artifact" : "Could not remove saved artifact");
          rollback(msg);
          return {
            ok: false,
            saved: prevSaved,
            rolledBack: true,
            status: (res && res.status) || 0,
            error: msg,
            artifact_key: key,
          };
        }
        const data = res.data && typeof res.data === "object" ? res.data : {};
        if (targetSaved && data.artifact && typeof data.artifact === "object") {
          savedMeta.set(key, Object.assign({}, data.artifact, { artifact_key: key }));
        } else if (!targetSaved) {
          savedMeta.delete(key);
        }
        if (Array.isArray(data.saved_keys)) {
          syncSavedKeys(data.saved_keys, { source: "toggle", preserveInFlight: true });
        }
        emitChange({ source: "confirmed", artifactKey: key, saved: targetSaved });
        return { ok: true, saved: targetSaved, artifact_key: key, data: data };
      }, function (err) {
        inFlightKeys.delete(key);
        const msg = (err && err.message) || "Network error updating saved artifact";
        rollback(msg);
        return { ok: false, saved: prevSaved, rolledBack: true, status: 0, error: msg, artifact_key: key };
      });
    }

    function enrichArtifacts(list, ctx) {
      const items = Array.isArray(list) ? list : [];
      const c = ctx && typeof ctx === "object" ? ctx : {};
      const sid = cleanStr(c.sessionId);
      const pid = cleanStr(c.projectId);
      const backendForSid = sid ? (backendCurrentBySession.get(sid) || []) : [];

      const merged = backendForSid.length
        ? mergeLineageArtifacts(items, backendForSid, { currentSessionId: sid, savedKeys: savedKeys }).artifacts
        : items.map(function (it) { return it && typeof it === "object" ? Object.assign({}, it) : it; });

      for (let i = 0; i < merged.length; i += 1) {
        const it = merged[i];
        if (!it || typeof it !== "object") continue;
        if (!it.projectId && pid) it.projectId = pid;
        if (!it.originSessionId && sid) it.originSessionId = sid;
        if (!it.artifactKey) {
          const rk = resolveArtifactKey(it);
          if (rk) it.artifactKey = rk;
        }
        it.saved = isArtifactSaved(it);
      }
      return merged;
    }

    function filterArtifacts(list, filterKey) {
      const items = Array.isArray(list) ? list : [];
      const f = cleanStr(filterKey || "all").toLowerCase();
      if (f === "saved") {
        return items.filter(function (it) { return isArtifactSaved(it); });
      }
      if (f === "all" || !f) return items.slice();
      const validGroups = { html: true, code: true, docs: true, cards: true, images: true };
      if (!Object.prototype.hasOwnProperty.call(validGroups, f)) return items.slice();
      return items.filter(function (it) { return it && it.filterGroup === f; });
    }

    function hydrateLineage(ctx) {
      const c = ctx && typeof ctx === "object" ? ctx : {};
      const cleanId = typeof c.cleanId === "function" ? c.cleanId : cleanStr;
      const st = c.state && typeof c.state === "object" ? c.state : {};
      const targetSessionId = cleanId(c.targetSessionId || st.activeId || (c.meta && c.meta.id));
      if (!targetSessionId) return Promise.resolve([]);
      const reqSeq = c.reqSeq != null ? c.reqSeq : st.panelHydrateSeq;
      const refreshFn = typeof c.refresh === "function" ? c.refresh : function () {};

      const isStale = function () {
        if (c.reqSeq != null && st.panelHydrateSeq !== reqSeq) return true;
        if (st.activeId && cleanId(st.activeId) !== targetSessionId) return true;
        return false;
      };

      const carrySid = cleanId(st.panelRotationCarrySessionId);
      const carriedPriors = (carrySid && carrySid === targetSessionId && Array.isArray(st.panelPriorShiftArtifacts))
        ? st.panelPriorShiftArtifacts.slice()
        : [];

      const url = "/api/sessions/" + encodeURIComponent(targetSessionId) + "/artifacts?include_prior=1";
      return fetchJson(url, { headers: { Accept: "application/json" } }).then(function (res) {
        if (isStale()) return [];
        if (!res || !res.ok || !res.data || typeof res.data !== "object" || res.data.ok === false) {
          if (carriedPriors.length) {
            st.panelPriorShiftArtifacts = carriedPriors;
            refreshFn(true);
            return carriedPriors;
          }
          return [];
        }
        const data = res.data;
        if (Array.isArray(data.saved_keys)) {
          loaded = true;
          syncSavedKeys(data.saved_keys, { source: "lineage", preserveInFlight: true });
        }
        const rawArtifacts = Array.isArray(data.artifacts) ? data.artifacts : [];
        const currentBackend = [];
        const priorBackend = [];
        for (let i = 0; i < rawArtifacts.length; i += 1) {
          const ra = rawArtifacts[i];
          if (!ra || typeof ra !== "object") continue;
          const rsid = cleanId(ra.session_id);
          if (rsid && rsid === targetSessionId) {
            currentBackend.push(ra);
          } else {
            priorBackend.push(ra);
          }
        }
        backendCurrentBySession.set(targetSessionId, currentBackend);

        if (typeof c.recordAliases === "function" && Array.isArray(data.lineage)) {
          const lineageIds = data.lineage
            .map(function (s) { return s && s.session_id ? cleanId(s.session_id) : ""; })
            .filter(Boolean);
          const lKey = typeof c.getLineageKey === "function" ? c.getLineageKey(c.meta) : "";
          if (lKey && lineageIds.length) {
            try { c.recordAliases(lineageIds, lKey); } catch (_) {}
          }
        }

        const merged = mergeLineageArtifacts([], priorBackend, {
          currentSessionId: targetSessionId,
          carriedPriors: carriedPriors,
          savedKeys: savedKeys,
        });
        st.panelPriorShiftArtifacts = merged.priors;
        st.panelRotationCarrySessionId = "";

        const activeKey = typeof c.getLineageKey === "function" ? c.getLineageKey(c.meta) : "";
        if (activeKey && typeof c.getPersisted === "function" && typeof c.restorePersisted === "function" && c.getPersisted(activeKey)) {
          c.restorePersisted(activeKey, { openIfSaved: true });
        } else {
          refreshFn(true);
        }
        return merged.priors;
      }, function () {
        if (isStale()) return [];
        if (carriedPriors.length) {
          st.panelPriorShiftArtifacts = carriedPriors;
          refreshFn(true);
          return carriedPriors;
        }
        return [];
      });
    }

    function syncFavoritesPillCount(containerEl, listOrCount) {
      if (!containerEl || typeof containerEl.querySelector !== "function") return 0;
      const count = typeof listOrCount === "number"
        ? Math.max(0, Math.floor(listOrCount))
        : filterArtifacts(listOrCount, "saved").length;
      const countEl = containerEl.querySelector("#artifactFavoritesCount, .artifact-saved-count");
      if (countEl) countEl.textContent = "(" + count + ")";
      const pillEl = containerEl.querySelector('[data-artifact-filter="saved"]');
      if (pillEl && typeof pillEl.setAttribute === "function") {
        pillEl.setAttribute("aria-label", "Favorites (" + count + ")");
      }
      return count;
    }

    function renderStarButtonHtml(art, opts2) {
      const o2 = opts2 && typeof opts2 === "object" ? opts2 : {};
      const key = cleanStr(o2.artifactKey) || resolveArtifactKey(art);
      const saved = isArtifactSaved(art);
      const title = cleanStr((art && (art.title || art.file_name || art.filename)) || "artifact");
      const ctx = cleanStr(o2.context);
      const ctxCls = ctx === "sidebar-chip"
        ? " artifact-chip-star"
        : (ctx === "sidebar" ? " artifact-stage-star"
          : (ctx === "inbox-row" ? " inbox-card-star"
            : (ctx === "inbox-viewer" ? " inbox-viewer-star" : "")));
      const showLabel = Boolean(o2.showLabel);
      const labelHtml = showLabel ? ('<span>' + esc(saved ? "Favorited" : "Favorite") + "</span>") : "";
      return (
        '<button type="button" class="artifact-star-btn' + (saved ? " is-saved" : "") + ctxCls + '"' +
          ' data-artifact-action="toggle-save"' +
          ' data-artifact-star-key="' + esc(key) + '"' +
          ' aria-pressed="' + (saved ? "true" : "false") + '"' +
          ' aria-label="' + esc((saved ? "Remove from Favorites: " : "Save to Favorites: ") + title) + '"' +
          ' title="' + esc(saved ? "Remove from Favorites" : "Save to Favorites") + '">' +
          STAR_SVG +
          labelHtml +
        "</button>"
      );
    }

    return {
      isValidArtifactKey: isValidArtifactKey,
      resolveArtifactKey: resolveArtifactKey,
      buildSavePayload: buildSavePayload,
      normalizeBackendArtifact: normalizeBackendArtifact,
      mergeLineageArtifacts: mergeLineageArtifacts,
      getSavedKeys: getSavedKeys,
      hasSavedKey: hasSavedKey,
      isArtifactSaved: isArtifactSaved,
      isLoaded: function () { return loaded; },
      syncSavedKeys: syncSavedKeys,
      syncFavoritesPillCount: syncFavoritesPillCount,
      getSavedRecords: getSavedRecords,
      onSavedChange: onSavedChange,
      loadSavedArtifacts: loadSavedArtifacts,
      toggleSaveArtifact: toggleSaveArtifact,
      applyStarButtonVisual: applyStarButtonVisual,
      enrichArtifacts: enrichArtifacts,
      filterArtifacts: filterArtifacts,
      hydrateLineage: hydrateLineage,
      renderStarButtonHtml: renderStarButtonHtml,
      esc: esc,
    };
  }

  const defaultController = createSavedArtifactsController();

  return Object.assign({
    ARTIFACT_KEY_RE: ARTIFACT_KEY_RE,
    esc: esc,
    isValidArtifactKey: isValidArtifactKey,
    resolveArtifactKey: resolveArtifactKey,
    buildSavePayload: buildSavePayload,
    normalizeSavedType: normalizeSavedType,
    normalizeBackendArtifact: normalizeBackendArtifact,
    mergeLineageArtifacts: mergeLineageArtifacts,
    createSavedArtifactsController: createSavedArtifactsController,
  }, defaultController);
});
