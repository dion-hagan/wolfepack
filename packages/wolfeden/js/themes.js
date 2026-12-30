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

  /* Canonical theme registry — exact token values from the v1 spec table. */
  const THEMES = {
    "default": {
      id: "default",
      label: "Default",
      blurb: "Classic Obsidian Dark & Warm Light",
      scheme: null,
      metaColor: null,
      swatch: "linear-gradient(135deg, #231e1a 0%, #2c2520 55%, #e89c52 100%)",
      bgAsset: null,
      tokens: null,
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

  /* The base scheme to restore when falling back to "default": the user's
   * saved classic preference, else the currently applied data-theme. */
  function readSavedBaseScheme() {
    for (let i = 0; i < BASE_THEME_KEYS.length; i++) {
      const stored = readStore(BASE_THEME_KEYS[i]);
      if (stored === "light" || stored === "dark") return stored;
    }
    const rootEl = docRoot();
    const cur = rootEl && rootEl.getAttribute ? rootEl.getAttribute("data-theme") : null;
    if (cur === "light" || cur === "dark") return cur;
    return "dark";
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

  /* --- smart Dark/Light toggle hook -----------------------------------------
   * green-day <-> green-night flip directly; any other custom theme returns
   * cleanly to "default" with the base scheme toggled; "default" lets the
   * classic inline toggle run untouched. */
  function resolveSmartToggleTarget(active) {
    if (active === "green-day") return "green-night";
    if (active === "green-night") return "green-day";
    if (active !== "default") return "default";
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
    const id = saved ? normalizeColorTheme(saved) : "default";
    if (id !== "default") {
      applyColorTheme(id, { persist: false });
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

  function makeThemeRow(def) {
    const row = makeEl("button", "wd-theme-row");
    row.type = "button";
    row.setAttribute("data-wd-theme-row", def.id);
    row.setAttribute("aria-pressed", "false");
    row.appendChild(makeSwatch(def));
    const label = makeEl("span", "wd-theme-row-label");
    label.appendChild(makeEl("span", null, def.label));
    if (def.blurb) label.appendChild(makeEl("small", null, def.blurb));
    row.appendChild(label);
    if (def.scheme) row.appendChild(makeEl("span", "wd-theme-scheme-chip", def.scheme === "light" ? "Light" : "Dark"));
    row.appendChild(makeEl("span", "wd-theme-check", "✓"));
    return row;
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

  function makeThemeCard(def) {
    const card = makeEl("button", "wd-theme-card");
    card.type = "button";
    card.setAttribute("data-wd-theme-card", def.id);
    card.setAttribute("aria-pressed", "false");
    card.appendChild(makeSwatch(def));
    const label = makeEl("span", "wd-theme-card-label");
    label.appendChild(makeEl("span", null, def.label));
    if (def.blurb) label.appendChild(makeEl("small", null, def.blurb));
    card.appendChild(label);
    return card;
  }

  function buildSettingsRow() {
    const row = makeEl("div", "appearance-layout-row wd-color-theme-row");
    row.id = "settingsColorThemeRow";
    row.setAttribute("data-setting-row", "color-theme");
    row.setAttribute("data-keywords",
      "color theme wallpaper background palette custom green home day rainy night pink room hacker terminal christmas kanagawa great wave opacity subtle rich off");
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
    for (const id of POPOVER_ORDER) grid.appendChild(makeThemeCard(THEMES[id]));
    body.appendChild(grid);

    const greenRow = makeEl("div", "wd-opacity-wrap");
    const greenLabel = makeEl("span", "wd-opacity-label", "Green Home");
    greenRow.appendChild(greenLabel);
    greenRow.appendChild(makeGreenSub());
    body.appendChild(greenRow);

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
        const isActive = id === active;
        elNode.classList.toggle("active", isActive);
        elNode.setAttribute("aria-pressed", isActive ? "true" : "false");
      }
      const greenEls = document.querySelectorAll("[data-wd-green-sub]");
      for (const elNode of greenEls) {
        elNode.setAttribute("aria-pressed", elNode.getAttribute("data-wd-green-sub") === active ? "true" : "false");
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
          for (const id of POPOVER_ORDER) pop.appendChild(makeThemeRow(THEMES[id]));
          pop.appendChild(makeGreenSub());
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
        });
      } else {
        initThemePicker();
        boot();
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
    normalizeColorTheme: normalizeColorTheme,
    normalizeBgOpacity: normalizeBgOpacity,
    getActiveColorTheme: getActiveColorTheme,
    getActiveBgOpacity: getActiveBgOpacity,
    applyColorTheme: applyColorTheme,
    setBgOpacity: setBgOpacity,
    getReportThemeTokens: getReportThemeTokens,
    resolveSmartToggleTarget: resolveSmartToggleTarget,
    initThemePicker: initThemePicker,
    boot: boot,
  };
});