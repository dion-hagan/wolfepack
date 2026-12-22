/* WolfeDen Standard vs. Power User UI Mode Phase A (wp-06a.21)
 * Progressive disclosure for Settings and chrome: "standard" is the calm
 * default, "power" reveals the agent-managed infrastructure surfaces.
 * Orthogonal to data-theme (dark/light) and data-layout (classic/team-den).
 *
 * Zero DOM deletion: every #sec-* card, row and nav item stays mounted, so
 * deep links, existing tests and the ops APIs keep working. Standard mode only
 * hides power-tier nodes with CSS and re-reveals them (with a "Power User"
 * pill) while Settings search is active.
 *
 * Dual-runtime UMD:
 *   - Browser: window.WolfeDenUiMode
 *   - Node.js: module.exports
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenUiMode = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const STORAGE_KEY = "wolfeden_ui_mode";
  const DEFAULT_MODE = "standard";

  const MODES = Object.freeze({
    STANDARD: "standard",
    POWER: "power",
  });

  const POWER_ALIASES = Object.freeze(["power", "advanced", "expert"]);

  // Agent-managed infrastructure cards: hidden in Standard, revealed in Power.
  const POWER_SECTION_IDS = Object.freeze([
    "sec-naming",
    "packProfilesCard",
    "sec-routing",
    "sec-mapping",
    "sec-permissions",
    "ccrManagerCard",
    "sec-lan-hub",
    "sec-ngrok",
  ]);

  // Everyday cards that stay visible in Standard mode.
  const STANDARD_SECTION_IDS = Object.freeze([
    "sec-appearance",
    "sec-den-lead",
    "packAdvisorCard",
    "sec-quota",
    "sec-workspace",
    "sec-updates",
  ]);

  const POWER_TIER_ATTR = "power";
  const REVEALED_CLASS = "ui-mode-search-revealed";
  const BADGE_CLASS = "ui-mode-search-badge";
  const UNLOCK_ATTR = "data-ui-mode-unlock";
  const BANNER_ID = "settingsManagedByPackBanner";

  // Phase B (wp-06a.22): collapsible Agent Ops command-nav group and the
  // Schedule view's "Scheduled tasks" disclosure. Both persist in localStorage
  // and stay mounted in Standard mode (zero DOM deletion): Standard hides the
  // group behind its toggle, Power User mode always shows it expanded.
  const AGENT_OPS_KEY = "wolfeden_cmd_agent_ops_open";
  const AGENT_OPS_VIEWS = Object.freeze(["performance", "schedules", "memory"]);
  const AGENT_OPS_WRAP_ID = "commandAgentOpsWrap";
  const AGENT_OPS_TOGGLE_ID = "commandAgentOpsToggle";
  const SCHED_TASKS_KEY = "wolfeden_sched_tasks_open";
  const SCHED_WRAP_ID = "schedTasksDisclosure";
  const SCHED_TOGGLE_ID = "schedTasksCollapsibleToggle";
  const SCHED_FORM_CARD_ID = "newScheduleFormCard";
  const SCHED_AUTO_OPEN_SELECTOR = "#toggleNewScheduleBtn, button[data-preset-idx]";

  function normalizeUiMode(raw) {
    const val = String(raw === null || raw === undefined ? "" : raw).trim().toLowerCase();
    return POWER_ALIASES.indexOf(val) !== -1 ? MODES.POWER : MODES.STANDARD;
  }

  function resolveStorage(explicit) {
    if (explicit && typeof explicit.getItem === "function" && typeof explicit.setItem === "function") {
      return explicit;
    }
    try {
      if (typeof localStorage !== "undefined" && localStorage) return localStorage;
    } catch (_) {}
    return null;
  }

  function resolveDoc(doc) {
    if (doc) return doc;
    if (typeof document !== "undefined" && document) return document;
    return null;
  }

  function resolveWin(doc, win) {
    if (win) return win;
    const d = resolveDoc(doc);
    if (d && d.defaultView) return d.defaultView;
    if (typeof window !== "undefined" && window) return window;
    return null;
  }

  function getAttr(node, name) {
    if (!node || typeof node.getAttribute !== "function") return "";
    const val = node.getAttribute(name);
    return val === null || val === undefined ? "" : String(val);
  }

  function hasClass(node, cls) {
    if (!node || !cls) return false;
    if (node.classList && typeof node.classList.contains === "function") {
      return Boolean(node.classList.contains(cls));
    }
    if (typeof node.className === "string") {
      return node.className.split(/\s+/).indexOf(cls) !== -1;
    }
    return false;
  }

  function setClassToggle(el, className, force) {
    if (!el || !el.classList || typeof el.classList.toggle !== "function") return;
    el.classList.toggle(className, Boolean(force));
  }

  function queryOne(node, selector) {
    if (!node || typeof node.querySelector !== "function") return null;
    try {
      return node.querySelector(selector);
    } catch (_) {
      return null;
    }
  }

  function queryAll(node, selector) {
    if (!node || typeof node.querySelectorAll !== "function") return [];
    try {
      return Array.prototype.slice.call(node.querySelectorAll(selector));
    } catch (_) {
      return [];
    }
  }

  function getStoredUiMode(storage) {
    const store = resolveStorage(storage);
    if (!store) return DEFAULT_MODE;
    try {
      return normalizeUiMode(store.getItem(STORAGE_KEY));
    } catch (_) {
      return DEFAULT_MODE;
    }
  }

  function writeUiMode(mode, storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      store.setItem(STORAGE_KEY, mode);
      return true;
    } catch (_) {
      return false;
    }
  }

  function getCurrentUiMode(doc) {
    const d = resolveDoc(doc);
    const html = d ? d.documentElement : null;
    const attr = getAttr(html, "data-ui-mode");
    if (attr) return normalizeUiMode(attr);
    const win = resolveWin(d, null);
    if (win) return getStoredUiMode(win.localStorage);
    return DEFAULT_MODE;
  }

  function dispatchUiModeChanged(doc, win, mode) {
    const d = resolveDoc(doc);
    const w = resolveWin(d, win);
    if (!d || typeof d.dispatchEvent !== "function") return false;
    let ev = null;
    try {
      if (w && typeof w.CustomEvent === "function") {
        ev = new w.CustomEvent("wolfeden:ui-mode-changed", { detail: { mode: mode } });
      }
    } catch (_) {
      ev = null;
    }
    if (!ev && typeof d.createEvent === "function") {
      try {
        ev = d.createEvent("CustomEvent");
        if (ev && typeof ev.initCustomEvent === "function") {
          ev.initCustomEvent("wolfeden:ui-mode-changed", false, false, { detail: { mode: mode } });
        }
      } catch (_) {
        ev = null;
      }
    }
    if (!ev) return false;
    try {
      if (typeof ev.detail === "undefined") ev.detail = { mode: mode };
    } catch (_) {}
    try {
      d.dispatchEvent(ev);
      return true;
    } catch (_) {
      return false;
    }
  }

  function syncModeButtons(doc, mode) {
    const d = resolveDoc(doc);
    if (!d) return 0;
    const btns = queryAll(d, "[data-ui-mode-btn]");
    let synced = 0;
    for (let i = 0; i < btns.length; i += 1) {
      const btn = btns[i];
      if (!btn) continue;
      const btnMode = normalizeUiMode(getAttr(btn, "data-ui-mode-btn"));
      const active = btnMode === mode;
      setClassToggle(btn, "active", active);
      setClassToggle(btn, "is-active", active);
      if (typeof btn.setAttribute === "function") {
        btn.setAttribute("aria-pressed", active ? "true" : "false");
        if (btnMode === MODES.STANDARD) {
          btn.setAttribute("title", "Standard — calm, everyday WolfeDen controls");
        } else {
          btn.setAttribute("title", "Power User — reveal agent-managed infrastructure settings");
        }
      }
      synced += 1;
    }
    return synced;
  }

  function syncQuickToggles(doc, mode) {
    const d = resolveDoc(doc);
    if (!d) return 0;
    const isPower = mode === MODES.POWER;
    const label = isPower ? "Power" : "Standard";
    const btns = queryAll(d, "[data-ui-mode-quick-toggle]");
    let synced = 0;
    for (let i = 0; i < btns.length; i += 1) {
      const btn = btns[i];
      if (!btn) continue;
      const labelEl = queryOne(btn, ".ui-mode-quick-label");
      if (labelEl) {
        labelEl.textContent = label;
      } else if (typeof btn.textContent !== "undefined") {
        btn.textContent = label;
      }
      if (typeof btn.setAttribute === "function") {
        btn.setAttribute("data-active-mode", mode);
        btn.setAttribute("aria-pressed", isPower ? "true" : "false");
        btn.setAttribute(
          "title",
          isPower
            ? "UI Mode: Power User — click for Standard (calm) mode"
            : "UI Mode: Standard — click for Power User mode"
        );
        btn.setAttribute(
          "aria-label",
          isPower ? "UI Mode Power User, switch to Standard" : "UI Mode Standard, switch to Power User"
        );
      }
      synced += 1;
    }
    return synced;
  }

  function syncBanner(doc, mode, searching) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return false;
    const banner = d.getElementById(BANNER_ID);
    if (!banner) return false;
    const show = mode === MODES.STANDARD && !searching;
    if (banner.style) {
      banner.style.display = show ? "flex" : "none";
    }
    if (typeof banner.setAttribute === "function") {
      banner.setAttribute("aria-hidden", show ? "false" : "true");
    }
    return show;
  }

  function createBadge(doc) {
    const d = resolveDoc(doc);
    if (!d || typeof d.createElement !== "function") return null;
    const badge = d.createElement("button");
    if (!badge) return null;
    if (typeof badge.setAttribute === "function") {
      badge.setAttribute("type", "button");
      badge.setAttribute(UNLOCK_ATTR, "1");
      badge.setAttribute("aria-label", "Switch to Power User mode to edit this section");
      badge.setAttribute("title", "Switch to Power User mode to edit this section");
    }
    badge.className = BADGE_CLASS;
    badge.textContent = "Power User · Unlock";
    return badge;
  }

  function clearSearchReveal(doc) {
    const d = resolveDoc(doc);
    if (!d) return 0;
    let cleared = 0;
    const revealed = queryAll(d, "." + REVEALED_CLASS);
    for (let i = 0; i < revealed.length; i += 1) {
      setClassToggle(revealed[i], REVEALED_CLASS, false);
      cleared += 1;
    }
    const badges = queryAll(d, "." + BADGE_CLASS);
    for (let j = 0; j < badges.length; j += 1) {
      const badge = badges[j];
      if (badge && badge.parentNode && typeof badge.parentNode.removeChild === "function") {
        badge.parentNode.removeChild(badge);
      }
    }
    return cleared;
  }

  function isPowerTierNode(node) {
    return getAttr(node, "data-ui-tier") === POWER_TIER_ATTR;
  }

  function findCardAncestor(node) {
    let cur = node;
    while (cur) {
      if (hasClass(cur, "settings-card")) return cur;
      cur = cur.parentNode;
    }
    return null;
  }

  function revealNode(doc, node) {
    let revealed = false;
    if (!hasClass(node, REVEALED_CLASS)) {
      setClassToggle(node, REVEALED_CLASS, true);
      revealed = true;
    }
    // The "Power User" pill belongs on the enclosing card, so a revealed
    // advanced ROW still shows an unlock affordance inside the calm card.
    const card = hasClass(node, "settings-card") ? node : findCardAncestor(node);
    let badgeAdded = false;
    if (card && !hasClass(card, "settings-search-hidden") && !queryOne(card, "." + BADGE_CLASS)) {
      setClassToggle(card, REVEALED_CLASS, true);
      const badge = createBadge(doc);
      if (badge && typeof card.appendChild === "function") {
        card.appendChild(badge);
        badgeAdded = true;
      }
    }
    return { revealed: revealed, badgeAdded: badgeAdded };
  }

  /**
   * Standard mode + an active Settings search: temporarily reveal every
   * power-tier node the search left visible, and tag the revealed power cards
   * with a 1-click "Power User - Unlock" pill. No query, or Power mode, clears
   * the reveal and the badges.
   */
  function syncSettingsSearchReveal(doc, rawQuery, searchRes) {
    const d = resolveDoc(doc);
    if (!d) return { mode: DEFAULT_MODE, searching: false, revealed: 0, badges: 0, bannerVisible: false };

    const mode = getCurrentUiMode(d);
    const query = String(rawQuery === null || rawQuery === undefined ? "" : rawQuery).trim();
    const filtered = Boolean(searchRes && searchRes.isFiltered);
    const searching = mode === MODES.STANDARD && (query.length > 0 || filtered);

    clearSearchReveal(d);
    const bannerVisible = syncBanner(d, mode, searching);

    if (!searching) {
      return { mode: mode, searching: false, revealed: 0, badges: 0, bannerVisible: bannerVisible };
    }

    const nodes = queryAll(d, '[data-ui-tier="' + POWER_TIER_ATTR + '"]');
    let revealed = 0;
    let badges = 0;
    for (let i = 0; i < nodes.length; i += 1) {
      const node = nodes[i];
      if (!node || !isPowerTierNode(node)) continue;
      // applySettingsSearch already toggled .settings-search-hidden: anything
      // still visible is a search match for this query.
      if (hasClass(node, "settings-search-hidden")) continue;
      const res = revealNode(d, node);
      if (res.revealed) revealed += 1;
      if (res.badgeAdded) badges += 1;
    }

    return {
      mode: mode,
      searching: true,
      revealed: revealed,
      badges: badges,
      bannerVisible: bannerVisible,
    };
  }

  function setUiMode(mode, doc, storage, win) {
    const nextMode = normalizeUiMode(mode);
    const d = resolveDoc(doc);
    const w = resolveWin(d, win);
    const store = resolveStorage(storage) || (w ? resolveStorage(w.localStorage) : null);

    writeUiMode(nextMode, store);

    const isPower = nextMode === MODES.POWER;
    if (d) {
      const html = d.documentElement || null;
      if (html) {
        if (typeof html.setAttribute === "function") {
          html.setAttribute("data-ui-mode", nextMode);
        }
        setClassToggle(html, "ui-mode-power", isPower);
      }
      syncModeButtons(d, nextMode);
      syncQuickToggles(d, nextMode);
      syncBanner(d, nextMode, false);
      // Leaving Power mode while a search is active must drop stale badges.
      clearSearchReveal(d);
      // Phase B (wp-06a.22): Power User mode always shows the Agent Ops group.
      syncCommandAgentOpsUI(d, store);
    }

    dispatchUiModeChanged(d, w, nextMode);
    return nextMode;
  }

  function toggleUiMode(doc, storage, win) {
    const current = getCurrentUiMode(doc);
    const next = current === MODES.POWER ? MODES.STANDARD : MODES.POWER;
    return setUiMode(next, doc, storage, win);
  }

  function syncAppearanceLayoutButtons(doc, layoutMode) {
    const d = resolveDoc(doc);
    if (!d) return 0;
    const current = String(layoutMode === null || layoutMode === undefined ? "" : layoutMode).trim().toLowerCase();
    const btns = queryAll(d, "[data-appearance-layout-btn]");
    let synced = 0;
    for (let i = 0; i < btns.length; i += 1) {
      const btn = btns[i];
      if (!btn) continue;
      const want = String(getAttr(btn, "data-appearance-layout-btn")).trim().toLowerCase();
      const active = Boolean(current) && want === current;
      setClassToggle(btn, "active", active);
      if (typeof btn.setAttribute === "function") {
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      }
      synced += 1;
    }
    return synced;
  }

  function readLayoutMode(doc, win) {
    const d = resolveDoc(doc);
    const html = d ? d.documentElement : null;
    const attr = getAttr(html, "data-layout");
    if (attr) return attr;
    const w = resolveWin(d, win);
    const layoutApi = w && w.WolfeDenTeamDenLayout;
    if (layoutApi && typeof layoutApi.readLayoutMode === "function") {
      try {
        return layoutApi.readLayoutMode(w.localStorage);
      } catch (_) {
        return "";
      }
    }
    return "";
  }

  function applyAppearanceLayout(mode, doc, win, storage) {
    const d = resolveDoc(doc);
    const w = resolveWin(d, win);
    const layoutApi = w && w.WolfeDenTeamDenLayout;
    const store = resolveStorage(storage) || (w ? resolveStorage(w.localStorage) : null);
    if (layoutApi && typeof layoutApi.applyLayoutMode === "function") {
      try {
        const applied = layoutApi.applyLayoutMode(mode, d, store);
        syncAppearanceLayoutButtons(d, applied || mode);
        return applied || mode;
      } catch (_) {}
    }
    syncAppearanceLayoutButtons(d, mode);
    return mode;
  }

  // --- Phase B (wp-06a.22): Agent Ops command-nav group ----------------------

  function readCommandAgentOpsOpen(storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      return store.getItem(AGENT_OPS_KEY) === "1";
    } catch (_) {
      return false;
    }
  }

  function writeCommandAgentOpsOpen(open, storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      store.setItem(AGENT_OPS_KEY, open ? "1" : "0");
      return true;
    } catch (_) {
      return false;
    }
  }

  /** Effective open state: Power User mode always expands the group. */
  function isAgentOpsViewOpen(doc, storage) {
    return getCurrentUiMode(doc) === MODES.POWER || readCommandAgentOpsOpen(storage);
  }

  function syncCommandAgentOpsUI(doc, storage) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return false;
    const wrap = d.getElementById(AGENT_OPS_WRAP_ID);
    const toggle = d.getElementById(AGENT_OPS_TOGGLE_ID);
    const store = resolveStorage(storage);
    const open = isAgentOpsViewOpen(d, store);
    if (wrap && typeof wrap.setAttribute === "function") {
      wrap.setAttribute("data-command-agent-ops-open", open ? "true" : "false");
    }
    if (toggle && typeof toggle.setAttribute === "function") {
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
    }
    if (toggle && typeof toggle.addEventListener === "function" &&
        bindOnce(toggle, "data-command-agent-ops-bound")) {
      toggle.addEventListener("click", function () {
        setCommandAgentOpsOpen(!readCommandAgentOpsOpen(store), d, store);
      });
    }
    return open;
  }

  function setCommandAgentOpsOpen(open, doc, storage) {
    const d = resolveDoc(doc);
    const store = resolveStorage(storage);
    writeCommandAgentOpsOpen(Boolean(open), store);
    return syncCommandAgentOpsUI(d, store);
  }

  // --- Phase B (wp-06a.22): Schedule view "Scheduled tasks" disclosure -------

  function readSchedTasksOpen(storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      return store.getItem(SCHED_TASKS_KEY) === "true";
    } catch (_) {
      return false;
    }
  }

  function writeSchedTasksOpen(open, storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      store.setItem(SCHED_TASKS_KEY, open ? "true" : "false");
      return true;
    } catch (_) {
      return false;
    }
  }

  function syncSchedTasksUI(doc, storage) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return false;
    const wrap = d.getElementById(SCHED_WRAP_ID);
    const toggle = d.getElementById(SCHED_TOGGLE_ID);
    const store = resolveStorage(storage);
    const open = readSchedTasksOpen(store);
    if (wrap && typeof wrap.setAttribute === "function") {
      wrap.setAttribute("data-sched-tasks-open", open ? "true" : "false");
    }
    if (toggle && typeof toggle.setAttribute === "function") {
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
    }
    if (toggle && typeof toggle.addEventListener === "function" &&
        bindOnce(toggle, "data-sched-tasks-bound")) {
      toggle.addEventListener("click", function () {
        setSchedTasksOpen(!readSchedTasksOpen(store), d, store);
      });
    }
    // Auto-expand while the user starts creating a schedule ("+ New Schedule"
    // or a preset click): the list they are about to edit must be visible.
    // This bubbled listener runs after the trigger's own inline handler, so
    // newScheduleFormCard already reflects the click; skip when it closed.
    if (typeof d.addEventListener === "function" && bindOnce(d, "data-sched-tasks-auto-bound")) {
      d.addEventListener("click", function (ev) {
        const target = ev && ev.target;
        if (!target) return;
        const trigger = typeof target.closest === "function"
          ? target.closest(SCHED_AUTO_OPEN_SELECTOR)
          : null;
        if (!trigger) return;
        const card = typeof d.getElementById === "function" ? d.getElementById(SCHED_FORM_CARD_ID) : null;
        if (card && card.style && card.style.display === "none") return;
        setSchedTasksOpen(true, d, store);
      });
    }
    return open;
  }

  function setSchedTasksOpen(open, doc, storage) {
    const d = resolveDoc(doc);
    const store = resolveStorage(storage);
    writeSchedTasksOpen(Boolean(open), store);
    return syncSchedTasksUI(d, store);
  }

  function bindOnce(node, key) {
    if (!node || typeof node.getAttribute !== "function" || typeof node.setAttribute !== "function") {
      return false;
    }
    if (getAttr(node, key) === "1") return false;
    node.setAttribute(key, "1");
    return true;
  }

  function initUiMode(doc, win) {
    const d = resolveDoc(doc);
    const w = resolveWin(d, win);
    if (!d) return null;

    const storage = w ? resolveStorage(w.localStorage) : null;
    const savedMode = getStoredUiMode(storage);
    setUiMode(savedMode, d, storage, w);
    syncAppearanceLayoutButtons(d, readLayoutMode(d, w));
    // Phase B (wp-06a.22): hydrate the collapsible Agent Ops group and the
    // Schedule view's "Scheduled tasks" disclosure from their saved state.
    syncCommandAgentOpsUI(d, storage);
    syncSchedTasksUI(d, storage);

    const modeBtns = queryAll(d, "[data-ui-mode-btn]");
    for (let i = 0; i < modeBtns.length; i += 1) {
      const btn = modeBtns[i];
      if (!bindOnce(btn, "data-ui-mode-bound") || typeof btn.addEventListener !== "function") continue;
      btn.addEventListener("click", function (ev) {
        if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
        setUiMode(getAttr(btn, "data-ui-mode-btn"), d, storage, w);
      });
    }

    const quickToggles = queryAll(d, "[data-ui-mode-quick-toggle]");
    for (let q = 0; q < quickToggles.length; q += 1) {
      const btn = quickToggles[q];
      if (!bindOnce(btn, "data-ui-mode-bound") || typeof btn.addEventListener !== "function") continue;
      btn.addEventListener("click", function (ev) {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
        toggleUiMode(d, storage, w);
      });
    }

    const enablePowerBtn = typeof d.getElementById === "function"
      ? d.getElementById("settingsEnablePowerBtn")
      : null;
    if (enablePowerBtn && typeof enablePowerBtn.addEventListener === "function" &&
        bindOnce(enablePowerBtn, "data-ui-mode-bound")) {
      enablePowerBtn.addEventListener("click", function (ev) {
        if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
        setUiMode(MODES.POWER, d, storage, w);
      });
    }

    const layoutBtns = queryAll(d, "[data-appearance-layout-btn]");
    for (let l = 0; l < layoutBtns.length; l += 1) {
      const btn = layoutBtns[l];
      if (!bindOnce(btn, "data-ui-mode-bound") || typeof btn.addEventListener !== "function") continue;
      btn.addEventListener("click", function (ev) {
        if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
        applyAppearanceLayout(getAttr(btn, "data-appearance-layout-btn"), d, w, storage);
      });
    }

    // Delegated 1-click unlock from the revealed "Power User - Unlock" pill.
    if (d && typeof d.addEventListener === "function" && getAttr(d, "data-ui-mode-delegated") !== "1") {
      if (typeof d.setAttribute === "function") d.setAttribute("data-ui-mode-delegated", "1");
      d.addEventListener("click", function (ev) {
        const target = ev && ev.target;
        if (!target) return;
        const unlock = typeof target.closest === "function" ? target.closest("[" + UNLOCK_ATTR + "]") : null;
        if (!unlock) return;
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        if (typeof ev.stopPropagation === "function") ev.stopPropagation();
        setUiMode(MODES.POWER, d, storage, w);
      });
    }

    if (w && typeof w.addEventListener === "function" && getAttr(w, "data-ui-mode-layout-bound") !== "1") {
      if (typeof w.setAttribute === "function") w.setAttribute("data-ui-mode-layout-bound", "1");
      w.addEventListener("wolfeden:layout-mode-changed", function (ev) {
        let next = "";
        try {
          next = ev && ev.detail ? String(ev.detail.mode || "") : "";
        } catch (_) {
          next = "";
        }
        syncAppearanceLayoutButtons(d, next || readLayoutMode(d, w));
      });
    }

    return {
      mode: savedMode,
      layoutMode: readLayoutMode(d, w),
    };
  }

  // Auto-initialize in browser environments only (never during Node require()).
  if (typeof document !== "undefined" && typeof window !== "undefined") {
    if (document.readyState === "loading" && typeof document.addEventListener === "function") {
      document.addEventListener("DOMContentLoaded", function () {
        initUiMode(document, window);
      });
    } else {
      initUiMode(document, window);
    }
  }

  return {
    STORAGE_KEY: STORAGE_KEY,
    DEFAULT_MODE: DEFAULT_MODE,
    MODES: MODES,
    POWER_ALIASES: POWER_ALIASES,
    POWER_SECTION_IDS: POWER_SECTION_IDS,
    STANDARD_SECTION_IDS: STANDARD_SECTION_IDS,
    REVEALED_CLASS: REVEALED_CLASS,
    BADGE_CLASS: BADGE_CLASS,
    BANNER_ID: BANNER_ID,
    normalizeUiMode: normalizeUiMode,
    getStoredUiMode: getStoredUiMode,
    writeUiMode: writeUiMode,
    getCurrentUiMode: getCurrentUiMode,
    setUiMode: setUiMode,
    toggleUiMode: toggleUiMode,
    syncModeButtons: syncModeButtons,
    syncQuickToggles: syncQuickToggles,
    syncBanner: syncBanner,
    syncSettingsSearchReveal: syncSettingsSearchReveal,
    clearSearchReveal: clearSearchReveal,
    syncAppearanceLayoutButtons: syncAppearanceLayoutButtons,
    AGENT_OPS_KEY: AGENT_OPS_KEY,
    AGENT_OPS_VIEWS: AGENT_OPS_VIEWS,
    SCHED_TASKS_KEY: SCHED_TASKS_KEY,
    isAgentOpsViewOpen: isAgentOpsViewOpen,
    readCommandAgentOpsOpen: readCommandAgentOpsOpen,
    setCommandAgentOpsOpen: setCommandAgentOpsOpen,
    syncCommandAgentOpsUI: syncCommandAgentOpsUI,
    readSchedTasksOpen: readSchedTasksOpen,
    setSchedTasksOpen: setSchedTasksOpen,
    syncSchedTasksUI: syncSchedTasksUI,
    initUiMode: initUiMode,
  };
});
