/* WolfeDen Beads Initiative Bar UI module (wp-bl9.2)
 * UMD module exporting pure helpers for Node.js unit tests (module.exports)
 * and the browser controller for the collapsible Initiative/Epic filter bar
 * (window.WolfeDenInitiativesBar).
 * wp-06a.30: buildQuickSwitcherOptions() takes an optional third viewMode
 * argument ("active" | "completed") so the Active|Completed toggle filters the
 * quick switcher; omitted keeps the legacy unfiltered list. The Active/
 * Completed state itself lives in js/initiative-detail.js.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenInitiativesBar = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const LS_KEY = "wolfeden.initiativesBarCollapsed";
  const AUTO_COLLAPSE_MAX_WIDTH = 1180;

  function readCollapseOverride(storage) {
    try {
      const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
      const raw = store ? store.getItem(LS_KEY) : null;
      if (raw === "1") return true;
      if (raw === "0") return false;
      return null;
    } catch (_) {
      return null;
    }
  }

  function writeCollapseOverride(collapsed, storage) {
    try {
      const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
      if (!store) return false;
      store.setItem(LS_KEY, collapsed ? "1" : "0");
      return true;
    } catch (_) {
      return false;
    }
  }

  function resolveCollapsed(viewportWidth, override) {
    if (override === true) return true;
    if (override === false) return false;
    const w = Number(viewportWidth);
    if (Number.isFinite(w) && w > 0) return w <= AUTO_COLLAPSE_MAX_WIDTH;
    return false;
  }

  function countActiveInitiatives(epics) {
    if (!Array.isArray(epics)) return 0;
    let count = 0;
    for (const ep of epics) {
      if (!ep || typeof ep !== "object") continue;
      const total = Number(ep.total || 0);
      const closed = Number(ep.closed || 0);
      if (total > 0) {
        if (closed < total) count += 1;
      } else {
        const status = String((ep.bead && ep.bead.status) || "open").toLowerCase();
        if (status !== "closed") count += 1;
      }
    }
    return count;
  }

  // Local completion predicate — mirrors WolfeDenInitiativeDetail.isInitiativeCompleted
  // (wp-06a.30): completed when every child is closed (total > 0 and closed >= total),
  // or when the epic row itself is closed and no child counts are carried. Kept
  // private on purpose: the exported surface of this module is frozen by
  // tests/test_collapsible_initiatives_bar.py (test_module_shape_and_constants).
  function isCompletedEpic(safeEp) {
    const total = Number(safeEp.total || 0);
    const closed = Number(safeEp.closed || 0);
    if (total > 0) return closed >= total;
    const status = String((safeEp.bead && safeEp.bead.status) || "open").toLowerCase();
    return status === "closed";
  }

  function buildQuickSwitcherOptions(info, midDot, viewMode) {
    // Default separator is U+00B7 (middle dot), same as the page's BEADS_MID_DOT.
    const dot = midDot || String.fromCharCode(0x00b7);
    const safeInfo = info && typeof info === "object" ? info : {};
    const allEpics = Array.isArray(safeInfo.epics) ? safeInfo.epics : [];
    // Optional Active|Completed filter (wp-06a.30). Omitted or unknown values
    // keep the legacy unfiltered list so older callers are unaffected; the
    // host page passes "active" (default) or "completed" from the toggle.
    const mode = String(viewMode == null ? "" : viewMode).trim().toLowerCase();
    const filterMode = mode === "active" || mode === "completed" ? mode : "";
    const epics = filterMode
      ? allEpics.filter(function (ep) {
          const safeEp = ep && typeof ep === "object" ? ep : {};
          const completed = isCompletedEpic(safeEp);
          return filterMode === "completed" ? completed : !completed;
        })
      : allEpics;
    const totalTasks = Number(safeInfo.totalTasks || 0);
    const standaloneCount = Number(safeInfo.standaloneCount || 0);
    const standaloneActiveCount = Number(safeInfo.standaloneActiveCount || 0);
    const options = [
      { value: "all", label: "All Initiatives (" + totalTasks + " beads)" },
    ];
    for (const ep of epics) {
      const safeEp = ep && typeof ep === "object" ? ep : {};
      const name = String(safeEp.name || safeEp.id || "Initiative");
      const closed = Number(safeEp.closed || 0);
      const total = Number(safeEp.total || 0);
      const pct = Number(safeEp.pct || 0);
      const blocked = Number(safeEp.blocked || 0);
      let meta = closed + "/" + total + " " + dot + " " + pct + "%";
      if (blocked > 0) meta += " " + dot + " " + blocked + " blocked";
      options.push({ value: String(safeEp.id || ""), label: name + " (" + meta + ")" });
    }
    options.push({
      value: "standalone",
      label: "Standalone (" + standaloneActiveCount + " active " + dot + " " + standaloneCount + ")",
    });
    return options;
  }

  function resolveEffectiveFilter(currentFilter, options) {
    const cur = String(currentFilter || "all");
    if (Array.isArray(options) && options.some(function (opt) {
      return opt && typeof opt === "object" && opt.value === cur;
    })) {
      return cur;
    }
    return "all";
  }

  return {
    LS_KEY: LS_KEY,
    AUTO_COLLAPSE_MAX_WIDTH: AUTO_COLLAPSE_MAX_WIDTH,
    readCollapseOverride: readCollapseOverride,
    writeCollapseOverride: writeCollapseOverride,
    resolveCollapsed: resolveCollapsed,
    countActiveInitiatives: countActiveInitiatives,
    buildQuickSwitcherOptions: buildQuickSwitcherOptions,
    resolveEffectiveFilter: resolveEffectiveFilter,
  };
});
