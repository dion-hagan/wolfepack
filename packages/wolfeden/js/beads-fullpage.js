/* WolfeDen Full-Page Task Board Expand helper module (wp-06a.10)
 * Pure helpers (plus thin DOM sync) shared by the browser runtime
 * (window.WolfeDenBeadsFullPage, also aliased window.WolfeDenTasksFullPage)
 * and Node.js unit tests (module.exports).
 *
 * The persisted preference lives in localStorage under FULLPAGE_LS_KEY
 * ("wolfeden_beads_fullpage_v1") as "1" / "0" (legacy "true" / "false" are
 * normalized too). Full page is only ever *active* while the Tasks board is
 * open: leaving Tasks removes the shell classes but keeps the preference, and
 * returning to Tasks re-applies it automatically.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenBeadsFullPage = api;
    root.WolfeDenTasksFullPage = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const FULLPAGE_LS_KEY = "wolfeden_beads_fullpage_v1";
  const TASKS_VIEW_ID = "tasksView";
  const BTN_ID = "beadsFullPageBtn";
  const LABEL_CLASS = "beads-fullpage-label";
  const TASKS_VIEW_CLASS = "is-fullpage";
  const SHELL_CLASS = "tasks-board-fullpage";
  const LABEL_ENTER = "Full Page";
  const LABEL_EXIT = "Exit Full Page";
  const TITLE_ENTER = "Expand the Tasks & Beads board to full page";
  const TITLE_EXIT = "Exit Full Page (Esc)";

  const TRUTHY_VALUES = ["1", "true", "on", "yes"];

  // Input types whose focused field wants the Escape key before anything
  // else reacts to it (text entry, search, etc.). Buttons / checkboxes /
  // radios do not count.
  const TEXT_ENTERING_INPUT_TYPES = ["", "text", "search", "email", "url", "password", "number", "tel", "date", "time", "datetime-local", "month", "week"];

  // Overlays that consume Escape (or must be dismissed first) before the
  // full-page board may exit. Class conventions follow the existing open-state
  // markers (.modal-backdrop.open, .proj-drawer.open, .tr-drawer-backdrop.open,
  // hidden attribute for the beads popovers, aria-hidden for the drawers).
  const BLOCKING_OVERLAY_SELECTORS = Object.freeze([
    ".modal-backdrop.open",
    ".modal.open",
    ".cmd-modal.open",
    "#beadShowView.open",
    "#beadsFilterPopover:not([hidden])",
    "#beadsSaveViewPopover:not([hidden])",
    "#taskRecoveryDrawer.open",
    ".tr-drawer-backdrop.open",
    ".proj-drawer.open",
    ".fleet-whatif-drawer.open",
    ".fleet-drawer-backdrop.open",
    '[role="dialog"]:not([hidden])',
    '[role="menu"].open',
    '[role="listbox"].open',
    ".bead-card.menu-open",
  ]);

  function normalizeFullPagePref(raw) {
    if (typeof raw === "boolean") return raw;
    const val = String(raw === null || raw === undefined ? "" : raw).trim().toLowerCase();
    return TRUTHY_VALUES.indexOf(val) !== -1;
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

  function loadFullPagePref(storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      return normalizeFullPagePref(store.getItem(FULLPAGE_LS_KEY));
    } catch (_) {
      return false;
    }
  }

  function saveFullPagePref(on, storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      store.setItem(FULLPAGE_LS_KEY, on ? "1" : "0");
      return true;
    } catch (_) {
      return false;
    }
  }

  // Pure reducer: the outer shell class is active only while #tasksView is
  // open AND the persisted pref is on. The pref itself survives view switches.
  function computeShellFlags(opts) {
    const o = opts || {};
    const tasksViewOpen = Boolean(o.tasksViewOpen);
    const prefOn = normalizeFullPagePref(o.prefOn);
    return {
      tasksViewOpen: tasksViewOpen,
      prefOn: prefOn,
      fullPageActive: tasksViewOpen && prefOn,
    };
  }

  function setLabelText(btn, text) {
    if (!btn) return;
    let labelEl = null;
    if (typeof btn.querySelector === "function") {
      try { labelEl = btn.querySelector("." + LABEL_CLASS); } catch (_) {}
    }
    if (labelEl && typeof labelEl.textContent !== "undefined") {
      labelEl.textContent = text;
      return;
    }
    if (typeof btn.textContent !== "undefined" && !btn.querySelector) {
      btn.textContent = text;
    }
  }

  // Applies the DOM state for (pref, tasksViewOpen): toggles `is-fullpage`
  // (+ data-fullpage) on #tasksView, `tasks-board-fullpage` on the outer .app
  // shell, and the button's aria-pressed / title / visible label. Returns the
  // effective active flag.
  function syncFullPageDom(opts) {
    const o = opts || {};
    const flags = computeShellFlags({ tasksViewOpen: o.tasksViewOpen, prefOn: o.on });
    const active = flags.fullPageActive;
    const tv = o.tasksView;
    if (tv && tv.classList) {
      tv.classList.toggle(TASKS_VIEW_CLASS, active);
      if (typeof tv.setAttribute === "function") {
        tv.setAttribute("data-fullpage", active ? "true" : "false");
      }
    }
    const shell = o.shell;
    if (shell && shell.classList) {
      shell.classList.toggle(SHELL_CLASS, active);
    }
    const btn = o.btn;
    if (btn && typeof btn.setAttribute === "function") {
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("title", active ? TITLE_EXIT : TITLE_ENTER);
      btn.setAttribute("aria-label", active ? LABEL_EXIT : LABEL_ENTER);
    }
    setLabelText(btn, active ? LABEL_EXIT : LABEL_ENTER);
    return active;
  }

  // Visibility-filtered probe: an overlay counts only when it is actually
  // rendered. Closes the trap of role="dialog" elements that are hidden via
  // inline style.display, an ancestor's display:none, or visibility:hidden
  // (the closed .proj-drawer state) instead of the hidden attribute.
  function isElementVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden === true) return false;
    if (typeof el.getAttribute === "function" && el.getAttribute("aria-hidden") === "true") return false;
    if (el.style && typeof el.style.display === "string" && el.style.display.trim().toLowerCase() === "none") return false;
    if (typeof el.checkVisibility === "function") {
      try {
        return Boolean(el.checkVisibility({ visibilityProperty: true }));
      } catch (_) { /* fall through to the style-based probe */ }
    }
    if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
      try {
        const cs = window.getComputedStyle(el);
        if (cs && (cs.display === "none" || cs.visibility === "hidden")) return false;
      } catch (_) {}
    }
    return true;
  }

  function isBlockingOverlayOpen(doc) {
    if (!doc || typeof doc.querySelectorAll !== "function") return false;
    for (let i = 0; i < BLOCKING_OVERLAY_SELECTORS.length; i += 1) {
      let nodes = null;
      try { nodes = doc.querySelectorAll(BLOCKING_OVERLAY_SELECTORS[i]); } catch (_) { continue; }
      if (!nodes || !nodes.length) continue;
      for (let j = 0; j < nodes.length; j += 1) {
        if (isElementVisible(nodes[j])) return true;
      }
    }
    return false;
  }

  function focusedInputNeedsEscape(el) {
    if (!el || el.nodeType !== 1) return false;
    const tag = String(el.tagName || "").toUpperCase();
    if (tag === "TEXTAREA") return true;
    if (el.isContentEditable === true) return true;
    if (tag !== "INPUT") return false;
    let type = "";
    if (typeof el.type === "string" && el.type) {
      type = el.type;
    } else if (typeof el.getAttribute === "function") {
      type = el.getAttribute("type") || "";
    }
    type = String(type).trim().toLowerCase();
    if (!type) type = "text";
    return TEXT_ENTERING_INPUT_TYPES.indexOf(type) !== -1;
  }

  // Pure reducer for the Escape keypress: exit full page only when the Tasks
  // board is open, full page is active, and nothing above consumed the key.
  function shouldExitFullPageOnEscape(opts) {
    const o = opts || {};
    if (!o.tasksViewOpen) return false;
    if (!o.fullPageActive) return false;
    if (o.consumedByUi) return false;
    if (o.blockingOverlayOpen) return false;
    if (o.focusedInputNeedsEscape) return false;
    return true;
  }

  return {
    FULLPAGE_LS_KEY: FULLPAGE_LS_KEY,
    TASKS_VIEW_ID: TASKS_VIEW_ID,
    BTN_ID: BTN_ID,
    LABEL_CLASS: LABEL_CLASS,
    TASKS_VIEW_CLASS: TASKS_VIEW_CLASS,
    SHELL_CLASS: SHELL_CLASS,
    LABEL_ENTER: LABEL_ENTER,
    LABEL_EXIT: LABEL_EXIT,
    TITLE_ENTER: TITLE_ENTER,
    TITLE_EXIT: TITLE_EXIT,
    BLOCKING_OVERLAY_SELECTORS: BLOCKING_OVERLAY_SELECTORS,
    normalizeFullPagePref: normalizeFullPagePref,
    loadFullPagePref: loadFullPagePref,
    saveFullPagePref: saveFullPagePref,
    computeShellFlags: computeShellFlags,
    syncFullPageDom: syncFullPageDom,
    isElementVisible: isElementVisible,
    isBlockingOverlayOpen: isBlockingOverlayOpen,
    focusedInputNeedsEscape: focusedInputNeedsEscape,
    shouldExitFullPageOnEscape: shouldExitFullPageOnEscape,
  };
});