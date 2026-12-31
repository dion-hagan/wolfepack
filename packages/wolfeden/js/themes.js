/* WolfeDen Custom Color Themes & Chat Wallpapers — frontend engine (wp-l4a.2).
 *
 * Canonical registry of the 5 custom themes (6 backgrounds) plus the classic
 * "default", the attribute contract (data-color-theme / data-theme-bg-opacity
 * on <html>), persistence, the sidebar/settings theme picker, the smart
 * Dark/Light toggle hook, and report-card token propagation.
 *
 * Spec: docs/specs/custom-themes-v1-spec.md · Styles: css/themes.css
 * Monolith freeze (wp-8zf.2): index.html carries only tiny boot/link hooks.
 *
 * UMD: exposes window.WolfeDenThemes in the browser and module.exports for
 * Node tests. Every DOM/localStorage touch is guarded so the module loads
 * headlessly.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) { module.exports = api; }
  if (root && typeof root === "object") { root.WolfeDenThemes = api; }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const COLOR_THEME_KEY = "wolfeden_color_theme";
  const BG_OPACITY_KEY = "wolfeden_theme_bg_opacity";
  const BASE_THEME_KEYS = ["wolfeden_theme", "wolfeden_about_theme"];
  const DEFAULT_META_COLORS = { light: "#f8f5ef", dark: "#0b0a09" };
  /* Gate 3 graduated plugin themes folded into Core "default" (wp-06a.101). */
  const GRADUATED_THEME_SCHEMES = {
    "wolfepack-dev": "dark",
    "wolfepack-dev-light": "light",
  };

  /* Canonical theme registry — Warm Ivory & Ember / Obsidian & Ember Core default
   * plus the 5 custom themes (6 backgrounds). */
  const THEMES = {
    "default": {
      id: "default",
      label: "Default",
      blurb: "Warm Ivory & Ember (Light) / Obsidian & Ember (Dark)",
      scheme: null,
      metaColor: "#f8f5ef",
      swatch: "linear-gradient(135deg, #f8f5ef 0%, #fdfbf7 52%, #bf4f12 100%)",
      bgAsset: null,
      tokens: {
        light: {
          bg: "#f8f5ef", sidebar: "#e8e1d4", surface: "#fdfbf7",
          surface2: "#f0ebe2", elevated: "#fdfbf7", hover: "#e6dfd2",
          border: "rgba(24, 20, 16, 0.11)", borderStrong: "rgba(24, 20, 16, 0.24)",
          text: "#171310", muted: "#675c51", dim: "#988b7d",
          accent: "#bf4f12", claude: "#bf4f12", accent2: "#b45309",
          ok: "#177240", warn: "#b45309", danger: "#b42b23",
          accentSoft: "rgba(191, 79, 18, 0.065)", accentLine: "rgba(191, 79, 18, 0.45)",
          metaColor: "#f8f5ef",
          swatch: "linear-gradient(135deg, #f8f5ef 0%, #fdfbf7 52%, #bf4f12 100%)",
        },
        dark: {
          bg: "#0b0a09", sidebar: "#100e0c", surface: "#191613",
          surface2: "#1c1814", elevated: "#1c1814", hover: "#241f1a",
          border: "rgba(245, 239, 230, 0.10)", borderStrong: "rgba(245, 239, 230, 0.20)",
          text: "#f4eee5", muted: "#8c8276", dim: "#5e564d",
          accent: "#e8863e", claude: "#e8863e", accent2: "#f59e0b",
          ok: "#58c285", warn: "#f59e0b", danger: "#eb7368",
          accentSoft: "rgba(232, 134, 62, 0.08)", accentLine: "rgba(232, 134, 62, 0.48)",
          metaColor: "#0b0a09",
          swatch: "linear-gradient(135deg, #0b0a09 0%, #191613 52%, #e8863e 100%)",
        },
      },
    },
    "green-day": {
      id: "green-day",
      label: "Green Home · Day",
      blurb: "Sunlit botanical conservatory",
      scheme: "light",
      metaColor: "#eff5ee",
      swatch: "linear-gradient(135deg, #f9fbf8 0%, #e8f1e7 45%, #3f6b47 100%)",
      bgAsset: "/assets/themes/green-home-day.webp",
      tokens: {
        bg: "#f9fbf8", sidebar: "#eff5ee", surface: "#e8f1e7",
        surface2: "#ffffff", elevated: "#ffffff", hover: "#ddebe0",
        border: "#cde0cb", borderStrong: "#9bb999",
        text: "#1d2e22", muted: "#47604f", dim: "#627b6a",
        accent: "#3f6b47", claude: "#3f6b47", accent2: "#5e8f66",
        ok: "#267343", warn: "#9c6411", danger: "#b53b3b",
      },
    },
    "green-night": {
      id: "green-night",
      label: "Green Home · Rainy Night",
      blurb: "Rainy greenhouse, brass lamp & fireflies",
      scheme: "dark",
      metaColor: "#1c2621",
      swatch: "linear-gradient(135deg, #1c2621 0%, #23302a 45%, #d9a95b 100%)",
      bgAsset: "/assets/themes/green-home-night.webp",
      tokens: {
        bg: "#1c2621", sidebar: "#151e1a", surface: "#23302a",
        surface2: "#2b3b34", elevated: "#2b3b34", hover: "#32453c",
        border: "#34483e", borderStrong: "#4a6558",
        text: "#edf3ee", muted: "#a6bab0", dim: "#7d9689",
        accent: "#d9a95b", claude: "#d9a95b", accent2: "#8bc4a3",
        ok: "#6bc48c", warn: "#e3b868", danger: "#e27a78",
      },
    },
    "pink-room": {
      id: "pink-room",
      label: "Pink Room",
      blurb: "Pastel bunting, clouds & ribbons",
      scheme: "light",
      metaColor: "#fff0f6",
      swatch: "linear-gradient(135deg, #fff9fb 0%, #ffe4ef 45%, #c93d79 100%)",
      bgAsset: "/assets/themes/pink-room.webp",
      tokens: {
        bg: "#fff9fb", sidebar: "#fff0f6", surface: "#ffe4ef",
        surface2: "#fff4cc", elevated: "#fff4cc", hover: "#ffd6e7",
        border: "#f5c2d8", borderStrong: "#e697ba",
        text: "#432133", muted: "#784861", dim: "#94657d",
        accent: "#c93d79", claude: "#c93d79", accent2: "#e86a9e",
        ok: "#257c58", warn: "#a8630f", danger: "#c23254",
      },
    },
    "hacker": {
      id: "hacker",
      label: "Hacker Terminal",
      blurb: "Matte CRT obsidian, emerald phosphor",
      scheme: "dark",
      metaColor: "#070b09",
      swatch: "linear-gradient(135deg, #070b09 0%, #0f1713 45%, #00e676 100%)",
      bgAsset: "/assets/themes/hacker-terminal.webp",
      tokens: {
        bg: "#070b09", sidebar: "#040806", surface: "#0f1713",
        surface2: "#14211b", elevated: "#14211b", hover: "#192a22",
        border: "#1d3528", borderStrong: "#2e5741",
        text: "#dff7ea", muted: "#86b89e", dim: "#5c8a73",
        accent: "#00e676", claude: "#00e676", accent2: "#22d3ee",
        ok: "#00e676", warn: "#facc15", danger: "#ff5c72",
      },
    },
    "christmas": {
      id: "christmas",
      label: "Christmas Wolfe Den",
      blurb: "Candlelit hearth, spruce & golden bokeh",
      scheme: "dark",
      metaColor: "#140f12",
      swatch: "linear-gradient(135deg, #140f12 0%, #22181c 45%, #d9a657 78%, #9e2f40 100%)",
      bgAsset: "/assets/themes/christmas-den.webp",
      tokens: {
        bg: "#140f12", sidebar: "#0f0b0d", surface: "#22181c",
        surface2: "#2c1f24", elevated: "#2c1f24", hover: "#35252b",
        border: "#3e2b33", borderStrong: "#5d404b",
        text: "#f6efe7", muted: "#c6b4ab", dim: "#99847b",
        accent: "#d9a657", claude: "#d9a657", accent2: "#9e2f40",
        ok: "#5fb082", warn: "#e5b96a", danger: "#e66e7b",
      },
    },
    "kanagawa": {
      id: "kanagawa",
      label: "Kanagawa Great Wave",
      blurb: "Sumi night sky, Mt. Fuji & hanko dot",
      scheme: "dark",
      metaColor: "#16161d",
      swatch: "linear-gradient(135deg, #16161d 0%, #223249 45%, #7e9cd8 78%, #c34043 100%)",
      bgAsset: "/assets/themes/kanagawa-wave.webp",
      tokens: {
        bg: "#16161d", sidebar: "#111118", surface: "#223249",
        surface2: "#2a3d59", elevated: "#2a3d59", hover: "#314766",
        border: "#344a69", borderStrong: "#4b6991",
        text: "#dcd7ba", muted: "#b0ae9d", dim: "#868996",
        accent: "#7e9cd8", claude: "#7e9cd8", accent2: "#c34043",
        ok: "#82a874", warn: "#dca561", danger: "#c34043",
      },
    },
  };

  /* Every theme (7), then picker display order: Green Home is one row with an
   * inline Day / Rainy Night sub-toggle, so green-night gets no own row. */
  const THEME_ORDER = ["default", "green-day", "green-night", "pink-room", "hacker", "christmas", "kanagawa"];
  const POPOVER_ORDER = ["default", "green-day", "pink-room", "hacker", "christmas", "kanagawa"];
  const BUILTIN_IDS = new Set(Object.keys(THEMES));
  const PLUGIN_THEME_IDS = [];
  const PLUGIN_STYLE_ID = "wolfeden-plugin-themes";
  const PLUGIN_THEMES_ENDPOINT = "/api/plugins/themes";
  const THEME_ID_RE = /^[a-z0-9][a-z0-9-]{1,47}$/;
  const RESERVED_THEME_IDS = new Set(["default", "constructor", "prototype", "tostring", "valueof"]);
  const ALLOWED_CSS_VARS = new Set([
    "--bg", "--sidebar", "--surface", "--surface-2", "--elevated", "--hover",
    "--border", "--border-strong", "--text", "--muted", "--dim",
    "--accent", "--claude", "--accent-2", "--ok", "--warn", "--danger",
    "--zone-rail", "--zone-controls", "--zone-list", "--zone-canvas",
    "--radius-sm", "--radius-md", "--radius-lg", "--theme-card-radius",
    "--theme-bg-image",
  ]);
  const LENGTH_CSS_VARS = new Set(["--radius-sm", "--radius-md", "--radius-lg", "--theme-card-radius"]);
  const TOKEN_TO_CSS_VAR = {
    bg: "--bg",
    sidebar: "--sidebar",
    surface: "--surface",
    surface2: "--surface-2",
    elevated: "--elevated",
    hover: "--hover",
    border: "--border",
    borderStrong: "--border-strong",
    text: "--text",
    muted: "--muted",
    dim: "--dim",
    accent: "--accent",
    claude: "--claude",
    accent2: "--accent-2",
    ok: "--ok",
    warn: "--warn",
    danger: "--danger",
  };
  const CSS_VAR_TO_TOKEN = {
    "--bg": "bg",
    "--sidebar": "sidebar",
    "--surface": "surface",
    "--surface-2": "surface2",
    "--elevated": "elevated",
    "--hover": "hover",
    "--border": "border",
    "--border-strong": "borderStrong",
    "--text": "text",
    "--muted": "muted",
    "--dim": "dim",
    "--accent": "accent",
    "--claude": "claude",
    "--accent-2": "accent2",
    "--ok": "ok",
    "--warn": "warn",
    "--danger": "danger",
  };
  const FORBIDDEN_CSS_SUBSTR_RE = /url\s*\(|expression\s*\(|@import|javascript:|data:|vbscript:|behavior\s*:|[;{}<>\\]|\/\*|\*\/|\r|\n/i;
  const HEX_COLOR_RE = /^#(?:[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})$/i;
  const HEX6_COLOR_RE = /^#[0-9a-f]{6}$/i;
  const FUNC_COLOR_RE = /^(?:rgba?|hsla?)\(\s*[0-9.,%\s\/+-]+\)$/i;
  const COLOR_MIX_RE = /^color-mix\(\s*in\s+(?:srgb|oklch|oklab)\s*,\s*(?:var\(--[a-z0-9-]+\)|#[0-9a-f]{3,8}|(?:rgba?|hsla?)\([0-9.,%\s\/+-]+\))(?:\s+[0-9.]+%)?\s*,\s*(?:var\(--[a-z0-9-]+\)|#[0-9a-f]{3,8}|(?:rgba?|hsla?)\([0-9.,%\s\/+-]+\))(?:\s+[0-9.]+%)?\s*\)$/i;
  const VAR_REF_RE = /^var\(--[a-z0-9-]+\)$/i;
  const LENGTH_RE = /^(?:0|[0-9]{1,3}(?:\.[0-9]{1,2})?(?:px|rem|em))$/i;
  const GRADIENT_RE = /^(?:linear|radial)-gradient\(\s*[a-z0-9#(),.%\s\/+-]+\)$/i;
  const SAFE_GRADIENT_WORDS = new Set(["deg", "rad", "turn", "grad", "to", "top", "bottom", "left", "right", "at", "circle", "ellipse", "rgb", "rgba", "hsl", "hsla"]);
  const BASE_SETTINGS_KEYWORDS =
    "color theme wallpaper background palette custom green home day rainy night pink room hacker terminal christmas kanagawa great wave opacity subtle rich off";

  const BG_OPACITY_MODES = [
    { id: "off", label: "Off", hint: "No wallpaper veil" },
    { id: "subtle", label: "Subtle", hint: "Soft veil (default)" },
    { id: "rich", label: "Rich", hint: "Stronger artwork" },
  ];

  /* --- guarded environment helpers (Node-testable) -------------------------- */

  function docRoot() {
    try {
      if (typeof document === "undefined" || !document) return null;
      return document.documentElement || null;
    } catch (_) { return null; }
  }

  function readStore(key) {
    try {
      if (typeof localStorage === "undefined" || !localStorage) return null;
      const v = localStorage.getItem(key);
      return v === null || v === undefined ? null : String(v);
    } catch (_) { return null; }
  }

  function writeStore(key, value) {
    try {
      if (typeof localStorage === "undefined" || !localStorage) return false;
      localStorage.setItem(key, String(value));
      return true;
    } catch (_) { return false; }
  }

  /* --- normalizers & active-state readers ----------------------------------- */

  function normalizeColorTheme(raw) {
    const id = typeof raw === "string" ? raw.trim() : "";
    return Object.prototype.hasOwnProperty.call(THEMES, id) ? id : "default";
  }

  function normalizeBgOpacity(raw) {
    const m = typeof raw === "string" ? raw.trim().toLowerCase() : "";
    return (m === "off" || m === "rich") ? m : "subtle";
  }

  function getActiveColorTheme() {
    const rootEl = docRoot();
    const attr = rootEl && rootEl.getAttribute ? rootEl.getAttribute("data-color-theme") : null;
    if (attr) return normalizeColorTheme(attr);
    return normalizeColorTheme(readStore(COLOR_THEME_KEY));
  }

  function getActiveBgOpacity() {
    const rootEl = docRoot();
    const attr = rootEl && rootEl.getAttribute ? rootEl.getAttribute("data-theme-bg-opacity") : null;
    if (attr) return normalizeBgOpacity(attr);
    return normalizeBgOpacity(readStore(BG_OPACITY_KEY));
  }

  function readExplicitBaseScheme() {
    for (let i = 0; i < BASE_THEME_KEYS.length; i++) {
      const stored = readStore(BASE_THEME_KEYS[i]);
      if (stored === "light" || stored === "dark") return stored;
    }
    return null;
  }

  /* The base scheme to restore when falling back to "default": the user's
   * saved classic preference, else the currently applied data-theme, else
   * "light" for fresh users (wp-06a.101). */
  function readSavedBaseScheme() {
    const stored = readExplicitBaseScheme();
    if (stored) return stored;
    const rootEl = docRoot();
    const cur = rootEl && rootEl.getAttribute ? rootEl.getAttribute("data-theme") : null;
    if (cur === "light" || cur === "dark") return cur;
    return "light";
  }

  function migrateGraduatedColorTheme(raw) {
    const id = typeof raw === "string" ? raw.trim() : "";
    if (!Object.prototype.hasOwnProperty.call(GRADUATED_THEME_SCHEMES, id)) return null;
    const fallbackScheme = GRADUATED_THEME_SCHEMES[id];
    const explicitBase = readExplicitBaseScheme();
    const targetScheme = explicitBase || fallbackScheme;
    writeStore(COLOR_THEME_KEY, "default");
    if (!explicitBase) writeStore(BASE_THEME_KEYS[0], fallbackScheme);
    return { from: id, theme: "default", scheme: targetScheme, preservedExplicitBase: !!explicitBase };
  }

  function setMetaThemeColor(color) {
    try {
      if (typeof document === "undefined" || !document || !color) return;
      const meta = document.querySelector('meta[name="theme-color"]');
      if (meta) meta.setAttribute("content", color);
    } catch (_) {}
  }

  /* --- core apply ----------------------------------------------------------- */

  /* Apply a color theme. Custom themes never overwrite the classic
   * wolfeden_theme / wolfeden_about_theme keys (persist=false), so the user's
   * base preference survives a return to "default". opts.scheme overrides the
   * theme's own scheme (smart-toggle flip); opts.persist === false skips the
   * storage write (cross-tab sync already persisted it). */
  function applyColorTheme(themeId, opts) {
    opts = opts || {};
    const id = normalizeColorTheme(themeId);
    const def = THEMES[id] || THEMES["default"];
    const rootEl = docRoot();
    let scheme;
    if (id === "default") {
      scheme = (opts.scheme === "light" || opts.scheme === "dark") ? opts.scheme : readSavedBaseScheme();
    } else {
      scheme = (opts.scheme === "light" || opts.scheme === "dark") ? opts.scheme : def.scheme;
    }

    if (rootEl && rootEl.setAttribute) {
      rootEl.setAttribute("data-color-theme", id);
    }

    const persistBase = id === "default" && opts.persist !== false;
    if (typeof window !== "undefined" && window && typeof window._applyWolfeDenTheme === "function") {
      try { window._applyWolfeDenTheme(scheme, persistBase); } catch (_) {}
    } else if (rootEl && rootEl.setAttribute) {
      rootEl.setAttribute("data-theme", scheme);
      if (rootEl.classList) rootEl.classList.toggle("theme-light", scheme === "light");
      try {
        if (typeof document !== "undefined" && document.body && document.body.classList) {
          document.body.classList.toggle("theme-light", scheme === "light");
          document.body.classList.toggle("light", scheme === "light");
        }
      } catch (_) {}
    }

    if (id !== "default" && def.metaColor) setMetaThemeColor(def.metaColor);
    else if (id === "default") setMetaThemeColor(DEFAULT_META_COLORS[scheme] || DEFAULT_META_COLORS.light);
    if (opts.persist !== false) writeStore(COLOR_THEME_KEY, id);

    refreshPickerUI();

    if (typeof window !== "undefined" && window && typeof window.syncHtmlReportCardThemes === "function") {
      try { window.syncHtmlReportCardThemes(); } catch (_) {}
    }
    return { theme: id, scheme: scheme };
  }

  function setBgOpacity(mode, opts) {
    opts = opts || {};
    const m = normalizeBgOpacity(mode);
    const rootEl = docRoot();
    if (rootEl && rootEl.setAttribute) rootEl.setAttribute("data-theme-bg-opacity", m);
    if (opts.persist !== false) writeStore(BG_OPACITY_KEY, m);
    refreshPickerUI();
    return m;
  }

  /* Report-card token propagation (wp-l4a.2 contract): a fresh copy of the
   * active custom theme's tokens for BOTH light and dark customs; null for
   * "default" so index.html falls back to its classic light/dark map. */
  function getReportThemeTokens(baseTheme) {
    const active = getActiveColorTheme();
    if (active === "default") return null;
    const def = THEMES[active];
    if (!def || !def.tokens) return null;
    const t = def.tokens;
    return {
      bg: t.bg, surface: t.surface, surface2: t.surface2,
      border: t.border, borderStrong: t.borderStrong,
      text: t.text, muted: t.muted, dim: t.dim,
      accent: t.accent, ok: t.ok, warn: t.warn, danger: t.danger,
      colorScheme: def.scheme,
    };
  }

  /* --- plugin theme sanitizer, CSS generator & registry -------------------- */

  function stripControlChars(raw, maxLen) {
    if (typeof raw !== "string") return "";
    return raw.replace(/[\u0000-\u001f\u007f]/g, "").trim().slice(0, maxLen || 160);
  }

  function hasForbiddenCss(val) {
    return typeof val !== "string" || FORBIDDEN_CSS_SUBSTR_RE.test(val);
  }

  function hasBalancedParens(val) {
    let depth = 0;
    for (let i = 0; i < val.length; i++) {
      const ch = val.charAt(i);
      if (ch === "(") depth += 1;
      else if (ch === ")") {
        depth -= 1;
        if (depth < 0) return false;
      }
    }
    return depth === 0;
  }

  function isSafeColorValue(val) {
    if (typeof val !== "string") return false;
    const s = val.trim();
    if (!s || s.length > 160 || hasForbiddenCss(s)) return false;
    if (HEX_COLOR_RE.test(s)) return true;
    if (s === "transparent" || s.toLowerCase() === "currentcolor") return true;
    if (FUNC_COLOR_RE.test(s) && hasBalancedParens(s)) return true;
    if (COLOR_MIX_RE.test(s) && hasBalancedParens(s)) return true;
    if (VAR_REF_RE.test(s)) return true;
    return false;
  }

  function isSafeCssVarValue(name, val) {
    if (typeof val !== "string") return false;
    const s = val.trim();
    if (!s || s.length > 180 || hasForbiddenCss(s)) return false;
    if (name === "--theme-bg-image") return s.toLowerCase() === "none";
    if (LENGTH_CSS_VARS.has(name)) return LENGTH_RE.test(s);
    return isSafeColorValue(s);
  }

  function isSafeSwatch(val) {
    if (typeof val !== "string") return false;
    const s = val.trim();
    if (!s || s.length > 240 || hasForbiddenCss(s)) return false;
    if (isSafeColorValue(s)) return true;
    if (!GRADIENT_RE.test(s) || !hasBalancedParens(s)) return false;
    // Strip hex colors first so letters a-f inside #rrggbb are not treated as words.
    const withoutHex = s.slice(s.indexOf("(") + 1, -1).replace(/#[0-9a-f]{3,8}/gi, "");
    const words = withoutHex.match(/[a-z]+/gi) || [];
    for (let i = 0; i < words.length; i++) {
      if (!SAFE_GRADIENT_WORDS.has(words[i].toLowerCase())) return false;
    }
    return true;
  }

  function isValidPluginThemeId(id) {
    if (typeof id !== "string") return false;
    return THEME_ID_RE.test(id)
      && !BUILTIN_IDS.has(id)
      && !RESERVED_THEME_IDS.has(id)
      && !Object.prototype.hasOwnProperty.call(GRADUATED_THEME_SCHEMES, id);
  }

  function sanitizePluginTheme(raw) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
    const id = typeof raw.id === "string" ? raw.id.trim() : "";
    if (!isValidPluginThemeId(id)) return null;

    const schemeRaw = typeof raw.scheme === "string" ? raw.scheme.trim().toLowerCase() : "";
    if (schemeRaw !== "dark" && schemeRaw !== "light") return null;

    const label = stripControlChars(raw.label, 80);
    if (!label) return null;
    const blurb = stripControlChars(raw.blurb, 160);
    const pluginId = stripControlChars(raw.pluginId, 100);
    const pluginName = stripControlChars(raw.pluginName, 80);
    const pluginVersion = stripControlChars(raw.pluginVersion, 32);
    const source = stripControlChars(raw.source, 32);

    let pairId = null;
    if (typeof raw.pairId === "string" && raw.pairId.trim()) {
      const candidatePair = raw.pairId.trim();
      if (candidatePair !== id && isValidPluginThemeId(candidatePair)) {
        pairId = candidatePair;
      }
    }

    const cleanCssVars = Object.create(null);
    if (raw.cssVars !== undefined && raw.cssVars !== null) {
      if (typeof raw.cssVars !== "object" || Array.isArray(raw.cssVars)) return null;
      const keys = Object.keys(raw.cssVars);
      for (let i = 0; i < keys.length; i++) {
        const k = keys[i];
        const v = raw.cssVars[k];
        if (typeof v !== "string" || hasForbiddenCss(v)) return null;
        if (!ALLOWED_CSS_VARS.has(k)) continue;
        if (!isSafeCssVarValue(k, v)) return null;
        cleanCssVars[k] = v.trim();
      }
    }

    const cleanTokens = Object.create(null);
    if (raw.tokens !== undefined && raw.tokens !== null) {
      if (typeof raw.tokens !== "object" || Array.isArray(raw.tokens)) return null;
      const tKeys = Object.keys(raw.tokens);
      for (let i = 0; i < tKeys.length; i++) {
        const tk = tKeys[i];
        const tv = raw.tokens[tk];
        if (typeof tv !== "string" || hasForbiddenCss(tv)) return null;
        if (!Object.prototype.hasOwnProperty.call(TOKEN_TO_CSS_VAR, tk)) continue;
        if (!isSafeColorValue(tv)) return null;
        cleanTokens[tk] = tv.trim();
      }
    }

    // Backfill tokens from cssVars and vice versa so partial payloads stay consistent.
    const cvKeys = Object.keys(CSS_VAR_TO_TOKEN);
    for (let i = 0; i < cvKeys.length; i++) {
      const cv = cvKeys[i];
      const tk = CSS_VAR_TO_TOKEN[cv];
      if (!cleanTokens[tk] && cleanCssVars[cv] && isSafeColorValue(cleanCssVars[cv])) {
        cleanTokens[tk] = cleanCssVars[cv];
      } else if (!cleanCssVars[cv] && cleanTokens[tk]) {
        cleanCssVars[cv] = cleanTokens[tk];
      }
    }

    if (!cleanTokens.bg || !cleanTokens.text || !cleanTokens.accent) return null;
    cleanTokens.sidebar = cleanTokens.sidebar || cleanTokens.bg;
    cleanTokens.surface = cleanTokens.surface || cleanTokens.sidebar;
    cleanTokens.surface2 = cleanTokens.surface2 || cleanTokens.elevated || cleanTokens.surface;
    cleanTokens.elevated = cleanTokens.elevated || cleanTokens.surface2;
    cleanTokens.hover = cleanTokens.hover || cleanTokens.surface2;
    cleanTokens.border = cleanTokens.border || cleanTokens.hover;
    cleanTokens.borderStrong = cleanTokens.borderStrong || cleanTokens.border;
    cleanTokens.muted = cleanTokens.muted || cleanTokens.text;
    cleanTokens.dim = cleanTokens.dim || cleanTokens.muted;
    cleanTokens.claude = cleanTokens.claude || cleanTokens.accent;
    cleanTokens.accent2 = cleanTokens.accent2 || cleanTokens.accent;
    cleanTokens.ok = cleanTokens.ok || cleanTokens.accent;
    cleanTokens.warn = cleanTokens.warn || cleanTokens.accent;
    cleanTokens.danger = cleanTokens.danger || cleanTokens.accent;

    if (!cleanCssVars["--bg"]) cleanCssVars["--bg"] = cleanTokens.bg;
    if (!cleanCssVars["--text"]) cleanCssVars["--text"] = cleanTokens.text;
    if (!cleanCssVars["--accent"]) cleanCssVars["--accent"] = cleanTokens.accent;

    let metaColor = null;
    if (raw.metaColor !== undefined && raw.metaColor !== null && raw.metaColor !== "") {
      if (typeof raw.metaColor !== "string" || hasForbiddenCss(raw.metaColor)) return null;
      const mc = raw.metaColor.trim();
      if (!HEX6_COLOR_RE.test(mc)) return null;
      metaColor = mc;
    } else if (HEX6_COLOR_RE.test(cleanTokens.bg)) {
      metaColor = cleanTokens.bg;
    }

    let swatch = null;
    if (raw.swatch !== undefined && raw.swatch !== null && raw.swatch !== "") {
      if (typeof raw.swatch !== "string" || hasForbiddenCss(raw.swatch)) return null;
      if (!isSafeSwatch(raw.swatch)) return null;
      swatch = raw.swatch.trim();
    } else {
      swatch = "linear-gradient(135deg, " + cleanTokens.bg + " 0%, " + cleanTokens.surface + " 52%, " + cleanTokens.accent + " 100%)";
    }

    // Freeze plain copies (with Object prototype) for clean serialization/inspection.
    const plainTokens = {};
    const tokKeys = Object.keys(cleanTokens);
    for (let i = 0; i < tokKeys.length; i++) plainTokens[tokKeys[i]] = cleanTokens[tokKeys[i]];
    const plainCssVars = {};
    const outVarKeys = Object.keys(cleanCssVars);
    for (let i = 0; i < outVarKeys.length; i++) plainCssVars[outVarKeys[i]] = cleanCssVars[outVarKeys[i]];

    return {
      id: id,
      label: label,
      blurb: blurb,
      scheme: schemeRaw,
      metaColor: metaColor,
      swatch: swatch,
      bgAsset: null,
      tokens: plainTokens,
      cssVars: plainCssVars,
      isPlugin: true,
      pluginId: pluginId || null,
      pluginName: pluginName || null,
      pluginVersion: pluginVersion || null,
      source: source || null,
      pairId: pairId,
    };
  }

  function buildPluginThemeCss(themesInput) {
    const list = Array.isArray(themesInput)
      ? themesInput
      : (themesInput && typeof themesInput === "object" ? [themesInput] : getPluginThemes());
    const blocks = [];
    for (let i = 0; i < list.length; i++) {
      const def = list[i];
      if (!def || !isValidPluginThemeId(def.id) || (def.scheme !== "dark" && def.scheme !== "light")) continue;
      const lines = ["  color-scheme: " + def.scheme + ";"];
      const vars = def.cssVars && typeof def.cssVars === "object" ? def.cssVars : {};
      const varNames = Object.keys(vars);
      for (let j = 0; j < varNames.length; j++) {
        const name = varNames[j];
        if (!ALLOWED_CSS_VARS.has(name)) continue;
        if (!isSafeCssVarValue(name, vars[name])) continue;
        lines.push("  " + name + ": " + String(vars[name]).trim() + ";");
      }
      if (!Object.prototype.hasOwnProperty.call(vars, "--zone-rail")) {
        const railMix = def.scheme === "light" ? "94%" : "82%";
        const railBase = Object.prototype.hasOwnProperty.call(vars, "--sidebar") ? "var(--sidebar)" : "var(--bg)";
        lines.push("  --zone-rail: color-mix(in srgb, " + railBase + " " + railMix + ", #000);");
      }
      if (!Object.prototype.hasOwnProperty.call(vars, "--zone-controls")) {
        lines.push("  --zone-controls: var(--surface);");
      }
      if (!Object.prototype.hasOwnProperty.call(vars, "--zone-list")) {
        lines.push("  --zone-list: var(--sidebar);");
      }
      if (!Object.prototype.hasOwnProperty.call(vars, "--zone-canvas")) {
        lines.push("  --zone-canvas: var(--bg);");
      }
      if (!Object.prototype.hasOwnProperty.call(vars, "--theme-bg-image")) {
        lines.push("  --theme-bg-image: none;");
      }
      blocks.push(
        ':root[data-theme][data-color-theme="' + def.id + '"],\n' +
        ':root[data-theme][data-color-theme="' + def.id + '"] body {\n' +
        lines.join("\n") + "\n}"
      );
    }
    return blocks.join("\n\n");
  }

  function injectPluginThemeStyles(cssText) {
    try {
      if (typeof document === "undefined" || !document || !document.head) return false;
      let styleEl = document.getElementById(PLUGIN_STYLE_ID);
      if (!cssText) {
        if (styleEl && styleEl.parentNode) styleEl.parentNode.removeChild(styleEl);
        return false;
      }
      if (!styleEl) {
        styleEl = document.createElement("style");
        styleEl.id = PLUGIN_STYLE_ID;
        document.head.appendChild(styleEl);
      }
      styleEl.textContent = cssText;
      return true;
    } catch (_) {
      return false;
    }
  }

  function getPluginThemes() {
    const out = [];
    for (let i = 0; i < PLUGIN_THEME_IDS.length; i++) {
      const def = THEMES[PLUGIN_THEME_IDS[i]];
      if (!def || !def.isPlugin) continue;
      out.push({
        id: def.id,
        label: def.label,
        blurb: def.blurb,
        scheme: def.scheme,
        metaColor: def.metaColor,
        swatch: def.swatch,
        bgAsset: def.bgAsset,
        tokens: def.tokens ? Object.assign({}, def.tokens) : null,
        cssVars: def.cssVars ? Object.assign({}, def.cssVars) : null,
        isPlugin: true,
        pluginId: def.pluginId,
        pluginName: def.pluginName,
        pluginVersion: def.pluginVersion,
        source: def.source,
        pairId: def.pairId,
      });
    }
    return out;
  }

  function getPluginDisplayEntries() {
    const entries = [];
    const seen = new Set();
    for (let i = 0; i < PLUGIN_THEME_IDS.length; i++) {
      const id = PLUGIN_THEME_IDS[i];
      if (seen.has(id)) continue;
      const def = THEMES[id];
      if (!def || !def.isPlugin) continue;
      seen.add(id);
      let pair = null;
      if (def.pairId && Object.prototype.hasOwnProperty.call(THEMES, def.pairId)) {
        const candidate = THEMES[def.pairId];
        if (candidate && candidate.isPlugin && !seen.has(candidate.id)) {
          pair = candidate;
          seen.add(candidate.id);
        }
      }
      entries.push({ primary: def, pair: pair });
    }
    return entries;
  }

  function pluginBaseLabel(label) {
    if (typeof label !== "string") return "";
    const sep = label.indexOf(" · ");
    return (sep > 0 ? label.slice(0, sep) : label).trim();
  }

  function pluginPairButtonLabel(def, sibling) {
    if (def.scheme && sibling && def.scheme !== sibling.scheme) {
      return def.scheme === "light" ? "Light" : "Dark";
    }
    const sep = def.label ? def.label.indexOf(" · ") : -1;
    if (sep > 0) return def.label.slice(sep + 3).trim();
    return def.label || def.id;
  }

  function syncPopoverOrderForPlugins() {
    // Keep all built-in entries intact, then append only the primary entry of each plugin group.
    const builtinPop = POPOVER_ORDER.filter(function (id) { return BUILTIN_IDS.has(id); });
    POPOVER_ORDER.length = 0;
    for (let i = 0; i < builtinPop.length; i++) POPOVER_ORDER.push(builtinPop[i]);
    const entries = getPluginDisplayEntries();
    for (let i = 0; i < entries.length; i++) {
      if (POPOVER_ORDER.indexOf(entries[i].primary.id) === -1) {
        POPOVER_ORDER.push(entries[i].primary.id);
      }
    }
  }

  function registerPluginThemes(payloadOrArray, opts) {
    opts = opts || {};
    const list = Array.isArray(payloadOrArray)
      ? payloadOrArray
      : (payloadOrArray && Array.isArray(payloadOrArray.themes) ? payloadOrArray.themes : []);

    if (opts.replace) {
      for (let i = 0; i < PLUGIN_THEME_IDS.length; i++) {
        const oldId = PLUGIN_THEME_IDS[i];
        if (!BUILTIN_IDS.has(oldId)) delete THEMES[oldId];
        const ordIdx = THEME_ORDER.indexOf(oldId);
        if (ordIdx !== -1 && !BUILTIN_IDS.has(oldId)) THEME_ORDER.splice(ordIdx, 1);
      }
      PLUGIN_THEME_IDS.length = 0;
    }

    const registered = [];
    const rejected = [];
    for (let i = 0; i < list.length; i++) {
      const raw = list[i];
      const clean = sanitizePluginTheme(raw);
      if (!clean) {
        rejected.push({
          id: raw && typeof raw.id === "string" ? raw.id : null,
          reason: "invalid_or_unsafe_plugin_theme",
        });
        continue;
      }
      THEMES[clean.id] = clean;
      if (PLUGIN_THEME_IDS.indexOf(clean.id) === -1) PLUGIN_THEME_IDS.push(clean.id);
      if (THEME_ORDER.indexOf(clean.id) === -1) THEME_ORDER.push(clean.id);
      registered.push(clean.id);
    }

    syncPopoverOrderForPlugins();
    injectPluginThemeStyles(buildPluginThemeCss(getPluginThemes()));
    renderPluginThemeSlots();

    // Hydrate a saved plugin theme after async discovery without clobbering localStorage earlier.
    const saved = readStore(COLOR_THEME_KEY);
    const savedId = saved ? saved.trim() : "";
    if (savedId && PLUGIN_THEME_IDS.indexOf(savedId) !== -1 && registered.indexOf(savedId) !== -1) {
      applyColorTheme(savedId, { persist: false });
    } else if (opts.replace && savedId && !Object.prototype.hasOwnProperty.call(THEMES, savedId)) {
      refreshPickerUI();
    } else {
      refreshPickerUI();
    }

    return { registered: registered, rejected: rejected };
  }

  function loadPluginThemes(fetchImpl) {
    const fetcher = typeof fetchImpl === "function"
      ? fetchImpl
      : (typeof fetch === "function" ? fetch : null);
    if (!fetcher) {
      return Promise.resolve({ ok: false, registered: [], rejected: [] });
    }
    return Promise.resolve()
      .then(function () {
        return fetcher(PLUGIN_THEMES_ENDPOINT, {
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        });
      })
      .then(function (resp) {
        if (!resp || !resp.ok) return { ok: false, registered: [], rejected: [] };
        return resp.json().then(function (data) {
          if (!data || !Array.isArray(data.themes)) {
            return { ok: false, registered: [], rejected: [] };
          }
          const result = registerPluginThemes(data, { replace: true });
          return { ok: true, registered: result.registered, rejected: result.rejected };
        });
      })
      .catch(function () {
        return { ok: false, registered: [], rejected: [] };
      });
  }

  /* --- smart Dark/Light toggle hook -----------------------------------------
   * green-day <-> green-night and paired plugin themes flip directly; any
   * other custom theme returns cleanly to "default" with the base scheme
   * toggled; "default" lets the classic inline toggle run untouched. */
  function resolveSmartToggleTarget(active) {
    if (active === "green-day") return "green-night";
    if (active === "green-night") return "green-day";
    const def = active && Object.prototype.hasOwnProperty.call(THEMES, active) ? THEMES[active] : null;
    if (def && def.pairId && Object.prototype.hasOwnProperty.call(THEMES, def.pairId)) {
      return def.pairId;
    }
    if (active && active !== "default") return "default";
    return null;
  }

  function onSmartToggleClick(ev) {
    try {
      const target = ev && ev.target && ev.target.closest
        ? ev.target.closest("[data-wolfeden-theme-toggle]") : null;
      if (!target) return;
      const active = getActiveColorTheme();
      const resolved = resolveSmartToggleTarget(active);
      if (!resolved) return; // classic theme: inline listener handles it
      ev.preventDefault();
      ev.stopPropagation();
      if (resolved === "default") {
        const customScheme = (THEMES[active] && THEMES[active].scheme) || readSavedBaseScheme();
        const flipped = customScheme === "light" ? "dark" : "light";
        applyColorTheme("default", { scheme: flipped });
      } else {
        applyColorTheme(resolved);
      }
    } catch (_) {}
  }

  /* --- report sync ---------------------------------------------------------- */

  /* Re-apply after boot: the inline theme controller (index.html) runs its
   * saved-base-theme pass during parse and can clobber data-theme after this
   * module registered; DOMContentLoaded fires after every sync inline script,
   * so re-applying here restores the custom palette before first paint. */
  function boot() {
    const saved = readStore(COLOR_THEME_KEY);
    const migrated = migrateGraduatedColorTheme(saved);
    if (migrated) {
      applyColorTheme("default", { scheme: migrated.scheme, persist: false });
      refreshPickerUI();
      return;
    }
    const id = saved ? normalizeColorTheme(saved) : "default";
    if (id !== "default") {
      applyColorTheme(id, { persist: false });
    } else if (!docRoot() || !docRoot().getAttribute || !docRoot().getAttribute("data-theme")) {
      applyColorTheme("default", { scheme: readSavedBaseScheme(), persist: false });
    }
    refreshPickerUI();
  }

  /* --- picker UI ------------------------------------------------------------- */

  let pickerInitialized = false;

  function makeEl(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function makeSwatch(def) {
    const s = makeEl("span", "wd-theme-swatch");
    s.setAttribute("aria-hidden", "true");
    if (def && def.swatch) s.style.background = def.swatch;
    return s;
  }

  function makePluginBadge(def) {
    const badge = makeEl("span", "wd-theme-plugin-badge", "Plugin");
    if (def && def.pluginName) {
      badge.title = def.pluginName + (def.pluginVersion ? " v" + def.pluginVersion : "");
    }
    return badge;
  }

  function makeThemeRow(def, pairDef) {
    const row = makeEl("button", "wd-theme-row");
    row.type = "button";
    row.setAttribute("data-wd-theme-row", def.id);
    if (pairDef) row.setAttribute("data-wd-theme-pair", pairDef.id);
    row.setAttribute("aria-pressed", "false");
    row.appendChild(makeSwatch(def));
    const label = makeEl("span", "wd-theme-row-label");
    label.appendChild(makeEl("span", null, def.label));
    if (def.blurb) label.appendChild(makeEl("small", null, def.blurb));
    row.appendChild(label);
    if (def.isPlugin) row.appendChild(makePluginBadge(def));
    if (def.scheme) row.appendChild(makeEl("span", "wd-theme-scheme-chip", def.scheme === "light" ? "Light" : "Dark"));
    row.appendChild(makeEl("span", "wd-theme-check", "✓"));
    return row;
  }

  function makePluginPairSub(primary, pair) {
    const wrap = makeEl("div", "wd-plugin-pair-sub");
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-label", pluginBaseLabel(primary.label) + " variant");
    const variants = [primary, pair];
    for (let i = 0; i < variants.length; i++) {
      const v = variants[i];
      const sib = variants[i === 0 ? 1 : 0];
      const b = makeEl("button", null, pluginPairButtonLabel(v, sib));
      b.type = "button";
      b.setAttribute("data-wd-plugin-sub", v.id);
      b.setAttribute("aria-pressed", "false");
      wrap.appendChild(b);
    }
    return wrap;
  }

  function makeGreenSub() {
    const wrap = makeEl("div", "wd-green-sub");
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-label", "Green Home variant");
    wrap.appendChild(makeGreenSubBtn("green-day", "Day"));
    wrap.appendChild(makeGreenSubBtn("green-night", "Rainy Night"));
    return wrap;
  }

  function makeGreenSubBtn(id, text) {
    const b = makeEl("button", null, text);
    b.type = "button";
    b.setAttribute("data-wd-green-sub", id);
    b.setAttribute("aria-pressed", "false");
    return b;
  }

  function makeOpacitySeg(className) {
    const seg = makeEl("div", "wd-theme-seg" + (className ? " " + className : ""));
    seg.setAttribute("role", "group");
    seg.setAttribute("aria-label", "Wallpaper veil opacity");
    for (const mode of BG_OPACITY_MODES) {
      const b = makeEl("button", "wd-seg-btn", mode.label);
      b.type = "button";
      b.setAttribute("data-wd-bg-opacity", mode.id);
      b.setAttribute("aria-pressed", "false");
      b.title = mode.hint;
      seg.appendChild(b);
    }
    return seg;
  }

  function makeThemeCard(def, pairDef) {
    const card = makeEl("button", "wd-theme-card");
    card.type = "button";
    card.setAttribute("data-wd-theme-card", def.id);
    if (pairDef) card.setAttribute("data-wd-theme-pair", pairDef.id);
    card.setAttribute("aria-pressed", "false");
    card.appendChild(makeSwatch(def));
    const label = makeEl("span", "wd-theme-card-label");
    if (def.isPlugin) {
      const head = makeEl("span", "wd-theme-card-head");
      head.appendChild(makeEl("span", null, def.label));
      head.appendChild(makePluginBadge(def));
      label.appendChild(head);
    } else {
      label.appendChild(makeEl("span", null, def.label));
    }
    if (def.blurb) label.appendChild(makeEl("small", null, def.blurb));
    card.appendChild(label);
    return card;
  }

  function updateSettingsKeywords(settingsRow) {
    if (!settingsRow || !settingsRow.setAttribute) return;
    const parts = [BASE_SETTINGS_KEYWORDS];
    if (PLUGIN_THEME_IDS.length) {
      parts.push("plugin");
      for (let i = 0; i < PLUGIN_THEME_IDS.length; i++) {
        const def = THEMES[PLUGIN_THEME_IDS[i]];
        if (!def) continue;
        parts.push(def.id);
        if (def.label) parts.push(def.label.toLowerCase());
        if (def.blurb) parts.push(def.blurb.toLowerCase());
        if (def.pluginName) parts.push(def.pluginName.toLowerCase());
        if (def.pluginId) parts.push(def.pluginId.toLowerCase());
      }
    }
    settingsRow.setAttribute("data-keywords", parts.join(" "));
  }

  function renderPluginThemeSlots() {
    try {
      if (typeof document === "undefined" || !document) return;
      const entries = getPluginDisplayEntries();

      const popSlot = document.getElementById("wdPluginThemesPopoverSlot");
      if (popSlot) {
        while (popSlot.firstChild) popSlot.removeChild(popSlot.firstChild);
        if (entries.length) {
          popSlot.appendChild(makeEl("div", "wd-theme-pop-head", "Plugin Themes"));
          for (let i = 0; i < entries.length; i++) {
            const entry = entries[i];
            popSlot.appendChild(makeThemeRow(entry.primary, entry.pair));
            if (entry.pair) popSlot.appendChild(makePluginPairSub(entry.primary, entry.pair));
          }
        }
      }

      const settingsRow = document.getElementById("settingsColorThemeRow");
      if (settingsRow) {
        const grid = settingsRow.querySelector(".wd-theme-grid");
        if (grid) {
          const oldCards = grid.querySelectorAll("[data-wd-plugin-item]");
          for (let i = 0; i < oldCards.length; i++) {
            if (oldCards[i].parentNode) oldCards[i].parentNode.removeChild(oldCards[i]);
          }
          for (let i = 0; i < entries.length; i++) {
            const card = makeThemeCard(entries[i].primary, entries[i].pair);
            card.setAttribute("data-wd-plugin-item", "1");
            grid.appendChild(card);
          }
        }
        const pairSlot = settingsRow.querySelector("[data-wd-plugin-pairs-slot]");
        if (pairSlot) {
          while (pairSlot.firstChild) pairSlot.removeChild(pairSlot.firstChild);
          for (let i = 0; i < entries.length; i++) {
            const entry = entries[i];
            if (!entry.pair) continue;
            const pairRow = makeEl("div", "wd-opacity-wrap");
            pairRow.setAttribute("data-wd-plugin-item", "1");
            pairRow.appendChild(makeEl("span", "wd-opacity-label", pluginBaseLabel(entry.primary.label)));
            pairRow.appendChild(makePluginPairSub(entry.primary, entry.pair));
            pairSlot.appendChild(pairRow);
          }
        }
        updateSettingsKeywords(settingsRow);
      }
    } catch (_) {}
  }

  function buildSettingsRow() {
    const row = makeEl("div", "appearance-layout-row wd-color-theme-row");
    row.id = "settingsColorThemeRow";
    row.setAttribute("data-setting-row", "color-theme");
    updateSettingsKeywords(row);
    const head = makeEl("div");
    const label = makeEl("label", null, "Color Theme & Wallpaper");
    label.setAttribute("style", "font-size:12.5px;color:var(--text);font-weight:600");
    head.appendChild(label);
    const sub = makeEl("div", null, "Six palettes with chat wallpapers (classic + five custom). Green Home offers Day & Rainy Night.");
    sub.setAttribute("style", "font-size:11.5px;color:var(--dim)");
    head.appendChild(sub);
    row.appendChild(head);

    const body = makeEl("div", "wd-color-theme-body");
    const grid = makeEl("div", "wd-theme-grid");
    for (const id of POPOVER_ORDER) {
      if (BUILTIN_IDS.has(id)) grid.appendChild(makeThemeCard(THEMES[id]));
    }
    body.appendChild(grid);

    const greenRow = makeEl("div", "wd-opacity-wrap");
    const greenLabel = makeEl("span", "wd-opacity-label", "Green Home");
    greenRow.appendChild(greenLabel);
    greenRow.appendChild(makeGreenSub());
    body.appendChild(greenRow);

    const pluginPairsSlot = makeEl("div");
    pluginPairsSlot.setAttribute("data-wd-plugin-pairs-slot", "1");
    body.appendChild(pluginPairsSlot);

    const opRow = makeEl("div", "wd-opacity-wrap");
    const opLabel = makeEl("span", "wd-opacity-label", "Wallpaper");
    opRow.appendChild(opLabel);
    opRow.appendChild(makeOpacitySeg());
    body.appendChild(opRow);

    row.appendChild(body);
    return row;
  }

  function wireDelegatedClicks(container, cardAttr) {
    container.addEventListener("click", function (ev) {
      try {
        const t = ev.target;
        if (!t || !t.closest) return;
        const row = t.closest("[data-wd-theme-row], [" + cardAttr + "]");
        if (row) {
          const id = row.getAttribute("data-wd-theme-row") || row.getAttribute(cardAttr);
          if (id) { applyColorTheme(id); return; }
        }
        const green = t.closest("[data-wd-green-sub]");
        if (green) { applyColorTheme(green.getAttribute("data-wd-green-sub")); return; }
        const pluginSub = t.closest("[data-wd-plugin-sub]");
        if (pluginSub) { applyColorTheme(pluginSub.getAttribute("data-wd-plugin-sub")); return; }
        const op = t.closest("[data-wd-bg-opacity]");
        if (op) { setBgOpacity(op.getAttribute("data-wd-bg-opacity")); return; }
      } catch (_) {}
    });
  }

  function refreshPickerUI() {
    try {
      if (typeof document === "undefined" || !document) return;
      const active = getActiveColorTheme();
      const opacity = getActiveBgOpacity();
      const rowEls = document.querySelectorAll("[data-wd-theme-row], [data-wd-theme-card]");
      for (const elNode of rowEls) {
        const id = elNode.getAttribute("data-wd-theme-row") || elNode.getAttribute("data-wd-theme-card");
        const pairId = elNode.getAttribute("data-wd-theme-pair");
        const isActive = id === active || (pairId && pairId === active);
        elNode.classList.toggle("active", isActive);
        elNode.setAttribute("aria-pressed", isActive ? "true" : "false");
        if (pairId && elNode.querySelector) {
          const chip = elNode.querySelector(".wd-theme-scheme-chip");
          const shownDef = isActive && THEMES[active] ? THEMES[active] : THEMES[id];
          if (chip && shownDef && shownDef.scheme) {
            chip.textContent = shownDef.scheme === "light" ? "Light" : "Dark";
          }
        }
      }
      const greenEls = document.querySelectorAll("[data-wd-green-sub]");
      for (const elNode of greenEls) {
        elNode.setAttribute("aria-pressed", elNode.getAttribute("data-wd-green-sub") === active ? "true" : "false");
      }
      const pluginSubEls = document.querySelectorAll("[data-wd-plugin-sub]");
      for (const elNode of pluginSubEls) {
        elNode.setAttribute("aria-pressed", elNode.getAttribute("data-wd-plugin-sub") === active ? "true" : "false");
      }
      const opEls = document.querySelectorAll("[data-wd-bg-opacity]");
      for (const elNode of opEls) {
        elNode.setAttribute("aria-pressed", elNode.getAttribute("data-wd-bg-opacity") === opacity ? "true" : "false");
      }
      const dot = document.querySelector("#sidebarColorThemeBtn .wd-theme-dot");
      if (dot && THEMES[active] && THEMES[active].swatch) dot.style.background = THEMES[active].swatch;
    } catch (_) {}
  }

  function positionPopover(pop, btn) {
    pop.classList.remove("wd-pop-mobile");
    try {
      const vw = (typeof window !== "undefined" && window.innerWidth) ? window.innerWidth : 1024;
      const vh = (typeof window !== "undefined" && window.innerHeight) ? window.innerHeight : 768;
      if (vw <= 768) {
        pop.classList.add("wd-pop-mobile");
        pop.style.left = "";
        pop.style.top = "";
        pop.style.bottom = "";
        return;
      }
      const rect = btn.getBoundingClientRect();
      const popRect = pop.getBoundingClientRect();
      const width = popRect.width || 292;
      const height = popRect.height || 360;
      const margin = 8;
      const left = Math.max(margin, Math.min(rect.left, vw - width - margin));
      const spaceAbove = rect.top - margin;
      const spaceBelow = vh - rect.bottom - margin;
      const openUpward = spaceAbove >= Math.min(height, 220) || spaceAbove >= spaceBelow;
      let top = openUpward
        ? (rect.top - height - margin)
        : (rect.bottom + margin);
      top = Math.max(margin, Math.min(top, Math.max(margin, vh - height - margin)));
      pop.style.left = Math.round(left) + "px";
      pop.style.top = Math.round(top) + "px";
      pop.style.bottom = "auto";
      pop.setAttribute("data-placement", openUpward ? "top" : "bottom");
    } catch (_) {}
  }

  function initThemePicker() {
    if (pickerInitialized) return;
    try {
      if (typeof document === "undefined" || !document || typeof window === "undefined") return;
      pickerInitialized = true;

      /* Capture-phase smart toggle: fires before the classic inline bubble
       * listener on the same buttons and suppresses it while a custom theme
       * owns the toggle. */
      document.addEventListener("click", onSmartToggleClick, true);

      const sidebarBtn = document.getElementById("sidebarThemeToggle");
      const anchor = sidebarBtn || document.querySelector("[data-wolfeden-theme-toggle]");
      let pop = null;

      if (anchor && anchor.parentNode && !document.getElementById("sidebarColorThemeBtn")) {
        const btn = makeEl("button", "hearth-pill-btn wd-theme-picker-btn");
        btn.id = "sidebarColorThemeBtn";
        btn.type = "button";
        btn.setAttribute("aria-haspopup", "dialog");
        btn.setAttribute("aria-expanded", "false");
        btn.setAttribute("aria-controls", "colorThemePopover");
        btn.title = "Color Theme & Wallpaper";
        btn.appendChild(makeEl("span", "wd-theme-dot"));
        btn.appendChild(makeEl("span", null, "Theme"));
        anchor.parentNode.insertBefore(btn, anchor.nextSibling);

        if (!document.getElementById("colorThemePopover")) {
          pop = makeEl("div", "wd-theme-popover");
          pop.id = "colorThemePopover";
          pop.setAttribute("role", "dialog");
          pop.setAttribute("aria-label", "Color theme and wallpaper picker");
          pop.appendChild(makeEl("div", "wd-theme-pop-head", "Color Theme"));
          for (const id of POPOVER_ORDER) {
            if (BUILTIN_IDS.has(id)) pop.appendChild(makeThemeRow(THEMES[id]));
          }
          pop.appendChild(makeGreenSub());
          const pluginPopSlot = makeEl("div");
          pluginPopSlot.id = "wdPluginThemesPopoverSlot";
          pop.appendChild(pluginPopSlot);
          pop.appendChild(makeEl("div", "wd-theme-pop-head", "Wallpaper"));
          pop.appendChild(makeOpacitySeg());
          wireDelegatedClicks(pop, "data-wd-theme-row");
          document.body.appendChild(pop);
        } else {
          pop = document.getElementById("colorThemePopover");
        }

        let outsideHandler = null;
        let escHandler = null;
        function closePopover() {
          if (!pop) return;
          pop.classList.remove("open");
          btn.setAttribute("aria-expanded", "false");
          if (outsideHandler) document.removeEventListener("click", outsideHandler, true);
          if (escHandler) document.removeEventListener("keydown", escHandler, true);
          outsideHandler = null;
          escHandler = null;
        }
        function openPopover() {
          if (!pop) return;
          pop.classList.add("open");
          btn.setAttribute("aria-expanded", "true");
          positionPopover(pop, btn);
          refreshPickerUI();
          outsideHandler = function (ev) {
            try {
              const t = ev.target;
              if (pop.contains(t) || btn.contains(t)) return;
              closePopover();
            } catch (_) {}
          };
          escHandler = function (ev) {
            if (ev && ev.key === "Escape") { closePopover(); btn.focus(); }
          };
          document.addEventListener("click", outsideHandler, true);
          document.addEventListener("keydown", escHandler, true);
        }
        btn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (pop && pop.classList.contains("open")) closePopover();
          else openPopover();
        });
      }

      /* Settings > Appearance row, right after the classic theme row. */
      const secAppearance = document.getElementById("sec-appearance");
      if (secAppearance && !document.getElementById("settingsColorThemeRow")) {
        const settingsRow = buildSettingsRow();
        const themeRowAnchor = secAppearance.querySelector('[data-setting-row="appearance-theme"]');
        if (themeRowAnchor && themeRowAnchor.nextSibling) {
          secAppearance.insertBefore(settingsRow, themeRowAnchor.nextSibling);
        } else {
          secAppearance.appendChild(settingsRow);
        }
        wireDelegatedClicks(settingsRow, "data-wd-theme-card");
      }

      /* Cross-tab sync. Registered here (DOMContentLoaded at the earliest in
       * index.html) so it fires AFTER the inline theme controller's own
       * storage listener and can re-assert the custom palette. */
      window.addEventListener("storage", function (ev) {
        try {
          if (!ev) return;
          if (ev.key === COLOR_THEME_KEY) {
            applyColorTheme(normalizeColorTheme(ev.newValue), { persist: false });
          } else if (ev.key === BG_OPACITY_KEY) {
            setBgOpacity(normalizeBgOpacity(ev.newValue), { persist: false });
          } else if (BASE_THEME_KEYS.indexOf(ev.key) !== -1 && getActiveColorTheme() !== "default") {
            // The inline controller just re-applied the saved base scheme on
            // top of an active custom theme; restore the custom palette.
            applyColorTheme(getActiveColorTheme(), { persist: false });
          }
        } catch (_) {}
      });

      renderPluginThemeSlots();
      refreshPickerUI();
    } catch (_) {
      pickerInitialized = false;
    }
  }

  /* --- auto-init (browser only) ---------------------------------------------- */

  function autoInit() {
    try {
      if (typeof document === "undefined" || !document || typeof window === "undefined") return;
      if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () {
          initThemePicker();
          boot();
          loadPluginThemes();
        });
      } else {
        initThemePicker();
        boot();
        loadPluginThemes();
      }
    } catch (_) {}
  }
  autoInit();

  return {
    THEMES: THEMES,
    THEME_ORDER: THEME_ORDER,
    POPOVER_ORDER: POPOVER_ORDER,
    BG_OPACITY_MODES: BG_OPACITY_MODES,
    COLOR_THEME_KEY: COLOR_THEME_KEY,
    BG_OPACITY_KEY: BG_OPACITY_KEY,
    DEFAULT_META_COLORS: DEFAULT_META_COLORS,
    GRADUATED_THEME_SCHEMES: GRADUATED_THEME_SCHEMES,
    PLUGIN_THEMES_ENDPOINT: PLUGIN_THEMES_ENDPOINT,
    PLUGIN_STYLE_ID: PLUGIN_STYLE_ID,
    normalizeColorTheme: normalizeColorTheme,
    normalizeBgOpacity: normalizeBgOpacity,
    migrateGraduatedColorTheme: migrateGraduatedColorTheme,
    readSavedBaseScheme: readSavedBaseScheme,
    getActiveColorTheme: getActiveColorTheme,
    getActiveBgOpacity: getActiveBgOpacity,
    applyColorTheme: applyColorTheme,
    setBgOpacity: setBgOpacity,
    getReportThemeTokens: getReportThemeTokens,
    resolveSmartToggleTarget: resolveSmartToggleTarget,
    sanitizePluginTheme: sanitizePluginTheme,
    buildPluginThemeCss: buildPluginThemeCss,
    registerPluginThemes: registerPluginThemes,
    loadPluginThemes: loadPluginThemes,
    getPluginThemes: getPluginThemes,
    initThemePicker: initThemePicker,
    boot: boot,
  };
});