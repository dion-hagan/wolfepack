/* WolfeDen Plugin Sandboxed Iframe UI Slot Runtime (wp-3qi.4)
 * UMD module exporting pure helpers for Node.js unit tests (module.exports)
 * and the browser plugin slot runtime (window.WolfeDenPluginSlots).
 *
 * Implements the v1 L0/L2 plugin frontend runtime specified in
 * docs/specs/wolfeden-plugin-system-spec.md (Sections 3, 4, 6, and 10):
 * - v1 extracted js/ Slot Registry (nav.primary, inbox.card.<mime>,
 *   bead.detail.tab, header.status, settings.section) + slot-bindings.json
 *   exclusive collision quarantine (no silent last-write-wins).
 * - Sandboxed iframe renderer (sandbox="allow-scripts", strictly NO
 *   allow-same-origin, strict CSP blocking external origins) with live
 *   WolfeDen dark/light CSS variable injection.
 * - ui.bridge@1 postMessage JSON-RPC 2.0 host validating source iframe,
 *   per-plugin capability allowlist, and strict /api/plugins/<id>/ fetch fence.
 * - L0 declarative CSS theme override validator (with WCAG contrast check)
 *   and schema-driven settings.section form renderer masking Tier-3 $secret
 *   vault inputs (never echoing secret values).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenPluginSlots = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const BRIDGE_PROTOCOL = "ui.bridge.v1";
  const IFRAME_SANDBOX = "allow-scripts";
  const IFRAME_CSP = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:;";
  const PLUGIN_API_PREFIX = "/api/plugins";

  const WORKSPACE_DOCK_SLOT = "workspace.dock";

  const V1_SLOTS = Object.freeze([
    "nav.primary",
    "inbox.card.<mime>",
    "bead.detail.tab",
    "header.status",
    "settings.section",
  ]);

  const V1_1_SLOTS = Object.freeze(V1_SLOTS.concat([WORKSPACE_DOCK_SLOT]));

  const V1_EXACT_SLOTS = new Set([
    "nav.primary",
    "bead.detail.tab",
    "header.status",
    "settings.section",
    WORKSPACE_DOCK_SLOT,
  ]);

  const V2_ONLY_SLOTS = new Set([
    "thread.card",
    "cockpit.widget",
    "command.palette",
  ]);

  const THEME_TOKEN_KEYS = Object.freeze([
    "--bg",
    "--surface",
    "--surface-2",
    "--border",
    "--text",
    "--muted",
    "--accent",
    "--ok",
    "--warn",
    "--danger",
  ]);

  const THEME_TOKEN_SET = new Set(THEME_TOKEN_KEYS);

  const DEFAULT_THEME_TOKENS = Object.freeze({
    dark: Object.freeze({
      "--bg": "#0b0a09",
      "--surface": "#191613",
      "--surface-2": "#1c1814",
      "--border": "rgba(245, 239, 230, 0.10)",
      "--text": "#f4eee5",
      "--muted": "#8c8276",
      "--accent": "#e8863e",
      "--ok": "#58c285",
      "--warn": "#f59e0b",
      "--danger": "#eb7368",
    }),
    light: Object.freeze({
      "--bg": "#f8f5ef",
      "--surface": "#fdfbf7",
      "--surface-2": "#f0ebe2",
      "--border": "rgba(24, 20, 16, 0.11)",
      "--text": "#171310",
      "--muted": "#675c51",
      "--accent": "#bf4f12",
      "--ok": "#177240",
      "--warn": "#b45309",
      "--danger": "#b42b23",
    }),
  });

  const BRIDGE_CAPABILITIES = Object.freeze([
    "resize",
    "theme.read",
    "api.fetch",
    "toast",
  ]);

  const BRIDGE_CAPABILITY_SET = new Set(BRIDGE_CAPABILITIES);
  const DEFAULT_CAPABILITIES = Object.freeze(["resize", "theme.read"]);

  const ALLOWED_FETCH_METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]);
  const FORBIDDEN_FETCH_HEADERS = new Set([
    "host",
    "authorization",
    "cookie",
    "set-cookie",
    "x-wolfeden-human-token",
    "x-wolfeden-scope",
    "x-wolfeden-actor",
    "x-wolfeden-role",
    "x-wolfeden-thread-id",
  ]);

  const RESERVED_CORE_PREFIXES = Object.freeze([
    "/api/beads",
    "/api/permissions",
    "/api/updates",
    "/api/pulse",
  ]);

  const PLUGIN_ID_RE = /^[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)+$/;
  const INBOX_CARD_SLOT_RE = /^inbox\.card\.[a-z0-9][a-z0-9.+/_-]*$/i;
  const SAFE_HEX_RE = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i;
  const SAFE_RGB_RE = /^rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)$/i;
  const SAFE_HSL_RE = /^hsla?\(\s*\d{1,3}(?:\.\d+)?\s*,\s*\d{1,3}(?:\.\d+)?%\s*,\s*\d{1,3}(?:\.\d+)?%(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)$/i;
  const SAFE_REF_RE = /^[A-Za-z0-9._:-]+$/;
  const SAFE_TOAST_KINDS = new Set(["info", "ok", "warn", "danger"]);
  const MIN_IFRAME_HEIGHT = 24;
  const MAX_IFRAME_HEIGHT = 4000;
  const MAX_TOAST_LEN = 240;
  // S3: hard cap on ui.bridge@1 api.fetch response bodies (1 MiB, in UTF-8
  // bytes) so a hostile or runaway plugin endpoint cannot exhaust the host.
  const MAX_FETCH_RESPONSE_BYTES = 1024 * 1024;

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function utf8ByteLength(str) {
    // Byte length of a string for the 1 MiB bridge response cap (S3).
    if (typeof TextEncoder === "function") {
      return new TextEncoder().encode(String(str == null ? "" : str)).length;
    }
    return String(str == null ? "" : str).length; // legacy fallback: UTF-16 units
  }

  function validatePluginId(pluginId) {
    const raw = String(pluginId || "").trim();
    if (!raw || raw.length > 128 || raw.indexOf("..") !== -1 || !PLUGIN_ID_RE.test(raw)) {
      return null;
    }
    return raw;
  }

  function isSupportedSlot(slotName) {
    const raw = String(slotName || "").trim();
    if (!raw || raw.indexOf("..") !== -1 || /\s/.test(raw)) return false;
    if (V1_EXACT_SLOTS.has(raw)) return true;
    return INBOX_CARD_SLOT_RE.test(raw);
  }

  function isExclusiveSlotByDefault(slotName) {
    const raw = String(slotName || "").trim();
    return raw === WORKSPACE_DOCK_SLOT || INBOX_CARD_SLOT_RE.test(raw);
  }

  function normalizeThemeName(theme) {
    return String(theme || "").trim().toLowerCase() === "dark" ? "dark" : "light";
  }

  // -------------------------------------------------------------------------
  // L0 Declarative Theme Token Validation & Contrast Checking
  // -------------------------------------------------------------------------

  function isSafeColorValue(val) {
    const s = String(val || "").trim();
    if (!s || s.length > 64) return false;
    const lower = s.toLowerCase();
    if (
      lower.indexOf("url(") !== -1 ||
      lower.indexOf("expression(") !== -1 ||
      s.indexOf(";") !== -1 ||
      s.indexOf("{") !== -1 ||
      s.indexOf("}") !== -1
    ) {
      return false;
    }
    return SAFE_HEX_RE.test(s) || SAFE_RGB_RE.test(s) || SAFE_HSL_RE.test(s);
  }

  function parseCssColor(val) {
    const s = String(val || "").trim();
    const hexMatch = SAFE_HEX_RE.exec(s);
    if (hexMatch) {
      const hex = hexMatch[1];
      if (hex.length === 3) {
        return {
          r: parseInt(hex[0] + hex[0], 16),
          g: parseInt(hex[1] + hex[1], 16),
          b: parseInt(hex[2] + hex[2], 16),
        };
      }
      return {
        r: parseInt(hex.slice(0, 2), 16),
        g: parseInt(hex.slice(2, 4), 16),
        b: parseInt(hex.slice(4, 6), 16),
      };
    }
    const rgbMatch = /^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\)$/i.exec(s);
    if (rgbMatch) {
      const r = Math.min(255, parseInt(rgbMatch[1], 10));
      const g = Math.min(255, parseInt(rgbMatch[2], 10));
      const b = Math.min(255, parseInt(rgbMatch[3], 10));
      return { r: r, g: g, b: b };
    }
    return null;
  }

  function _channelLuminance(channel) {
    const c = channel / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  }

  function relativeLuminance(rgb) {
    if (!rgb) return null;
    return (
      0.2126 * _channelLuminance(rgb.r) +
      0.7152 * _channelLuminance(rgb.g) +
      0.0722 * _channelLuminance(rgb.b)
    );
  }

  function contrastRatio(fgVal, bgVal) {
    const fg = relativeLuminance(parseCssColor(fgVal));
    const bg = relativeLuminance(parseCssColor(bgVal));
    if (fg === null || bg === null) return null;
    const lighter = Math.max(fg, bg);
    const darker = Math.min(fg, bg);
    return Number(((lighter + 0.05) / (darker + 0.05)).toFixed(2));
  }

  function resolveThemeTokens(theme, customTokens) {
    const norm = normalizeThemeName(theme);
    const base = Object.assign({}, DEFAULT_THEME_TOKENS[norm]);
    if (customTokens && typeof customTokens === "object") {
      for (let i = 0; i < THEME_TOKEN_KEYS.length; i += 1) {
        const key = THEME_TOKEN_KEYS[i];
        const raw = customTokens[key];
        if (raw && isSafeColorValue(raw)) {
          base[key] = String(raw).trim();
        }
      }
    }
    return base;
  }

  function readActiveThemeTokens(doc) {
    const d = doc || (typeof document !== "undefined" ? document : null);
    let theme = "light";
    const overrides = {};
    if (d && d.documentElement) {
      theme = normalizeThemeName(d.documentElement.getAttribute("data-theme"));
      const win = (typeof window !== "undefined" && window) ? window : null;
      if (win && typeof win.getComputedStyle === "function") {
        try {
          const cs = win.getComputedStyle(d.documentElement);
          for (let i = 0; i < THEME_TOKEN_KEYS.length; i += 1) {
            const key = THEME_TOKEN_KEYS[i];
            const val = cs.getPropertyValue(key);
            if (val && isSafeColorValue(val)) {
              overrides[key] = val.trim();
            }
          }
        } catch (_) {}
      }
    }
    return {
      theme: theme,
      tokens: resolveThemeTokens(theme, overrides),
    };
  }

  function validateThemeOverride(overrides, baseTokens) {
    const base = Object.assign({}, DEFAULT_THEME_TOKENS.light, baseTokens || {});
    const validTokens = {};
    const rejected = [];
    const input = overrides && typeof overrides === "object" ? overrides : {};
    const keys = Object.keys(input);
    for (let i = 0; i < keys.length; i += 1) {
      const key = keys[i];
      if (!THEME_TOKEN_SET.has(key)) {
        rejected.push({ key: key, reason: "disallowed_token" });
        continue;
      }
      const raw = String(input[key] == null ? "" : input[key]).trim();
      if (!isSafeColorValue(raw)) {
        rejected.push({ key: key, reason: "invalid_color" });
        continue;
      }
      validTokens[key] = raw;
      base[key] = raw;
    }

    const contrast = {
      textOnBg: contrastRatio(base["--text"], base["--bg"]),
      textOnSurface: contrastRatio(base["--text"], base["--surface"]),
      mutedOnBg: contrastRatio(base["--muted"], base["--bg"]),
    };
    const contrastIssues = [];
    if (contrast.textOnBg !== null && contrast.textOnBg < 4.5) {
      contrastIssues.push("--text on --bg contrast " + contrast.textOnBg + " < 4.5");
    }
    if (contrast.textOnSurface !== null && contrast.textOnSurface < 4.5) {
      contrastIssues.push("--text on --surface contrast " + contrast.textOnSurface + " < 4.5");
    }
    if (contrast.mutedOnBg !== null && contrast.mutedOnBg < 3.0) {
      contrastIssues.push("--muted on --bg contrast " + contrast.mutedOnBg + " < 3.0");
    }

    return {
      ok: rejected.length === 0 && contrastIssues.length === 0,
      validTokens: validTokens,
      mergedTokens: resolveThemeTokens("light", base),
      rejected: rejected,
      contrast: contrast,
      contrastIssues: contrastIssues,
    };
  }

  function applyL0Theme(overrides, doc, opts) {
    const d = doc || (typeof document !== "undefined" ? document : null);
    const options = opts || {};
    const active = readActiveThemeTokens(d);
    const check = validateThemeOverride(overrides, active.tokens);
    if (!check.ok && !options.allowPartial) {
      return { applied: false, theme: active.theme, validation: check };
    }
    const targetEl = (d && d.documentElement) || null;
    if (targetEl && targetEl.style && typeof targetEl.style.setProperty === "function") {
      const keys = Object.keys(check.validTokens);
      for (let i = 0; i < keys.length; i += 1) {
        targetEl.style.setProperty(keys[i], check.validTokens[keys[i]]);
      }
    }
    if (options.bridge && typeof options.bridge.broadcastTheme === "function") {
      const updated = resolveThemeTokens(active.theme, Object.assign({}, active.tokens, check.validTokens));
      options.bridge.broadcastTheme(active.theme, updated);
    }
    return { applied: true, theme: active.theme, validation: check };
  }

  function buildThemeStyleBlock(theme, tokens) {
    const norm = normalizeThemeName(theme);
    const resolved = resolveThemeTokens(norm, tokens);
    const lines = THEME_TOKEN_KEYS.map(function (key) {
      return "  " + key + ": " + resolved[key] + ";";
    });
    return (
      ':root, :root[data-theme="' + norm + '"] {\n' +
      "  color-scheme: " + norm + ";\n" +
      lines.join("\n") + "\n" +
      "}\n" +
      "html, body {\n" +
      "  margin: 0;\n" +
      "  padding: 0;\n" +
      "  background: transparent;\n" +
      "  color: var(--text);\n" +
      "  font-family: -apple-system, BlinkMacSystemFont, \"Segoe UI\", Roboto, sans-serif;\n" +
      "}"
    );
  }

  // -------------------------------------------------------------------------
  // v1 Slot Registry & slot-bindings.json Collision Quarantine
  // -------------------------------------------------------------------------

  function createSlotRegistry(opts) {
    const options = opts || {};
    const bindings = Object.assign({}, options.slotBindings || {});
    const entries = [];

    function register(rawEntry) {
      const e = rawEntry && typeof rawEntry === "object" ? rawEntry : {};
      const pluginId = validatePluginId(e.pluginId || e.plugin_id);
      if (!pluginId) {
        return { ok: false, error: "Invalid pluginId (expected <scope>.<slug>)" };
      }
      const slot = String(e.slot || "").trim();
      if (V2_ONLY_SLOTS.has(slot)) {
        return { ok: false, error: "Slot '" + slot + "' is deferred to v2" };
      }
      if (!isSupportedSlot(slot)) {
        return { ok: false, error: "Unsupported v1 slot: " + slot };
      }
      const id = String(e.id || (pluginId + ":" + slot)).trim();
      const rawCaps = Array.isArray(e.capabilities) ? e.capabilities : DEFAULT_CAPABILITIES;
      const capabilities = rawCaps
        .map(function (c) { return String(c || "").trim(); })
        .filter(function (c) { return BRIDGE_CAPABILITY_SET.has(c); });

      const entry = Object.freeze({
        pluginId: pluginId,
        slot: slot,
        id: id,
        title: String(e.title || pluginId),
        entry: String(e.entry || ""),
        html: typeof e.html === "string" ? e.html : "",
        mode: "sandboxed-iframe",
        priority: Number.isFinite(Number(e.priority)) ? Number(e.priority) : 100,
        exclusive: typeof e.exclusive === "boolean" ? e.exclusive : isExclusiveSlotByDefault(slot),
        capabilities: Object.freeze(capabilities),
        configSchema: e.configSchema || null,
      });

      for (let i = entries.length - 1; i >= 0; i -= 1) {
        if (entries[i].pluginId === pluginId && entries[i].slot === slot && entries[i].id === id) {
          entries.splice(i, 1);
        }
      }
      entries.push(entry);
      return { ok: true, entry: entry };
    }

    function unregisterPlugin(pluginId) {
      let removed = 0;
      for (let i = entries.length - 1; i >= 0; i -= 1) {
        if (entries[i].pluginId === pluginId) {
          entries.splice(i, 1);
          removed += 1;
        }
      }
      return removed;
    }

    function setSlotBinding(slotName, pluginId) {
      const slot = String(slotName || "").trim();
      if (!pluginId) {
        delete bindings[slot];
        return;
      }
      bindings[slot] = String(pluginId).trim();
    }

    function resolveSlot(slotName) {
      const slot = String(slotName || "").trim();
      const matches = entries
        .filter(function (item) { return item.slot === slot; })
        .sort(function (a, b) {
          if (a.priority !== b.priority) return a.priority - b.priority;
          if (a.pluginId !== b.pluginId) return a.pluginId < b.pluginId ? -1 : 1;
          return a.id < b.id ? -1 : (a.id > b.id ? 1 : 0);
        });

      if (matches.length === 0) {
        return { status: "empty", slot: slot, winner: null, active: [], quarantined: [] };
      }

      const requiresExclusive = matches.some(function (m) { return m.exclusive; });
      if (!requiresExclusive || matches.length === 1) {
        return {
          status: "ok",
          slot: slot,
          winner: matches[0],
          active: matches,
          quarantined: [],
        };
      }

      const boundPluginId = bindings[slot];
      if (boundPluginId) {
        const chosen = matches.find(function (m) { return m.pluginId === boundPluginId; });
        if (chosen) {
          return {
            status: "bound",
            slot: slot,
            winner: chosen,
            active: [chosen],
            quarantined: matches.filter(function (m) { return m !== chosen; }),
          };
        }
      }

      // No silent last-write-wins: quarantine all competing plugins until bound.
      return {
        status: "conflict",
        slot: slot,
        winner: null,
        active: [],
        quarantined: matches,
      };
    }

    function listSlots() {
      const seen = new Set();
      const out = [];
      for (let i = 0; i < entries.length; i += 1) {
        if (!seen.has(entries[i].slot)) {
          seen.add(entries[i].slot);
          out.push(entries[i].slot);
        }
      }
      return out.sort();
    }

    return {
      register: register,
      unregisterPlugin: unregisterPlugin,
      setSlotBinding: setSlotBinding,
      resolveSlot: resolveSlot,
      listSlots: listSlots,
    };
  }

  // -------------------------------------------------------------------------
  // ui.bridge@1 Scoped Path Fence & postMessage JSON-RPC 2.0 Host
  // -------------------------------------------------------------------------

  function _decodeRepeatedly(str) {
    let cur = str;
    for (let i = 0; i < 3; i += 1) {
      let next = cur;
      try {
        next = decodeURIComponent(cur);
      } catch (_) {
        return null;
      }
      if (next === cur) break;
      cur = next;
    }
    return cur;
  }

  function validateScopedPluginApiPath(pluginId, rawPath) {
    const pid = validatePluginId(pluginId);
    if (!pid) return { ok: false, error: "Invalid plugin id" };
    if (typeof rawPath !== "string" || !rawPath.trim()) {
      return { ok: false, error: "Path must be a non-empty string" };
    }
    const raw = rawPath.trim();
    if (raw.length > 512) return { ok: false, error: "Path too long" };
    if (raw.charAt(0) !== "/" || raw.indexOf("//") === 0 || /^[a-z]+:/i.test(raw)) {
      return { ok: false, error: "External or non-relative URLs are forbidden" };
    }
    const pathOnly = raw.split("?", 1)[0].split("#", 1)[0];
    const lowerRaw = pathOnly.toLowerCase();
    if (
      pathOnly.indexOf("\0") !== -1 ||
      pathOnly.indexOf("\\") !== -1 ||
      lowerRaw.indexOf("%2e") !== -1 ||
      lowerRaw.indexOf("%2f") !== -1 ||
      lowerRaw.indexOf("%5c") !== -1 ||
      lowerRaw.indexOf("%00") !== -1
    ) {
      return { ok: false, error: "Forbidden path characters or encoding" };
    }
    const decoded = _decodeRepeatedly(pathOnly);
    if (decoded === null) return { ok: false, error: "Malformed percent-encoding" };
    const lowerDec = decoded.toLowerCase();
    for (let i = 0; i < RESERVED_CORE_PREFIXES.length; i += 1) {
      const pref = RESERVED_CORE_PREFIXES[i];
      if (lowerDec === pref || lowerDec.indexOf(pref + "/") === 0) {
        return { ok: false, error: "Core prefix forbidden: " + pref };
      }
    }
    if (decoded.indexOf("//") !== -1 || decoded.indexOf("\\") !== -1 || decoded.indexOf("\0") !== -1) {
      return { ok: false, error: "Invalid path separator" };
    }
    const segs = decoded.split("/").slice(1);
    for (let i = 0; i < segs.length; i += 1) {
      if (segs[i] === "." || segs[i] === "..") {
        return { ok: false, error: "Path traversal segment forbidden" };
      }
    }
    const expectedPrefix = PLUGIN_API_PREFIX + "/" + pid;
    if (decoded !== expectedPrefix && decoded.indexOf(expectedPrefix + "/") !== 0) {
      return { ok: false, error: "Path escapes plugin fence " + expectedPrefix + "/" };
    }
    return { ok: true, path: raw, pathname: decoded };
  }

  function _bridgeReply(targetWindow, id, result, error) {
    if (!targetWindow || typeof targetWindow.postMessage !== "function") return;
    const msg = {
      jsonrpc: "2.0",
      protocol: BRIDGE_PROTOCOL,
      id: id,
    };
    if (error) {
      msg.error = error;
    } else {
      msg.result = result;
    }
    try {
      // WHATWG HTML spec: a sandboxed iframe without allow-same-origin has an
      // opaque origin, and postMessage rejects "null" as targetOrigin (throws
      // SyntaxError), so "*" is the only valid target here. Isolation is
      // enforced on the inbound side: handleMessage only replies to
      // event.source when it matches a registered iframe.contentWindow.
      targetWindow.postMessage(msg, "*");
    } catch (_) {}
  }

  function createBridgeHost(opts) {
    const options = opts || {};
    const mounted = [];
    const getTheme = typeof options.getTheme === "function"
      ? options.getTheme
      : function () { return readActiveThemeTokens(); };
    const fetchImpl = typeof options.fetchImpl === "function"
      ? options.fetchImpl
      : (typeof fetch === "function" ? fetch : null);
    const onToast = typeof options.onToast === "function" ? options.onToast : function () {};
    const win = options.window || (typeof window !== "undefined" ? window : null);
    let attached = false;

    function findBySource(sourceWin) {
      if (!sourceWin) return null;
      for (let i = 0; i < mounted.length; i += 1) {
        if (mounted[i].iframe && mounted[i].iframe.contentWindow === sourceWin) {
          return mounted[i];
        }
      }
      return null;
    }

    function registerIframe(iframe, pluginId, capabilities) {
      const pid = validatePluginId(pluginId);
      if (!pid) throw new Error("Invalid pluginId for bridge registration: " + pluginId);
      const rawCaps = Array.isArray(capabilities) ? capabilities : DEFAULT_CAPABILITIES;
      const capSet = new Set(
        rawCaps
          .map(function (c) { return String(c || "").trim(); })
          .filter(function (c) { return BRIDGE_CAPABILITY_SET.has(c); })
      );
      const rec = { iframe: iframe, pluginId: pid, capabilities: capSet };
      mounted.push(rec);
      return function unregister() {
        const idx = mounted.indexOf(rec);
        if (idx !== -1) mounted.splice(idx, 1);
      };
    }

    function handleMessage(event) {
      if (!event || !event.data || typeof event.data !== "object") {
        return Promise.resolve({ handled: false, reason: "invalid_event" });
      }
      const msg = event.data;
      if (msg.jsonrpc !== "2.0" || msg.protocol !== BRIDGE_PROTOCOL) {
        return Promise.resolve({ handled: false, reason: "wrong_protocol" });
      }
      const rec = findBySource(event.source);
      if (!rec) {
        return Promise.resolve({ handled: false, reason: "unknown_source" });
      }
      const reqId = msg.id;
      const method = String(msg.method || "").trim();
      const params = (msg.params && typeof msg.params === "object") ? msg.params : {};

      if (method === "resize") {
        if (!rec.capabilities.has("resize")) {
          const err = { code: -32001, message: "Capability 'resize' denied" };
          _bridgeReply(event.source, reqId, null, err);
          return Promise.resolve({ handled: true, ok: false, error: err });
        }
        const rawH = Number(params.height);
        if (!Number.isFinite(rawH)) {
          const err = { code: -32602, message: "Invalid height" };
          _bridgeReply(event.source, reqId, null, err);
          return Promise.resolve({ handled: true, ok: false, error: err });
        }
        const clamped = Math.max(MIN_IFRAME_HEIGHT, Math.min(MAX_IFRAME_HEIGHT, Math.round(rawH)));
        if (rec.iframe && rec.iframe.style) {
          rec.iframe.style.height = clamped + "px";
        }
        const res = { height: clamped };
        _bridgeReply(event.source, reqId, res, null);
        return Promise.resolve({ handled: true, ok: true, result: res });
      }

      if (method === "theme.read") {
        if (!rec.capabilities.has("theme.read")) {
          const err = { code: -32001, message: "Capability 'theme.read' denied" };
          _bridgeReply(event.source, reqId, null, err);
          return Promise.resolve({ handled: true, ok: false, error: err });
        }
        const active = getTheme();
        const res = {
          theme: normalizeThemeName(active && active.theme),
          tokens: resolveThemeTokens(active && active.theme, active && active.tokens),
        };
        _bridgeReply(event.source, reqId, res, null);
        return Promise.resolve({ handled: true, ok: true, result: res });
      }

      if (method === "toast") {
        if (!rec.capabilities.has("toast")) {
          const err = { code: -32001, message: "Capability 'toast' denied" };
          _bridgeReply(event.source, reqId, null, err);
          return Promise.resolve({ handled: true, ok: false, error: err });
        }
        const message = String(params.message || "").trim().slice(0, MAX_TOAST_LEN);
        const rawKind = String(params.kind || "info").trim().toLowerCase();
        const kind = SAFE_TOAST_KINDS.has(rawKind) ? rawKind : "info";
        if (!message) {
          const err = { code: -32602, message: "Toast message required" };
          _bridgeReply(event.source, reqId, null, err);
          return Promise.resolve({ handled: true, ok: false, error: err });
        }
        onToast({ pluginId: rec.pluginId, message: message, kind: kind });
        const res = { shown: true, kind: kind };
        _bridgeReply(event.source, reqId, res, null);
        return Promise.resolve({ handled: true, ok: true, result: res });
      }

      if (method === "api.fetch") {
        if (!rec.capabilities.has("api.fetch")) {
          const err = { code: -32001, message: "Capability 'api.fetch' denied" };
          _bridgeReply(event.source, reqId, null, err);
          return Promise.resolve({ handled: true, ok: false, error: err });
        }
        const pathCheck = validateScopedPluginApiPath(rec.pluginId, params.path);
        if (!pathCheck.ok) {
          const err = { code: -32002, message: pathCheck.error };
          _bridgeReply(event.source, reqId, null, err);
          return Promise.resolve({ handled: true, ok: false, error: err });
        }
        const httpMethod = String(params.method || "GET").trim().toUpperCase();
        if (!ALLOWED_FETCH_METHODS.has(httpMethod)) {
          const err = { code: -32602, message: "Disallowed HTTP method: " + httpMethod };
          _bridgeReply(event.source, reqId, null, err);
          return Promise.resolve({ handled: true, ok: false, error: err });
        }
        if (!fetchImpl) {
          const err = { code: -32003, message: "Fetch unavailable in host" };
          _bridgeReply(event.source, reqId, null, err);
          return Promise.resolve({ handled: true, ok: false, error: err });
        }
        const safeHeaders = {};
        if (params.headers && typeof params.headers === "object") {
          const hKeys = Object.keys(params.headers);
          for (let i = 0; i < hKeys.length; i += 1) {
            const lk = hKeys[i].trim().toLowerCase();
            if (!FORBIDDEN_FETCH_HEADERS.has(lk)) {
              safeHeaders[lk] = String(params.headers[hKeys[i]] || "");
            }
          }
        }
        const init = { method: httpMethod, headers: safeHeaders };
        if (httpMethod !== "GET" && httpMethod !== "HEAD" && params.body !== undefined) {
          init.body = typeof params.body === "string" ? params.body : JSON.stringify(params.body);
          if (!safeHeaders["content-type"]) {
            safeHeaders["content-type"] = "application/json";
          }
        }
        return Promise.resolve()
          .then(function () { return fetchImpl(pathCheck.path, init); })
          .then(function (resp) {
            // S3: cap response bodies at 1 MiB BEFORE reading/posting back.
            // A declared Content-Length over the cap short-circuits without
            // reading the body at all; streamed bodies (no reliable
            // Content-Length) are byte-checked after read.
            let declared = 0;
            try {
              if (resp.headers && typeof resp.headers.get === "function") {
                declared = parseInt(resp.headers.get("content-length") || "0", 10);
              }
            } catch (_) { declared = 0; }
            if (Number.isFinite(declared) && declared > MAX_FETCH_RESPONSE_BYTES) {
              const tooLarge = { ok: false, status: 413, error: "response_too_large" };
              _bridgeReply(event.source, reqId, tooLarge, null);
              return { handled: true, ok: false, status: 413, error: "response_too_large" };
            }
            return resp.text().then(function (text) {
              if (utf8ByteLength(text) > MAX_FETCH_RESPONSE_BYTES) {
                const tooLarge = { ok: false, status: 413, error: "response_too_large" };
                _bridgeReply(event.source, reqId, tooLarge, null);
                return { handled: true, ok: false, status: 413, error: "response_too_large" };
              }
              let parsed = null;
              try { parsed = text ? JSON.parse(text) : null; } catch (_) { parsed = text; }
              const res = { status: resp.status, ok: Boolean(resp.ok), body: parsed };
              _bridgeReply(event.source, reqId, res, null);
              return { handled: true, ok: true, result: res };
            });
          })
          .catch(function (fetchErr) {
            const err = { code: -32004, message: (fetchErr && fetchErr.message) || "Fetch failed" };
            _bridgeReply(event.source, reqId, null, err);
            return { handled: true, ok: false, error: err };
          });
      }

      const err = { code: -32601, message: "Unknown bridge method: " + method };
      _bridgeReply(event.source, reqId, null, err);
      return Promise.resolve({ handled: true, ok: false, error: err });
    }

    function broadcastTheme(theme, tokens) {
      const norm = normalizeThemeName(theme);
      const resolved = resolveThemeTokens(norm, tokens);
      const note = {
        jsonrpc: "2.0",
        protocol: BRIDGE_PROTOCOL,
        method: "theme.changed",
        params: { theme: norm, tokens: resolved },
      };
      for (let i = 0; i < mounted.length; i += 1) {
        const rec = mounted[i];
        const cw = rec.iframe && rec.iframe.contentWindow;
        if (cw && typeof cw.postMessage === "function") {
          try {
            // WHATWG HTML spec: opaque-origin (sandboxed, no allow-same-origin)
            // iframes cannot use "null" as targetOrigin — it throws
            // SyntaxError — so "*" is required. The receiving side only trusts
            // messages whose event.source === its own iframe.contentWindow.
            cw.postMessage(note, "*");
          } catch (_) {}
        }
      }
      return note;
    }

    function attach() {
      if (attached || !win || typeof win.addEventListener !== "function") return;
      win.addEventListener("message", handleMessage);
      attached = true;
    }

    function detach() {
      if (!attached || !win || typeof win.removeEventListener !== "function") return;
      win.removeEventListener("message", handleMessage);
      attached = false;
    }

    return {
      registerIframe: registerIframe,
      handleMessage: handleMessage,
      broadcastTheme: broadcastTheme,
      attach: attach,
      detach: detach,
      mountedCount: function () { return mounted.length; },
    };
  }

  // -------------------------------------------------------------------------
  // Sandboxed Iframe Renderer
  // -------------------------------------------------------------------------

  function _buildIframeBridgeClientScript() {
    // The iframe-side client posts to window.parent with targetOrigin "*":
    // per the WHATWG HTML spec an opaque-origin (sandboxed, no
    // allow-same-origin) document cannot use "null" as targetOrigin — it
    // throws SyntaxError. The host validates every inbound message by
    // event.source === registered iframe.contentWindow.
    return (
      "(function(){var seq=0,pending={};" +
      "function applyTheme(t,tok){var r=document.documentElement;if(t)r.setAttribute('data-theme',t);" +
      "if(tok){Object.keys(tok).forEach(function(k){if(k.indexOf('--')===0)r.style.setProperty(k,tok[k]);});}}" +
      "window.addEventListener('message',function(ev){var m=ev&&ev.data;if(!m||m.protocol!=='" + BRIDGE_PROTOCOL + "')return;" +
      "if(m.method==='theme.changed'&&m.params){applyTheme(m.params.theme,m.params.tokens);return;}" +
      "if(m.id&&pending[m.id]){var p=pending[m.id];delete pending[m.id];if(m.error)p.reject(m.error);else p.resolve(m.result);}});" +
      "function call(method,params){return new Promise(function(resolve,reject){var id='b'+(++seq);" +
      "pending[id]={resolve:resolve,reject:reject};" +
      "window.parent.postMessage({jsonrpc:'2.0',protocol:'" + BRIDGE_PROTOCOL + "',id:id,method:method,params:params||{}},'*');});}" +
      "window.WolfeDenBridge={protocol:'" + BRIDGE_PROTOCOL + "',call:call," +
      "resize:function(h){return call('resize',{height:h});}," +
      "readTheme:function(){return call('theme.read',{});}," +
      "fetch:function(path,opts){var o=opts||{};return call('api.fetch',{path:path,method:o.method||'GET',headers:o.headers,body:o.body});}," +
      "toast:function(message,kind){return call('toast',{message:message,kind:kind||'info'});}};" +
      "})();"
    );
  }

  function buildSandboxedSrcdoc(pluginHtml, opts) {
    const o = opts || {};
    const theme = normalizeThemeName(o.theme);
    const tokens = resolveThemeTokens(theme, o.tokens);
    const cspMeta = '<meta http-equiv="Content-Security-Policy" content="' + escapeHtml(IFRAME_CSP) + '">';
    const styleBlock = "<style>\n" + buildThemeStyleBlock(theme, tokens) + "\n</style>";
    const bridgeScript = "<script>" + _buildIframeBridgeClientScript() + "</script>";
    const bodyContent = typeof pluginHtml === "string" ? pluginHtml : "";
    return (
      "<!DOCTYPE html>\n" +
      '<html lang="en" data-theme="' + theme + '">\n' +
      "<head>\n" +
      '<meta charset="utf-8">\n' +
      cspMeta + "\n" +
      styleBlock + "\n" +
      bridgeScript + "\n" +
      "</head>\n" +
      "<body>\n" +
      bodyContent + "\n" +
      "</body>\n" +
      "</html>"
    );
  }

  function mountSlotIframe(container, entry, opts) {
    const options = opts || {};
    const doc = options.document || (typeof document !== "undefined" ? document : null);
    if (!doc || !container) {
      throw new Error("mountSlotIframe requires a DOM container and document");
    }
    const active = options.theme
      ? { theme: normalizeThemeName(options.theme), tokens: resolveThemeTokens(options.theme, options.tokens) }
      : readActiveThemeTokens(doc);

    const iframe = doc.createElement("iframe");
    // Strictly allow-scripts only: NEVER allow-same-origin.
    iframe.setAttribute("sandbox", IFRAME_SANDBOX);
    iframe.setAttribute("referrerpolicy", "no-referrer");
    iframe.setAttribute("data-plugin-id", String(entry.pluginId || ""));
    iframe.setAttribute("data-slot", String(entry.slot || ""));
    iframe.setAttribute("data-slot-entry-id", String(entry.id || ""));
    iframe.setAttribute("title", String(entry.title || entry.pluginId || "Plugin slot"));
    iframe.style.width = "100%";
    iframe.style.border = "0";
    iframe.style.display = "block";
    iframe.style.background = "transparent";
    iframe.style.height = (Number.isFinite(Number(options.initialHeight)) ? Number(options.initialHeight) : 120) + "px";
    iframe.srcdoc = buildSandboxedSrcdoc(options.html != null ? options.html : entry.html, active);
    container.appendChild(iframe);

    let unregister = function () {};
    if (options.bridge && typeof options.bridge.registerIframe === "function") {
      unregister = options.bridge.registerIframe(iframe, entry.pluginId, entry.capabilities || DEFAULT_CAPABILITIES);
    }

    return {
      iframe: iframe,
      pluginId: entry.pluginId,
      slot: entry.slot,
      updateTheme: function (nextTheme, nextTokens) {
        if (options.bridge && typeof options.bridge.broadcastTheme === "function") {
          options.bridge.broadcastTheme(nextTheme, nextTokens);
        }
      },
      destroy: function () {
        unregister();
        if (iframe.parentNode && typeof iframe.parentNode.removeChild === "function") {
          iframe.parentNode.removeChild(iframe);
        }
      },
    };
  }

  // -------------------------------------------------------------------------
  // Schema-Driven settings.section Renderer (with masked Tier-3 $secret inputs)
  // -------------------------------------------------------------------------

  function _extractSecretRef(raw) {
    if (raw && typeof raw === "object" && typeof raw.$secret === "string") {
      const ref = raw.$secret.trim();
      return SAFE_REF_RE.test(ref) ? ref : "";
    }
    return "";
  }

  function isSecretSchemaField(propSchema, currentValue) {
    const s = propSchema && typeof propSchema === "object" ? propSchema : {};
    if (s["x-secret"] === true || s.secret === true) return true;
    const fmt = String(s.format || "").trim().toLowerCase();
    if (fmt === "secret" || fmt === "password") return true;
    if (_extractSecretRef(currentValue)) return true;
    if (_extractSecretRef(s.default)) return true;
    if (s.properties && typeof s.properties.$secret === "object") return true;
    return false;
  }

  function buildSettingsFormModel(pluginId, configSchema, currentConfig) {
    const pid = validatePluginId(pluginId) || String(pluginId || "");
    const schema = configSchema && typeof configSchema === "object" ? configSchema : {};
    const props = schema.properties && typeof schema.properties === "object" ? schema.properties : {};
    const requiredSet = new Set(Array.isArray(schema.required) ? schema.required : []);
    const cfg = currentConfig && typeof currentConfig === "object" ? currentConfig : {};

    const keys = Object.keys(props);
    const fields = [];
    for (let i = 0; i < keys.length; i += 1) {
      const key = keys[i];
      const prop = props[key] && typeof props[key] === "object" ? props[key] : {};
      const rawVal = Object.prototype.hasOwnProperty.call(cfg, key) ? cfg[key] : prop.default;
      const secret = isSecretSchemaField(prop, rawVal);
      const secretRef = secret ? (_extractSecretRef(rawVal) || _extractSecretRef(prop.default) || "") : "";
      const hasStoredSecret = secret && Boolean(secretRef || (typeof rawVal === "string" && rawVal.length > 0));
      const schemaType = String(prop.type || "string").trim().toLowerCase();
      let inputType = "text";
      if (secret) {
        inputType = "password";
      } else if (Array.isArray(prop.enum) && prop.enum.length > 0) {
        inputType = "select";
      } else if (schemaType === "boolean") {
        inputType = "checkbox";
      } else if (schemaType === "integer" || schemaType === "number") {
        inputType = "number";
      }

      fields.push({
        key: key,
        title: String(prop.title || key),
        description: String(prop.description || ""),
        type: schemaType,
        inputType: inputType,
        required: requiredSet.has(key),
        isSecret: secret,
        secretRef: secretRef,
        hasStoredSecret: hasStoredSecret,
        // Never echo secret values into form state or HTML markup.
        value: secret ? "" : (rawVal === undefined || rawVal === null ? "" : rawVal),
        enum: Array.isArray(prop.enum) ? prop.enum.slice() : null,
        minimum: typeof prop.minimum === "number" ? prop.minimum : null,
        maximum: typeof prop.maximum === "number" ? prop.maximum : null,
      });
    }

    return {
      pluginId: pid,
      title: String(schema.title || pid),
      description: String(schema.description || ""),
      fields: fields,
    };
  }

  function renderSettingsSectionHtml(pluginId, configSchema, currentConfig, opts) {
    const o = opts || {};
    const model = buildSettingsFormModel(pluginId, configSchema, currentConfig);
    const lines = [];
    lines.push(
      '<form class="plugin-settings-section" data-plugin-id="' + escapeHtml(model.pluginId) + '" ' +
      'style="background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:14px;color:var(--text);">'
    );
    lines.push(
      '<h3 style="margin:0 0 4px 0;font-size:14px;color:var(--text);">' +
      escapeHtml(model.title) + "</h3>"
    );
    if (model.description) {
      lines.push(
        '<p style="margin:0 0 12px 0;font-size:12px;color:var(--muted);">' +
        escapeHtml(model.description) + "</p>"
      );
    }

    for (let i = 0; i < model.fields.length; i += 1) {
      const f = model.fields[i];
      const fieldId = "plugin-cfg-" + model.pluginId.replace(/[^a-z0-9_-]/gi, "-") + "-" + f.key.replace(/[^a-z0-9_-]/gi, "-");
      const reqAttr = f.required ? " required" : "";
      lines.push('<div class="plugin-settings-field" style="margin-bottom:10px;">');
      lines.push(
        '<label for="' + escapeHtml(fieldId) + '" style="display:flex;align-items:center;gap:6px;font-size:12px;color:var(--text);margin-bottom:4px;">' +
        '<span>' + escapeHtml(f.title) + (f.required ? " *" : "") + "</span>" +
        (f.isSecret
          ? '<span data-tier3-vault="true" style="font-size:10px;padding:1px 6px;border-radius:999px;border:1px solid var(--warn);color:var(--warn);">Tier-3 Vault</span>'
          : "") +
        "</label>"
      );

      if (f.isSecret) {
        const placeholder = f.hasStoredSecret
          ? "Stored in OS vault (leave blank to keep)"
          : "Enter secret (stored in OS vault)";
        lines.push(
          '<input id="' + escapeHtml(fieldId) + '" name="' + escapeHtml(f.key) + '" type="password" value="" ' +
          'autocomplete="new-password" data-secret-field="true" ' +
          'data-secret-ref="' + escapeHtml(f.secretRef) + '" ' +
          'placeholder="' + escapeHtml(placeholder) + '"' + reqAttr +
          ' style="width:100%;box-sizing:border-box;background:var(--surface-2);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px 8px;">'
        );
      } else if (f.inputType === "checkbox") {
        const checkedAttr = f.value === true ? " checked" : "";
        lines.push(
          '<input id="' + escapeHtml(fieldId) + '" name="' + escapeHtml(f.key) + '" type="checkbox"' + checkedAttr + ">"
        );
      } else if (f.inputType === "select" && f.enum) {
        lines.push(
          '<select id="' + escapeHtml(fieldId) + '" name="' + escapeHtml(f.key) + '"' + reqAttr +
          ' style="width:100%;box-sizing:border-box;background:var(--surface-2);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px 8px;">'
        );
        for (let j = 0; j < f.enum.length; j += 1) {
          const optVal = String(f.enum[j]);
          const sel = String(f.value) === optVal ? " selected" : "";
          lines.push('<option value="' + escapeHtml(optVal) + '"' + sel + ">" + escapeHtml(optVal) + "</option>");
        }
        lines.push("</select>");
      } else if (f.inputType === "number") {
        const minAttr = f.minimum !== null ? ' min="' + escapeHtml(f.minimum) + '"' : "";
        const maxAttr = f.maximum !== null ? ' max="' + escapeHtml(f.maximum) + '"' : "";
        lines.push(
          '<input id="' + escapeHtml(fieldId) + '" name="' + escapeHtml(f.key) + '" type="number" value="' +
          escapeHtml(f.value) + '"' + minAttr + maxAttr + reqAttr +
          ' style="width:100%;box-sizing:border-box;background:var(--surface-2);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px 8px;">'
        );
      } else {
        lines.push(
          '<input id="' + escapeHtml(fieldId) + '" name="' + escapeHtml(f.key) + '" type="text" value="' +
          escapeHtml(f.value) + '"' + reqAttr +
          ' style="width:100%;box-sizing:border-box;background:var(--surface-2);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px 8px;">'
        );
      }

      if (f.description) {
        lines.push(
          '<div style="font-size:11px;color:var(--muted);margin-top:2px;">' +
          escapeHtml(f.description) + "</div>"
        );
      }
      lines.push("</div>");
    }

    lines.push(
      '<button type="submit" style="background:var(--accent);color:var(--bg);border:0;border-radius:6px;padding:6px 12px;font-weight:600;cursor:pointer;">' +
      escapeHtml(o.submitLabel || "Save Settings") + "</button>"
    );
    lines.push("</form>");
    return lines.join("\n");
  }

  function renderSettingsSection(container, pluginId, configSchema, currentConfig, opts) {
    const o = opts || {};
    container.innerHTML = renderSettingsSectionHtml(pluginId, configSchema, currentConfig, o);
    const form = typeof container.querySelector === "function" ? container.querySelector("form.plugin-settings-section") : null;
    if (!form || typeof o.onSave !== "function" || typeof form.addEventListener !== "function") {
      return form;
    }
    const model = buildSettingsFormModel(pluginId, configSchema, currentConfig);
    form.addEventListener("submit", function (ev) {
      if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
      const values = {};
      const secretUpdates = {};
      for (let i = 0; i < model.fields.length; i += 1) {
        const f = model.fields[i];
        const input = (form.elements && form.elements[f.key]) || null;
        if (!input) continue;
        if (f.isSecret) {
          if (typeof input.value === "string" && input.value.length > 0) {
            secretUpdates[f.key] = input.value;
            input.value = "";
          }
        } else if (f.inputType === "checkbox") {
          values[f.key] = Boolean(input.checked);
        } else if (f.inputType === "number") {
          values[f.key] = input.value === "" ? null : Number(input.value);
        } else {
          values[f.key] = input.value;
        }
      }
      o.onSave({ pluginId: model.pluginId, values: values, secretUpdates: secretUpdates });
    });
    return form;
  }

  // -------------------------------------------------------------------------
  // Wave 1A: Custom Chat Cards Registry (contributes.chatCards / thread.card)
  // Additive surface — does NOT alter V1_EXACT_SLOTS / V2_ONLY_SLOTS so
  // existing createSlotRegistry v1 contracts stay unchanged.
  // -------------------------------------------------------------------------

  const CHAT_CARDS_SCHEMA = "wolfeden-plugin-chat-cards.v1";
  const CHAT_CARDS_ROUTE_PATH = "/api/plugins/chat-cards";
  const CHAT_CARD_ENTRY_PREFIX = "/api/plugins/chat-cards/";
  const CHAT_CARD_MIN_HEIGHT = 60;
  const CHAT_CARD_MAX_HEIGHT = 2400;
  const CHAT_CARD_DEFAULT_MAX_HEIGHT = 480;
  const CHAT_CARD_BRIDGE_VERSION = "1.0.0";
  const CHAT_CARD_ID_RE = /^[a-z0-9][a-z0-9-]{1,47}$/;
  const CHAT_CARD_ENTRY_URL_RE = /^\/api\/plugins\/chat-cards\/[a-z0-9][a-z0-9._-]*\/[a-z0-9][a-z0-9-]{1,47}\/entry$/;
  const CHAT_CARD_CONTROL_RE = /[\x00-\x1f\x7f]/;

  const RESERVED_CHAT_CARD_FENCES = Object.freeze([
    "html",
    "svg",
    "mermaid",
    "dispatch-card",
    "action-card",
    "decision-card",
    "json",
    "markdown",
    "md",
    "text",
    "bash",
    "sh",
    "python",
    "js",
    "ts",
    "css",
    "yaml",
    "toml",
    "sql",
    "diff",
  ]);
  const RESERVED_CHAT_CARD_FENCE_SET = new Set(RESERVED_CHAT_CARD_FENCES);

  const _chatCardRegistry = new Map();

  function _validateChatCardEntryUrl(rawUrl, pluginId, cardId) {
    if (typeof rawUrl !== "string") return null;
    const url = rawUrl.trim();
    if (!url || url.indexOf(CHAT_CARD_ENTRY_PREFIX) !== 0) return null;
    if (CHAT_CARD_CONTROL_RE.test(url)) return null;
    if (url.indexOf("..") !== -1 || url.indexOf("\\") !== -1) return null;
    if (url.indexOf("?") !== -1 || url.indexOf("#") !== -1) return null;
    const lower = url.toLowerCase();
    if (
      lower.indexOf("%2e") !== -1 ||
      lower.indexOf("%2f") !== -1 ||
      lower.indexOf("%5c") !== -1 ||
      lower.indexOf("%00") !== -1
    ) {
      return null;
    }
    if (!CHAT_CARD_ENTRY_URL_RE.test(url)) return null;
    const expected = CHAT_CARD_ENTRY_PREFIX + pluginId + "/" + cardId + "/entry";
    return url === expected ? url : null;
  }

  function _validateChatCardDescriptor(raw) {
    if (!raw || typeof raw !== "object") {
      return { ok: false, reason: "invalid_descriptor" };
    }
    const pluginId = validatePluginId(raw.pluginId || raw.plugin_id);
    if (!pluginId) {
      return { ok: false, reason: "invalid_plugin_id" };
    }
    const id = typeof raw.id === "string" ? raw.id : "";
    if (!CHAT_CARD_ID_RE.test(id)) {
      return { ok: false, reason: "invalid_card_id" };
    }
    const fence = typeof raw.fence === "string" ? raw.fence : "";
    if (!CHAT_CARD_ID_RE.test(fence)) {
      return { ok: false, reason: "invalid_fence" };
    }
    if (RESERVED_CHAT_CARD_FENCE_SET.has(fence)) {
      return { ok: false, reason: "reserved_fence" };
    }
    if (raw.slot !== undefined && raw.slot !== "thread.card") {
      return { ok: false, reason: "invalid_slot" };
    }
    if (raw.mode !== undefined && raw.mode !== "sandboxed-iframe") {
      return { ok: false, reason: "invalid_mode" };
    }
    const entryUrl = _validateChatCardEntryUrl(raw.entryUrl, pluginId, id);
    if (!entryUrl) {
      return { ok: false, reason: "invalid_entry_url" };
    }
    let maxHeightPx = CHAT_CARD_DEFAULT_MAX_HEIGHT;
    if (raw.maxHeightPx !== undefined) {
      const mh = raw.maxHeightPx;
      if (typeof mh !== "number" || !Number.isFinite(mh) || Math.floor(mh) !== mh || mh < CHAT_CARD_MIN_HEIGHT || mh > CHAT_CARD_MAX_HEIGHT) {
        return { ok: false, reason: "invalid_max_height" };
      }
      maxHeightPx = mh;
    }
    const rawTitle = typeof raw.title === "string" ? raw.title.replace(CHAT_CARD_CONTROL_RE, "").trim() : "";
    const title = rawTitle ? rawTitle.slice(0, 80) : id;
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "user";
    return {
      ok: true,
      card: Object.freeze({
        id: id,
        pluginId: pluginId,
        pluginName: typeof raw.pluginName === "string" ? raw.pluginName.replace(CHAT_CARD_CONTROL_RE, "").trim().slice(0, 80) : pluginId,
        pluginVersion: typeof raw.pluginVersion === "string" ? raw.pluginVersion.replace(CHAT_CARD_CONTROL_RE, "").trim().slice(0, 32) : "",
        source: source,
        fence: fence,
        slot: "thread.card",
        mode: "sandboxed-iframe",
        title: title,
        maxHeightPx: maxHeightPx,
        entryUrl: entryUrl,
      }),
    };
  }

  function registerPluginChatCards(cards, opts) {
    const options = opts || {};
    const replace = options.replace !== false;
    if (replace) {
      _chatCardRegistry.clear();
    }
    const registered = [];
    const rejected = [];
    if (!Array.isArray(cards)) {
      rejected.push({ fence: null, reason: "cards_must_be_array" });
      return { ok: false, registered: registered, rejected: rejected };
    }
    for (let i = 0; i < cards.length; i += 1) {
      const check = _validateChatCardDescriptor(cards[i]);
      if (!check.ok) {
        rejected.push({
          fence: cards[i] && typeof cards[i].fence === "string" ? cards[i].fence : null,
          pluginId: cards[i] && typeof cards[i].pluginId === "string" ? cards[i].pluginId : null,
          reason: check.reason,
        });
        continue;
      }
      if (_chatCardRegistry.has(check.card.fence)) {
        rejected.push({
          fence: check.card.fence,
          pluginId: check.card.pluginId,
          reason: "duplicate_fence",
        });
        continue;
      }
      _chatCardRegistry.set(check.card.fence, check.card);
      registered.push(check.card);
    }
    return { ok: true, registered: registered, rejected: rejected };
  }

  function getRegisteredChatCards() {
    return Array.from(_chatCardRegistry.values());
  }

  function matchChatCardFence(fence) {
    if (typeof fence !== "string") return null;
    const key = fence.trim().toLowerCase();
    if (!key || RESERVED_CHAT_CARD_FENCE_SET.has(key)) return null;
    return _chatCardRegistry.get(key) || null;
  }

  function loadPluginChatCards(opts) {
    const options = opts || {};
    const fetchImpl = typeof options.fetchImpl === "function"
      ? options.fetchImpl
      : (typeof fetch === "function" ? fetch : null);
    if (!fetchImpl) {
      return Promise.resolve({
        ok: false,
        error: "fetch_unavailable",
        registered: [],
        rejected: [],
        errors: [],
      });
    }
    const url = typeof options.url === "string" && options.url.trim()
      ? options.url.trim()
      : CHAT_CARDS_ROUTE_PATH;
    return Promise.resolve()
      .then(function () {
        return fetchImpl(url, {
          method: "GET",
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
      })
      .then(function (resp) {
        if (!resp || !resp.ok) {
          return {
            ok: false,
            error: "http_" + (resp ? resp.status : "error"),
            registered: [],
            rejected: [],
            errors: [],
          };
        }
        return resp.json().then(function (data) {
          if (
            !data ||
            typeof data !== "object" ||
            data.ok !== true ||
            !Array.isArray(data.cards) ||
            (data.schema && data.schema !== CHAT_CARDS_SCHEMA)
          ) {
            return {
              ok: false,
              error: "invalid_payload",
              registered: [],
              rejected: [],
              errors: [],
            };
          }
          const res = registerPluginChatCards(data.cards, { replace: true });
          return {
            ok: res.ok,
            registered: res.registered,
            rejected: res.rejected,
            errors: Array.isArray(data.errors) ? data.errors : [],
          };
        });
      })
      .catch(function (err) {
        return {
          ok: false,
          error: (err && err.message) || "load_failed",
          registered: [],
          rejected: [],
          errors: [],
        };
      });
  }

  function _getChatCardThemeTokens(win) {
    if (
      win &&
      win.WolfeDenThemes &&
      typeof win.WolfeDenThemes.getReportThemeTokens === "function"
    ) {
      try {
        return win.WolfeDenThemes.getReportThemeTokens() || null;
      } catch (_) {
        return null;
      }
    }
    return null;
  }

  function _clampChatCardHeight(rawHeight, maxHeightPx) {
    const n = Number(rawHeight);
    if (!Number.isFinite(n)) return null;
    const cap = Math.max(CHAT_CARD_MIN_HEIGHT, Math.min(CHAT_CARD_MAX_HEIGHT, maxHeightPx || CHAT_CARD_DEFAULT_MAX_HEIGHT));
    return Math.max(CHAT_CARD_MIN_HEIGHT, Math.min(cap, Math.round(n)));
  }

  function renderPluginChatCard(fence, payload, opts) {
    const card = matchChatCardFence(fence);
    if (!card) return null;
    const options = opts || {};
    const doc = options.document || (typeof document !== "undefined" ? document : null);
    const win = options.window || (typeof window !== "undefined" ? window : null);
    if (!doc) {
      throw new Error("renderPluginChatCard requires a DOM document");
    }

    const wrapper = doc.createElement("div");
    wrapper.className = "wd-plugin-chat-card";
    wrapper.setAttribute("data-plugin-id", card.pluginId);
    wrapper.setAttribute("data-card-id", card.id);
    wrapper.setAttribute("data-card-fence", card.fence);
    wrapper.setAttribute("data-card-slot", "thread.card");
    if (wrapper.style) {
      wrapper.style.border = "1px solid var(--border)";
      wrapper.style.borderRadius = "10px";
      wrapper.style.overflow = "hidden";
      wrapper.style.background = "var(--surface)";
    }

    const header = doc.createElement("div");
    header.className = "wd-plugin-chat-card-header";
    header.textContent = card.title;
    if (header.style) {
      header.style.padding = "6px 10px";
      header.style.fontSize = "11px";
      header.style.fontWeight = "600";
      header.style.color = "var(--muted)";
      header.style.borderBottom = "1px solid var(--border)";
    }
    wrapper.appendChild(header);

    const iframe = doc.createElement("iframe");
    // Strictly allow-scripts only: NEVER allow-same-origin.
    iframe.setAttribute("sandbox", IFRAME_SANDBOX);
    iframe.setAttribute("referrerpolicy", "no-referrer");
    iframe.setAttribute("loading", "lazy");
    iframe.setAttribute("data-plugin-id", card.pluginId);
    iframe.setAttribute("data-card-fence", card.fence);
    iframe.setAttribute("title", card.title);
    if (iframe.style) {
      iframe.style.width = "100%";
      iframe.style.border = "0";
      iframe.style.display = "block";
      iframe.style.background = "transparent";
      const initH = options.initialHeight !== undefined
        ? _clampChatCardHeight(options.initialHeight, card.maxHeightPx)
        : Math.min(card.maxHeightPx, 200);
      iframe.style.height = (initH !== null ? initH : Math.min(card.maxHeightPx, 200)) + "px";
    }
    if (typeof options.srcdoc === "string") {
      iframe.srcdoc = options.srcdoc;
    } else {
      iframe.setAttribute("src", card.entryUrl);
    }
    wrapper.appendChild(iframe);

    function buildInitMessage() {
      return {
        type: "wolfeden:chat-card:init",
        bridgeVersion: CHAT_CARD_BRIDGE_VERSION,
        protocol: BRIDGE_PROTOCOL,
        fence: card.fence,
        payload: payload == null ? "" : payload,
        theme: _getChatCardThemeTokens(win),
      };
    }

    function sendInit() {
      const cw = iframe.contentWindow;
      if (!cw || typeof cw.postMessage !== "function") return null;
      const msg = buildInitMessage();
      try {
        // Sandboxed opaque-origin iframe requires targetOrigin "*";
        // inbound messages are strictly verified by event.source === iframe.contentWindow.
        cw.postMessage(msg, "*");
      } catch (_) {}
      return msg;
    }

    function onMessage(ev) {
      if (!ev || !ev.data || typeof ev.data !== "object") return;
      if (!ev.source || !iframe.contentWindow || ev.source !== iframe.contentWindow) return;
      const data = ev.data;

      if (data.type === "wolfeden:chat-card:ready") {
        sendInit();
        return;
      }

      if (data.type === "wolfeden:chat-card:resize") {
        const clamped = _clampChatCardHeight(data.height, card.maxHeightPx);
        if (clamped !== null && iframe.style) {
          iframe.style.height = clamped + "px";
        }
        return;
      }

      if (data.jsonrpc === "2.0" && data.protocol === BRIDGE_PROTOCOL) {
        const method = String(data.method || "").trim();
        const params = data.params && typeof data.params === "object" ? data.params : {};
        if (method === "resize") {
          const clamped = _clampChatCardHeight(params.height, card.maxHeightPx);
          if (clamped === null) {
            _bridgeReply(ev.source, data.id, null, { code: -32602, message: "Invalid height" });
            return;
          }
          if (iframe.style) {
            iframe.style.height = clamped + "px";
          }
          _bridgeReply(ev.source, data.id, { height: clamped }, null);
          return;
        }
        if (method === "theme.read") {
          const active = readActiveThemeTokens(doc);
          _bridgeReply(
            ev.source,
            data.id,
            {
              theme: active.theme,
              tokens: _getChatCardThemeTokens(win) || active.tokens,
            },
            null
          );
          return;
        }
      }
    }

    if (typeof iframe.addEventListener === "function") {
      iframe.addEventListener("load", sendInit);
    }
    if (win && typeof win.addEventListener === "function") {
      win.addEventListener("message", onMessage);
    }

    wrapper._wdChatCardSendInit = sendInit;
    wrapper._wdChatCardDestroy = function () {
      if (typeof iframe.removeEventListener === "function") {
        iframe.removeEventListener("load", sendInit);
      }
      if (win && typeof win.removeEventListener === "function") {
        win.removeEventListener("message", onMessage);
      }
    };

    return wrapper;
  }

  // -------------------------------------------------------------------------
  // Wave 2 Shared Safety Helpers (zero DOM HTML sinks; strictly additive)
  // -------------------------------------------------------------------------

  const WAVE2_ID_RE = /^[a-z0-9][a-z0-9-]{1,47}$/;
  const WAVE2_CONTROL_RE = /[\x00-\x1f\x7f]/;
  const WAVE2_PROMPT_CONTROL_RE = /[\x00-\x08\x0b-\x1f\x7f]/;
  const WAVE2_HEX_COLOR_RE = /^#[0-9a-fA-F]{3,8}$/;
  const WAVE2_RPC_ACTION_RE = /^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}$/;
  const WAVE2_SLASH_RE = /^\/[a-z][a-z0-9-]{1,31}$/;

  function _isSafeWave2BoundedText(raw, maxLen, allowEmpty) {
    if (typeof raw !== "string") return false;
    if (WAVE2_CONTROL_RE.test(raw)) return false;
    if (raw.indexOf("<") !== -1 || raw.indexOf(">") !== -1) return false;
    if (!allowEmpty && !raw.trim()) return false;
    return raw.length <= maxLen;
  }

  function _sanitizeWave2Text(raw, maxLen) {
    if (typeof raw !== "string") return "";
    return raw.replace(WAVE2_CONTROL_RE, "").replace(/[<>]/g, "").trim().slice(0, maxLen);
  }

  function _validateWave2RouteUrl(rawUrl, prefix, routeRe, expected) {
    if (typeof rawUrl !== "string") return null;
    const url = rawUrl.trim();
    if (!url || url.indexOf(prefix) !== 0) return null;
    if (WAVE2_CONTROL_RE.test(url)) return null;
    if (url.indexOf("..") !== -1 || url.indexOf("\\") !== -1) return null;
    if (url.indexOf("?") !== -1 || url.indexOf("#") !== -1) return null;
    const lower = url.toLowerCase();
    if (
      lower.indexOf("%2e") !== -1 ||
      lower.indexOf("%2f") !== -1 ||
      lower.indexOf("%5c") !== -1 ||
      lower.indexOf("%00") !== -1
    ) {
      return null;
    }
    if (!routeRe.test(url)) return null;
    return url === expected ? url : null;
  }

  // -------------------------------------------------------------------------
  // Wave 2A: PluginCockpitWidgets (contributes.cockpitWidgets / cockpit.widget)
  // -------------------------------------------------------------------------

  const COCKPIT_WIDGETS_SCHEMA = "wolfeden-plugin-cockpit-widgets.v1";
  const COCKPIT_WIDGETS_ROUTE_PATH = "/api/plugins/cockpit-widgets";
  const COCKPIT_WIDGET_ENTRY_PREFIX = "/api/plugins/cockpit-widgets/";
  const COCKPIT_WIDGET_ENTRY_URL_RE = /^\/api\/plugins\/cockpit-widgets\/[a-z0-9][a-z0-9._-]*\/[a-z0-9][a-z0-9-]{1,47}\/entry$/;
  const COCKPIT_WIDGET_SIZES = Object.freeze(["sm", "md", "lg"]);
  const COCKPIT_WIDGET_SIZE_SET = new Set(COCKPIT_WIDGET_SIZES);
  const COCKPIT_WIDGET_DEFAULT_HEIGHT = Object.freeze({ sm: 180, md: 260, lg: 360 });
  const COCKPIT_WIDGET_MIN_HEIGHT = 60;
  const COCKPIT_WIDGET_MAX_HEIGHT = 1200;
  const COCKPIT_WIDGET_BRIDGE_VERSION = "1.0.0";

  const _cockpitWidgetRegistry = new Map();

  function _validateCockpitWidgetDescriptor(raw) {
    if (!raw || typeof raw !== "object") {
      return { ok: false, reason: "invalid_descriptor" };
    }
    const pluginId = validatePluginId(raw.pluginId || raw.plugin_id);
    if (!pluginId) {
      return { ok: false, reason: "invalid_plugin_id" };
    }
    const id = typeof raw.id === "string" ? raw.id : "";
    if (!WAVE2_ID_RE.test(id)) {
      return { ok: false, reason: "invalid_widget_id" };
    }
    if (!_isSafeWave2BoundedText(raw.title, 64, false)) {
      return { ok: false, reason: "invalid_title" };
    }
    if (raw.slot !== undefined && raw.slot !== "cockpit.widget") {
      return { ok: false, reason: "invalid_slot" };
    }
    if (raw.mode !== undefined && raw.mode !== "sandboxed-iframe") {
      return { ok: false, reason: "invalid_mode" };
    }
    const size = raw.size === undefined ? "md" : raw.size;
    if (typeof size !== "string" || !COCKPIT_WIDGET_SIZE_SET.has(size)) {
      return { ok: false, reason: "invalid_size" };
    }
    let priority = 100;
    if (raw.priority !== undefined) {
      if (typeof raw.priority !== "number" || !Number.isFinite(raw.priority) || Math.floor(raw.priority) !== raw.priority || raw.priority < 0 || raw.priority > 1000) {
        return { ok: false, reason: "invalid_priority" };
      }
      priority = raw.priority;
    }
    let refreshSec = null;
    if (raw.refreshSec !== undefined && raw.refreshSec !== null) {
      if (typeof raw.refreshSec !== "number" || !Number.isFinite(raw.refreshSec) || Math.floor(raw.refreshSec) !== raw.refreshSec || raw.refreshSec < 5 || raw.refreshSec > 3600) {
        return { ok: false, reason: "invalid_refresh_sec" };
      }
      refreshSec = raw.refreshSec;
    }
    const expectedUrl = COCKPIT_WIDGET_ENTRY_PREFIX + pluginId + "/" + id + "/entry";
    const entryUrl = _validateWave2RouteUrl(
      raw.entryUrl,
      COCKPIT_WIDGET_ENTRY_PREFIX,
      COCKPIT_WIDGET_ENTRY_URL_RE,
      expectedUrl
    );
    if (!entryUrl) {
      return { ok: false, reason: "invalid_entry_url" };
    }
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "user";
    return {
      ok: true,
      widget: Object.freeze({
        id: id,
        key: "widget:" + pluginId + ":" + id,
        pluginId: pluginId,
        pluginName: _sanitizeWave2Text(raw.pluginName, 80) || pluginId,
        pluginVersion: _sanitizeWave2Text(raw.pluginVersion, 32),
        source: source,
        slot: "cockpit.widget",
        mode: "sandboxed-iframe",
        title: raw.title.trim(),
        size: size,
        priority: priority,
        refreshSec: refreshSec,
        entryUrl: entryUrl,
      }),
    };
  }

  function registerPluginCockpitWidgets(widgets, opts) {
    const options = opts || {};
    const replace = options.replace !== false;
    if (replace) {
      _cockpitWidgetRegistry.clear();
    }
    const registered = [];
    const rejected = [];
    if (!Array.isArray(widgets)) {
      rejected.push({ id: null, reason: "widgets_must_be_array" });
      return { ok: false, registered: registered, rejected: rejected };
    }
    for (let i = 0; i < widgets.length; i += 1) {
      const check = _validateCockpitWidgetDescriptor(widgets[i]);
      if (!check.ok) {
        rejected.push({
          id: widgets[i] && typeof widgets[i].id === "string" ? widgets[i].id : null,
          pluginId: widgets[i] && typeof widgets[i].pluginId === "string" ? widgets[i].pluginId : null,
          reason: check.reason,
        });
        continue;
      }
      if (_cockpitWidgetRegistry.has(check.widget.key)) {
        rejected.push({
          id: check.widget.id,
          pluginId: check.widget.pluginId,
          reason: "duplicate_widget",
        });
        continue;
      }
      _cockpitWidgetRegistry.set(check.widget.key, check.widget);
      registered.push(check.widget);
    }
    return { ok: true, registered: registered, rejected: rejected };
  }

  function getRegisteredCockpitWidgets() {
    return Array.from(_cockpitWidgetRegistry.values()).sort(function (a, b) {
      if (a.priority !== b.priority) return a.priority - b.priority;
      if (a.pluginId !== b.pluginId) return a.pluginId < b.pluginId ? -1 : 1;
      return a.id < b.id ? -1 : (a.id > b.id ? 1 : 0);
    });
  }

  function _resolveRegisteredWidget(widgetOrKey) {
    if (typeof widgetOrKey === "string") {
      const raw = widgetOrKey.trim();
      if (_cockpitWidgetRegistry.has(raw)) {
        return _cockpitWidgetRegistry.get(raw);
      }
      const matches = Array.from(_cockpitWidgetRegistry.values()).filter(function (w) {
        return w.id === raw;
      });
      return matches.length === 1 ? matches[0] : null;
    }
    if (widgetOrKey && typeof widgetOrKey === "object") {
      if (typeof widgetOrKey.key === "string" && _cockpitWidgetRegistry.has(widgetOrKey.key)) {
        return _cockpitWidgetRegistry.get(widgetOrKey.key);
      }
      const pid = validatePluginId(widgetOrKey.pluginId || widgetOrKey.plugin_id);
      if (pid && typeof widgetOrKey.id === "string") {
        const key = "widget:" + pid + ":" + widgetOrKey.id;
        return _cockpitWidgetRegistry.get(key) || null;
      }
    }
    return null;
  }

  function _clampCockpitWidgetHeight(rawHeight) {
    const n = Number(rawHeight);
    if (!Number.isFinite(n)) return null;
    return Math.max(COCKPIT_WIDGET_MIN_HEIGHT, Math.min(COCKPIT_WIDGET_MAX_HEIGHT, Math.round(n)));
  }

  function renderPluginCockpitWidget(widgetOrKey, opts) {
    const widget = _resolveRegisteredWidget(widgetOrKey);
    if (!widget) return null;
    const options = opts || {};
    const doc = options.document || (typeof document !== "undefined" ? document : null);
    const win = options.window || (typeof window !== "undefined" ? window : null);
    if (!doc) {
      throw new Error("renderPluginCockpitWidget requires a DOM document");
    }

    const wrapper = doc.createElement("div");
    wrapper.className = "wd-plugin-cockpit-widget";
    wrapper.setAttribute("data-plugin-id", widget.pluginId);
    wrapper.setAttribute("data-widget-id", widget.id);
    wrapper.setAttribute("data-widget-key", widget.key);
    wrapper.setAttribute("data-widget-slot", "cockpit.widget");
    wrapper.setAttribute("data-widget-size", widget.size);
    if (wrapper.style) {
      wrapper.style.border = "1px solid var(--border)";
      wrapper.style.borderRadius = "10px";
      wrapper.style.overflow = "hidden";
      wrapper.style.background = "var(--surface)";
    }

    const header = doc.createElement("div");
    header.className = "wd-plugin-cockpit-widget-header";
    header.textContent = widget.title;
    if (header.style) {
      header.style.padding = "6px 10px";
      header.style.fontSize = "11px";
      header.style.fontWeight = "600";
      header.style.color = "var(--muted)";
      header.style.borderBottom = "1px solid var(--border)";
    }
    wrapper.appendChild(header);

    const iframe = doc.createElement("iframe");
    // Strictly allow-scripts only: NEVER allow-same-origin.
    iframe.setAttribute("sandbox", IFRAME_SANDBOX);
    iframe.setAttribute("referrerpolicy", "no-referrer");
    iframe.setAttribute("loading", "lazy");
    iframe.setAttribute("data-plugin-id", widget.pluginId);
    iframe.setAttribute("data-widget-id", widget.id);
    iframe.setAttribute("title", widget.title);
    const defaultH = COCKPIT_WIDGET_DEFAULT_HEIGHT[widget.size] || 260;
    const initH = options.initialHeight !== undefined
      ? (_clampCockpitWidgetHeight(options.initialHeight) || defaultH)
      : defaultH;
    if (iframe.style) {
      iframe.style.width = "100%";
      iframe.style.border = "0";
      iframe.style.display = "block";
      iframe.style.background = "transparent";
      iframe.style.height = initH + "px";
    }
    if (typeof options.srcdoc === "string") {
      iframe.srcdoc = options.srcdoc;
    } else {
      iframe.setAttribute("src", widget.entryUrl);
    }
    wrapper.appendChild(iframe);

    function buildInitMessage() {
      return {
        type: "wolfeden:cockpit-widget:init",
        bridgeVersion: COCKPIT_WIDGET_BRIDGE_VERSION,
        protocol: BRIDGE_PROTOCOL,
        widgetId: widget.id,
        widgetKey: widget.key,
        size: widget.size,
        refreshSec: widget.refreshSec,
        theme: _getChatCardThemeTokens(win),
      };
    }

    function sendInit() {
      const cw = iframe.contentWindow;
      if (!cw || typeof cw.postMessage !== "function") return null;
      const msg = buildInitMessage();
      try {
        // Sandboxed opaque-origin iframe requires targetOrigin "*";
        // inbound messages are strictly verified by event.source === iframe.contentWindow.
        cw.postMessage(msg, "*");
      } catch (_) {}
      return msg;
    }

    function onMessage(ev) {
      if (!ev || !ev.data || typeof ev.data !== "object") return;
      if (!ev.source || !iframe.contentWindow || ev.source !== iframe.contentWindow) return;
      const data = ev.data;

      if (data.type === "wolfeden:cockpit-widget:ready") {
        sendInit();
        return;
      }

      if (data.type === "wolfeden:cockpit-widget:resize") {
        const clamped = _clampCockpitWidgetHeight(data.height);
        if (clamped !== null && iframe.style) {
          iframe.style.height = clamped + "px";
        }
        return;
      }

      if (data.jsonrpc === "2.0" && data.protocol === BRIDGE_PROTOCOL) {
        const method = String(data.method || "").trim();
        const params = data.params && typeof data.params === "object" ? data.params : {};
        if (method === "resize") {
          const clamped = _clampCockpitWidgetHeight(params.height);
          if (clamped === null) {
            _bridgeReply(ev.source, data.id, null, { code: -32602, message: "Invalid height" });
            return;
          }
          if (iframe.style) {
            iframe.style.height = clamped + "px";
          }
          _bridgeReply(ev.source, data.id, { height: clamped }, null);
          return;
        }
        if (method === "theme.read") {
          const active = readActiveThemeTokens(doc);
          _bridgeReply(
            ev.source,
            data.id,
            {
              theme: active.theme,
              tokens: _getChatCardThemeTokens(win) || active.tokens,
            },
            null
          );
          return;
        }
      }
    }

    if (typeof iframe.addEventListener === "function") {
      iframe.addEventListener("load", sendInit);
    }
    if (win && typeof win.addEventListener === "function") {
      win.addEventListener("message", onMessage);
    }

    wrapper._wdCockpitWidgetSendInit = sendInit;
    wrapper._wdCockpitWidgetDestroy = function () {
      if (typeof iframe.removeEventListener === "function") {
        iframe.removeEventListener("load", sendInit);
      }
      if (win && typeof win.removeEventListener === "function") {
        win.removeEventListener("message", onMessage);
      }
    };

    return wrapper;
  }

  // -------------------------------------------------------------------------
  // Wave 2B: PluginComposerActions (contributes.composerActions / plain-text)
  // -------------------------------------------------------------------------

  const COMPOSER_ACTIONS_SCHEMA = "wolfeden-plugin-composer-actions.v1";
  const COMPOSER_ACTIONS_ROUTE_PATH = "/api/plugins/composer-actions";
  const COMPOSER_ACTION_PLACEMENTS = Object.freeze(["composer", "palette", "both"]);
  const COMPOSER_ACTION_PLACEMENT_SET = new Set(COMPOSER_ACTION_PLACEMENTS);
  const COMPOSER_ACTION_KINDS = Object.freeze(["prompt_template", "rpc"]);
  const COMPOSER_ACTION_KIND_SET = new Set(COMPOSER_ACTION_KINDS);

  const RESERVED_SLASH_COMMANDS = Object.freeze([
    "/clear",
    "/compact",
    "/plan",
    "/goal",
    "/swarm",
    "/triage",
    "/retro",
    "/init",
    "/alias",
    "/teach-me",
    "/learn",
    "/boost",
    "/browser",
    "/schedule",
    "/teamwork",
    "/grill-me",
    "/faq",
    "/glossary",
    "/help",
    "/status",
    "/reset",
    "/recall",
    "/propose-skill",
  ]);
  const RESERVED_SLASH_COMMAND_SET = new Set(RESERVED_SLASH_COMMANDS);

  const _composerActionRegistry = new Map();
  const _composerSlashRegistry = new Map();

  function _validateComposerActionDescriptor(raw) {
    if (!raw || typeof raw !== "object") {
      return { ok: false, reason: "invalid_descriptor" };
    }
    const pluginId = validatePluginId(raw.pluginId || raw.plugin_id);
    if (!pluginId) {
      return { ok: false, reason: "invalid_plugin_id" };
    }
    const id = typeof raw.id === "string" ? raw.id : "";
    if (!WAVE2_ID_RE.test(id)) {
      return { ok: false, reason: "invalid_action_id" };
    }
    if (!_isSafeWave2BoundedText(raw.label, 48, false)) {
      return { ok: false, reason: "invalid_label" };
    }
    let description = "";
    if (raw.description !== undefined && raw.description !== null) {
      if (!_isSafeWave2BoundedText(raw.description, 140, true)) {
        return { ok: false, reason: "invalid_description" };
      }
      description = raw.description;
    }
    let slashCommand = null;
    if (raw.slashCommand !== undefined && raw.slashCommand !== null) {
      if (typeof raw.slashCommand !== "string" || !WAVE2_SLASH_RE.test(raw.slashCommand)) {
        return { ok: false, reason: "invalid_slash_command" };
      }
      if (RESERVED_SLASH_COMMAND_SET.has(raw.slashCommand)) {
        return { ok: false, reason: "reserved_slash_command" };
      }
      slashCommand = raw.slashCommand;
    }
    const placement = raw.placement === undefined ? "both" : raw.placement;
    if (typeof placement !== "string" || !COMPOSER_ACTION_PLACEMENT_SET.has(placement)) {
      return { ok: false, reason: "invalid_placement" };
    }
    const kind = raw.kind;
    if (typeof kind !== "string" || !COMPOSER_ACTION_KIND_SET.has(kind)) {
      return { ok: false, reason: "invalid_kind" };
    }
    let promptTemplate = null;
    let action = null;
    if (kind === "prompt_template") {
      if (
        typeof raw.promptTemplate !== "string" ||
        !raw.promptTemplate.trim() ||
        raw.promptTemplate.length > 2000 ||
        WAVE2_PROMPT_CONTROL_RE.test(raw.promptTemplate)
      ) {
        return { ok: false, reason: "invalid_prompt_template" };
      }
      if (raw.action !== undefined) {
        return { ok: false, reason: "forbidden_action_field" };
      }
      promptTemplate = raw.promptTemplate;
    } else if (kind === "rpc") {
      if (typeof raw.action !== "string" || !WAVE2_RPC_ACTION_RE.test(raw.action)) {
        return { ok: false, reason: "invalid_rpc_action" };
      }
      action = raw.action;
    }
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "user";
    return {
      ok: true,
      composerAction: Object.freeze({
        id: id,
        key: "composer:" + pluginId + ":" + id,
        pluginId: pluginId,
        pluginName: _sanitizeWave2Text(raw.pluginName, 80) || pluginId,
        pluginVersion: _sanitizeWave2Text(raw.pluginVersion, 32),
        source: source,
        label: raw.label.trim(),
        description: description,
        slashCommand: slashCommand,
        placement: placement,
        kind: kind,
        promptTemplate: promptTemplate,
        action: action,
      }),
    };
  }

  function registerPluginComposerActions(actions, opts) {
    const options = opts || {};
    const replace = options.replace !== false;
    if (replace) {
      _composerActionRegistry.clear();
      _composerSlashRegistry.clear();
    }
    const registered = [];
    const rejected = [];
    if (!Array.isArray(actions)) {
      rejected.push({ id: null, reason: "actions_must_be_array" });
      return { ok: false, registered: registered, rejected: rejected };
    }
    for (let i = 0; i < actions.length; i += 1) {
      const check = _validateComposerActionDescriptor(actions[i]);
      if (!check.ok) {
        rejected.push({
          id: actions[i] && typeof actions[i].id === "string" ? actions[i].id : null,
          slashCommand: actions[i] && typeof actions[i].slashCommand === "string" ? actions[i].slashCommand : null,
          pluginId: actions[i] && typeof actions[i].pluginId === "string" ? actions[i].pluginId : null,
          reason: check.reason,
        });
        continue;
      }
      const item = check.composerAction;
      if (_composerActionRegistry.has(item.key)) {
        rejected.push({
          id: item.id,
          slashCommand: item.slashCommand,
          pluginId: item.pluginId,
          reason: "duplicate_action",
        });
        continue;
      }
      if (item.slashCommand && _composerSlashRegistry.has(item.slashCommand)) {
        rejected.push({
          id: item.id,
          slashCommand: item.slashCommand,
          pluginId: item.pluginId,
          reason: "duplicate_slash_command",
        });
        continue;
      }
      _composerActionRegistry.set(item.key, item);
      if (item.slashCommand) {
        _composerSlashRegistry.set(item.slashCommand, item);
      }
      registered.push(item);
    }
    return { ok: true, registered: registered, rejected: rejected };
  }

  function getRegisteredComposerActions(opts) {
    const options = opts || {};
    const all = Array.from(_composerActionRegistry.values());
    const placement = typeof options.placement === "string" ? options.placement.trim() : "";
    if (!placement || placement === "both") return all;
    if (!COMPOSER_ACTION_PLACEMENT_SET.has(placement)) return [];
    return all.filter(function (a) {
      return a.placement === placement || a.placement === "both";
    });
  }

  function matchPluginSlashCommand(rawInput) {
    if (typeof rawInput !== "string") return null;
    const trimmed = rawInput.trimStart();
    if (!trimmed || trimmed.charAt(0) !== "/") return null;
    const wsIdx = trimmed.search(/\s/);
    const token = (wsIdx === -1 ? trimmed : trimmed.slice(0, wsIdx)).toLowerCase();
    if (!WAVE2_SLASH_RE.test(token)) return null;
    if (RESERVED_SLASH_COMMAND_SET.has(token)) return null;
    return _composerSlashRegistry.get(token) || null;
  }

  function renderPluginPromptTemplate(actionOrCommand, vars) {
    let item = null;
    if (typeof actionOrCommand === "string") {
      const key = actionOrCommand.trim();
      item = _composerActionRegistry.get(key) || matchPluginSlashCommand(key);
    } else if (actionOrCommand && typeof actionOrCommand === "object") {
      if (typeof actionOrCommand.key === "string" && _composerActionRegistry.has(actionOrCommand.key)) {
        item = _composerActionRegistry.get(actionOrCommand.key);
      } else if (typeof actionOrCommand.slashCommand === "string") {
        item = matchPluginSlashCommand(actionOrCommand.slashCommand);
      }
    }
    if (!item || item.kind !== "prompt_template" || typeof item.promptTemplate !== "string") {
      return null;
    }
    const cleanMap = Object.create(null);
    if (typeof vars === "string") {
      const cleanVal = vars.replace(WAVE2_PROMPT_CONTROL_RE, "");
      cleanMap.input = cleanVal;
      cleanMap.args = cleanVal;
    } else if (vars && typeof vars === "object") {
      const keys = Object.keys(vars);
      for (let i = 0; i < keys.length; i += 1) {
        const k = keys[i];
        if (!/^[a-zA-Z_][a-zA-Z0-9_-]{0,31}$/.test(k)) continue;
        const v = vars[k];
        cleanMap[k] = v == null ? "" : String(v).replace(WAVE2_PROMPT_CONTROL_RE, "");
      }
    }
    const rendered = item.promptTemplate.replace(/\{\{\s*([a-zA-Z_][a-zA-Z0-9_-]{0,31})\s*\}\}/g, function (match, name) {
      return Object.prototype.hasOwnProperty.call(cleanMap, name) ? cleanMap[name] : match;
    });
    return rendered.replace(WAVE2_PROMPT_CONTROL_RE, "");
  }

  // -------------------------------------------------------------------------
  // Wave 2C: PluginPersonas (contributes.personas / declarative packs)
  // -------------------------------------------------------------------------

  const PERSONAS_SCHEMA = "wolfeden-plugin-personas.v1";
  const PERSONAS_ROUTE_PATH = "/api/plugins/personas";
  const PERSONA_AVATAR_PREFIX = "/api/plugins/personas/";
  const PERSONA_AVATAR_URL_RE = /^\/api\/plugins\/personas\/[a-z0-9][a-z0-9._-]*\/[a-z0-9][a-z0-9-]{1,47}\/avatar$/;

  const RESERVED_PERSONA_IDS = Object.freeze([
    "torin",
    "sara",
    "wolfe",
    "sable",
    "vesper",
    "wren",
    "lux",
    "rook",
    "den",
    "human",
    "system",
    "all",
  ]);
  const RESERVED_PERSONA_ID_SET = new Set(RESERVED_PERSONA_IDS);

  const _personaRegistry = new Map();

  function _validatePersonaDescriptor(raw) {
    if (!raw || typeof raw !== "object") {
      return { ok: false, reason: "invalid_descriptor" };
    }
    const pluginId = validatePluginId(raw.pluginId || raw.plugin_id);
    if (!pluginId) {
      return { ok: false, reason: "invalid_plugin_id" };
    }
    const id = typeof raw.id === "string" ? raw.id : "";
    if (!WAVE2_ID_RE.test(id)) {
      return { ok: false, reason: "invalid_persona_id" };
    }
    if (RESERVED_PERSONA_ID_SET.has(id)) {
      return { ok: false, reason: "reserved_persona_id" };
    }
    if (!_isSafeWave2BoundedText(raw.name, 48, false)) {
      return { ok: false, reason: "invalid_name" };
    }
    let tagline = "";
    if (raw.tagline !== undefined && raw.tagline !== null) {
      if (!_isSafeWave2BoundedText(raw.tagline, 120, true)) {
        return { ok: false, reason: "invalid_tagline" };
      }
      tagline = raw.tagline;
    }
    let traits = [];
    if (raw.traits !== undefined && raw.traits !== null) {
      if (
        !Array.isArray(raw.traits) ||
        raw.traits.length > 8 ||
        !raw.traits.every(function (t) { return _isSafeWave2BoundedText(t, 32, false); })
      ) {
        return { ok: false, reason: "invalid_traits" };
      }
      traits = raw.traits.map(function (t) { return t.trim(); });
    }
    let accentColor = null;
    if (raw.accentColor !== undefined && raw.accentColor !== null) {
      if (typeof raw.accentColor !== "string" || !WAVE2_HEX_COLOR_RE.test(raw.accentColor)) {
        return { ok: false, reason: "invalid_accent_color" };
      }
      accentColor = raw.accentColor;
    }
    let avatarEmoji = null;
    if (raw.avatarEmoji !== undefined && raw.avatarEmoji !== null) {
      if (!_isSafeWave2BoundedText(raw.avatarEmoji, 16, false)) {
        return { ok: false, reason: "invalid_avatar_emoji" };
      }
      avatarEmoji = raw.avatarEmoji;
    }
    let avatarUrl = null;
    if (raw.avatarUrl !== undefined && raw.avatarUrl !== null) {
      const expectedAvatar = PERSONA_AVATAR_PREFIX + pluginId + "/" + id + "/avatar";
      const validAvatar = _validateWave2RouteUrl(
        raw.avatarUrl,
        PERSONA_AVATAR_PREFIX,
        PERSONA_AVATAR_URL_RE,
        expectedAvatar
      );
      if (!validAvatar) {
        return { ok: false, reason: "invalid_avatar_url" };
      }
      avatarUrl = validAvatar;
    }
    let promptStyle = "";
    if (raw.promptStyle !== undefined && raw.promptStyle !== null) {
      if (!_isSafeWave2BoundedText(raw.promptStyle, 600, true)) {
        return { ok: false, reason: "invalid_prompt_style" };
      }
      promptStyle = raw.promptStyle;
    }
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "user";
    return {
      ok: true,
      persona: Object.freeze({
        id: id,
        key: "persona:" + pluginId + ":" + id,
        pluginId: pluginId,
        pluginName: _sanitizeWave2Text(raw.pluginName, 80) || pluginId,
        pluginVersion: _sanitizeWave2Text(raw.pluginVersion, 32),
        source: source,
        name: raw.name.trim(),
        tagline: tagline,
        traits: Object.freeze(traits),
        accentColor: accentColor,
        avatarEmoji: avatarEmoji,
        avatarUrl: avatarUrl,
        promptStyle: promptStyle,
      }),
    };
  }

  function registerPluginPersonas(personas, opts) {
    const options = opts || {};
    const replace = options.replace !== false;
    if (replace) {
      _personaRegistry.clear();
    }
    const registered = [];
    const rejected = [];
    if (!Array.isArray(personas)) {
      rejected.push({ id: null, reason: "personas_must_be_array" });
      return { ok: false, registered: registered, rejected: rejected };
    }
    for (let i = 0; i < personas.length; i += 1) {
      const check = _validatePersonaDescriptor(personas[i]);
      if (!check.ok) {
        rejected.push({
          id: personas[i] && typeof personas[i].id === "string" ? personas[i].id : null,
          pluginId: personas[i] && typeof personas[i].pluginId === "string" ? personas[i].pluginId : null,
          reason: check.reason,
        });
        continue;
      }
      if (_personaRegistry.has(check.persona.id)) {
        rejected.push({
          id: check.persona.id,
          pluginId: check.persona.pluginId,
          reason: "duplicate_persona_id",
        });
        continue;
      }
      _personaRegistry.set(check.persona.id, check.persona);
      registered.push(check.persona);
    }
    return { ok: true, registered: registered, rejected: rejected };
  }

  function getRegisteredPersonas() {
    return Array.from(_personaRegistry.values());
  }

  // -------------------------------------------------------------------------
  // Wave 3 Shared Safety Helpers (zero DOM HTML sinks; strictly additive)
  // -------------------------------------------------------------------------

  const WAVE3_ID_RE = /^[a-z0-9][a-z0-9_-]{0,47}$/;
  const WAVE3_HEALTH_RPC_RE = /^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,75}$/;
  const WAVE3_NAV_HREF_MAX_LEN = 500;

  function _isSafeWave3BoundedInt(raw, min, max) {
    return (
      typeof raw === "number" &&
      Number.isFinite(raw) &&
      Math.floor(raw) === raw &&
      raw >= min &&
      raw <= max
    );
  }

  function _isSafeWave3Markdown(raw, maxLen) {
    if (typeof raw !== "string" || !raw.trim()) return false;
    if (raw.length > maxLen) return false;
    if (raw.indexOf("<") !== -1 || raw.indexOf(">") !== -1) return false;
    if (WAVE2_PROMPT_CONTROL_RE.test(raw)) return false;
    return true;
  }

  function _validateWave3InternalNavHref(raw, allowFragment) {
    if (typeof raw !== "string") return null;
    if (WAVE2_CONTROL_RE.test(raw)) return null;
    const trimmed = raw.trim();
    if (!trimmed || trimmed.length > WAVE3_NAV_HREF_MAX_LEN) return null;
    if (trimmed.charAt(0) === "#") {
      if (!allowFragment || trimmed.length < 2) return null;
    } else if (trimmed.charAt(0) !== "/") {
      return null;
    }
    if (trimmed.indexOf("//") !== -1) return null;
    if (trimmed.indexOf("..") !== -1) return null;
    if (trimmed.indexOf("\\") !== -1) return null;
    const lower = trimmed.toLowerCase();
    if (
      lower.indexOf("%2e") !== -1 ||
      lower.indexOf("%2f") !== -1 ||
      lower.indexOf("%5c") !== -1 ||
      lower.indexOf("%00") !== -1
    ) {
      return null;
    }
    return trimmed;
  }

  // -------------------------------------------------------------------------
  // Wave 3A: PluginComputeProviders (contributes.computeProviders)
  // -------------------------------------------------------------------------

  const COMPUTE_PROVIDERS_SCHEMA = "wolfeden-plugin-compute-providers.v1";
  const COMPUTE_PROVIDERS_ROUTE_PATH = "/api/plugins/compute-providers";
  const COMPUTE_PROVIDER_TRANSPORTS = Object.freeze(["http", "quic", "stdio"]);
  const COMPUTE_PROVIDER_TRANSPORT_SET = new Set(COMPUTE_PROVIDER_TRANSPORTS);
  const COMPUTE_PROVIDER_BASE_URL_POLICIES = Object.freeze([
    "localhost_only",
    "lan_private",
    "https_only",
  ]);
  const COMPUTE_PROVIDER_BASE_URL_POLICY_SET = new Set(COMPUTE_PROVIDER_BASE_URL_POLICIES);
  const COMPUTE_PROVIDER_CAPABILITIES = Object.freeze(["build", "review", "chat", "embed"]);
  const COMPUTE_PROVIDER_CAPABILITY_SET = new Set(COMPUTE_PROVIDER_CAPABILITIES);

  const _computeProviderRegistry = new Map();

  function _validateComputeProviderDescriptor(raw) {
    if (!raw || typeof raw !== "object") {
      return { ok: false, reason: "invalid_descriptor" };
    }
    const pluginId = validatePluginId(raw.pluginId || raw.plugin_id);
    if (!pluginId) {
      return { ok: false, reason: "invalid_plugin_id" };
    }
    const id = typeof raw.id === "string" ? raw.id : "";
    if (!WAVE3_ID_RE.test(id)) {
      return { ok: false, reason: "invalid_provider_id" };
    }
    if (!_isSafeWave2BoundedText(raw.label, 60, false)) {
      return { ok: false, reason: "invalid_label" };
    }
    if (typeof raw.transport !== "string" || !COMPUTE_PROVIDER_TRANSPORT_SET.has(raw.transport)) {
      return { ok: false, reason: "invalid_transport" };
    }
    const baseUrlPolicy = raw.baseUrlPolicy === undefined ? "localhost_only" : raw.baseUrlPolicy;
    if (
      typeof baseUrlPolicy !== "string" ||
      !COMPUTE_PROVIDER_BASE_URL_POLICY_SET.has(baseUrlPolicy)
    ) {
      return { ok: false, reason: "invalid_base_url_policy" };
    }
    if (!Array.isArray(raw.capabilities) || raw.capabilities.length === 0) {
      return { ok: false, reason: "invalid_capabilities" };
    }
    const capabilities = [];
    const seenCaps = new Set();
    for (let i = 0; i < raw.capabilities.length; i += 1) {
      const cap = raw.capabilities[i];
      if (typeof cap !== "string" || !COMPUTE_PROVIDER_CAPABILITY_SET.has(cap)) {
        return { ok: false, reason: "invalid_capabilities" };
      }
      if (seenCaps.has(cap)) {
        return { ok: false, reason: "duplicate_capability" };
      }
      seenCaps.add(cap);
      capabilities.push(cap);
    }
    const maxConcurrency = raw.maxConcurrency === undefined ? 2 : raw.maxConcurrency;
    if (!_isSafeWave3BoundedInt(maxConcurrency, 1, 16)) {
      return { ok: false, reason: "invalid_max_concurrency" };
    }
    if (typeof raw.healthCheckRpc !== "string" || !WAVE3_HEALTH_RPC_RE.test(raw.healthCheckRpc)) {
      return { ok: false, reason: "invalid_health_check_rpc" };
    }
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "user";
    return {
      ok: true,
      provider: Object.freeze({
        id: id,
        key: "compute:" + pluginId + ":" + id,
        pluginId: pluginId,
        pluginName: _sanitizeWave2Text(raw.pluginName, 80) || pluginId,
        pluginVersion: _sanitizeWave2Text(raw.pluginVersion, 32),
        source: source,
        label: raw.label.trim(),
        transport: raw.transport,
        baseUrlPolicy: baseUrlPolicy,
        capabilities: Object.freeze(capabilities),
        maxConcurrency: maxConcurrency,
        healthCheckRpc: raw.healthCheckRpc,
      }),
    };
  }

  function registerPluginComputeProviders(providers, opts) {
    const options = opts || {};
    const replace = options.replace !== false;
    if (replace) {
      _computeProviderRegistry.clear();
    }
    const registered = [];
    const rejected = [];
    if (!Array.isArray(providers)) {
      rejected.push({ id: null, reason: "providers_must_be_array" });
      return { ok: false, registered: registered, rejected: rejected };
    }
    for (let i = 0; i < providers.length; i += 1) {
      const check = _validateComputeProviderDescriptor(providers[i]);
      if (!check.ok) {
        rejected.push({
          id: providers[i] && typeof providers[i].id === "string" ? providers[i].id : null,
          pluginId: providers[i] && typeof providers[i].pluginId === "string" ? providers[i].pluginId : null,
          reason: check.reason,
        });
        continue;
      }
      if (_computeProviderRegistry.has(check.provider.key)) {
        rejected.push({
          id: check.provider.id,
          pluginId: check.provider.pluginId,
          reason: "duplicate_compute_provider",
        });
        continue;
      }
      _computeProviderRegistry.set(check.provider.key, check.provider);
      registered.push(check.provider);
    }
    return { ok: true, registered: registered, rejected: rejected };
  }

  function getRegisteredComputeProviders(opts) {
    const options = opts || {};
    const all = Array.from(_computeProviderRegistry.values()).sort(function (a, b) {
      if (a.pluginId !== b.pluginId) return a.pluginId < b.pluginId ? -1 : 1;
      return a.id < b.id ? -1 : (a.id > b.id ? 1 : 0);
    });
    const cap = typeof options.capability === "string" ? options.capability.trim() : "";
    if (!cap) return all;
    if (!COMPUTE_PROVIDER_CAPABILITY_SET.has(cap)) return [];
    return all.filter(function (p) {
      return p.capabilities.indexOf(cap) !== -1;
    });
  }

  // -------------------------------------------------------------------------
  // Wave 3B: PluginGuideExtensions (guideSections + onboardingSteps)
  // -------------------------------------------------------------------------

  const GUIDE_EXTENSIONS_SCHEMA = "wolfeden-plugin-guide-extensions.v1";
  const GUIDE_EXTENSIONS_ROUTE_PATH = "/api/plugins/guide-extensions";
  const GUIDE_SECTION_ENTRY_PREFIX = "/api/plugins/guide-extensions/";
  const GUIDE_SECTION_ENTRY_URL_RE = /^\/api\/plugins\/guide-extensions\/[a-z0-9][a-z0-9._-]*\/[a-z0-9][a-z0-9_-]{0,47}\/entry$/;
  const GUIDE_SECTION_KINDS = Object.freeze(["guide", "glossary", "faq"]);
  const GUIDE_SECTION_KIND_SET = new Set(GUIDE_SECTION_KINDS);

  const _guideSectionRegistry = new Map();
  const _onboardingStepRegistry = new Map();

  function _validateGuideSectionDescriptor(raw) {
    if (!raw || typeof raw !== "object") {
      return { ok: false, reason: "invalid_descriptor" };
    }
    const pluginId = validatePluginId(raw.pluginId || raw.plugin_id);
    if (!pluginId) {
      return { ok: false, reason: "invalid_plugin_id" };
    }
    const id = typeof raw.id === "string" ? raw.id : "";
    if (!WAVE3_ID_RE.test(id)) {
      return { ok: false, reason: "invalid_section_id" };
    }
    if (!_isSafeWave2BoundedText(raw.title, 80, false)) {
      return { ok: false, reason: "invalid_title" };
    }
    const section = raw.section === undefined ? "guide" : raw.section;
    if (typeof section !== "string" || !GUIDE_SECTION_KIND_SET.has(section)) {
      return { ok: false, reason: "invalid_section_kind" };
    }
    const order = raw.order === undefined ? 100 : raw.order;
    if (!_isSafeWave3BoundedInt(order, 0, 10000)) {
      return { ok: false, reason: "invalid_order" };
    }
    let summary = "";
    if (raw.summary !== undefined && raw.summary !== null) {
      if (!_isSafeWave2BoundedText(raw.summary, 240, true)) {
        return { ok: false, reason: "invalid_summary" };
      }
      summary = raw.summary;
    }
    let markdown = null;
    if (raw.markdown !== undefined && raw.markdown !== null) {
      if (!_isSafeWave3Markdown(raw.markdown, 16000)) {
        return { ok: false, reason: "invalid_markdown" };
      }
      markdown = raw.markdown;
    }
    let entryUrl = null;
    if (raw.entryUrl !== undefined && raw.entryUrl !== null) {
      const expected = GUIDE_SECTION_ENTRY_PREFIX + pluginId + "/" + id + "/entry";
      const validEntry = _validateWave2RouteUrl(
        raw.entryUrl,
        GUIDE_SECTION_ENTRY_PREFIX,
        GUIDE_SECTION_ENTRY_URL_RE,
        expected
      );
      if (!validEntry) {
        return { ok: false, reason: "invalid_entry_url" };
      }
      entryUrl = validEntry;
    }
    if (markdown === null && entryUrl === null) {
      return { ok: false, reason: "missing_content" };
    }
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "user";
    return {
      ok: true,
      section: Object.freeze({
        id: id,
        key: "guide-section:" + pluginId + ":" + id,
        pluginId: pluginId,
        pluginName: _sanitizeWave2Text(raw.pluginName, 80) || pluginId,
        pluginVersion: _sanitizeWave2Text(raw.pluginVersion, 32),
        source: source,
        title: raw.title.trim(),
        section: section,
        order: order,
        summary: summary,
        markdown: markdown,
        entryUrl: entryUrl,
      }),
    };
  }

  function _validateOnboardingStepDescriptor(raw) {
    if (!raw || typeof raw !== "object") {
      return { ok: false, reason: "invalid_descriptor" };
    }
    const pluginId = validatePluginId(raw.pluginId || raw.plugin_id);
    if (!pluginId) {
      return { ok: false, reason: "invalid_plugin_id" };
    }
    const id = typeof raw.id === "string" ? raw.id : "";
    if (!WAVE3_ID_RE.test(id)) {
      return { ok: false, reason: "invalid_step_id" };
    }
    if (!_isSafeWave2BoundedText(raw.title, 80, false)) {
      return { ok: false, reason: "invalid_title" };
    }
    if (!_isSafeWave2BoundedText(raw.description, 320, false)) {
      return { ok: false, reason: "invalid_description" };
    }
    const order = raw.order === undefined ? 100 : raw.order;
    if (!_isSafeWave3BoundedInt(order, 0, 10000)) {
      return { ok: false, reason: "invalid_order" };
    }
    let actionLabel = null;
    if (raw.actionLabel !== undefined && raw.actionLabel !== null) {
      if (!_isSafeWave2BoundedText(raw.actionLabel, 40, false)) {
        return { ok: false, reason: "invalid_action_label" };
      }
      actionLabel = raw.actionLabel.trim();
    }
    let actionHref = null;
    if (raw.actionHref !== undefined && raw.actionHref !== null) {
      const validHref = _validateWave3InternalNavHref(raw.actionHref, true);
      if (!validHref) {
        return { ok: false, reason: "invalid_action_href" };
      }
      actionHref = validHref;
    }
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "user";
    return {
      ok: true,
      step: Object.freeze({
        id: id,
        key: "onboarding-step:" + pluginId + ":" + id,
        pluginId: pluginId,
        pluginName: _sanitizeWave2Text(raw.pluginName, 80) || pluginId,
        pluginVersion: _sanitizeWave2Text(raw.pluginVersion, 32),
        source: source,
        title: raw.title.trim(),
        description: raw.description.trim(),
        order: order,
        actionLabel: actionLabel,
        actionHref: actionHref,
      }),
    };
  }

  function registerPluginGuideExtensions(extensions, opts) {
    const options = opts || {};
    const replace = options.replace !== false;
    if (replace) {
      _guideSectionRegistry.clear();
      _onboardingStepRegistry.clear();
    }
    const registeredSections = [];
    const rejectedSections = [];
    const registeredSteps = [];
    const rejectedSteps = [];
    if (!extensions || typeof extensions !== "object" || Array.isArray(extensions)) {
      rejectedSections.push({ id: null, reason: "extensions_must_be_object" });
      return {
        ok: false,
        registeredSections: registeredSections,
        rejectedSections: rejectedSections,
        registeredSteps: registeredSteps,
        rejectedSteps: rejectedSteps,
      };
    }
    let ok = true;
    const rawSections = extensions.guideSections === undefined ? [] : extensions.guideSections;
    if (!Array.isArray(rawSections)) {
      ok = false;
      rejectedSections.push({ id: null, reason: "guide_sections_must_be_array" });
    } else {
      for (let i = 0; i < rawSections.length; i += 1) {
        const check = _validateGuideSectionDescriptor(rawSections[i]);
        if (!check.ok) {
          rejectedSections.push({
            id: rawSections[i] && typeof rawSections[i].id === "string" ? rawSections[i].id : null,
            pluginId: rawSections[i] && typeof rawSections[i].pluginId === "string" ? rawSections[i].pluginId : null,
            reason: check.reason,
          });
          continue;
        }
        if (_guideSectionRegistry.has(check.section.key)) {
          rejectedSections.push({
            id: check.section.id,
            pluginId: check.section.pluginId,
            reason: "duplicate_guide_section",
          });
          continue;
        }
        _guideSectionRegistry.set(check.section.key, check.section);
        registeredSections.push(check.section);
      }
    }
    const rawSteps = extensions.onboardingSteps === undefined ? [] : extensions.onboardingSteps;
    if (!Array.isArray(rawSteps)) {
      ok = false;
      rejectedSteps.push({ id: null, reason: "onboarding_steps_must_be_array" });
    } else {
      for (let i = 0; i < rawSteps.length; i += 1) {
        const check = _validateOnboardingStepDescriptor(rawSteps[i]);
        if (!check.ok) {
          rejectedSteps.push({
            id: rawSteps[i] && typeof rawSteps[i].id === "string" ? rawSteps[i].id : null,
            pluginId: rawSteps[i] && typeof rawSteps[i].pluginId === "string" ? rawSteps[i].pluginId : null,
            reason: check.reason,
          });
          continue;
        }
        if (_onboardingStepRegistry.has(check.step.key)) {
          rejectedSteps.push({
            id: check.step.id,
            pluginId: check.step.pluginId,
            reason: "duplicate_onboarding_step",
          });
          continue;
        }
        _onboardingStepRegistry.set(check.step.key, check.step);
        registeredSteps.push(check.step);
      }
    }
    return {
      ok: ok,
      registeredSections: registeredSections,
      rejectedSections: rejectedSections,
      registeredSteps: registeredSteps,
      rejectedSteps: rejectedSteps,
    };
  }

  function _sortByOrderPluginId(a, b) {
    if (a.order !== b.order) return a.order - b.order;
    if (a.pluginId !== b.pluginId) return a.pluginId < b.pluginId ? -1 : 1;
    return a.id < b.id ? -1 : (a.id > b.id ? 1 : 0);
  }

  function getRegisteredGuideSections(opts) {
    const options = opts || {};
    const all = Array.from(_guideSectionRegistry.values()).sort(_sortByOrderPluginId);
    const kind = typeof options.section === "string" ? options.section.trim() : "";
    if (!kind) return all;
    if (!GUIDE_SECTION_KIND_SET.has(kind)) return [];
    return all.filter(function (s) {
      return s.section === kind;
    });
  }

  function getRegisteredOnboardingSteps() {
    return Array.from(_onboardingStepRegistry.values()).sort(_sortByOrderPluginId);
  }

  // -------------------------------------------------------------------------
  // Wave 3C: PluginCompanionCards (trayItems + mobileCards / sandboxed iframe)
  // -------------------------------------------------------------------------

  const COMPANION_CARDS_SCHEMA = "wolfeden-plugin-companion-cards.v1";
  const COMPANION_CARDS_ROUTE_PATH = "/api/plugins/companion-cards";
  const MOBILE_CARD_ENTRY_PREFIX = "/api/plugins/companion-cards/";
  const MOBILE_CARD_ENTRY_URL_RE = /^\/api\/plugins\/companion-cards\/[a-z0-9][a-z0-9._-]*\/[a-z0-9][a-z0-9_-]{0,47}\/entry$/;
  const TRAY_ITEM_ACTION_KINDS = Object.freeze(["open_path", "rpc"]);
  const TRAY_ITEM_ACTION_KIND_SET = new Set(TRAY_ITEM_ACTION_KINDS);
  const MOBILE_CARD_DEFAULT_HEIGHT = 240;
  const MOBILE_CARD_MIN_HEIGHT = 60;
  const MOBILE_CARD_MAX_HEIGHT = 1200;
  const MOBILE_CARD_BRIDGE_VERSION = "1.0.0";

  const _trayItemRegistry = new Map();
  const _mobileCardRegistry = new Map();

  function _validateTrayItemDescriptor(raw) {
    if (!raw || typeof raw !== "object") {
      return { ok: false, reason: "invalid_descriptor" };
    }
    const pluginId = validatePluginId(raw.pluginId || raw.plugin_id);
    if (!pluginId) {
      return { ok: false, reason: "invalid_plugin_id" };
    }
    const id = typeof raw.id === "string" ? raw.id : "";
    if (!WAVE3_ID_RE.test(id)) {
      return { ok: false, reason: "invalid_tray_item_id" };
    }
    if (!_isSafeWave2BoundedText(raw.label, 48, false)) {
      return { ok: false, reason: "invalid_label" };
    }
    const order = raw.order === undefined ? 100 : raw.order;
    if (!_isSafeWave3BoundedInt(order, 0, 10000)) {
      return { ok: false, reason: "invalid_order" };
    }
    const actionKind = raw.actionKind;
    if (typeof actionKind !== "string" || !TRAY_ITEM_ACTION_KIND_SET.has(actionKind)) {
      return { ok: false, reason: "invalid_action_kind" };
    }
    let openPath = null;
    let rpcMethod = null;
    if (actionKind === "open_path") {
      if (raw.rpcMethod !== undefined && raw.rpcMethod !== null) {
        return { ok: false, reason: "forbidden_rpc_method" };
      }
      const validPath = _validateWave3InternalNavHref(raw.openPath, false);
      if (!validPath) {
        return { ok: false, reason: "invalid_open_path" };
      }
      openPath = validPath;
    } else {
      if (raw.openPath !== undefined && raw.openPath !== null) {
        return { ok: false, reason: "forbidden_open_path" };
      }
      if (typeof raw.rpcMethod !== "string" || !WAVE2_RPC_ACTION_RE.test(raw.rpcMethod)) {
        return { ok: false, reason: "invalid_rpc_method" };
      }
      rpcMethod = raw.rpcMethod;
    }
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "user";
    return {
      ok: true,
      trayItem: Object.freeze({
        id: id,
        key: "tray:" + pluginId + ":" + id,
        pluginId: pluginId,
        pluginName: _sanitizeWave2Text(raw.pluginName, 80) || pluginId,
        pluginVersion: _sanitizeWave2Text(raw.pluginVersion, 32),
        source: source,
        label: raw.label.trim(),
        actionKind: actionKind,
        order: order,
        openPath: openPath,
        rpcMethod: rpcMethod,
      }),
    };
  }

  function _validateMobileCardDescriptor(raw) {
    if (!raw || typeof raw !== "object") {
      return { ok: false, reason: "invalid_descriptor" };
    }
    const pluginId = validatePluginId(raw.pluginId || raw.plugin_id);
    if (!pluginId) {
      return { ok: false, reason: "invalid_plugin_id" };
    }
    const id = typeof raw.id === "string" ? raw.id : "";
    if (!WAVE3_ID_RE.test(id)) {
      return { ok: false, reason: "invalid_card_id" };
    }
    if (!_isSafeWave2BoundedText(raw.title, 60, false)) {
      return { ok: false, reason: "invalid_title" };
    }
    if (raw.slot !== undefined && raw.slot !== "mobile.card") {
      return { ok: false, reason: "invalid_slot" };
    }
    if (raw.mode !== undefined && raw.mode !== "sandboxed-iframe") {
      return { ok: false, reason: "invalid_mode" };
    }
    const priority = raw.priority === undefined ? 100 : raw.priority;
    if (!_isSafeWave3BoundedInt(priority, 0, 1000)) {
      return { ok: false, reason: "invalid_priority" };
    }
    const refreshSec = raw.refreshSec === undefined ? 60 : raw.refreshSec;
    if (!_isSafeWave3BoundedInt(refreshSec, 0, 3600)) {
      return { ok: false, reason: "invalid_refresh_sec" };
    }
    const expectedUrl = MOBILE_CARD_ENTRY_PREFIX + pluginId + "/" + id + "/entry";
    const entryUrl = _validateWave2RouteUrl(
      raw.entryUrl,
      MOBILE_CARD_ENTRY_PREFIX,
      MOBILE_CARD_ENTRY_URL_RE,
      expectedUrl
    );
    if (!entryUrl) {
      return { ok: false, reason: "invalid_entry_url" };
    }
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "user";
    return {
      ok: true,
      card: Object.freeze({
        id: id,
        key: "mobile-card:" + pluginId + ":" + id,
        pluginId: pluginId,
        pluginName: _sanitizeWave2Text(raw.pluginName, 80) || pluginId,
        pluginVersion: _sanitizeWave2Text(raw.pluginVersion, 32),
        source: source,
        title: raw.title.trim(),
        slot: "mobile.card",
        mode: "sandboxed-iframe",
        priority: priority,
        refreshSec: refreshSec,
        entryUrl: entryUrl,
      }),
    };
  }

  function registerPluginCompanionCards(payload, opts) {
    const options = opts || {};
    const replace = options.replace !== false;
    if (replace) {
      _trayItemRegistry.clear();
      _mobileCardRegistry.clear();
    }
    const registeredTrayItems = [];
    const rejectedTrayItems = [];
    const registeredMobileCards = [];
    const rejectedMobileCards = [];
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
      rejectedTrayItems.push({ id: null, reason: "payload_must_be_object" });
      return {
        ok: false,
        registeredTrayItems: registeredTrayItems,
        rejectedTrayItems: rejectedTrayItems,
        registeredMobileCards: registeredMobileCards,
        rejectedMobileCards: rejectedMobileCards,
      };
    }
    let ok = true;
    const rawTrayItems = payload.trayItems === undefined ? [] : payload.trayItems;
    if (!Array.isArray(rawTrayItems)) {
      ok = false;
      rejectedTrayItems.push({ id: null, reason: "tray_items_must_be_array" });
    } else {
      for (let i = 0; i < rawTrayItems.length; i += 1) {
        const check = _validateTrayItemDescriptor(rawTrayItems[i]);
        if (!check.ok) {
          rejectedTrayItems.push({
            id: rawTrayItems[i] && typeof rawTrayItems[i].id === "string" ? rawTrayItems[i].id : null,
            pluginId: rawTrayItems[i] && typeof rawTrayItems[i].pluginId === "string" ? rawTrayItems[i].pluginId : null,
            reason: check.reason,
          });
          continue;
        }
        if (_trayItemRegistry.has(check.trayItem.key)) {
          rejectedTrayItems.push({
            id: check.trayItem.id,
            pluginId: check.trayItem.pluginId,
            reason: "duplicate_tray_item",
          });
          continue;
        }
        _trayItemRegistry.set(check.trayItem.key, check.trayItem);
        registeredTrayItems.push(check.trayItem);
      }
    }
    const rawMobileCards = payload.mobileCards === undefined ? [] : payload.mobileCards;
    if (!Array.isArray(rawMobileCards)) {
      ok = false;
      rejectedMobileCards.push({ id: null, reason: "mobile_cards_must_be_array" });
    } else {
      for (let i = 0; i < rawMobileCards.length; i += 1) {
        const check = _validateMobileCardDescriptor(rawMobileCards[i]);
        if (!check.ok) {
          rejectedMobileCards.push({
            id: rawMobileCards[i] && typeof rawMobileCards[i].id === "string" ? rawMobileCards[i].id : null,
            pluginId: rawMobileCards[i] && typeof rawMobileCards[i].pluginId === "string" ? rawMobileCards[i].pluginId : null,
            reason: check.reason,
          });
          continue;
        }
        if (_mobileCardRegistry.has(check.card.key)) {
          rejectedMobileCards.push({
            id: check.card.id,
            pluginId: check.card.pluginId,
            reason: "duplicate_mobile_card",
          });
          continue;
        }
        _mobileCardRegistry.set(check.card.key, check.card);
        registeredMobileCards.push(check.card);
      }
    }
    return {
      ok: ok,
      registeredTrayItems: registeredTrayItems,
      rejectedTrayItems: rejectedTrayItems,
      registeredMobileCards: registeredMobileCards,
      rejectedMobileCards: rejectedMobileCards,
    };
  }

  function getRegisteredTrayItems() {
    return Array.from(_trayItemRegistry.values()).sort(_sortByOrderPluginId);
  }

  function getRegisteredMobileCards() {
    return Array.from(_mobileCardRegistry.values()).sort(function (a, b) {
      if (a.priority !== b.priority) return a.priority - b.priority;
      if (a.pluginId !== b.pluginId) return a.pluginId < b.pluginId ? -1 : 1;
      return a.id < b.id ? -1 : (a.id > b.id ? 1 : 0);
    });
  }

  function _resolveRegisteredMobileCard(cardOrKey) {
    if (typeof cardOrKey === "string") {
      const raw = cardOrKey.trim();
      if (_mobileCardRegistry.has(raw)) {
        return _mobileCardRegistry.get(raw);
      }
      const matches = Array.from(_mobileCardRegistry.values()).filter(function (c) {
        return c.id === raw;
      });
      return matches.length === 1 ? matches[0] : null;
    }
    if (cardOrKey && typeof cardOrKey === "object") {
      if (typeof cardOrKey.key === "string" && _mobileCardRegistry.has(cardOrKey.key)) {
        return _mobileCardRegistry.get(cardOrKey.key);
      }
      const pid = validatePluginId(cardOrKey.pluginId || cardOrKey.plugin_id);
      if (pid && typeof cardOrKey.id === "string") {
        const key = "mobile-card:" + pid + ":" + cardOrKey.id;
        return _mobileCardRegistry.get(key) || null;
      }
    }
    return null;
  }

  function _clampMobileCardHeight(rawHeight) {
    const n = Number(rawHeight);
    if (!Number.isFinite(n)) return null;
    return Math.max(MOBILE_CARD_MIN_HEIGHT, Math.min(MOBILE_CARD_MAX_HEIGHT, Math.round(n)));
  }

  function renderPluginMobileCard(cardOrKey, opts) {
    const card = _resolveRegisteredMobileCard(cardOrKey);
    if (!card) return null;
    const options = opts || {};
    const doc = options.document || (typeof document !== "undefined" ? document : null);
    const win = options.window || (typeof window !== "undefined" ? window : null);
    if (!doc) {
      throw new Error("renderPluginMobileCard requires a DOM document");
    }

    const wrapper = doc.createElement("div");
    wrapper.className = "wd-plugin-mobile-card";
    wrapper.setAttribute("data-plugin-id", card.pluginId);
    wrapper.setAttribute("data-card-id", card.id);
    wrapper.setAttribute("data-card-key", card.key);
    wrapper.setAttribute("data-card-slot", "mobile.card");
    if (wrapper.style) {
      wrapper.style.border = "1px solid var(--border)";
      wrapper.style.borderRadius = "10px";
      wrapper.style.overflow = "hidden";
      wrapper.style.background = "var(--surface)";
    }

    const header = doc.createElement("div");
    header.className = "wd-plugin-mobile-card-header";
    header.textContent = card.title;
    if (header.style) {
      header.style.padding = "6px 10px";
      header.style.fontSize = "11px";
      header.style.fontWeight = "600";
      header.style.color = "var(--muted)";
      header.style.borderBottom = "1px solid var(--border)";
    }
    wrapper.appendChild(header);

    const iframe = doc.createElement("iframe");
    // Strictly allow-scripts only: NEVER allow-same-origin.
    iframe.setAttribute("sandbox", IFRAME_SANDBOX);
    iframe.setAttribute("referrerpolicy", "no-referrer");
    iframe.setAttribute("loading", "lazy");
    iframe.setAttribute("data-plugin-id", card.pluginId);
    iframe.setAttribute("data-card-id", card.id);
    iframe.setAttribute("title", card.title);
    const initH = options.initialHeight !== undefined
      ? (_clampMobileCardHeight(options.initialHeight) || MOBILE_CARD_DEFAULT_HEIGHT)
      : MOBILE_CARD_DEFAULT_HEIGHT;
    if (iframe.style) {
      iframe.style.width = "100%";
      iframe.style.border = "0";
      iframe.style.display = "block";
      iframe.style.background = "transparent";
      iframe.style.height = initH + "px";
    }
    if (typeof options.srcdoc === "string") {
      iframe.srcdoc = options.srcdoc;
    } else {
      iframe.setAttribute("src", card.entryUrl);
    }
    wrapper.appendChild(iframe);

    function buildInitMessage() {
      return {
        type: "wolfeden:mobile-card:init",
        bridgeVersion: MOBILE_CARD_BRIDGE_VERSION,
        protocol: BRIDGE_PROTOCOL,
        cardId: card.id,
        cardKey: card.key,
        slot: "mobile.card",
        refreshSec: card.refreshSec,
        theme: _getChatCardThemeTokens(win),
      };
    }

    function sendInit() {
      const cw = iframe.contentWindow;
      if (!cw || typeof cw.postMessage !== "function") return null;
      const msg = buildInitMessage();
      try {
        // Sandboxed opaque-origin iframe requires targetOrigin "*";
        // inbound messages are strictly verified by event.source === iframe.contentWindow.
        cw.postMessage(msg, "*");
      } catch (_) {}
      return msg;
    }

    function onMessage(ev) {
      if (!ev || !ev.data || typeof ev.data !== "object") return;
      if (!ev.source || !iframe.contentWindow || ev.source !== iframe.contentWindow) return;
      const data = ev.data;

      if (data.type === "wolfeden:mobile-card:ready") {
        sendInit();
        return;
      }

      if (data.type === "wolfeden:mobile-card:resize") {
        const clamped = _clampMobileCardHeight(data.height);
        if (clamped !== null && iframe.style) {
          iframe.style.height = clamped + "px";
        }
        return;
      }

      if (data.jsonrpc === "2.0" && data.protocol === BRIDGE_PROTOCOL) {
        const method = String(data.method || "").trim();
        const params = data.params && typeof data.params === "object" ? data.params : {};
        if (method === "resize") {
          const clamped = _clampMobileCardHeight(params.height);
          if (clamped === null) {
            _bridgeReply(ev.source, data.id, null, { code: -32602, message: "Invalid height" });
            return;
          }
          if (iframe.style) {
            iframe.style.height = clamped + "px";
          }
          _bridgeReply(ev.source, data.id, { height: clamped }, null);
          return;
        }
        if (method === "theme.read") {
          const active = readActiveThemeTokens(doc);
          _bridgeReply(
            ev.source,
            data.id,
            {
              theme: active.theme,
              tokens: _getChatCardThemeTokens(win) || active.tokens,
            },
            null
          );
          return;
        }
      }
    }

    if (typeof iframe.addEventListener === "function") {
      iframe.addEventListener("load", sendInit);
    }
    if (win && typeof win.addEventListener === "function") {
      win.addEventListener("message", onMessage);
    }

    wrapper._wdMobileCardSendInit = sendInit;
    wrapper._wdMobileCardDestroy = function () {
      if (typeof iframe.removeEventListener === "function") {
        iframe.removeEventListener("load", sendInit);
      }
      if (win && typeof win.removeEventListener === "function") {
        win.removeEventListener("message", onMessage);
      }
    };

    return wrapper;
  }

  return {
    BRIDGE_PROTOCOL: BRIDGE_PROTOCOL,
    IFRAME_SANDBOX: IFRAME_SANDBOX,
    IFRAME_CSP: IFRAME_CSP,
    PLUGIN_API_PREFIX: PLUGIN_API_PREFIX,
    V1_SLOTS: V1_SLOTS,
    V1_1_SLOTS: V1_1_SLOTS,
    WORKSPACE_DOCK_SLOT: WORKSPACE_DOCK_SLOT,
    THEME_TOKEN_KEYS: THEME_TOKEN_KEYS,
    DEFAULT_THEME_TOKENS: DEFAULT_THEME_TOKENS,
    BRIDGE_CAPABILITIES: BRIDGE_CAPABILITIES,
    CHAT_CARDS_SCHEMA: CHAT_CARDS_SCHEMA,
    CHAT_CARDS_ROUTE_PATH: CHAT_CARDS_ROUTE_PATH,
    RESERVED_CHAT_CARD_FENCES: RESERVED_CHAT_CARD_FENCES,
    COCKPIT_WIDGETS_SCHEMA: COCKPIT_WIDGETS_SCHEMA,
    COCKPIT_WIDGETS_ROUTE_PATH: COCKPIT_WIDGETS_ROUTE_PATH,
    COMPOSER_ACTIONS_SCHEMA: COMPOSER_ACTIONS_SCHEMA,
    COMPOSER_ACTIONS_ROUTE_PATH: COMPOSER_ACTIONS_ROUTE_PATH,
    RESERVED_SLASH_COMMANDS: RESERVED_SLASH_COMMANDS,
    PERSONAS_SCHEMA: PERSONAS_SCHEMA,
    PERSONAS_ROUTE_PATH: PERSONAS_ROUTE_PATH,
    RESERVED_PERSONA_IDS: RESERVED_PERSONA_IDS,
    COMPUTE_PROVIDERS_SCHEMA: COMPUTE_PROVIDERS_SCHEMA,
    COMPUTE_PROVIDERS_ROUTE_PATH: COMPUTE_PROVIDERS_ROUTE_PATH,
    COMPUTE_PROVIDER_TRANSPORTS: COMPUTE_PROVIDER_TRANSPORTS,
    COMPUTE_PROVIDER_BASE_URL_POLICIES: COMPUTE_PROVIDER_BASE_URL_POLICIES,
    COMPUTE_PROVIDER_CAPABILITIES: COMPUTE_PROVIDER_CAPABILITIES,
    GUIDE_EXTENSIONS_SCHEMA: GUIDE_EXTENSIONS_SCHEMA,
    GUIDE_EXTENSIONS_ROUTE_PATH: GUIDE_EXTENSIONS_ROUTE_PATH,
    GUIDE_SECTION_KINDS: GUIDE_SECTION_KINDS,
    COMPANION_CARDS_SCHEMA: COMPANION_CARDS_SCHEMA,
    COMPANION_CARDS_ROUTE_PATH: COMPANION_CARDS_ROUTE_PATH,
    TRAY_ITEM_ACTION_KINDS: TRAY_ITEM_ACTION_KINDS,
    validatePluginId: validatePluginId,
    isSupportedSlot: isSupportedSlot,
    isExclusiveSlotByDefault: isExclusiveSlotByDefault,
    isSafeColorValue: isSafeColorValue,
    parseCssColor: parseCssColor,
    relativeLuminance: relativeLuminance,
    contrastRatio: contrastRatio,
    resolveThemeTokens: resolveThemeTokens,
    readActiveThemeTokens: readActiveThemeTokens,
    validateThemeOverride: validateThemeOverride,
    applyL0Theme: applyL0Theme,
    buildThemeStyleBlock: buildThemeStyleBlock,
    createSlotRegistry: createSlotRegistry,
    validateScopedPluginApiPath: validateScopedPluginApiPath,
    createBridgeHost: createBridgeHost,
    buildSandboxedSrcdoc: buildSandboxedSrcdoc,
    mountSlotIframe: mountSlotIframe,
    isSecretSchemaField: isSecretSchemaField,
    buildSettingsFormModel: buildSettingsFormModel,
    renderSettingsSectionHtml: renderSettingsSectionHtml,
    renderSettingsSection: renderSettingsSection,
    registerPluginChatCards: registerPluginChatCards,
    loadPluginChatCards: loadPluginChatCards,
    matchChatCardFence: matchChatCardFence,
    renderPluginChatCard: renderPluginChatCard,
    getRegisteredChatCards: getRegisteredChatCards,
    registerPluginCockpitWidgets: registerPluginCockpitWidgets,
    getRegisteredCockpitWidgets: getRegisteredCockpitWidgets,
    renderPluginCockpitWidget: renderPluginCockpitWidget,
    registerPluginComposerActions: registerPluginComposerActions,
    getRegisteredComposerActions: getRegisteredComposerActions,
    matchPluginSlashCommand: matchPluginSlashCommand,
    renderPluginPromptTemplate: renderPluginPromptTemplate,
    registerPluginPersonas: registerPluginPersonas,
    getRegisteredPersonas: getRegisteredPersonas,
    registerPluginComputeProviders: registerPluginComputeProviders,
    getRegisteredComputeProviders: getRegisteredComputeProviders,
    registerPluginGuideExtensions: registerPluginGuideExtensions,
    getRegisteredGuideSections: getRegisteredGuideSections,
    getRegisteredOnboardingSteps: getRegisteredOnboardingSteps,
    registerPluginCompanionCards: registerPluginCompanionCards,
    getRegisteredTrayItems: getRegisteredTrayItems,
    getRegisteredMobileCards: getRegisteredMobileCards,
    renderPluginMobileCard: renderPluginMobileCard,
  };
});
