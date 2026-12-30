/* WolfeDen Alpha Self-Generated PFPs — Settings & Live Avatar Rendering (wp-l4a.4)
 *
 * Dual-runtime UMD:
 *   - Browser: window.WolfeDenAlphaSelfPfp
 *   - Node.js: module.exports
 *
 * Backed by packages/wolfeden/avatar_routes.py (wp-l4a.3):
 *   - GET   /api/alphas/avatar-config
 *   - PATCH /api/alphas/avatar-config         ({ alpha_auto_pfp_enabled?, style_words? })
 *   - GET   /api/alphas/<handle>/avatar       (image/webp or 404)
 *   - GET   /api/alphas/<handle>/avatar?meta=1 ({ ok, handle, meta })
 *   - POST  /api/alphas/<handle>/avatar/regenerate
 *   - POST  /api/alphas/avatars/regenerate-all ({ max_batch, force })
 *
 * Coexists cleanly with js/emoji-pfp-picker.js (wp-06a.23/.46):
 *   - When alpha_auto_pfp_enabled is OFF (default), Emoji PFPs / initials stay untouched.
 *   - When ON and a generated WebP exists, overlays a circular <img class="aspfp-img">
 *     with onerror fallback so broken images never appear and Emoji PFPs restore cleanly.
 *   - Accessible hover/focus popover shows an enlarged portrait beside each Alpha's
 *     role/persona description (never the image-generation prompt) via textContent
 *     (zero XSS), clamped inside the viewport on desktop, tablet, and phone (wp-l4a.12).
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenAlphaSelfPfp = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const MOUNT_ID = "sec-alpha-self-pfp";
  const TOOLTIP_ID = "aspfpTooltip";
  const USER_HANDLE = "human";
  const MAX_STYLE_WORDS = 3;
  const MAX_STYLE_WORD_CHARS = 32;
  const MAX_USER_UPLOAD_BYTES = 5 * 1024 * 1024;
  const MAX_USER_PROMPT_CHARS = 750;
  const ROLE_DESC_MAX_CHARS = 240;
  const TOOLTIP_IMG_PX = 104;
  const TOOLTIP_VIEWPORT_PAD = 8;
  const PROVIDER_NANO_BANANA = "antigravity_nano_banana";
  const PROVIDER_LOCAL_COMFYUI = "local_comfyui";
  const DEFAULT_COMFYUI_URL = "http://127.0.0.1:8188";
  const MAX_COMFYUI_WORKFLOW_BYTES = 512 * 1024;
  const STYLE_SWEEP_DEBOUNCE_MS = 2000;
  const ALLOWED_USER_MIMES = new Set(["image/png", "image/jpeg", "image/jpg", "image/webp"]);
  const HANDLE_RE = /^[a-z0-9][a-z0-9_-]{0,31}$/;
  const HTML_TAG_RE = /<[^>]*>/g;
  const STYLE_UNSAFE_RE = /[^a-z0-9 _-]+/g;
  const WS_RE = /\s+/g;

  const USER_AVATAR_SELECTOR = ".epfp-user-avatar, .td-user-avatar";

  const AVATAR_SELECTOR = [
    ".epfp-avatar[data-epfp-handle]",
    ".td-roster-row[data-roster-session] .td-avatar-monogram",
    ".session-item[data-id] .td-avatar-wrap .td-avatar-monogram",
    ".council-avatar[data-alpha-handle]",
    ".bbg-burst-avatar[data-alpha-handle]",
    ".council-avatar",
    ".bbg-burst-avatar",
  ].join(", ");

  let _cfg = { doc: null, win: null, getState: null, fetchImpl: null, styleSweepDebounceMs: STYLE_SWEEP_DEBOUNCE_MS };
  let _config = {
    alpha_auto_pfp_enabled: false,
    style_words: [],
    max_concurrent: 2,
    min_interval_sec: 15,
    size: 512,
    image_provider: PROVIDER_NANO_BANANA,
    comfyui_url: DEFAULT_COMFYUI_URL,
    comfyui_workflow_json: "",
    comfyui_workflow_path: "",
    comfyui_prompt_node: "",
    comfyui_fallback_to_nano_banana: false,
    alpha_custom_prompts: {},
    stale_style_handles: [],
    stale_style_count: 0,
  };
  let _configLoaded = false;
  let _alphas = [];
  let _metaCache = new Map();     // handle -> { status: "ready"|"missing"|"error", meta: object|null, bust: number }
  let _metaInFlight = new Map();  // handle -> Promise
  let _imgFailed = new Set();     // handle -> failed image load fallback guard
  let _regenBusy = new Set();     // handle -> currently regenerating
  let _regenAllBusy = false;
  let _sweepCancelled = false;
  let _sweepDone = 0;
  let _sweepTotal = 0;
  let _sweepLabel = "";
  let _styleSweepTimer = null;
  let _styleUpdatedNeedsSweep = false;
  let _includeHumanInSweep = false;
  let _patchBusy = false;
  let _mountEl = null;
  let _tooltipEl = null;
  let _tooltipTarget = null;
  let _observer = null;
  let _refreshQueued = false;
  let _listenersBound = false;
  let _booted = false;
  let _statusMsg = "";
  let _statusKind = "";
  let _chipMsg = "";
  let _chipKind = "";
  let _userMeta = null;           // { status: "ready"|"missing"|"error", meta: object|null, bust: number }
  let _userMetaInFlight = null;   // Promise | null
  let _userImgFailed = false;
  let _userBusy = false;
  let _userStatusMsg = "";
  let _userStatusKind = "";
  let _userPromptDraft = "";
  let _comfyStatusMsg = "";
  let _comfyStatusKind = "";
  let _comfyUrlDraft = "";
  let _comfyWorkflowDraft = "";
  let _comfyPromptNodeDraft = "";
  let _selectedAlphaPromptHandle = "";
  let _alphaPromptDrafts = {};
  let _alphaPromptStatusMsg = "";
  let _alphaPromptStatusKind = "";

  // ---------------------------------------------------------------------------
  // Environment & pure helpers
  // ---------------------------------------------------------------------------

  function docOf() {
    if (_cfg.doc) return _cfg.doc;
    return (typeof document !== "undefined" && document) ? document : null;
  }

  function winOf() {
    if (_cfg.win) return _cfg.win;
    return (typeof window !== "undefined" && window) ? window : root;
  }

  function fetchOf() {
    if (typeof _cfg.fetchImpl === "function") return _cfg.fetchImpl;
    const w = winOf();
    if (w && typeof w.fetch === "function") return w.fetch.bind(w);
    if (typeof fetch === "function") return fetch;
    return null;
  }

  function stateOf() {
    if (typeof _cfg.getState === "function") {
      try { return _cfg.getState() || null; } catch (_) { return null; }
    }
    return null;
  }

  function esc(val) {
    return String(val === null || val === undefined ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normalizeHandle(raw) {
    if (raw === null || raw === undefined) return "";
    const slug = String(raw).trim().toLowerCase().replace(/^@+/, "");
    return HANDLE_RE.test(slug) ? slug : "";
  }

  function stripControlChars(str) {
    let out = "";
    for (let i = 0; i < str.length; i += 1) {
      const code = str.charCodeAt(i);
      out += (code < 0x20 || (code >= 0x7f && code <= 0x9f)) ? " " : str.charAt(i);
    }
    return out;
  }

  /**
   * Mirror avatar_pipeline.sanitize_style_words for client-side normalization.
   */
  function sanitizeStyleWord(raw) {
    if (raw === null || raw === undefined) return "";
    let text = String(raw);
    text = text.replace(HTML_TAG_RE, " ");
    text = stripControlChars(text);
    text = text.toLowerCase().replace(STYLE_UNSAFE_RE, " ");
    text = text.replace(WS_RE, " ").replace(/^[ _-]+|[ _-]+$/g, "");
    if (!text) return "";
    text = text.slice(0, MAX_STYLE_WORD_CHARS).replace(/^[ _-]+|[ _-]+$/g, "");
    return text;
  }

  function sanitizeStyleWords(raw) {
    if (raw === null || raw === undefined) return [];
    let candidates = [];
    if (typeof raw === "string") candidates = raw.split(",");
    else if (Array.isArray(raw)) candidates = raw;
    else return [];

    const out = [];
    const seen = new Set();
    for (let i = 0; i < candidates.length; i += 1) {
      const word = sanitizeStyleWord(candidates[i]);
      if (!word || seen.has(word)) continue;
      seen.add(word);
      out.push(word);
      if (out.length >= MAX_STYLE_WORDS) break;
    }
    return out;
  }

  /**
   * Validate candidate word(s) to append against current chips, matching
   * avatar_routes._validate_style_override (reject >3 rather than truncating).
   */
  function mergeStyleInput(existingWords, rawInput) {
    const base = sanitizeStyleWords(existingWords);
    const seen = new Set(base);
    const parts = String(rawInput === null || rawInput === undefined ? "" : rawInput).split(",");
    const added = [];
    const errors = [];

    for (let i = 0; i < parts.length; i += 1) {
      const rawPart = parts[i].trim();
      if (!rawPart) continue;
      const word = sanitizeStyleWord(rawPart);
      if (!word) {
        errors.push("Use letters, numbers, spaces, or hyphens for style words.");
        continue;
      }
      if (seen.has(word)) {
        errors.push('"' + word + '" is already added.');
        continue;
      }
      if (base.length + added.length >= MAX_STYLE_WORDS) {
        errors.push("Up to " + MAX_STYLE_WORDS + " aesthetic words allowed.");
        break;
      }
      seen.add(word);
      added.push(word);
    }

    return {
      words: base.concat(added),
      added: added,
      error: errors[0] || "",
    };
  }

  function getAvatarUrl(handle, bust) {
    const slug = normalizeHandle(handle);
    if (!slug) return "";
    const base = "/api/alphas/" + encodeURIComponent(slug) + "/avatar";
    return bust ? (base + "?v=" + encodeURIComponent(String(bust))) : base;
  }

  function getConfig() {
    return {
      alpha_auto_pfp_enabled: Boolean(_config.alpha_auto_pfp_enabled),
      style_words: _config.style_words.slice(),
      max_concurrent: _config.max_concurrent,
      min_interval_sec: _config.min_interval_sec,
      size: _config.size,
      image_provider: _config.image_provider || PROVIDER_NANO_BANANA,
      comfyui_url: _config.comfyui_url || DEFAULT_COMFYUI_URL,
      comfyui_workflow_json: _config.comfyui_workflow_json || "",
      comfyui_workflow_path: _config.comfyui_workflow_path || "",
      comfyui_prompt_node: _config.comfyui_prompt_node || "",
      comfyui_fallback_to_nano_banana: Boolean(_config.comfyui_fallback_to_nano_banana),
      alpha_custom_prompts: Object.assign({}, _config.alpha_custom_prompts || {}),
      stale_style_handles: Array.isArray(_config.stale_style_handles) ? _config.stale_style_handles.slice() : [],
      stale_style_count: typeof _config.stale_style_count === "number" ? _config.stale_style_count : 0,
    };
  }

  function sanitizeUserPrompt(raw) {
    if (raw === null || raw === undefined) return "";
    let text = String(raw).replace(HTML_TAG_RE, " ");
    text = stripControlChars(text).replace(WS_RE, " ").trim();
    return text.slice(0, MAX_USER_PROMPT_CHARS).trim();
  }

  function setComfyStatus(msg, kind) {
    _comfyStatusMsg = String(msg || "");
    _comfyStatusKind = String(kind || "");
  }

  function setAlphaPromptStatus(msg, kind) {
    _alphaPromptStatusMsg = String(msg || "");
    _alphaPromptStatusKind = String(kind || "");
  }

  function styleWordsEqual(a, b) {
    const la = sanitizeStyleWords(a);
    const lb = sanitizeStyleWords(b);
    if (la.length !== lb.length) return false;
    for (let i = 0; i < la.length; i += 1) {
      if (la[i] !== lb[i]) return false;
    }
    return true;
  }

  function isHumanAvatarAiGenerated() {
    if (!_userMeta || _userMeta.status !== "ready" || !_userMeta.meta) return false;
    return String(_userMeta.meta.source || "").trim().toLowerCase() !== "upload";
  }

  function hasAnyReadyAlpha() {
    let found = false;
    _metaCache.forEach(function (entry) {
      if (entry && entry.status === "ready") found = true;
    });
    return found;
  }

  function clearStyleSweepTimer() {
    if (_styleSweepTimer !== null) {
      clearTimeout(_styleSweepTimer);
      _styleSweepTimer = null;
    }
  }

  function scheduleStyleSweep(newStyleWords) {
    clearStyleSweepTimer();
    const delay = (typeof _cfg.styleSweepDebounceMs === "number" && _cfg.styleSweepDebounceMs >= 0)
      ? _cfg.styleSweepDebounceMs
      : STYLE_SWEEP_DEBOUNCE_MS;
    const words = sanitizeStyleWords(newStyleWords);
    setStatus("Style words saved — refreshing portraits shortly…", "");
    renderSettingsCard();
    _styleSweepTimer = setTimeout(function () {
      _styleSweepTimer = null;
      if (!_config.alpha_auto_pfp_enabled) return;
      _styleUpdatedNeedsSweep = false;
      regenerateAll({
        max_batch: _config.max_concurrent || 2,
        force: true,
        only_stale_style: true,
        style_words: words,
        include_human: Boolean(_includeHumanInSweep && isHumanAvatarAiGenerated()),
      });
    }, delay);
  }

  function getAlphasList(explicitList) {
    if (Array.isArray(explicitList) && explicitList.length) return explicitList;
    const st = stateOf();
    if (st && Array.isArray(st.alphas) && st.alphas.length) return st.alphas;
    return _alphas;
  }

  function findAlphaRecord(handle) {
    const slug = normalizeHandle(handle);
    if (!slug) return null;
    const list = getAlphasList();
    for (let i = 0; i < list.length; i += 1) {
      const rec = list[i];
      if (rec && normalizeHandle(rec.handle) === slug) return rec;
    }
    return null;
  }

  function alphaDisplayName(rec, fallbackHandle) {
    if (rec && rec.name && String(rec.name).trim()) return String(rec.name).trim();
    const slug = normalizeHandle((rec && rec.handle) || fallbackHandle);
    if (!slug) return "Alpha";
    return slug.charAt(0).toUpperCase() + slug.slice(1);
  }

  function alphaFallbackText(rec, handle) {
    if (rec) {
      const emoji = String(rec.emoji || rec.avatar_emoji || "").trim();
      if (emoji) return emoji;
    }
    const name = alphaDisplayName(rec, handle);
    return name.charAt(0).toUpperCase() || "A";
  }

  /**
   * Collapse a role/persona string into a crisp popover summary: strip markdown
   * heading markers and wrapping quotes, collapse whitespace, and cap at the last
   * word boundary with an ellipsis. Image-generation prompts (meta.prompt /
   * avatar_prompt) must NEVER be passed here — see getSelfDescription (wp-l4a.12).
   */
  function summarizeRoleText(raw, maxChars) {
    if (typeof raw !== "string") return "";
    const limit = (typeof maxChars === "number" && maxChars > 0) ? maxChars : ROLE_DESC_MAX_CHARS;
    let text = raw.replace(/^[ \t]*#{1,6}[ \t]*/gm, "");
    text = text.replace(WS_RE, " ").trim();
    text = text.replace(/^["'“”‘’]+|["'“”‘’]+$/g, "").trim();
    if (!text) return "";
    if (text.length <= limit) return text;
    let cut = text.slice(0, limit);
    const sp = cut.lastIndexOf(" ");
    if (sp > Math.floor(limit * 0.6)) cut = cut.slice(0, sp);
    return cut.replace(/[\s,;:.!]+$/, "") + "…";
  }

  function deriveFallbackDescription(rec) {
    if (!rec || typeof rec !== "object") return "";
    const bits = [];
    if (rec.role || rec.tier) bits.push(String(rec.role || rec.tier).trim());
    if (rec.pronouns || rec.gender) bits.push(String(rec.pronouns || rec.gender).trim());
    if (rec.pack_affinity || rec.pack_id || rec.pack) bits.push("pack: " + String(rec.pack_affinity || rec.pack_id || rec.pack).trim());
    const traits = Array.isArray(rec.traits) ? rec.traits : (typeof rec.traits === "string" && rec.traits.trim() ? [rec.traits.trim()] : []);
    if (traits.length) bits.push("traits: " + traits.slice(0, 4).join(", "));
    else if (typeof rec.personality === "string" && rec.personality.trim()) bits.push(rec.personality.trim());
    return bits.filter(Boolean).join(" · ");
  }

  /**
   * Description shown beside each Alpha's portrait (popover, title, gallery): the
   * agent's ROLE / PERSONA text — never the image-generation prompt
   * (meta.prompt / avatar_prompt), which belongs to the portrait pipeline only
   * (wp-l4a.12).
   */
  function getSelfDescription(handle) {
    const slug = normalizeHandle(handle);
    if (!slug) return "";
    const rec = findAlphaRecord(slug);
    const persona = summarizeRoleText(rec && rec.persona_prompt);
    if (persona) return persona;
    const rich = summarizeRoleText(rec && (rec.role_description || rec.description || rec.bio || rec.role));
    if (rich) return rich;
    const derived = deriveFallbackDescription(rec);
    if (derived) return derived;
    return "WolfePack Alpha";
  }

  function hasAvailableAvatar(handle) {
    const slug = normalizeHandle(handle);
    if (!slug || _imgFailed.has(slug)) return false;
    const entry = _metaCache.get(slug);
    if (entry && entry.status === "ready") return true;
    const rec = findAlphaRecord(slug);
    if (rec && typeof rec.avatar_url === "string" && rec.avatar_url.trim()) return true;
    return false;
  }

  function resolveAvatarSrc(handle) {
    const slug = normalizeHandle(handle);
    if (!slug) return "";
    const entry = _metaCache.get(slug);
    if (entry && entry.status === "ready") return getAvatarUrl(slug, entry.bust);
    const rec = findAlphaRecord(slug);
    if (rec && typeof rec.avatar_url === "string" && rec.avatar_url.trim()) {
      return rec.avatar_url.trim();
    }
    return "";
  }

  /** Popover-safe image srcs only: http(s) or root-relative. Never javascript:, data:, blob:. */
  function isSafeAvatarSrc(raw) {
    const s = String(raw === null || raw === undefined ? "" : raw).trim();
    if (!s) return false;
    if (/^https?:\/\//i.test(s)) return true;
    return s.charAt(0) === "/" && s.charAt(1) !== "/";
  }

  function tooltipFallbackGlyph(rec, handle) {
    if (rec) {
      const emoji = String(rec.emoji || rec.avatar_emoji || "").trim();
      if (emoji) return emoji;
    }
    const name = alphaDisplayName(rec, handle);
    const words = String(name).trim().split(/\s+/).filter(Boolean);
    if (words.length >= 2) return (words[0].charAt(0) + words[1].charAt(0)).toUpperCase();
    return name.charAt(0).toUpperCase() || "A";
  }

  function resolveTooltipImageSrc(target, handle) {
    let src = "";
    if (handle && hasAvailableAvatar(handle)) src = resolveAvatarSrc(handle);
    if (!src && target && typeof target.querySelector === "function") {
      const img = target.querySelector("img");
      if (img && typeof img.getAttribute === "function") src = img.getAttribute("src") || "";
    }
    return isSafeAvatarSrc(src) ? String(src).trim() : "";
  }

  function tooltipBadgeText(rec, desc) {
    if (!rec) return "";
    const badge = String(rec.role || rec.tier || "").trim();
    if (!badge) return "";
    if (desc && String(desc).toLowerCase().indexOf(badge.toLowerCase()) !== -1) return "";
    return badge;
  }

  function renderAvatarTooltipHtml(handle, description) {
    const slug = normalizeHandle(handle);
    const rec = findAlphaRecord(slug);
    const name = alphaDisplayName(rec, slug);
    const desc = description !== undefined ? String(description) : getSelfDescription(slug);
    const imgSrc = resolveTooltipImageSrc(null, slug);
    const glyph = tooltipFallbackGlyph(rec, slug);
    const media = imgSrc
      ? '<img class="aspfp-tooltip-img" src="' + esc(imgSrc) + '" alt="' + esc(name + " portrait") + '"' +
        ' width="' + TOOLTIP_IMG_PX + '" height="' + TOOLTIP_IMG_PX + '" loading="eager" decoding="async"' +
        ' onerror="this.style.display=\'none\';if(this.nextElementSibling)this.nextElementSibling.style.display=\'flex\';">' +
        '<span class="aspfp-tooltip-fallback" style="display:none">' + esc(glyph) + "</span>"
      : '<span class="aspfp-tooltip-fallback">' + esc(glyph) + "</span>";
    const badge = tooltipBadgeText(rec, desc);
    return (
      '<div class="aspfp-tooltip-media">' + media + "</div>" +
      '<div class="aspfp-tooltip-content">' +
      '<div class="aspfp-tooltip-head">' + esc(name) +
      (slug ? '<span class="aspfp-tooltip-handle">@' + esc(slug) + "</span>" : "") +
      "</div>" +
      (badge ? '<div class="aspfp-tooltip-badge">' + esc(badge) + "</div>" : "") +
      '<div class="aspfp-tooltip-body">' + esc(desc) + "</div>" +
      "</div>"
    );
  }

  // ---------------------------------------------------------------------------
  // API calls (100% aligned with packages/wolfeden/avatar_routes.py)
  // ---------------------------------------------------------------------------

  function readJsonSafe(resp) {
    if (!resp || typeof resp.json !== "function") return Promise.resolve({});
    return resp.json().catch(function () { return {}; });
  }

  function applyConfigObject(raw) {
    const src = (raw && typeof raw === "object") ? raw : {};
    if (typeof src.alpha_auto_pfp_enabled === "boolean") {
      _config.alpha_auto_pfp_enabled = src.alpha_auto_pfp_enabled;
    }
    if (Array.isArray(src.style_words)) {
      _config.style_words = sanitizeStyleWords(src.style_words);
    } else if (typeof src.style_words === "string") {
      _config.style_words = sanitizeStyleWords(src.style_words);
    }
    if (typeof src.max_concurrent === "number" && !isNaN(src.max_concurrent)) {
      _config.max_concurrent = src.max_concurrent;
    }
    if (typeof src.min_interval_sec === "number" && !isNaN(src.min_interval_sec)) {
      _config.min_interval_sec = src.min_interval_sec;
    }
    if (typeof src.size === "number" && !isNaN(src.size)) {
      _config.size = src.size;
    }
    if (src.image_provider === PROVIDER_NANO_BANANA || src.image_provider === PROVIDER_LOCAL_COMFYUI) {
      _config.image_provider = src.image_provider;
    }
    if (typeof src.comfyui_url === "string" && src.comfyui_url.trim()) {
      _config.comfyui_url = src.comfyui_url.trim();
      _comfyUrlDraft = _config.comfyui_url;
    }
    if (typeof src.comfyui_workflow_json === "string") {
      _config.comfyui_workflow_json = src.comfyui_workflow_json;
      _comfyWorkflowDraft = src.comfyui_workflow_json;
    }
    if (typeof src.comfyui_workflow_path === "string") {
      _config.comfyui_workflow_path = src.comfyui_workflow_path;
    }
    if (typeof src.comfyui_prompt_node === "string") {
      _config.comfyui_prompt_node = src.comfyui_prompt_node;
      _comfyPromptNodeDraft = src.comfyui_prompt_node;
    }
    if (typeof src.comfyui_fallback_to_nano_banana === "boolean") {
      _config.comfyui_fallback_to_nano_banana = src.comfyui_fallback_to_nano_banana;
    }
    if (src.alpha_custom_prompts && typeof src.alpha_custom_prompts === "object" && !Array.isArray(src.alpha_custom_prompts)) {
      const cleaned = {};
      Object.keys(src.alpha_custom_prompts).forEach(function (k) {
        const slug = normalizeHandle(k);
        const val = sanitizeUserPrompt(src.alpha_custom_prompts[k]);
        if (slug && val) cleaned[slug] = val;
      });
      _config.alpha_custom_prompts = cleaned;
    }
    if (Array.isArray(src.stale_style_handles)) {
      _config.stale_style_handles = src.stale_style_handles
        .map(normalizeHandle)
        .filter(Boolean);
    }
    if (Array.isArray(src.available_handles)) {
      _config.available_handles = src.available_handles
        .map(normalizeHandle)
        .filter(Boolean);
    } else if (Object.prototype.hasOwnProperty.call(src, "available_handles")) {
      _config.available_handles = [];
    }
    if (typeof src.stale_style_count === "number" && !isNaN(src.stale_style_count)) {
      _config.stale_style_count = src.stale_style_count;
    } else if (Array.isArray(src.stale_style_handles)) {
      _config.stale_style_count = _config.stale_style_handles.length;
    }
    _configLoaded = true;
  }

  function loadConfig() {
    const f = fetchOf();
    if (!f) return Promise.resolve({ ok: false, error: "fetch unavailable" });
    return Promise.resolve(f("/api/alphas/avatar-config", { method: "GET" }))
      .then(function (resp) {
        return readJsonSafe(resp).then(function (data) {
          if (resp && resp.ok && data && data.ok !== false && data.config) {
            applyConfigObject(data.config);
            renderSettingsCard();
            if (_config.alpha_auto_pfp_enabled) {
              prefetchVisibleAlphaMeta();
            }
            applyLiveAvatars();
            return { ok: true, config: getConfig() };
          }
          return { ok: false, error: (data && data.error) || "Could not load avatar config" };
        });
      })
      .catch(function (err) {
        return { ok: false, error: (err && err.message) || "Network error loading avatar config" };
      });
  }

  function patchConfig(patch) {
    const f = fetchOf();
    if (!f) return Promise.resolve({ ok: false, error: "fetch unavailable" });
    const body = {};
    if (patch && typeof patch.alpha_auto_pfp_enabled === "boolean") {
      body.alpha_auto_pfp_enabled = patch.alpha_auto_pfp_enabled;
    }
    if (patch && Object.prototype.hasOwnProperty.call(patch, "style_words")) {
      body.style_words = sanitizeStyleWords(patch.style_words);
    }
    if (patch && Object.prototype.hasOwnProperty.call(patch, "image_provider")) {
      body.image_provider = String(patch.image_provider || "").trim().toLowerCase();
    }
    if (patch && Object.prototype.hasOwnProperty.call(patch, "comfyui_url")) {
      body.comfyui_url = String(patch.comfyui_url || "").trim();
    }
    if (patch && Object.prototype.hasOwnProperty.call(patch, "comfyui_workflow_json")) {
      body.comfyui_workflow_json = typeof patch.comfyui_workflow_json === "string"
        ? patch.comfyui_workflow_json
        : JSON.stringify(patch.comfyui_workflow_json || "");
    }
    if (patch && Object.prototype.hasOwnProperty.call(patch, "comfyui_workflow_path")) {
      body.comfyui_workflow_path = String(patch.comfyui_workflow_path || "").trim();
    }
    if (patch && Object.prototype.hasOwnProperty.call(patch, "comfyui_prompt_node")) {
      body.comfyui_prompt_node = String(patch.comfyui_prompt_node || "").trim();
    }
    if (patch && typeof patch.comfyui_fallback_to_nano_banana === "boolean") {
      body.comfyui_fallback_to_nano_banana = patch.comfyui_fallback_to_nano_banana;
    }
    if (patch && patch.alpha_custom_prompts && typeof patch.alpha_custom_prompts === "object" && !Array.isArray(patch.alpha_custom_prompts)) {
      const nextPrompts = {};
      Object.keys(patch.alpha_custom_prompts).forEach(function (k) {
        const slug = normalizeHandle(k);
        const val = sanitizeUserPrompt(patch.alpha_custom_prompts[k]);
        if (slug && val) nextPrompts[slug] = val;
      });
      body.alpha_custom_prompts = nextPrompts;
    }
    if (!Object.keys(body).length) {
      return Promise.resolve({ ok: false, error: "Nothing to update" });
    }
    const prev = getConfig();
    const styleChangedRequested = Object.prototype.hasOwnProperty.call(body, "style_words")
      && !styleWordsEqual(prev.style_words, body.style_words);
    _patchBusy = true;
    renderSettingsCard();
    return Promise.resolve(f("/api/alphas/avatar-config", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }))
      .then(function (resp) {
        return readJsonSafe(resp).then(function (data) {
          _patchBusy = false;
          if (resp && resp.ok && data && data.ok !== false && data.config) {
            applyConfigObject(data.config);
            if (_config.alpha_auto_pfp_enabled) {
              _imgFailed.clear();
              prefetchVisibleAlphaMeta();
            }
            const styleChanged = styleChangedRequested || !styleWordsEqual(prev.style_words, _config.style_words);
            if (styleChanged) {
              if (_config.alpha_auto_pfp_enabled) {
                _styleUpdatedNeedsSweep = false;
                scheduleStyleSweep(_config.style_words);
              } else {
                clearStyleSweepTimer();
                _styleUpdatedNeedsSweep = true;
                setStatus("Style words updated. Click Regenerate All in new style when ready.", "");
              }
            }
            renderSettingsCard();
            applyLiveAvatars();
            return { ok: true, config: getConfig() };
          }
          _config.alpha_auto_pfp_enabled = prev.alpha_auto_pfp_enabled;
          _config.style_words = prev.style_words;
          const msg = (data && data.error) || "Failed to save avatar settings";
          setStatus(msg, "error");
          renderSettingsCard();
          applyLiveAvatars();
          return { ok: false, error: msg, code: data && data.code };
        });
      })
      .catch(function (err) {
        _patchBusy = false;
        _config.alpha_auto_pfp_enabled = prev.alpha_auto_pfp_enabled;
        _config.style_words = prev.style_words;
        const msg = (err && err.message) || "Network error saving avatar settings";
        setStatus(msg, "error");
        renderSettingsCard();
        applyLiveAvatars();
        return { ok: false, error: msg };
      });
  }

  function fetchAlphaMeta(handle, forceRefresh) {
    const slug = normalizeHandle(handle);
    if (!slug) return Promise.resolve(null);
    if (!forceRefresh && _metaCache.has(slug)) {
      return Promise.resolve(_metaCache.get(slug));
    }
    if (_metaInFlight.has(slug)) {
      return _metaInFlight.get(slug);
    }
    if (!forceRefresh && Array.isArray(_config.available_handles) && _config.available_handles.indexOf(slug) === -1) {
      const entry = { status: "missing", meta: null, bust: 0 };
      _metaCache.set(slug, entry);
      return Promise.resolve(entry);
    }
    const f = fetchOf();
    if (!f) return Promise.resolve(null);
    const url = "/api/alphas/" + encodeURIComponent(slug) + "/avatar?meta=1";
    const promise = Promise.resolve(f(url, { method: "GET" }))
      .then(function (resp) {
        if (resp && resp.status === 404) {
          const entry = { status: "missing", meta: null, bust: 0 };
          _metaCache.set(slug, entry);
          return entry;
        }
        return readJsonSafe(resp).then(function (data) {
          if (resp && resp.ok && data && data.ok !== false && data.meta) {
            const bust = _metaCache.has(slug) ? (_metaCache.get(slug).bust || Date.now()) : Date.now();
            const entry = { status: "ready", meta: data.meta, bust: bust };
            _metaCache.set(slug, entry);
            _imgFailed.delete(slug);
            return entry;
          }
          const entry = { status: "error", meta: null, bust: 0 };
          _metaCache.set(slug, entry);
          return entry;
        });
      })
      .catch(function () {
        const entry = { status: "error", meta: null, bust: 0 };
        _metaCache.set(slug, entry);
        return entry;
      })
      .then(function (entry) {
        _metaInFlight.delete(slug);
        renderSettingsCard();
        applyLiveAvatars();
        return entry;
      });
    _metaInFlight.set(slug, promise);
    return promise;
  }

  function regenerateAlpha(handle, opts) {
    const slug = normalizeHandle(handle);
    if (!slug) return Promise.resolve({ ok: false, error: "Invalid Alpha handle" });
    if (_regenBusy.has(slug)) return Promise.resolve({ ok: false, error: "Already regenerating" });
    const f = fetchOf();
    if (!f) return Promise.resolve({ ok: false, error: "fetch unavailable" });
    const body = {};
    if (opts && Array.isArray(opts.style_words)) {
      body.style_words = sanitizeStyleWords(opts.style_words);
    }
    _regenBusy.add(slug);
    setStatus("Regenerating @" + slug + " portrait via Nano Banana…", "");
    renderSettingsCard();
    return Promise.resolve(f("/api/alphas/" + encodeURIComponent(slug) + "/avatar/regenerate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }))
      .then(function (resp) {
        return readJsonSafe(resp).then(function (data) {
          _regenBusy.delete(slug);
          if (resp && resp.ok && data && data.ok !== false) {
            const entry = { status: "ready", meta: data.meta || null, bust: Date.now() };
            _metaCache.set(slug, entry);
            _imgFailed.delete(slug);
            setStatus("Updated @" + slug + " portrait.", "ok");
            renderSettingsCard();
            applyLiveAvatars();
            return { ok: true, handle: slug, meta: data.meta || null };
          }
          const msg = (data && data.error) || ("Failed to regenerate @" + slug);
          setStatus(msg, "error");
          renderSettingsCard();
          return { ok: false, handle: slug, error: msg, code: data && data.code };
        });
      })
      .catch(function (err) {
        _regenBusy.delete(slug);
        const msg = (err && err.message) || ("Network error regenerating @" + slug);
        setStatus(msg, "error");
        renderSettingsCard();
        return { ok: false, handle: slug, error: msg };
      });
  }

  function cancelSweep() {
    if (!_regenAllBusy) return false;
    _sweepCancelled = true;
    setStatus("Cancelling after current batch…", "");
    renderSettingsCard();
    return true;
  }

  function regenerateAll(opts) {
    if (_regenAllBusy) return Promise.resolve({ ok: false, error: "Already running" });
    const f = fetchOf();
    if (!f) return Promise.resolve({ ok: false, error: "fetch unavailable" });
    const maxBatch = (opts && typeof opts.max_batch === "number")
      ? Math.max(1, Math.min(2, opts.max_batch))
      : Math.max(1, Math.min(2, _config.max_concurrent || 2));
    const forceFlag = (opts && Object.prototype.hasOwnProperty.call(opts, "force"))
      ? Boolean(opts.force)
      : true;
    const onlyStale = Boolean(opts && opts.only_stale_style);
    const handlesFilter = (opts && Array.isArray(opts.handles)) ? opts.handles.slice() : null;
    const targetStyles = (opts && Array.isArray(opts.style_words))
      ? sanitizeStyleWords(opts.style_words)
      : _config.style_words.slice();
    const includeHuman = Boolean(
      (opts && Object.prototype.hasOwnProperty.call(opts, "include_human") ? opts.include_human : _includeHumanInSweep)
      && isHumanAvatarAiGenerated()
    );

    clearStyleSweepTimer();
    _styleUpdatedNeedsSweep = false;
    _regenAllBusy = true;
    _sweepCancelled = false;
    _sweepDone = 0;
    const rosterCount = getAlphasList().length;
    _sweepTotal = (handlesFilter ? handlesFilter.length : rosterCount) + (includeHuman ? 1 : 0);
    _sweepLabel = _sweepTotal > 0 ? ("Regenerating 0/" + _sweepTotal + "…") : "Regenerating…";
    setStatus(_sweepLabel, "");
    renderSettingsCard();

    const skipHandles = [];
    const seenSkip = new Set();
    let totalGenerated = 0;
    let totalSkipped = 0;
    let totalFailed = 0;
    let lastData = null;

    function finishSweep(extraStatus, kind) {
      _regenAllBusy = false;
      _sweepCancelled = false;
      _sweepLabel = "";
      if (extraStatus) {
        setStatus(extraStatus, kind || "ok");
      } else {
        const parts = ["Generated " + totalGenerated];
        if (totalSkipped) parts.push("skipped " + totalSkipped);
        if (totalFailed) parts.push(totalFailed + " failed");
        setStatus(parts.join(", ") + ".", totalFailed ? "warn" : "ok");
      }
      renderSettingsCard();
      applyLiveAvatars();
      return {
        ok: true,
        generated: totalGenerated,
        skipped: totalSkipped,
        failed: totalFailed,
        data: lastData,
      };
    }

    function maybeRefreshHuman() {
      if (!includeHuman || _sweepCancelled) {
        if (_sweepCancelled) {
          return finishSweep("Cancelled after " + _sweepDone + "/" + (_sweepTotal || _sweepDone) + ".", "warn");
        }
        return finishSweep();
      }
      _sweepLabel = "Regenerating " + _sweepDone + "/" + Math.max(_sweepTotal, _sweepDone + 1) + " (human portrait)…";
      setStatus(_sweepLabel, "");
      renderSettingsCard();
      return generateUserAvatar(_userPromptDraft, { style_words: targetStyles }).then(function (uRes) {
        _sweepDone += 1;
        if (uRes && uRes.ok) totalGenerated += 1;
        else totalFailed += 1;
        return finishSweep();
      });
    }

    function runNextBatch() {
      if (_sweepCancelled) {
        return Promise.resolve(finishSweep("Cancelled after " + _sweepDone + "/" + (_sweepTotal || _sweepDone) + ".", "warn"));
      }
      const payload = {
        max_batch: maxBatch,
        force: forceFlag,
        only_stale_style: onlyStale,
        skip_handles: skipHandles.slice(),
      };
      if (handlesFilter) payload.handles = handlesFilter;
      if (opts && Array.isArray(opts.style_words)) payload.style_words = targetStyles;

      return Promise.resolve(f("/api/alphas/avatars/regenerate-all", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }))
        .then(function (resp) {
          return readJsonSafe(resp).then(function (data) {
            if (!resp || !resp.ok || !data || data.ok === false) {
              _regenAllBusy = false;
              _sweepCancelled = false;
              _sweepLabel = "";
              const msg = (data && data.error) || "Regenerate All failed";
              setStatus(msg, "error");
              renderSettingsCard();
              return { ok: false, error: msg, code: data && data.code };
            }
            lastData = data;
            const genList = Array.isArray(data.generated) ? data.generated : [];
            const skipList = Array.isArray(data.skipped) ? data.skipped : [];
            const errList = Array.isArray(data.failed)
              ? data.failed
              : (Array.isArray(data.errors) ? data.errors : []);
            const rem = typeof data.remaining === "number" ? data.remaining : 0;
            const now = Date.now();

            for (let i = 0; i < genList.length; i += 1) {
              const g = genList[i];
              const gHandle = normalizeHandle(g && g.handle);
              if (!gHandle) continue;
              _metaCache.set(gHandle, { status: "ready", meta: g.meta || null, bust: now + i });
              _imgFailed.delete(gHandle);
            }

            const batchProcessed = Array.isArray(data.processed_handles)
              ? data.processed_handles.map(normalizeHandle).filter(Boolean)
              : genList.concat(errList).map(function (x) { return normalizeHandle(x && x.handle); }).filter(Boolean);

            let newlyAdded = 0;
            for (let j = 0; j < batchProcessed.length; j += 1) {
              const h = batchProcessed[j];
              if (h && !seenSkip.has(h)) {
                seenSkip.add(h);
                skipHandles.push(h);
                newlyAdded += 1;
              }
            }

            totalGenerated += genList.length;
            totalFailed += errList.length;
            if (skipList.length && skipHandles.length === 0) {
              totalSkipped += skipList.length;
            }
            _sweepDone += batchProcessed.length;

            if (typeof data.total_targets === "number") {
              _sweepTotal = data.total_targets + (includeHuman ? 1 : 0);
            } else if (_sweepDone + rem + (includeHuman ? 1 : 0) > _sweepTotal) {
              _sweepTotal = _sweepDone + rem + (includeHuman ? 1 : 0);
            }

            if (_sweepTotal === 0 && !includeHuman) {
              return finishSweep(
                onlyStale ? "All portraits already match the current style." : "No portraits needed regeneration.",
                "ok"
              );
            }

            _sweepLabel = "Regenerating " + _sweepDone + "/" + Math.max(_sweepTotal, _sweepDone) + "…";
            setStatus(_sweepLabel, "");
            renderSettingsCard();
            applyLiveAvatars();

            if (_sweepCancelled) {
              return finishSweep("Cancelled after " + _sweepDone + "/" + Math.max(_sweepTotal, _sweepDone) + ".", "warn");
            }
            if (rem > 0 && newlyAdded > 0) {
              return runNextBatch();
            }
            return maybeRefreshHuman();
          });
        })
        .catch(function (err) {
          _regenAllBusy = false;
          _sweepCancelled = false;
          _sweepLabel = "";
          const msg = (err && err.message) || "Network error during Regenerate All";
          setStatus(msg, "error");
          renderSettingsCard();
          return { ok: false, error: msg };
        });
    }

    return runNextBatch();
  }

  function setStatus(msg, kind) {
    _statusMsg = String(msg || "");
    _statusKind = String(kind || "");
  }

  function setChipMsg(msg, kind) {
    _chipMsg = String(msg || "");
    _chipKind = String(kind || "");
  }

  function setUserStatus(msg, kind) {
    _userStatusMsg = String(msg || "");
    _userStatusKind = String(kind || "");
  }

  function hasUserAvatar() {
    return Boolean(_userMeta && _userMeta.status === "ready" && !_userImgFailed);
  }

  function resolveUserAvatarSrc() {
    if (!hasUserAvatar()) return "";
    return getAvatarUrl(USER_HANDLE, _userMeta.bust);
  }

  function fetchUserAvatarMeta(forceRefresh) {
    if (!forceRefresh && _userMeta && _userMeta.status !== "error") {
      return Promise.resolve(_userMeta);
    }
    if (_userMetaInFlight) return _userMetaInFlight;
    if (!forceRefresh && Array.isArray(_config.available_handles) && _config.available_handles.indexOf(USER_HANDLE) === -1) {
      _userMeta = { status: "missing", meta: null, bust: 0 };
      _userImgFailed = false;
      return Promise.resolve(_userMeta);
    }
    const f = fetchOf();
    if (!f) return Promise.resolve(null);
    const url = "/api/alphas/" + encodeURIComponent(USER_HANDLE) + "/avatar?meta=1";
    const promise = Promise.resolve(f(url, { method: "GET" }))
      .then(function (resp) {
        if (resp && resp.status === 404) {
          _userMeta = { status: "missing", meta: null, bust: 0 };
          _userImgFailed = false;
          return _userMeta;
        }
        return readJsonSafe(resp).then(function (data) {
          if (resp && resp.ok && data && data.ok !== false && data.meta) {
            const bust = (_userMeta && _userMeta.bust) ? _userMeta.bust : Date.now();
            _userMeta = { status: "ready", meta: data.meta, bust: bust };
            _userImgFailed = false;
            return _userMeta;
          }
          _userMeta = { status: "error", meta: null, bust: 0 };
          return _userMeta;
        });
      })
      .catch(function () {
        _userMeta = { status: "error", meta: null, bust: 0 };
        return _userMeta;
      })
      .then(function (entry) {
        _userMetaInFlight = null;
        renderSettingsCard();
        applyUserAvatar();
        return entry;
      });
    _userMetaInFlight = promise;
    return promise;
  }

  function uploadUserAvatar(dataUrlOrPayload) {
    if (_userBusy) return Promise.resolve({ ok: false, error: "Already updating profile picture" });
    const f = fetchOf();
    if (!f) return Promise.resolve({ ok: false, error: "fetch unavailable" });
    const body = (typeof dataUrlOrPayload === "string")
      ? { data_url: dataUrlOrPayload }
      : (dataUrlOrPayload && typeof dataUrlOrPayload === "object" ? dataUrlOrPayload : {});
    _userBusy = true;
    setUserStatus("Uploading and optimizing profile picture…", "");
    renderSettingsCard();
    return Promise.resolve(f("/api/alphas/human/avatar/upload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }))
      .then(function (resp) {
        return readJsonSafe(resp).then(function (data) {
          _userBusy = false;
          if (resp && resp.ok && data && data.ok !== false) {
            _userMeta = { status: "ready", meta: data.meta || null, bust: Date.now() };
            _userImgFailed = false;
            setUserStatus("Profile picture updated.", "ok");
            renderSettingsCard();
            applyUserAvatar();
            return { ok: true, meta: data.meta || null };
          }
          const msg = (data && data.error) || "Failed to upload profile picture.";
          setUserStatus(msg, "error");
          renderSettingsCard();
          return { ok: false, error: msg, code: data && data.code };
        });
      })
      .catch(function (err) {
        _userBusy = false;
        const msg = (err && err.message) || "Network error uploading profile picture.";
        setUserStatus(msg, "error");
        renderSettingsCard();
        return { ok: false, error: msg };
      });
  }

  function generateUserAvatar(promptText, opts) {
    if (_userBusy) return Promise.resolve({ ok: false, error: "Already updating profile picture" });
    const f = fetchOf();
    if (!f) return Promise.resolve({ ok: false, error: "fetch unavailable" });
    const body = {
      prompt: String(promptText !== undefined ? promptText : _userPromptDraft || "").slice(0, MAX_USER_PROMPT_CHARS),
    };
    if (opts && Array.isArray(opts.style_words)) {
      body.style_words = sanitizeStyleWords(opts.style_words);
    } else if (_config.style_words.length) {
      body.style_words = _config.style_words.slice();
    }
    _userBusy = true;
    setUserStatus("Generating custom portrait via $0 Nano Banana…", "");
    renderSettingsCard();
    return Promise.resolve(f("/api/alphas/human/avatar/regenerate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }))
      .then(function (resp) {
        return readJsonSafe(resp).then(function (data) {
          _userBusy = false;
          if (resp && resp.ok && data && data.ok !== false) {
            _userMeta = { status: "ready", meta: data.meta || null, bust: Date.now() };
            _userImgFailed = false;
            setUserStatus("Custom portrait generated.", "ok");
            renderSettingsCard();
            applyUserAvatar();
            return { ok: true, meta: data.meta || null };
          }
          const msg = (data && data.error) || "Failed to generate custom portrait.";
          setUserStatus(msg, "error");
          renderSettingsCard();
          return { ok: false, error: msg, code: data && data.code };
        });
      })
      .catch(function (err) {
        _userBusy = false;
        const msg = (err && err.message) || "Network error generating custom portrait.";
        setUserStatus(msg, "error");
        renderSettingsCard();
        return { ok: false, error: msg };
      });
  }

  function resetUserAvatar() {
    if (_userBusy) return Promise.resolve({ ok: false, error: "Already updating profile picture" });
    const f = fetchOf();
    if (!f) return Promise.resolve({ ok: false, error: "fetch unavailable" });
    _userBusy = true;
    setUserStatus("Resetting to default avatar…", "");
    renderSettingsCard();
    return Promise.resolve(f("/api/alphas/human/avatar", { method: "DELETE" }))
      .then(function (resp) {
        return readJsonSafe(resp).then(function (data) {
          _userBusy = false;
          if (resp && resp.ok && data && data.ok !== false) {
            _userMeta = { status: "missing", meta: null, bust: 0 };
            _userImgFailed = false;
            setUserStatus("Reverted to default emoji / initials avatar.", "ok");
            renderSettingsCard();
            applyUserAvatar();
            return { ok: true, deleted: Boolean(data.deleted) };
          }
          const msg = (data && data.error) || "Failed to reset profile picture.";
          setUserStatus(msg, "error");
          renderSettingsCard();
          return { ok: false, error: msg, code: data && data.code };
        });
      })
      .catch(function (err) {
        _userBusy = false;
        const msg = (err && err.message) || "Network error resetting profile picture.";
        setUserStatus(msg, "error");
        renderSettingsCard();
        return { ok: false, error: msg };
      });
  }

  function prefetchVisibleAlphaMeta(forceRefresh) {
    const list = getAlphasList();
    for (let i = 0; i < list.length; i += 1) {
      const slug = normalizeHandle(list[i] && list[i].handle);
      if (slug) fetchAlphaMeta(slug, Boolean(forceRefresh));
    }
  }

  // ---------------------------------------------------------------------------
  // Settings Card DOM builder & event handling
  // ---------------------------------------------------------------------------

  function makeEl(doc, tag, className, text) {
    const el = doc.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function findMountEl(doc) {
    if (!doc || typeof doc.getElementById !== "function") return null;
    if (_mountEl && _mountEl.ownerDocument === doc) return _mountEl;
    const existing = doc.getElementById(MOUNT_ID);
    if (existing) {
      _mountEl = existing;
      return existing;
    }
    return null;
  }

  function renderSettingsCard() {
    const doc = docOf();
    const mount = findMountEl(doc);
    if (!mount) return null;

    const prevInput = doc.getElementById ? doc.getElementById("aspfpStyleInput") : null;
    const prevDraft = prevInput ? String(prevInput.value || "") : "";
    const hadInputFocus = Boolean(prevInput && doc.activeElement === prevInput);

    mount.innerHTML = "";
    mount.setAttribute("data-aspfp-mounted", "1");
    if (!mount.getAttribute("data-keywords")) {
      mount.setAttribute("data-keywords", "alpha self pfp avatar portrait nano banana aesthetic style words regenerate");
    }

    // Header
    const head = makeEl(doc, "div", "aspfp-card-head");
    const titleWrap = makeEl(doc, "div", "");
    titleWrap.appendChild(makeEl(doc, "h2", "", "Alpha Self-Generated PFPs"));
    titleWrap.appendChild(makeEl(
      doc,
      "p",
      "settings-card-sub",
      "Optional portrait avatars generated by each Alpha using Antigravity Nano Banana. Coexists with Emoji PFPs and falls back seamlessly whenever disabled or unavailable."
    ));
    head.appendChild(titleWrap);
    const pill = makeEl(
      doc,
      "span",
      "aspfp-status-pill" + (_config.alpha_auto_pfp_enabled ? " is-enabled" : ""),
      _config.alpha_auto_pfp_enabled ? "Enabled" : "Off (Default)"
    );
    pill.setAttribute("id", "aspfpStatePill");
    head.appendChild(pill);
    mount.appendChild(head);

    // Human / CEO Profile Picture card (wp-l4a.9)
    mount.appendChild(buildUserPfpCard(doc));

    // Quota notice banner (explicit LLM + AGY image-gen plan quota warning)
    const notice = makeEl(doc, "div", "aspfp-quota-notice");
    notice.setAttribute("role", "note");
    notice.setAttribute("id", "aspfpQuotaNotice");
    notice.appendChild(makeEl(doc, "span", "aspfp-quota-notice-icon", "\u26A0\uFE0F")).setAttribute("aria-hidden", "true");
    const noticeBody = makeEl(doc, "div", "");
    noticeBody.appendChild(makeEl(doc, "strong", "", "Shared plan quota notice: "));
    noticeBody.appendChild(makeEl(
      doc,
      "span",
      "",
      "Opt-in only. Portrait generation uses Antigravity LLM + Nano Banana image-gen on your shared Antigravity plan quota (never paid OpenRouter image APIs). Keep OFF to stay on zero-quota Emoji PFPs; batch runs are rate-limited to " +
      (_config.max_concurrent || 2) + " portraits per sweep."
    ));
    notice.appendChild(noticeBody);
    mount.appendChild(notice);

    // Opt-in toggle row
    const toggleRow = makeEl(doc, "div", "aspfp-row");
    toggleRow.setAttribute("data-setting-row", "alpha-auto-pfp-enabled");
    const toggleText = makeEl(doc, "div", "");
    const toggleLbl = makeEl(doc, "label", "aspfp-row-label", "Enable Alpha Self-Generated PFPs");
    toggleLbl.setAttribute("for", "aspfpToggle");
    toggleText.appendChild(toggleLbl);
    toggleText.appendChild(makeEl(
      doc,
      "div",
      "aspfp-row-sub",
      "When ON, generated WebP portraits appear across sidebar, chat bubbles, Council, and Bridge cards with role-description hover popovers."
    ));
    toggleRow.appendChild(toggleText);

    const switchLabel = makeEl(doc, "label", "aspfp-switch");
    const toggleInput = doc.createElement("input");
    toggleInput.type = "checkbox";
    toggleInput.id = "aspfpToggle";
    toggleInput.setAttribute("role", "switch");
    toggleInput.checked = Boolean(_config.alpha_auto_pfp_enabled);
    toggleInput.setAttribute("aria-checked", _config.alpha_auto_pfp_enabled ? "true" : "false");
    toggleInput.setAttribute("aria-label", "Enable Alpha self-generated PFPs");
    toggleInput.disabled = _patchBusy;
    toggleInput.addEventListener("change", function () {
      const nextVal = Boolean(toggleInput.checked);
      toggleInput.setAttribute("aria-checked", nextVal ? "true" : "false");
      setStatus(nextVal ? "Enabling Alpha self-generated PFPs…" : "Switching back to Emoji PFPs…", "");
      patchConfig({ alpha_auto_pfp_enabled: nextVal }).then(function (res) {
        if (res && res.ok) {
          setStatus(nextVal ? "Enabled. Portraits will render when generated." : "Disabled. Showing Emoji PFPs.", "ok");
          renderSettingsCard();
        }
      });
    });
    const track = makeEl(doc, "span", "aspfp-switch-track");
    track.setAttribute("aria-hidden", "true");
    track.appendChild(makeEl(doc, "span", "aspfp-switch-thumb"));
    switchLabel.appendChild(toggleInput);
    switchLabel.appendChild(track);
    toggleRow.appendChild(switchLabel);
    mount.appendChild(toggleRow);

    // 3-word aesthetic chip input row
    const chipRow = makeEl(doc, "div", "aspfp-row aspfp-row-stack");
    chipRow.setAttribute("data-setting-row", "alpha-pfp-style-words");
    const chipHead = makeEl(doc, "div", "aspfp-chip-head");
    const chipLabel = makeEl(doc, "label", "aspfp-row-label", "Global Aesthetic Style Words");
    chipLabel.setAttribute("for", "aspfpStyleInput");
    chipHead.appendChild(chipLabel);
    const countSpan = makeEl(doc, "span", "aspfp-chip-count", _config.style_words.length + " / " + MAX_STYLE_WORDS + " words");
    countSpan.setAttribute("id", "aspfpStyleCount");
    chipHead.appendChild(countSpan);
    chipRow.appendChild(chipHead);
    chipRow.appendChild(makeEl(
      doc,
      "div",
      "aspfp-row-sub",
      "Optional up to 3 concise words (e.g. minimalist, painterly, warm) appended to every Alpha portrait prompt. Press Enter to add or Backspace to remove."
    ));

    const chipBox = makeEl(doc, "div", "aspfp-chip-box");
    chipBox.setAttribute("id", "aspfpChipBox");
    chipBox.setAttribute("role", "list");
    chipBox.setAttribute("aria-label", "Selected aesthetic style words");

    for (let i = 0; i < _config.style_words.length; i += 1) {
      const word = _config.style_words[i];
      const chip = makeEl(doc, "span", "aspfp-chip");
      chip.setAttribute("role", "listitem");
      chip.setAttribute("data-aspfp-chip", word);
      chip.appendChild(makeEl(doc, "span", "", word));
      const rmBtn = makeEl(doc, "button", "aspfp-chip-remove", "\u00D7");
      rmBtn.type = "button";
      rmBtn.setAttribute("aria-label", "Remove style word " + word);
      rmBtn.setAttribute("data-aspfp-remove-word", word);
      rmBtn.disabled = _patchBusy;
      rmBtn.addEventListener("click", function () {
        removeStyleWord(word);
      });
      chip.appendChild(rmBtn);
      chipBox.appendChild(chip);
    }

    const chipInput = doc.createElement("input");
    chipInput.type = "text";
    chipInput.id = "aspfpStyleInput";
    chipInput.className = "aspfp-chip-input";
    chipInput.placeholder = _config.style_words.length >= MAX_STYLE_WORDS ? "Max 3 words reached" : "Add style word…";
    chipInput.maxLength = MAX_STYLE_WORD_CHARS * 2;
    chipInput.autocomplete = "off";
    chipInput.disabled = _patchBusy || _config.style_words.length >= MAX_STYLE_WORDS;
    chipInput.value = _config.style_words.length >= MAX_STYLE_WORDS ? "" : prevDraft;

    const addBtn = makeEl(doc, "button", "aspfp-chip-add-btn", "Add");
    addBtn.type = "button";
    addBtn.id = "aspfpStyleAddBtn";
    addBtn.disabled = _patchBusy || _config.style_words.length >= MAX_STYLE_WORDS;

    function commitDraft() {
      const raw = String(chipInput.value || "").trim();
      if (!raw) return;
      const result = mergeStyleInput(_config.style_words, raw);
      if (!result.added.length) {
        setChipMsg(result.error || "Enter a valid style word.", "error");
        renderSettingsCard();
        return;
      }
      chipInput.value = "";
      setChipMsg(result.error ? result.error : ("Saved style: " + result.words.join(", ")), result.error ? "warn" : "ok");
      patchConfig({ style_words: result.words });
    }

    chipInput.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === ",") {
        ev.preventDefault();
        commitDraft();
      } else if (ev.key === "Backspace" && !chipInput.value && _config.style_words.length) {
        ev.preventDefault();
        removeStyleWord(_config.style_words[_config.style_words.length - 1]);
      }
    });
    addBtn.addEventListener("click", commitDraft);

    chipBox.appendChild(chipInput);
    chipBox.appendChild(addBtn);
    chipRow.appendChild(chipBox);

    const chipMsgEl = makeEl(doc, "div", "aspfp-inline-msg" + (_chipKind ? (" is-" + _chipKind) : ""), _chipMsg);
    chipMsgEl.setAttribute("id", "aspfpChipMsg");
    chipMsgEl.setAttribute("aria-live", "polite");
    chipRow.appendChild(chipMsgEl);

    const showStyleBanner = !_config.alpha_auto_pfp_enabled && !_regenAllBusy && (
      _styleUpdatedNeedsSweep || (_config.stale_style_count > 0 && hasAnyReadyAlpha())
    );
    if (showStyleBanner) {
      const banner = makeEl(doc, "div", "aspfp-style-banner");
      banner.setAttribute("id", "aspfpStyleBanner");
      banner.setAttribute("role", "status");
      banner.appendChild(makeEl(
        doc,
        "span",
        "aspfp-style-banner-text",
        "Style words updated — regenerate portraits in the new style."
      ));
      const bannerBtn = makeEl(
        doc,
        "button",
        "aspfp-btn aspfp-btn-primary aspfp-btn-sm",
        "Style words updated — Regenerate All in new style"
      );
      bannerBtn.type = "button";
      bannerBtn.id = "aspfpStyleRegenBtn";
      bannerBtn.addEventListener("click", function () {
        regenerateAll({
          max_batch: _config.max_concurrent || 2,
          force: true,
          only_stale_style: true,
          style_words: _config.style_words.slice(),
          include_human: Boolean(_includeHumanInSweep && isHumanAvatarAiGenerated()),
        });
      });
      banner.appendChild(bannerBtn);
      chipRow.appendChild(banner);
    }

    mount.appendChild(chipRow);

    // Actions bar
    const actions = makeEl(doc, "div", "aspfp-actions");
    const regenAllBtn = makeEl(
      doc,
      "button",
      "aspfp-btn aspfp-btn-primary",
      _regenAllBusy ? (_sweepLabel || "Regenerating…") : "Regenerate All"
    );
    regenAllBtn.type = "button";
    regenAllBtn.id = "aspfpRegenAllBtn";
    regenAllBtn.disabled = _regenAllBusy || !_config.alpha_auto_pfp_enabled;
    regenAllBtn.title = _config.alpha_auto_pfp_enabled
      ? "Regenerate every Alpha portrait across rate-limited batches"
      : "Enable Alpha Self-Generated PFPs first";
    regenAllBtn.addEventListener("click", function () {
      regenerateAll({
        max_batch: _config.max_concurrent || 2,
        force: true,
        only_stale_style: false,
        include_human: Boolean(_includeHumanInSweep && isHumanAvatarAiGenerated()),
      });
    });
    actions.appendChild(regenAllBtn);

    if (_regenAllBusy) {
      const cancelBtn = makeEl(doc, "button", "aspfp-btn aspfp-btn-sm", _sweepCancelled ? "Cancelling…" : "Cancel");
      cancelBtn.type = "button";
      cancelBtn.id = "aspfpCancelSweepBtn";
      cancelBtn.disabled = _sweepCancelled;
      cancelBtn.addEventListener("click", function () {
        cancelSweep();
      });
      actions.appendChild(cancelBtn);
    }

    const refreshBtn = makeEl(doc, "button", "aspfp-btn", "Refresh");
    refreshBtn.type = "button";
    refreshBtn.id = "aspfpRefreshBtn";
    refreshBtn.addEventListener("click", function () {
      setStatus("Refreshing avatar status…", "");
      loadConfig().then(function () {
        prefetchVisibleAlphaMeta(true);
        setStatus("Avatar status refreshed.", "ok");
        renderSettingsCard();
      });
    });
    actions.appendChild(refreshBtn);

    const humanAiEligible = isHumanAvatarAiGenerated();
    const humanChkLabel = makeEl(doc, "label", "aspfp-checkbox-label" + (humanAiEligible ? "" : " is-disabled"));
    humanChkLabel.setAttribute("for", "aspfpIncludeHumanCheckbox");
    if (!humanAiEligible) {
      humanChkLabel.title = (_userMeta && _userMeta.meta && String(_userMeta.meta.source || "").toLowerCase() === "upload")
        ? "Uploaded photos are never overwritten by style sweeps."
        : "Generate an AI portrait first to include it in Regenerate All.";
    }
    const humanChk = doc.createElement("input");
    humanChk.type = "checkbox";
    humanChk.id = "aspfpIncludeHumanCheckbox";
    humanChk.disabled = !humanAiEligible || _regenAllBusy;
    humanChk.checked = Boolean(humanAiEligible && _includeHumanInSweep);
    humanChk.addEventListener("change", function () {
      _includeHumanInSweep = Boolean(humanChk.checked && isHumanAvatarAiGenerated());
    });
    humanChkLabel.appendChild(humanChk);
    humanChkLabel.appendChild(makeEl(doc, "span", "", "Also refresh my AI-generated portrait"));
    actions.appendChild(humanChkLabel);

    const statusEl = makeEl(doc, "span", "aspfp-status-text" + (_statusKind ? (" is-" + _statusKind) : ""), _statusMsg);
    statusEl.setAttribute("id", "aspfpStatus");
    statusEl.setAttribute("role", "status");
    statusEl.setAttribute("aria-live", "polite");
    actions.appendChild(statusEl);
    mount.appendChild(actions);

    if (_regenAllBusy) {
      const progressWrap = makeEl(doc, "div", "aspfp-progress-wrap");
      progressWrap.setAttribute("id", "aspfpProgressWrap");
      const progressTrack = makeEl(doc, "div", "aspfp-progress-track");
      const maxVal = Math.max(1, _sweepTotal || 1);
      const curVal = Math.max(0, Math.min(maxVal, _sweepDone));
      progressTrack.setAttribute("role", "progressbar");
      progressTrack.setAttribute("aria-valuemin", "0");
      progressTrack.setAttribute("aria-valuemax", String(maxVal));
      progressTrack.setAttribute("aria-valuenow", String(curVal));
      const pct = Math.round((curVal / maxVal) * 100);
      const progressFill = makeEl(doc, "div", "aspfp-progress-fill");
      progressFill.style.width = pct + "%";
      progressTrack.appendChild(progressFill);
      progressWrap.appendChild(progressTrack);
      progressWrap.appendChild(makeEl(doc, "span", "aspfp-progress-text", _sweepLabel || ("Regenerating " + curVal + "/" + maxVal + "…")));
      mount.appendChild(progressWrap);
    }

    // Per-Alpha gallery
    mount.appendChild(buildProviderPanel(doc));
    mount.appendChild(buildAlphaPromptEditor(doc));

    const galleryHead = makeEl(doc, "div", "aspfp-gallery-head");
    const alphas = getAlphasList();
    galleryHead.appendChild(makeEl(doc, "span", "aspfp-row-label", "Alpha Portrait Gallery (" + alphas.length + ")"));
    galleryHead.appendChild(makeEl(doc, "span", "aspfp-row-sub", "Hover any avatar in WolfeDen to inspect its prompt."));
    mount.appendChild(galleryHead);

    const gallery = makeEl(doc, "div", "aspfp-gallery");
    gallery.setAttribute("id", "aspfpGallery");

    if (!alphas.length) {
      gallery.appendChild(makeEl(doc, "div", "aspfp-empty", "No Alphas loaded yet. Open a project or refresh once the roster is ready."));
    } else {
      for (let i = 0; i < alphas.length; i += 1) {
        const rec = alphas[i];
        const handle = normalizeHandle(rec && rec.handle);
        if (!handle) continue;
        const card = makeEl(doc, "div", "aspfp-alpha-card");
        card.setAttribute("data-aspfp-card", handle);

        const top = makeEl(doc, "div", "aspfp-alpha-top");
        const preview = makeEl(doc, "div", "aspfp-preview");
        const fallbackSpan = makeEl(doc, "span", "", alphaFallbackText(rec, handle));
        fallbackSpan.setAttribute("aria-hidden", "true");
        preview.appendChild(fallbackSpan);

        const ready = hasAvailableAvatar(handle);
        if (ready) {
          const img = doc.createElement("img");
          img.src = resolveAvatarSrc(handle);
          img.alt = alphaDisplayName(rec, handle) + " portrait";
          img.loading = "lazy";
          img.addEventListener("error", function () {
            _imgFailed.add(handle);
            if (img.parentNode) img.parentNode.removeChild(img);
            applyLiveAvatars();
          });
          preview.appendChild(img);
        }
        top.appendChild(preview);

        const ident = makeEl(doc, "div", "aspfp-alpha-ident");
        ident.appendChild(makeEl(doc, "div", "aspfp-alpha-name", alphaDisplayName(rec, handle)));
        ident.appendChild(makeEl(doc, "div", "aspfp-alpha-handle", "@" + handle));
        top.appendChild(ident);

        const badge = makeEl(
          doc,
          "span",
          "aspfp-alpha-badge" + (ready ? " is-ready" : ""),
          ready ? "Generated" : "Fallback"
        );
        top.appendChild(badge);
        card.appendChild(top);

        const descText = getSelfDescription(handle);
        const descEl = makeEl(doc, "p", "aspfp-alpha-desc", descText);
        descEl.setAttribute("title", descText);
        card.appendChild(descEl);

        const foot = makeEl(doc, "div", "aspfp-alpha-foot");
        const metaEntry = _metaCache.get(handle);
        const metaTxt = (metaEntry && metaEntry.meta && metaEntry.meta.generated_at)
          ? String(metaEntry.meta.generated_at).slice(0, 10)
          : "Nano Banana";
        foot.appendChild(makeEl(doc, "span", "aspfp-alpha-meta", metaTxt));

        const isBusy = _regenBusy.has(handle);
        const regenBtn = makeEl(
          doc,
          "button",
          "aspfp-btn aspfp-btn-sm",
          isBusy ? "Rendering…" : "Regenerate"
        );
        regenBtn.type = "button";
        regenBtn.setAttribute("data-aspfp-regen", handle);
        regenBtn.disabled = isBusy || _regenAllBusy;
        regenBtn.addEventListener("click", function () {
          regenerateAlpha(handle);
        });
        foot.appendChild(regenBtn);
        card.appendChild(foot);

        gallery.appendChild(card);
      }
    }

    mount.appendChild(gallery);

    if (hadInputFocus && !chipInput.disabled && typeof chipInput.focus === "function") {
      try { chipInput.focus(); } catch (_) {}
    }
    return mount;
  }

  function buildProviderPanel(doc) {
    const wrap = makeEl(doc, "div", "aspfp-provider-panel");
    wrap.setAttribute("id", "aspfpProviderPanel");
    wrap.setAttribute("data-setting-row", "alpha-pfp-provider");

    const row = makeEl(doc, "div", "aspfp-row aspfp-provider-row");
    const lblWrap = makeEl(doc, "div", "");
    const lbl = makeEl(doc, "label", "aspfp-row-label", "Image Provider ($0 Local / Plan Quota)");
    lbl.setAttribute("for", "aspfpProviderSelect");
    lblWrap.appendChild(lbl);
    lblWrap.appendChild(makeEl(
      doc,
      "div",
      "aspfp-row-sub",
      "Paid external APIs (OpenRouter, OpenAI, Claude) are strictly blocked. Choose Antigravity Nano Banana or a local/LAN ComfyUI server."
    ));
    row.appendChild(lblWrap);

    const select = doc.createElement("select");
    select.id = "aspfpProviderSelect";
    select.className = "aspfp-select";
    select.disabled = _patchBusy;
    const optNano = doc.createElement("option");
    optNano.value = PROVIDER_NANO_BANANA;
    optNano.textContent = "Antigravity Nano Banana ($0)";
    const optComfy = doc.createElement("option");
    optComfy.value = PROVIDER_LOCAL_COMFYUI;
    optComfy.textContent = "Local ComfyUI (Krea2 / Custom Workflow)";
    select.appendChild(optNano);
    select.appendChild(optComfy);
    select.value = (_config.image_provider === PROVIDER_LOCAL_COMFYUI)
      ? PROVIDER_LOCAL_COMFYUI
      : PROVIDER_NANO_BANANA;
    select.addEventListener("change", function () {
      const next = select.value === PROVIDER_LOCAL_COMFYUI ? PROVIDER_LOCAL_COMFYUI : PROVIDER_NANO_BANANA;
      setComfyStatus(next === PROVIDER_LOCAL_COMFYUI ? "Switched to Local ComfyUI." : "Switched to Nano Banana.", "");
      patchConfig({ image_provider: next });
    });
    row.appendChild(select);
    wrap.appendChild(row);

    if (_config.image_provider === PROVIDER_LOCAL_COMFYUI) {
      const panel = makeEl(doc, "div", "aspfp-comfy-panel");
      panel.setAttribute("id", "aspfpComfyPanel");

      const note = makeEl(doc, "div", "aspfp-comfy-vram-note");
      note.setAttribute("id", "aspfpComfyVramNote");
      note.setAttribute("role", "note");
      note.appendChild(makeEl(doc, "strong", "", "VRAM Guard: "));
      note.appendChild(makeEl(
        doc,
        "span",
        "",
        "ComfyUI runs only when local Basalt is idle (local GPU protection) and always calls POST /free afterward to release VRAM. Loopback, RFC1918 LAN, and Tailscale IPs only."
      ));
      panel.appendChild(note);

      const grid = makeEl(doc, "div", "aspfp-comfy-grid");

      const urlField = makeEl(doc, "div", "aspfp-field");
      const urlLbl = makeEl(doc, "label", "aspfp-field-label", "ComfyUI URL");
      urlLbl.setAttribute("for", "aspfpComfyUrlInput");
      urlField.appendChild(urlLbl);
      const urlInput = doc.createElement("input");
      urlInput.type = "url";
      urlInput.id = "aspfpComfyUrlInput";
      urlInput.className = "aspfp-input";
      urlInput.placeholder = DEFAULT_COMFYUI_URL;
      urlInput.value = _comfyUrlDraft || _config.comfyui_url || DEFAULT_COMFYUI_URL;
      urlInput.disabled = _patchBusy;
      urlInput.addEventListener("input", function () {
        _comfyUrlDraft = String(urlInput.value || "");
      });
      urlField.appendChild(urlInput);
      grid.appendChild(urlField);

      const nodeField = makeEl(doc, "div", "aspfp-field");
      const nodeLbl = makeEl(doc, "label", "aspfp-field-label", "Positive Prompt Node (optional)");
      nodeLbl.setAttribute("for", "aspfpComfyPromptNodeInput");
      nodeField.appendChild(nodeLbl);
      const nodeInput = doc.createElement("input");
      nodeInput.type = "text";
      nodeInput.id = "aspfpComfyPromptNodeInput";
      nodeInput.className = "aspfp-input";
      nodeInput.placeholder = "Auto-detect or {{PROMPT}} (e.g. 6 or 6.text)";
      nodeInput.value = _comfyPromptNodeDraft !== "" ? _comfyPromptNodeDraft : (_config.comfyui_prompt_node || "");
      nodeInput.disabled = _patchBusy;
      nodeInput.addEventListener("input", function () {
        _comfyPromptNodeDraft = String(nodeInput.value || "");
      });
      nodeField.appendChild(nodeInput);
      grid.appendChild(nodeField);
      panel.appendChild(grid);

      const wfField = makeEl(doc, "div", "aspfp-field");
      const wfHead = makeEl(doc, "div", "aspfp-field-head");
      const wfLbl = makeEl(doc, "label", "aspfp-field-label", "API-Format Workflow JSON (max 512 KB)");
      wfLbl.setAttribute("for", "aspfpComfyWorkflowInput");
      wfHead.appendChild(wfLbl);

      const fileInput = doc.createElement("input");
      fileInput.type = "file";
      fileInput.id = "aspfpComfyWorkflowFile";
      fileInput.className = "aspfp-user-file-input";
      fileInput.accept = "application/json,.json";
      fileInput.addEventListener("change", function () {
        const file = fileInput.files && fileInput.files[0];
        if (!file) return;
        if (file.size > MAX_COMFYUI_WORKFLOW_BYTES) {
          setComfyStatus("Workflow file exceeds 512 KB limit.", "error");
          renderSettingsCard();
          return;
        }
        const w = winOf();
        const Reader = (w && w.FileReader) || (typeof FileReader !== "undefined" ? FileReader : null);
        if (!Reader) return;
        const reader = new Reader();
        reader.onload = function () {
          const text = String(reader.result || "");
          _comfyWorkflowDraft = text;
          wfInput.value = text;
          setComfyStatus("Loaded workflow JSON from " + (file.name || "file") + ". Click Save ComfyUI Settings.", "ok");
          const msgEl = doc.getElementById ? doc.getElementById("aspfpComfyStatus") : null;
          if (msgEl) {
            msgEl.textContent = _comfyStatusMsg;
            msgEl.className = "aspfp-inline-msg is-ok";
          }
        };
        reader.readAsText(file);
        fileInput.value = "";
      });
      wfHead.appendChild(fileInput);

      const loadFileBtn = makeEl(doc, "button", "aspfp-btn aspfp-btn-sm", "Load .json");
      loadFileBtn.type = "button";
      loadFileBtn.id = "aspfpComfyLoadFileBtn";
      loadFileBtn.disabled = _patchBusy;
      loadFileBtn.addEventListener("click", function () {
        if (typeof fileInput.click === "function") fileInput.click();
      });
      wfHead.appendChild(loadFileBtn);
      wfField.appendChild(wfHead);

      const wfInput = doc.createElement("textarea");
      wfInput.id = "aspfpComfyWorkflowInput";
      wfInput.className = "aspfp-textarea";
      wfInput.rows = 5;
      wfInput.placeholder = '{"6":{"class_type":"CLIPTextEncode","inputs":{"text":"{{PROMPT}}"}}}';
      wfInput.value = _comfyWorkflowDraft !== "" ? _comfyWorkflowDraft : (_config.comfyui_workflow_json || "");
      wfInput.disabled = _patchBusy;
      wfInput.addEventListener("input", function () {
        _comfyWorkflowDraft = String(wfInput.value || "");
      });
      wfField.appendChild(wfInput);
      panel.appendChild(wfField);

      const footer = makeEl(doc, "div", "aspfp-comfy-footer");
      const fbLabel = makeEl(doc, "label", "aspfp-checkbox-label");
      fbLabel.setAttribute("for", "aspfpComfyFallbackChk");
      const fbChk = doc.createElement("input");
      fbChk.type = "checkbox";
      fbChk.id = "aspfpComfyFallbackChk";
      fbChk.checked = Boolean(_config.comfyui_fallback_to_nano_banana);
      fbChk.disabled = _patchBusy;
      fbChk.addEventListener("change", function () {
        patchConfig({ comfyui_fallback_to_nano_banana: Boolean(fbChk.checked) });
      });
      fbLabel.appendChild(fbChk);
      fbLabel.appendChild(makeEl(doc, "span", "", "Fall back to Nano Banana if Basalt is busy"));
      footer.appendChild(fbLabel);

      const saveBtn = makeEl(doc, "button", "aspfp-btn aspfp-btn-primary aspfp-btn-sm", "Save ComfyUI Settings");
      saveBtn.type = "button";
      saveBtn.id = "aspfpComfySaveBtn";
      saveBtn.disabled = _patchBusy;
      saveBtn.addEventListener("click", function () {
        const nextUrl = String(urlInput.value || "").trim() || DEFAULT_COMFYUI_URL;
        const nextNode = String(nodeInput.value || "").trim();
        const nextWf = String(wfInput.value || "").trim();
        if (nextWf.length > MAX_COMFYUI_WORKFLOW_BYTES) {
          setComfyStatus("Workflow JSON exceeds the 512 KB cap.", "error");
          renderSettingsCard();
          return;
        }
        patchConfig({
          image_provider: PROVIDER_LOCAL_COMFYUI,
          comfyui_url: nextUrl,
          comfyui_prompt_node: nextNode,
          comfyui_workflow_json: nextWf,
          comfyui_fallback_to_nano_banana: Boolean(fbChk.checked),
        }).then(function (res) {
          if (res && res.ok) {
            setComfyStatus("ComfyUI settings saved.", "ok");
          } else {
            setComfyStatus((res && res.error) || "Could not save ComfyUI settings.", "error");
          }
          renderSettingsCard();
        });
      });
      footer.appendChild(saveBtn);
      panel.appendChild(footer);

      const statusEl = makeEl(
        doc,
        "div",
        "aspfp-inline-msg" + (_comfyStatusKind ? (" is-" + _comfyStatusKind) : ""),
        _comfyStatusMsg
      );
      statusEl.setAttribute("id", "aspfpComfyStatus");
      statusEl.setAttribute("role", "status");
      statusEl.setAttribute("aria-live", "polite");
      panel.appendChild(statusEl);

      wrap.appendChild(panel);
    }

    return wrap;
  }

  function buildAlphaPromptEditor(doc) {
    const alphas = getAlphasList();
    const wrap = makeEl(doc, "div", "aspfp-alpha-prompt-panel");
    wrap.setAttribute("id", "aspfpAlphaPromptPanel");

    const head = makeEl(doc, "div", "aspfp-field-head");
    const lbl = makeEl(doc, "label", "aspfp-row-label", "Per-Alpha Custom Prompt Override (optional)");
    lbl.setAttribute("for", "aspfpAlphaPromptInput");
    head.appendChild(lbl);

    const handleOptions = alphas.map(function (rec) {
      return normalizeHandle(rec && rec.handle);
    }).filter(Boolean);
    if (!_selectedAlphaPromptHandle && handleOptions.length) {
      _selectedAlphaPromptHandle = handleOptions[0];
    }

    const activeHandle = _selectedAlphaPromptHandle;
    const savedPrompt = (activeHandle && _config.alpha_custom_prompts && _config.alpha_custom_prompts[activeHandle]) || "";
    const currentDraft = (activeHandle && Object.prototype.hasOwnProperty.call(_alphaPromptDrafts, activeHandle))
      ? _alphaPromptDrafts[activeHandle]
      : savedPrompt;

    const countEl = makeEl(
      doc,
      "span",
      "aspfp-char-count",
      String(currentDraft.length) + " / " + MAX_USER_PROMPT_CHARS
    );
    countEl.setAttribute("id", "aspfpAlphaPromptCount");
    head.appendChild(countEl);
    wrap.appendChild(head);

    const controls = makeEl(doc, "div", "aspfp-alpha-prompt-controls");
    const select = doc.createElement("select");
    select.id = "aspfpAlphaPromptSelect";
    select.className = "aspfp-select";
    select.disabled = _patchBusy || !handleOptions.length;
    if (!handleOptions.length) {
      const emptyOpt = doc.createElement("option");
      emptyOpt.value = "";
      emptyOpt.textContent = "No Alphas loaded";
      select.appendChild(emptyOpt);
    } else {
      handleOptions.forEach(function (h) {
        const opt = doc.createElement("option");
        opt.value = h;
        opt.textContent = "@" + h;
        select.appendChild(opt);
      });
      select.value = activeHandle;
    }
    select.addEventListener("change", function () {
      _selectedAlphaPromptHandle = normalizeHandle(select.value);
      setAlphaPromptStatus("", "");
      renderSettingsCard();
    });
    controls.appendChild(select);

    const saveBtn = makeEl(doc, "button", "aspfp-btn aspfp-btn-primary aspfp-btn-sm", "Save Override");
    saveBtn.type = "button";
    saveBtn.id = "aspfpAlphaPromptSaveBtn";
    saveBtn.disabled = _patchBusy || !activeHandle;
    const clearBtn = makeEl(doc, "button", "aspfp-btn aspfp-btn-sm", "Clear Override");
    clearBtn.type = "button";
    clearBtn.id = "aspfpAlphaPromptClearBtn";
    clearBtn.disabled = _patchBusy || !activeHandle;
    controls.appendChild(saveBtn);
    controls.appendChild(clearBtn);
    wrap.appendChild(controls);

    const textarea = doc.createElement("textarea");
    textarea.id = "aspfpAlphaPromptInput";
    textarea.className = "aspfp-textarea";
    textarea.rows = 3;
    textarea.maxLength = MAX_USER_PROMPT_CHARS;
    textarea.placeholder = "Optional custom portrait prompt for this Alpha (global style words still apply)…";
    textarea.value = currentDraft;
    textarea.disabled = _patchBusy || !activeHandle;
    textarea.addEventListener("input", function () {
      const val = String(textarea.value || "").slice(0, MAX_USER_PROMPT_CHARS);
      if (activeHandle) _alphaPromptDrafts[activeHandle] = val;
      countEl.textContent = String(val.length) + " / " + MAX_USER_PROMPT_CHARS;
    });
    wrap.appendChild(textarea);

    saveBtn.addEventListener("click", function () {
      if (!activeHandle) return;
      const nextMap = Object.assign({}, _config.alpha_custom_prompts || {});
      const cleaned = sanitizeUserPrompt(textarea.value);
      if (cleaned) {
        nextMap[activeHandle] = cleaned;
      } else {
        delete nextMap[activeHandle];
      }
      _alphaPromptDrafts[activeHandle] = cleaned;
      patchConfig({ alpha_custom_prompts: nextMap }).then(function (res) {
        if (res && res.ok) {
          setAlphaPromptStatus(cleaned ? ("Saved custom prompt for @" + activeHandle + ".") : ("Cleared custom prompt for @" + activeHandle + "."), "ok");
        } else {
          setAlphaPromptStatus((res && res.error) || "Failed to save custom prompt.", "error");
        }
        renderSettingsCard();
      });
    });

    clearBtn.addEventListener("click", function () {
      if (!activeHandle) return;
      const nextMap = Object.assign({}, _config.alpha_custom_prompts || {});
      delete nextMap[activeHandle];
      _alphaPromptDrafts[activeHandle] = "";
      patchConfig({ alpha_custom_prompts: nextMap }).then(function (res) {
        if (res && res.ok) {
          setAlphaPromptStatus("Cleared custom prompt for @" + activeHandle + ".", "ok");
        }
        renderSettingsCard();
      });
    });

    const msgEl = makeEl(
      doc,
      "div",
      "aspfp-inline-msg" + (_alphaPromptStatusKind ? (" is-" + _alphaPromptStatusKind) : ""),
      _alphaPromptStatusMsg
    );
    msgEl.setAttribute("id", "aspfpAlphaPromptStatus");
    msgEl.setAttribute("aria-live", "polite");
    wrap.appendChild(msgEl);

    return wrap;
  }

  function buildUserPfpCard(doc) {
    const card = makeEl(doc, "div", "aspfp-user-card");
    card.setAttribute("id", "aspfpUserCard");
    card.setAttribute("data-setting-row", "human-profile-picture");

    const top = makeEl(doc, "div", "aspfp-user-head");
    const preview = makeEl(doc, "div", "aspfp-user-preview");
    preview.setAttribute("id", "aspfpUserPreview");
    const fallback = makeEl(doc, "span", "", "Y");
    fallback.setAttribute("aria-hidden", "true");
    preview.appendChild(fallback);

    const ready = hasUserAvatar();
    if (ready) {
      const img = doc.createElement("img");
      img.src = resolveUserAvatarSrc();
      img.alt = "Your custom profile picture";
      img.loading = "lazy";
      img.decoding = "async";
      img.addEventListener("error", function () {
        _userImgFailed = true;
        if (img.parentNode) img.parentNode.removeChild(img);
        applyUserAvatar();
      });
      preview.appendChild(img);
    }
    top.appendChild(preview);

    const meta = makeEl(doc, "div", "aspfp-user-meta");
    meta.appendChild(makeEl(doc, "h3", "aspfp-user-title", "Your Profile Picture (Human / CEO)"));
    meta.appendChild(makeEl(
      doc,
      "p",
      "aspfp-user-sub",
      "Upload a PNG, JPEG, or WebP (max 5 MB, cropped to 512\u00D7512 WebP) or generate a custom portrait using $0 Antigravity Nano Banana."
    ));
    top.appendChild(meta);

    const badge = makeEl(
      doc,
      "span",
      "aspfp-alpha-badge" + (ready ? " is-ready" : ""),
      ready ? "Custom" : "Default"
    );
    badge.setAttribute("id", "aspfpUserBadge");
    top.appendChild(badge);
    card.appendChild(top);

    const controls = makeEl(doc, "div", "aspfp-user-controls");

    const fileInput = doc.createElement("input");
    fileInput.type = "file";
    fileInput.id = "aspfpUserFileInput";
    fileInput.className = "aspfp-user-file-input";
    fileInput.accept = "image/png,image/jpeg,image/webp";
    fileInput.disabled = _userBusy;
    fileInput.addEventListener("change", function () {
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;
      const mime = String(file.type || "").toLowerCase();
      if (mime && !ALLOWED_USER_MIMES.has(mime)) {
        setUserStatus("Only PNG, JPEG, and WebP images are supported (no SVG/HTML).", "error");
        renderSettingsCard();
        return;
      }
      if (file.size > MAX_USER_UPLOAD_BYTES) {
        setUserStatus("Image exceeds the 5 MB limit.", "error");
        renderSettingsCard();
        return;
      }
      const w = winOf();
      const Reader = (w && w.FileReader) || (typeof FileReader !== "undefined" ? FileReader : null);
      if (!Reader) {
        setUserStatus("File reading is unavailable in this browser.", "error");
        renderSettingsCard();
        return;
      }
      const reader = new Reader();
      reader.onload = function () {
        uploadUserAvatar({ data_url: String(reader.result || ""), filename: file.name || "" });
      };
      reader.onerror = function () {
        setUserStatus("Could not read selected file.", "error");
        renderSettingsCard();
      };
      reader.readAsDataURL(file);
      fileInput.value = "";
    });
    controls.appendChild(fileInput);

    const uploadBtn = makeEl(doc, "button", "aspfp-btn aspfp-btn-sm", "Upload Image");
    uploadBtn.type = "button";
    uploadBtn.id = "aspfpUserUploadBtn";
    uploadBtn.disabled = _userBusy;
    uploadBtn.addEventListener("click", function () {
      if (typeof fileInput.click === "function") fileInput.click();
    });
    controls.appendChild(uploadBtn);

    const promptWrap = makeEl(doc, "div", "aspfp-prompt-field");
    const promptInput = doc.createElement("textarea");
    promptInput.id = "aspfpUserPromptInput";
    promptInput.className = "aspfp-user-prompt-input aspfp-textarea";
    promptInput.rows = 2;
    promptInput.placeholder = "Optional portrait cues (e.g. glasses, warm studio light, editorial lighting)…";
    promptInput.maxLength = MAX_USER_PROMPT_CHARS;
    promptInput.autocomplete = "off";
    promptInput.disabled = _userBusy;
    promptInput.value = _userPromptDraft;

    const userCount = makeEl(
      doc,
      "span",
      "aspfp-char-count",
      String(_userPromptDraft.length) + " / " + MAX_USER_PROMPT_CHARS
    );
    userCount.setAttribute("id", "aspfpUserPromptCount");
    promptInput.addEventListener("input", function () {
      _userPromptDraft = String(promptInput.value || "").slice(0, MAX_USER_PROMPT_CHARS);
      userCount.textContent = String(_userPromptDraft.length) + " / " + MAX_USER_PROMPT_CHARS;
    });
    promptWrap.appendChild(promptInput);
    promptWrap.appendChild(userCount);
    controls.appendChild(promptWrap);

    const genBtn = makeEl(
      doc,
      "button",
      "aspfp-btn aspfp-btn-primary aspfp-btn-sm",
      _userBusy ? "Working…" : "Generate Portrait"
    );
    genBtn.type = "button";
    genBtn.id = "aspfpUserGenBtn";
    genBtn.disabled = _userBusy;
    genBtn.addEventListener("click", function () {
      generateUserAvatar(promptInput.value);
    });
    controls.appendChild(genBtn);

    const resetBtn = makeEl(doc, "button", "aspfp-btn aspfp-btn-sm", "Reset to Default");
    resetBtn.type = "button";
    resetBtn.id = "aspfpUserResetBtn";
    resetBtn.disabled = _userBusy || !ready;
    resetBtn.addEventListener("click", function () {
      resetUserAvatar();
    });
    controls.appendChild(resetBtn);

    card.appendChild(controls);

    const statusEl = makeEl(
      doc,
      "div",
      "aspfp-inline-msg" + (_userStatusKind ? (" is-" + _userStatusKind) : ""),
      _userStatusMsg
    );
    statusEl.setAttribute("id", "aspfpUserStatus");
    statusEl.setAttribute("role", "status");
    statusEl.setAttribute("aria-live", "polite");
    card.appendChild(statusEl);

    return card;
  }

  function removeStyleWord(word) {
    const target = sanitizeStyleWord(word);
    if (!target) return Promise.resolve({ ok: false });
    const next = _config.style_words.filter(function (w) { return w !== target; });
    setChipMsg(next.length ? ("Saved style: " + next.join(", ")) : "Cleared style words.", "ok");
    return patchConfig({ style_words: next });
  }

  // ---------------------------------------------------------------------------
  // Live Avatar Overlay & Accessible Hover/Focus Tooltip
  // ---------------------------------------------------------------------------

  function isNonAlphaWorkerRole(rawRole) {
    const role = String(rawRole || "").trim().toLowerCase();
    return role === "pup" || role === "beta" || role === "reviewer" || role === "worker";
  }

  function seatListHandleFallback(seats, idSet) {
    if (!Array.isArray(seats)) return "";
    for (let i = 0; i < seats.length; i += 1) {
      const seat = seats[i];
      if (!seat || typeof seat !== "object") continue;
      const sTid = seat.thread_id ? String(seat.thread_id).trim() : "";
      if (sTid && idSet.has(sTid)) {
        const sh = normalizeHandle(seat.handle || seat.alpha_handle || "");
        if (sh) return sh;
      }
    }
    return "";
  }

  function parsePrefixNameFallback(rawTitle) {
    let text = String(rawTitle === null || rawTitle === undefined ? "" : rawTitle).trim();
    if (!text) return "";
    text = text.replace(/^[^A-Za-z0-9\[(@]+/, "").trim();
    text = text.replace(/^[\[\(]\s*[^\]\)]{1,20}\s*[\]\)]\s*/g, "").trim();
    if (!text) return "";
    const parts = text.split(/\s*(?:·|—|–|\||:|\s-\s)\s*/);
    let head = String(parts[0] || "").trim().replace(/^@+/, "");
    head = head.split(/\s+\(/)[0].trim();
    if (!head) return "";
    const words = head.split(/\s+/).filter(Boolean);
    if (words.length > 2 || (words.length === 2 && parts.length < 2)) return "";
    if (!/^[A-Za-z][A-Za-z0-9'’-]{1,22}(?:\s+[A-Za-z][A-Za-z0-9'’-]{1,20})?$/.test(head)) return "";
    return head;
  }

  function resolveHandleFromStateFallback(threadId, sessionHint, st) {
    const idSet = new Set();
    const visited = new Set();
    const queue = [];

    function enqueueId(raw) {
      const s = String(raw || "").trim();
      if (!s) return;
      idSet.add(s);
      if (!visited.has(s)) queue.push(s);
      if (s.indexOf("harness:") === 0) {
        const bare = s.slice("harness:".length).trim();
        if (bare) {
          idSet.add(bare);
          if (!visited.has(bare)) queue.push(bare);
        }
      } else if (s.indexOf(":") === -1) {
        const prefixed = "harness:" + s;
        idSet.add(prefixed);
        if (!visited.has(prefixed)) queue.push(prefixed);
      }
    }

    if (sessionHint && typeof sessionHint === "object") {
      const directH = normalizeHandle(sessionHint.alpha_handle || sessionHint.lead_alpha_handle || "");
      if (directH) return directH;
      if (sessionHint.id) enqueueId(sessionHint.id);
      if (Array.isArray(sessionHint.alias_ids)) {
        for (let i = 0; i < sessionHint.alias_ids.length; i += 1) {
          if (sessionHint.alias_ids[i]) enqueueId(sessionHint.alias_ids[i]);
        }
      }
      if (sessionHint.rotated_from) enqueueId(sessionHint.rotated_from);
    }
    enqueueId(threadId);
    if (!idSet.size) return "";

    if (st && Array.isArray(st.sessions) && st.sessions.length) {
      const byId = new Map();
      for (let i = 0; i < st.sessions.length; i += 1) {
        const s = st.sessions[i];
        if (!s || typeof s !== "object") continue;
        const sid = s.id ? String(s.id).trim() : "";
        if (sid && !byId.has(sid)) byId.set(sid, s);
        const rid = s.run_id ? String(s.run_id).trim() : "";
        if (rid) {
          if (!byId.has(rid)) byId.set(rid, s);
          const pref = "harness:" + rid;
          if (!byId.has(pref)) byId.set(pref, s);
        }
        if (Array.isArray(s.alias_ids)) {
          for (let j = 0; j < s.alias_ids.length; j += 1) {
            const aid = s.alias_ids[j] ? String(s.alias_ids[j]).trim() : "";
            if (aid && !byId.has(aid)) byId.set(aid, s);
          }
        }
      }
      let hops = 0;
      const MAX_HOPS = 64;
      while (queue.length && hops < MAX_HOPS) {
        const cur = queue.shift();
        if (!cur || visited.has(cur)) continue;
        visited.add(cur);
        hops += 1;
        const s = byId.get(cur);
        if (!s) continue;
        if (s.id) enqueueId(s.id);
        if (Array.isArray(s.alias_ids)) {
          for (let j = 0; j < s.alias_ids.length; j += 1) {
            if (s.alias_ids[j]) enqueueId(s.alias_ids[j]);
          }
        }
        const sh = normalizeHandle(s.alpha_handle || s.lead_alpha_handle || "");
        if (sh) return sh;
        if (s.rotated_from) enqueueId(s.rotated_from);
      }
    }

    if (st && st.denLead && typeof st.denLead === "object") {
      const dl = st.denLead;
      const dlTid = dl.thread_id ? String(dl.thread_id).trim() : "";
      if (dlTid && idSet.has(dlTid)) {
        const dh = normalizeHandle(dl.alpha_handle || (dl.alpha && dl.alpha.handle) || "");
        if (dh) return dh;
      }
    }

    if (st && Array.isArray(st.projects)) {
      for (let i = 0; i < st.projects.length; i += 1) {
        const proj = st.projects[i];
        if (!proj || typeof proj !== "object") continue;
        const pTid = proj.lead_thread_id ? String(proj.lead_thread_id).trim() : "";
        if (pTid && idSet.has(pTid)) {
          const ph = normalizeHandle(proj.lead_alpha_handle || "");
          if (ph) return ph;
        }
        const pSeat = seatListHandleFallback(proj.alpha_seats, idSet) || seatListHandleFallback(proj.domain_alphas, idSet);
        if (pSeat) return pSeat;
        if (Array.isArray(proj.packs)) {
          for (let j = 0; j < proj.packs.length; j += 1) {
            const pk = proj.packs[j];
            if (!pk || typeof pk !== "object") continue;
            const pkTid = pk.lead_thread_id ? String(pk.lead_thread_id).trim() : "";
            if (pkTid && idSet.has(pkTid)) {
              const pkh = normalizeHandle(pk.lead_alpha_handle || "");
              if (pkh) return pkh;
            }
            const pkSeat = seatListHandleFallback(pk.domain_alphas, idSet) || seatListHandleFallback(pk.alpha_seats, idSet);
            if (pkSeat) return pkSeat;
          }
        }
      }
    }

    const alphaList = getAlphasList();
    for (let i = 0; i < alphaList.length; i += 1) {
      const a = alphaList[i];
      if (!a || typeof a !== "object") continue;
      const ah = normalizeHandle(a.handle || "");
      if (!ah) continue;
      const tids = [a.thread_id, a.active_thread_id, a.session_id];
      for (let k = 0; k < tids.length; k += 1) {
        const atid = tids[k] ? String(tids[k]).trim() : "";
        if (atid && idSet.has(atid)) return ah;
      }
    }

    if (sessionHint && typeof sessionHint === "object" && !isNonAlphaWorkerRole(sessionHint.role || sessionHint.tier || "")) {
      const titles = [sessionHint.display_title, sessionHint.title, sessionHint.label];
      for (let t = 0; t < titles.length; t += 1) {
        const prefix = parsePrefixNameFallback(titles[t]).toLowerCase();
        if (!prefix) continue;
        for (let i = 0; i < alphaList.length; i += 1) {
          const a = alphaList[i];
          if (!a || typeof a !== "object") continue;
          const ah = normalizeHandle(a.handle || "");
          if (!ah) continue;
          if (String(a.name || "").trim().toLowerCase() === prefix) return ah;
        }
      }
    }
    return "";
  }

  function resolveHandleForSessionId(sid, st) {
    const cleanId = String(sid || "").trim();
    if (!cleanId) return "";
    const sessions = (st && Array.isArray(st.sessions)) ? st.sessions : [];
    let sess = null;
    for (let i = 0; i < sessions.length; i += 1) {
      const s = sessions[i];
      if (!s || typeof s !== "object") continue;
      if (String(s.id || "") === cleanId) {
        sess = s;
        break;
      }
      if (Array.isArray(s.alias_ids) && s.alias_ids.indexOf(cleanId) !== -1) {
        sess = s;
        break;
      }
    }
    const meta = sess || { id: cleanId };
    const picker = (root && root.WolfeDenEmojiPfpPicker) ? root.WolfeDenEmojiPfpPicker : null;
    const alphaList = getAlphasList();
    if (picker && typeof picker.resolveTargetForMeta === "function") {
      try {
        const target = picker.resolveTargetForMeta(meta, alphaList);
        if (target && target.handle) return normalizeHandle(target.handle);
      } catch (_) {}
    }
    if (picker && typeof picker.resolveHandleFromState === "function") {
      try {
        const h = normalizeHandle(picker.resolveHandleFromState(cleanId, meta.alias_ids, st));
        if (h) return h;
      } catch (_) {}
    }
    return resolveHandleFromStateFallback(cleanId, meta, st);
  }

  function resolveHandleForNode(node) {
    if (!node || typeof node.getAttribute !== "function") return "";
    const direct = normalizeHandle(
      node.getAttribute("data-epfp-handle") ||
      node.getAttribute("data-alpha-handle") ||
      ""
    );
    if (direct) return direct;

    const st = stateOf();
    const nodeThread = String(node.getAttribute("data-epfp-thread") || "").trim();

    // Look up Bridge burst parent sender key ("handle:wolfe" or "wolfe").
    if (typeof node.closest === "function") {
      const burst = node.closest(".bbg-burst[data-bbg-sender]");
      if (burst) {
        const sender = String(burst.getAttribute("data-bbg-sender") || "").trim();
        const m = sender.match(/^handle:(.+)$/i);
        const h = normalizeHandle(m ? m[1] : sender);
        if (h) return h;
      }
      // Look up Team Den roster row or sidebar session via shared resolver.
      const row = node.closest(".td-roster-row[data-roster-session], .session-item[data-id]");
      if (row) {
        const sid = row.getAttribute("data-roster-session") || row.getAttribute("data-id") || "";
        const h = resolveHandleForSessionId(sid, st);
        if (h) return h;
      }
      // Council speaker text fallback ("Wolfe @wolfe").
      const speaker = node.closest(".council-speaker");
      if (speaker && speaker.textContent) {
        const match = String(speaker.textContent).match(/@([a-z0-9][a-z0-9_-]{0,31})/i);
        if (match) return normalizeHandle(match[1]);
      }
    }
    if (nodeThread) {
      const h = resolveHandleForSessionId(nodeThread, st);
      if (h) return h;
    }
    return "";
  }

  function removeOverlayFromNode(node) {
    if (!node) return;
    if (node.classList) node.classList.remove("has-aspfp-img");
    if (typeof node.querySelectorAll === "function") {
      const imgs = node.querySelectorAll(".aspfp-img");
      for (let i = 0; i < imgs.length; i += 1) {
        const img = imgs[i];
        if (img && img.parentNode) img.parentNode.removeChild(img);
      }
    } else if (typeof node.querySelector === "function") {
      const img = node.querySelector(".aspfp-img");
      if (img && img.parentNode) img.parentNode.removeChild(img);
    }
    restoreOverlayFallback(node);
    if (typeof node.getAttribute === "function" && node.getAttribute("data-aspfp-handle")) {
      const origTitle = node.getAttribute("data-aspfp-orig-title");
      if (origTitle !== null && origTitle !== undefined) {
        if (origTitle) node.setAttribute("title", origTitle);
        else node.removeAttribute("title");
        node.removeAttribute("data-aspfp-orig-title");
      }
      node.removeAttribute("data-aspfp-handle");
      node.removeAttribute("data-aspfp-desc");
    }
    if (typeof node.removeAttribute === "function") node.removeAttribute("data-aspfp-fallback");
  }

  // ---------------------------------------------------------------------------
  // wp-9sh: overlay fallback bookkeeping
  //
  // A host carrying `has-aspfp-img` has its font-size/color zeroed by CSS so only
  // the portrait shows. When the <img> is dropped — 404, network failure, or a
  // host that swapped Alpha identity — the marker class and the <img> must both
  // go and the emoji/initial glyph must be visible again, otherwise the slot
  // renders as an empty circle (or a broken-image icon).
  // ---------------------------------------------------------------------------

  /** Stash the glyph the overlay is about to hide, once, before it is added. */
  function stashOverlayFallback(node) {
    if (!node || typeof node.getAttribute !== "function") return;
    if (node.getAttribute("data-aspfp-fallback") !== null) return;
    const glyph = String(node.textContent || "").trim();
    if (glyph) node.setAttribute("data-aspfp-fallback", glyph);
  }

  /** Re-show the stashed glyph, but never over text some other module just wrote. */
  function restoreOverlayFallback(node) {
    if (!node || typeof node.getAttribute !== "function") return;
    const glyph = node.getAttribute("data-aspfp-fallback");
    if (!glyph) return;
    if (!String(node.textContent || "").trim()) node.textContent = glyph;
  }

  /** Drop a host's portrait overlay (class first so the glyph shows at once). */
  function stripOverlay(node, doc) {
    if (!node) return;
    if (node.classList) node.classList.remove("has-aspfp-img");
    const imgs = (node.querySelectorAll && doc && typeof doc.createElement === "function")
      ? node.querySelectorAll(".aspfp-img")
      : null;
    if (imgs) {
      for (let i = 0; i < imgs.length; i += 1) {
        const img = imgs[i];
        if (img && img.parentNode) img.parentNode.removeChild(img);
      }
    }
    restoreOverlayFallback(node);
  }

  /** True for a node this module is allowed to decorate (an avatar host). */
  function isAvatarHost(node) {
    return Boolean(node && typeof node.matches === "function" && node.matches(AVATAR_SELECTOR));
  }

  /**
   * Split a ``class`` attribute value into a deduped token list.
   *
   * The overlay marker is what the observer actually cares about, and the host
   * is rewritten on every app frame (the thread header in particular), so
   * comparing tokens rather than raw strings keeps a reordered — but equivalent
   * — ``className`` write from looking like a real change.
   *
   * ``classList.add()`` / ``setAttribute()`` emit a MutationRecord even when
   * they change nothing, which is why the observer compares values instead of
   * trusting the record (see the callback in init()).
   */
  function classTokens(value) {
    const seen = {};
    const parts = String(value === null || value === undefined ? "" : value).split(/\s+/);
    const out = [];
    for (let i = 0; i < parts.length; i += 1) {
      const token = parts[i];
      if (!token || seen[token]) continue;
      seen[token] = true;
      out.push(token);
    }
    out.sort();
    return out.join(" ");
  }

  /**
   * True when a host still shows a portrait rendered for a *different* Alpha
   * than the one its ``data-epfp-*`` wiring now names — the stale-overlay case
   * that leaves thread A's face on thread B's header (wp-9sh).
   */
  function overlayHandleMismatch(node) {
    if (!node || typeof node.querySelector !== "function" || typeof node.getAttribute !== "function") {
      return false;
    }
    const img = node.querySelector(".aspfp-img");
    if (!img || typeof img.getAttribute !== "function") return false;
    const shown = normalizeHandle(img.getAttribute("data-aspfp-img-handle") || "");
    if (!shown) return false;
    const wanted = normalizeHandle(
      node.getAttribute("data-epfp-handle") ||
      node.getAttribute("data-alpha-handle") ||
      ""
    );
    return shown !== wanted;
  }

  function applyUserAvatar(doc) {
    const d = doc || docOf();
    if (!d || typeof d.querySelectorAll !== "function") return;
    const nodes = d.querySelectorAll(USER_AVATAR_SELECTOR);
    const ready = hasUserAvatar();
    const src = ready ? resolveUserAvatarSrc() : "";

    for (let i = 0; i < nodes.length; i += 1) {
      const node = nodes[i];
      if (!node || (node.closest && node.closest("#" + MOUNT_ID))) continue;
      if (!ready || !src) {
        if (node.classList) {
          node.classList.remove("has-aspfp-img");
          node.classList.remove("has-aspfp-user-img");
        }
        const stale = typeof node.querySelector === "function" ? node.querySelector(".aspfp-user-img") : null;
        if (stale && stale.parentNode) stale.parentNode.removeChild(stale);
        // Same as the Alpha path: the overlay zeroes the glyph, so dropping it
        // without restoring the text leaves a blank circle (wp-9sh).
        restoreOverlayFallback(node);
        continue;
      }
      let img = typeof node.querySelector === "function" ? node.querySelector(".aspfp-user-img") : null;
      stashOverlayFallback(node);
      if (!img) {
        img = d.createElement("img");
        img.className = "aspfp-img aspfp-user-img";
        img.alt = "Your profile picture";
        img.setAttribute("loading", "lazy");
        img.setAttribute("decoding", "async");
        img.setAttribute("data-aspfp-user-img", "1");
        img.addEventListener("error", function () {
          _userImgFailed = true;
          if (img.parentNode) img.parentNode.removeChild(img);
          if (node.classList) {
            node.classList.remove("has-aspfp-img");
            node.classList.remove("has-aspfp-user-img");
          }
          // No portrait means the zeroed font-size must go too, or the slot
          // renders as a blank circle instead of the emoji / initial (wp-9sh).
          restoreOverlayFallback(node);
        });
        node.appendChild(img);
      }
      if (img.getAttribute("src") !== src) img.setAttribute("src", src);
      if (node.classList) {
        node.classList.add("has-aspfp-img");
        node.classList.add("has-aspfp-user-img");
      }
    }
  }

  function applyLiveAvatars(doc) {
    const d = doc || docOf();
    if (!d || typeof d.querySelectorAll !== "function") return;
    applyUserAvatar(d);
    const nodes = d.querySelectorAll(AVATAR_SELECTOR);
    const enabled = Boolean(_config.alpha_auto_pfp_enabled);

    for (let i = 0; i < nodes.length; i += 1) {
      const node = nodes[i];
      if (!node || (node.closest && node.closest("#" + MOUNT_ID))) continue;
      if (!enabled) {
        removeOverlayFromNode(node);
        continue;
      }
      // wp-9sh: a host whose wiring now names a different Alpha than the
      // portrait it still shows is carrying a stale overlay. Tear it down and
      // fall back, so the wrong face never survives a header re-sync even if
      // that target has no portrait of its own.
      if (overlayHandleMismatch(node)) stripOverlay(node, d);

      const handle = resolveHandleForNode(node);
      if (!handle) {
        removeOverlayFromNode(node);
        continue;
      }

      // Lazy metadata probe (memoized so missing avatars never spam 404s).
      if (!_metaCache.has(handle) && !_metaInFlight.has(handle)) {
        const rec = findAlphaRecord(handle);
        if (!(rec && typeof rec.avatar_url === "string" && rec.avatar_url.trim())) {
          fetchAlphaMeta(handle, false);
        }
      }

      const desc = getSelfDescription(handle);
      if (desc) {
        if (node.getAttribute("data-aspfp-orig-title") === null) {
          node.setAttribute("data-aspfp-orig-title", node.getAttribute("title") || "");
        }
        node.setAttribute("data-aspfp-handle", handle);
        node.setAttribute("data-aspfp-desc", desc);
        node.setAttribute("title", alphaDisplayName(findAlphaRecord(handle), handle) + " — " + desc);
      }

      if (!hasAvailableAvatar(handle)) {
        if (node.classList) node.classList.remove("has-aspfp-img");
        const stale = typeof node.querySelector === "function" ? node.querySelector(".aspfp-img") : null;
        if (stale && stale.parentNode) stale.parentNode.removeChild(stale);
        restoreOverlayFallback(node);
        continue;
      }

      const src = resolveAvatarSrc(handle);
      let img = typeof node.querySelector === "function" ? node.querySelector(".aspfp-img") : null;
      const imgHandle = img && typeof img.getAttribute === "function"
        ? normalizeHandle(img.getAttribute("data-aspfp-img-handle") || "")
        : "";
      if (img && imgHandle && imgHandle !== normalizeHandle(handle)) {
        // Portrait belongs to a different Alpha: drop it so the new face is
        // rendered rather than the previous thread's (wp-9sh).
        if (img.parentNode) img.parentNode.removeChild(img);
        img = null;
      }
      stashOverlayFallback(node);
      if (!img) {
        img = d.createElement("img");
        img.className = "aspfp-img";
        img.alt = "";
        img.setAttribute("aria-hidden", "true");
        img.setAttribute("loading", "lazy");
        img.setAttribute("decoding", "async");
        img.setAttribute("data-aspfp-img-handle", handle);
        img.addEventListener("error", function () {
          _imgFailed.add(handle);
          if (img.parentNode) img.parentNode.removeChild(img);
          if (node.classList) node.classList.remove("has-aspfp-img");
          // The CSS zeroes the glyph behind the overlay; restore it so a 404
          // or dropped connection shows the emoji / initial, never a
          // broken-image icon or an empty circle (wp-9sh).
          restoreOverlayFallback(node);
        });
        node.appendChild(img);
      }
      if (img.getAttribute("src") !== src) img.setAttribute("src", src);
      if (img.getAttribute("data-aspfp-img-handle") !== handle) {
        img.setAttribute("data-aspfp-img-handle", handle);
      }
      if (node.classList) node.classList.add("has-aspfp-img");
    }
  }

  function ensureTooltipEl(doc) {
    if (!doc || !doc.body) return null;
    if (_tooltipEl && _tooltipEl.ownerDocument === doc) return _tooltipEl;
    const existing = doc.getElementById ? doc.getElementById(TOOLTIP_ID) : null;
    if (existing) {
      _tooltipEl = existing;
      return existing;
    }
    const tip = doc.createElement("div");
    tip.id = TOOLTIP_ID;
    tip.className = "aspfp-tooltip";
    tip.setAttribute("role", "tooltip");
    tip.setAttribute("aria-hidden", "true");
    doc.body.appendChild(tip);
    _tooltipEl = tip;
    return tip;
  }

  function measureTooltipSize(tip) {
    let w = 0;
    let h = 0;
    if (typeof tip.offsetWidth === "number" && tip.offsetWidth > 0) w = tip.offsetWidth;
    if (typeof tip.offsetHeight === "number" && tip.offsetHeight > 0) h = tip.offsetHeight;
    if ((!w || !h) && typeof tip.getBoundingClientRect === "function") {
      try {
        const r = tip.getBoundingClientRect();
        if (r) {
          if (!w && typeof r.width === "number" && r.width > 0) w = r.width;
          if (!h && typeof r.height === "number" && r.height > 0) h = r.height;
        }
      } catch (_) {}
    }
    // Headless/mock DOMs report zero layout metrics: fall back to the popover's
    // typical rendered size so clamping still keeps it on screen (wp-l4a.12).
    if (!w) w = 340;
    if (!h) h = 132;
    return { w: w, h: h };
  }

  function positionTooltip(target, tip, w) {
    if (!tip || !tip.style) return;
    const pad = TOOLTIP_VIEWPORT_PAD;
    const vw = (w && typeof w.innerWidth === "number" && w.innerWidth > 0) ? w.innerWidth : 1024;
    const vh = (w && typeof w.innerHeight === "number" && w.innerHeight > 0) ? w.innerHeight : 768;
    const dims = measureTooltipSize(tip);
    let rect = null;
    if (typeof target.getBoundingClientRect === "function") {
      try { rect = target.getBoundingClientRect(); } catch (_) { rect = null; }
    }
    const tLeft = (rect && typeof rect.left === "number") ? rect.left : pad;
    const tTop = (rect && typeof rect.top === "number") ? rect.top : pad;
    const tBottom = (rect && typeof rect.bottom === "number") ? rect.bottom : tTop;

    // Horizontal: align with the target's left edge, clamped to [pad, vw - tipW - pad].
    let left = tLeft;
    left = Math.min(Math.max(pad, left), Math.max(pad, vw - pad - dims.w));
    // Vertical: prefer below the target, flip above when it would clip, then clamp
    // to [pad, max(pad, vh - tipH - pad)] so the ~380px popover never leaves the screen.
    let top = tBottom + pad;
    if (top + dims.h > vh - pad) top = tTop - pad - dims.h;
    top = Math.min(Math.max(pad, top), Math.max(pad, vh - pad - dims.h));
    tip.style.top = Math.round(top) + "px";
    tip.style.left = Math.round(left) + "px";
  }

  function showTooltip(target) {
    const doc = docOf();
    const w = winOf();
    if (!doc || !target || typeof target.getAttribute !== "function") return;
    const handle = normalizeHandle(target.getAttribute("data-aspfp-handle") || "");
    if (!handle) return;
    // Role/persona description only (wp-l4a.12): never the image-generation
    // prompt, even if a stale data-aspfp-desc attribute still holds one.
    const desc = getSelfDescription(handle);
    if (!desc) return;
    const tip = ensureTooltipEl(doc);
    if (!tip) return;

    const rec = findAlphaRecord(handle);
    const name = alphaDisplayName(rec, handle);
    tip.textContent = "";

    // Left column: enlarged portrait (104px) with emoji/monogram fallback.
    const media = makeEl(doc, "div", "aspfp-tooltip-media");
    const imgSrc = resolveTooltipImageSrc(target, handle);
    if (imgSrc) {
      const img = doc.createElement("img");
      img.className = "aspfp-tooltip-img";
      img.setAttribute("alt", name + " portrait");
      img.setAttribute("width", String(TOOLTIP_IMG_PX));
      img.setAttribute("height", String(TOOLTIP_IMG_PX));
      img.setAttribute("loading", "eager");
      img.setAttribute("decoding", "async");
      img.addEventListener("error", function () {
        if (img.parentNode) img.parentNode.removeChild(img);
        if (typeof media.querySelector === "function" && !media.querySelector(".aspfp-tooltip-fallback")) {
          media.appendChild(makeEl(doc, "span", "aspfp-tooltip-fallback", tooltipFallbackGlyph(rec, handle)));
        }
      });
      img.setAttribute("src", imgSrc);
      media.appendChild(img);
    } else {
      media.appendChild(makeEl(doc, "span", "aspfp-tooltip-fallback", tooltipFallbackGlyph(rec, handle)));
    }
    tip.appendChild(media);

    // Right column: name, @handle, optional non-redundant role badge, description.
    const content = makeEl(doc, "div", "aspfp-tooltip-content");
    const head = makeEl(doc, "div", "aspfp-tooltip-head", name);
    head.appendChild(makeEl(doc, "span", "aspfp-tooltip-handle", "@" + handle));
    content.appendChild(head);
    const badge = tooltipBadgeText(rec, desc);
    if (badge) content.appendChild(makeEl(doc, "div", "aspfp-tooltip-badge", badge));
    content.appendChild(makeEl(doc, "div", "aspfp-tooltip-body", desc));
    tip.appendChild(content);

    _tooltipTarget = target;
    tip.setAttribute("aria-hidden", "false");
    tip.classList.add("is-open");
    positionTooltip(target, tip, w);
  }

  function hideTooltip() {
    if (_tooltipEl) {
      _tooltipEl.classList.remove("is-open");
      _tooltipEl.setAttribute("aria-hidden", "true");
    }
    _tooltipTarget = null;
  }

  function handlePointerOver(ev) {
    const t = ev && ev.target && typeof ev.target.closest === "function"
      ? ev.target.closest("[data-aspfp-handle][data-aspfp-desc]")
      : null;
    if (t && t !== _tooltipTarget) showTooltip(t);
  }

  function handlePointerOut(ev) {
    if (!_tooltipTarget) return;
    const t = ev && ev.target && typeof ev.target.closest === "function"
      ? ev.target.closest("[data-aspfp-handle][data-aspfp-desc]")
      : null;
    if (t === _tooltipTarget) hideTooltip();
  }

  function handleFocusIn(ev) {
    const t = ev && ev.target && typeof ev.target.closest === "function"
      ? ev.target.closest("[data-aspfp-handle][data-aspfp-desc]")
      : null;
    if (t) showTooltip(t);
  }

  function handleKeyDown(ev) {
    if (ev && ev.key === "Escape") hideTooltip();
  }

  function scheduleRefresh() {
    if (_refreshQueued) return;
    _refreshQueued = true;
    const w = winOf();
    const run = function () {
      _refreshQueued = false;
      applyLiveAvatars();
    };
    if (w && typeof w.requestAnimationFrame === "function") w.requestAnimationFrame(run);
    else setTimeout(run, 16);
  }

  function isOwnMutationNode(node) {
    if (!node || node.nodeType !== 1) return false;
    if (node.id === MOUNT_ID || node.id === TOOLTIP_ID) return true;
    if (node.classList && node.classList.contains("aspfp-img")) return true;
    if (typeof node.closest === "function" && node.closest("#" + MOUNT_ID)) return true;
    return false;
  }

  // ---------------------------------------------------------------------------
  // Public lifecycle API
  // ---------------------------------------------------------------------------

  function refresh(alphas) {
    if (Array.isArray(alphas)) _alphas = alphas;
    renderSettingsCard();
    if (_config.alpha_auto_pfp_enabled) prefetchVisibleAlphaMeta(false);
    applyLiveAvatars();
  }

  function init(opts) {
    if (opts && typeof opts === "object") {
      if (opts.doc) _cfg.doc = opts.doc;
      if (opts.win) _cfg.win = opts.win;
      if (typeof opts.getState === "function") _cfg.getState = opts.getState;
      if (typeof opts.fetchImpl === "function") _cfg.fetchImpl = opts.fetchImpl;
      if (opts.config && typeof opts.config === "object") applyConfigObject(opts.config);
      if (Array.isArray(opts.alphas)) _alphas = opts.alphas;
      if (typeof opts.styleSweepDebounceMs === "number" && opts.styleSweepDebounceMs >= 0) {
        _cfg.styleSweepDebounceMs = opts.styleSweepDebounceMs;
      }
    }
    const doc = docOf();
    if (!doc) return false;

    renderSettingsCard();
    if (!_listenersBound && typeof doc.addEventListener === "function") {
      doc.addEventListener("mouseenter", handlePointerOver, true);
      doc.addEventListener("mouseleave", handlePointerOut, true);
      doc.addEventListener("focusin", handleFocusIn, true);
      doc.addEventListener("focusout", hideTooltip, true);
      doc.addEventListener("keydown", handleKeyDown, true);
      _listenersBound = true;
    }

    const w = winOf();
    if (!_observer && w && typeof w.MutationObserver === "function" && doc.body) {
      // wp-9sh: the observer used to watch `childList` only, so a re-sync that
      // rewrote `class`/`text` on an *existing* avatar host — or retargeted it
      // to another Alpha — never re-triggered a refresh and the old portrait
      // stayed (or was wiped) until some unrelated mutation. Watch the
      // attributes that decide which portrait belongs on which host too.
      _observer = new w.MutationObserver(function (mutations) {
        const checkAlpha = Boolean(_config.alpha_auto_pfp_enabled);
        const checkUser = hasUserAvatar();
        if (!checkAlpha && !checkUser) return;
        for (let i = 0; i < mutations.length; i += 1) {
          const mutation = mutations[i];

          // Removals: a surviving host whose portrait was just torn out (e.g.
          // the emoji picker rewriting the header button) needs the fallback
          // restored. Deferred through scheduleRefresh so a mutation we caused
          // ourselves settles first — that keeps this from feeding back.
          const removed = mutation.removedNodes;
          if (removed && removed.length) {
            for (let j = 0; j < removed.length; j += 1) {
              const gone = removed[j];
              if (!gone || gone.nodeType !== 1 || !gone.classList) continue;
              if (gone.classList.contains("aspfp-img") && isAvatarHost(mutation.target)) {
                scheduleRefresh();
                break;
              }
            }
          }

          // Attribute writes on an avatar host: `class` (has-aspfp-img added or
          // stripped) or the `data-epfp-*` wiring naming the target Alpha.
          // A record fires even for a no-op classList/setAttribute write, so the
          // old value is compared before believing it — otherwise the header's
          // per-frame class rewrite would re-arm this observer forever.
          if (mutation.type === "attributes") {
            const node = mutation.target;
            if (!node || !isAvatarHost(node)) continue;
            const name = mutation.attributeName;
            if (name === "class") {
              if (!checkAlpha && !checkUser) continue;
              if (classTokens(mutation.oldValue) === classTokens(node.className)) continue;
            } else if (name === "data-epfp-handle" || name === "data-epfp-key" || name === "data-epfp-thread") {
              if (!checkAlpha) continue;
              if (mutation.oldValue === node.getAttribute(name)) continue;
            } else {
              continue;
            }
            scheduleRefresh();
          }

          const added = mutation.addedNodes;
          if (!added || !added.length) continue;
          for (let j = 0; j < added.length; j += 1) {
            const n = added[j];
            if (!n || n.nodeType !== 1 || isOwnMutationNode(n)) continue;
            const userMatch = checkUser && (
              (n.matches && n.matches(USER_AVATAR_SELECTOR)) ||
              (typeof n.querySelector === "function" && n.querySelector(USER_AVATAR_SELECTOR))
            );
            const alphaMatch = checkAlpha && (
              (n.matches && n.matches(AVATAR_SELECTOR)) ||
              (typeof n.querySelector === "function" && n.querySelector(AVATAR_SELECTOR))
            );
            if (userMatch || alphaMatch) {
              scheduleRefresh();
              break;
            }
          }
        }
      });
      try {
        _observer.observe(doc.body, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeOldValue: true,
          attributeFilter: ["class", "data-epfp-handle", "data-epfp-key", "data-epfp-thread"],
        });
      } catch (_) {}
    }

    if (!_configLoaded && !(opts && opts.skipFetch)) {
      loadConfig().then(function () {
        if (!_userMeta) fetchUserAvatarMeta(false);
      });
    } else {
      if (!_userMeta && !(opts && opts.skipFetch)) {
        fetchUserAvatarMeta(false);
      }
      applyLiveAvatars(doc);
    }

    _booted = true;
    return true;
  }

  function reset() {
    hideTooltip();
    const doc = docOf();
    if (_listenersBound && doc && typeof doc.removeEventListener === "function") {
      doc.removeEventListener("mouseenter", handlePointerOver, true);
      doc.removeEventListener("mouseleave", handlePointerOut, true);
      doc.removeEventListener("focusin", handleFocusIn, true);
      doc.removeEventListener("focusout", hideTooltip, true);
      doc.removeEventListener("keydown", handleKeyDown, true);
    }
    _listenersBound = false;
    if (_observer && typeof _observer.disconnect === "function") {
      try { _observer.disconnect(); } catch (_) {}
    }
    _observer = null;
    if (_tooltipEl && _tooltipEl.parentNode) _tooltipEl.parentNode.removeChild(_tooltipEl);
    _tooltipEl = null;
    _mountEl = null;
    _config = {
      alpha_auto_pfp_enabled: false,
      style_words: [],
      max_concurrent: 2,
      min_interval_sec: 15,
      size: 512,
      image_provider: PROVIDER_NANO_BANANA,
      comfyui_url: DEFAULT_COMFYUI_URL,
      comfyui_workflow_json: "",
      comfyui_workflow_path: "",
      comfyui_prompt_node: "",
      comfyui_fallback_to_nano_banana: false,
      alpha_custom_prompts: {},
      stale_style_handles: [],
      stale_style_count: 0,
    };
    _configLoaded = false;
    _alphas = [];
    _metaCache.clear();
    _metaInFlight.clear();
    _imgFailed.clear();
    _regenBusy.clear();
    clearStyleSweepTimer();
    _regenAllBusy = false;
    _sweepCancelled = false;
    _sweepDone = 0;
    _sweepTotal = 0;
    _sweepLabel = "";
    _styleUpdatedNeedsSweep = false;
    _includeHumanInSweep = false;
    _patchBusy = false;
    _statusMsg = "";
    _statusKind = "";
    _chipMsg = "";
    _chipKind = "";
    _userMeta = null;
    _userMetaInFlight = null;
    _userImgFailed = false;
    _userBusy = false;
    _userStatusMsg = "";
    _userStatusKind = "";
    _userPromptDraft = "";
    _comfyStatusMsg = "";
    _comfyStatusKind = "";
    _comfyUrlDraft = "";
    _comfyWorkflowDraft = "";
    _comfyPromptNodeDraft = "";
    _selectedAlphaPromptHandle = "";
    _alphaPromptDrafts = {};
    _alphaPromptStatusMsg = "";
    _alphaPromptStatusKind = "";
    _cfg = { doc: null, win: null, getState: null, fetchImpl: null, styleSweepDebounceMs: STYLE_SWEEP_DEBOUNCE_MS };
    _booted = false;
  }

  // Auto-boot in browser environments.
  if (typeof document !== "undefined" && document) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () {
        if (!_booted) init();
      }, { once: true });
    } else {
      setTimeout(function () {
        if (!_booted) init();
      }, 0);
    }
  }

  return {
    MOUNT_ID: MOUNT_ID,
    TOOLTIP_ID: TOOLTIP_ID,
    USER_HANDLE: USER_HANDLE,
    USER_AVATAR_SELECTOR: USER_AVATAR_SELECTOR,
    MAX_STYLE_WORDS: MAX_STYLE_WORDS,
    MAX_STYLE_WORD_CHARS: MAX_STYLE_WORD_CHARS,
    MAX_USER_PROMPT_CHARS: MAX_USER_PROMPT_CHARS,
    PROVIDER_NANO_BANANA: PROVIDER_NANO_BANANA,
    PROVIDER_LOCAL_COMFYUI: PROVIDER_LOCAL_COMFYUI,
    STYLE_SWEEP_DEBOUNCE_MS: STYLE_SWEEP_DEBOUNCE_MS,
    esc: esc,
    normalizeHandle: normalizeHandle,
    sanitizeStyleWord: sanitizeStyleWord,
    sanitizeStyleWords: sanitizeStyleWords,
    mergeStyleInput: mergeStyleInput,
    getAvatarUrl: getAvatarUrl,
    getConfig: getConfig,
    getSelfDescription: getSelfDescription,
    hasAvailableAvatar: hasAvailableAvatar,
    hasUserAvatar: hasUserAvatar,
    isHumanAvatarAiGenerated: isHumanAvatarAiGenerated,
    renderAvatarTooltipHtml: renderAvatarTooltipHtml,
    loadConfig: loadConfig,
    patchConfig: patchConfig,
    fetchAlphaMeta: fetchAlphaMeta,
    fetchUserAvatarMeta: fetchUserAvatarMeta,
    uploadUserAvatar: uploadUserAvatar,
    generateUserAvatar: generateUserAvatar,
    resetUserAvatar: resetUserAvatar,
    regenerateAlpha: regenerateAlpha,
    regenerateAll: regenerateAll,
    cancelSweep: cancelSweep,
    removeStyleWord: removeStyleWord,
    renderSettingsCard: renderSettingsCard,
    applyUserAvatar: applyUserAvatar,
    applyLiveAvatars: applyLiveAvatars,
    resolveHandleForNode: resolveHandleForNode,
    refresh: refresh,
    init: init,
    reset: reset,
  };
});
