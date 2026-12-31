/* ===========================================================================
   WolfeDen UI Polish — Wave 3 (wp-06a.80)
   Guarded, idempotent DOM sync for the Wave 3 visual craft pass, plus pure
   helpers testable in Node (no DOM required).

   Discipline (mirrors ui-polish-wave2.js):
   - Every MutationObserver uses an explicit options object; any observer
     that sets attributes:true also sets attributeFilter. Wave 3 observers
     are childList-only, so no attribute filters are needed at all.
   - scheduleSync() coalesces bursts through requestAnimationFrame.
   - runSyncPass() is wrapped in a _syncing re-entrancy guard.
   - Every DOM mutation checks its pre-state first, so repeated passes are
     no-ops and nodes are moved, never deleted or recreated.

   Exports: window.WolfeDenWave3 (browser) / module.exports (Node tests).
   =========================================================================== */
(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.WolfeDenWave3 = factory();
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  var _syncing = false;
  var _rafPending = false;
  var _initialized = false;
  var _observersDone = false;
  var _observers = [];
  var _delegationDone = false;

  /* -----------------------------------------------------------------------
     Pure helpers (DOM-free, unit-tested in Node)
     ----------------------------------------------------------------------- */

  var INBOX_READ_COPY = {
    "Mark Reviewed": "Mark read",
    "Mark Unread": "Mark unread"
  };

  /**
   * Standardize inbox read/unread button copy.
   * Returns the normalized string, or null when the text needs no change
   * (callers treat null as "leave untouched").
   */
  function normalizeInboxReadCopy(text) {
    if (typeof text !== "string") return null;
    var trimmed = text.trim();
    return Object.prototype.hasOwnProperty.call(INBOX_READ_COPY, trimmed)
      ? INBOX_READ_COPY[trimmed]
      : null;
  }

  /**
   * Flatten the three project metric boxes into one footer strip string:
   * "$0.00 spend · 14 threads · 2m ago".
   * metrics: [{ label, value }] — value renders first, label lowercased
   * after it; a value that already reads as relative time ("... ago") is
   * used alone without its label. Empty/missing entries are skipped.
   */
  function formatProjectFooterStrip(metrics) {
    if (!Array.isArray(metrics)) return "";
    var parts = [];
    for (var i = 0; i < metrics.length; i++) {
      var m = metrics[i];
      if (!m) continue;
      var value = m.value == null ? "" : String(m.value).trim();
      var label = m.label == null ? "" : String(m.label).trim().toLowerCase();
      if (!value && !label) continue;
      if (!value) { parts.push(label); continue; }
      if (!label) { parts.push(value); continue; }
      if (/\bago$/i.test(value)) { parts.push(value); continue; }
      parts.push(value + " " + label);
    }
    return parts.join(" · ");
  }

  var RAIL_SIGNAL_KEYS = ["inbox", "alert", "running"];
  var RAIL_SIGNAL_FLAG = {
    inbox: "hasInboxBadge",
    alert: "hasAlertDot",
    running: "hasRunningDot"
  };

  /**
   * Max 2 signals per 40x40 rail tile: the active left bar (CSS) plus at
   * most ONE DOM signal. Priority: inbox badge (already top-right), then
   * alert dot, then running dot. Non-inbox survivors are repositioned to
   * the top-right corner by the wd-w3-sig-right class.
   * signals: { hasInboxBadge, hasAlertDot, hasRunningDot } (booleans)
   * Returns { keep, reposition, hidden } — hidden lists the signal keys
   * that must wear wd-w3-sig-hidden.
   */
  function computeRailSignalCap(signals) {
    var s = signals || {};
    var keep = null;
    for (var i = 0; i < RAIL_SIGNAL_KEYS.length; i++) {
      var key = RAIL_SIGNAL_KEYS[i];
      if (s[RAIL_SIGNAL_FLAG[key]]) { keep = key; break; }
    }
    var hidden = [];
    for (var j = 0; j < RAIL_SIGNAL_KEYS.length; j++) {
      var k = RAIL_SIGNAL_KEYS[j];
      if (k !== keep && s[RAIL_SIGNAL_FLAG[k]]) hidden.push(k);
    }
    return { keep: keep, reposition: keep === "alert" || keep === "running", hidden: hidden };
  }

  /**
   * Tasks toolbar Rule-of-4 plan: which controls stay visible as primaries
   * and which quiet buttons move into the ⋯ overflow cluster. Full Page
   * stays in the toolbar but renders icon-only (its label is hidden in CSS;
   * title + aria-label are preserved on the button).
   */
  function computeTasksToolbarPlan() {
    return {
      keep: [
        "beadsLayoutTabs",
        "beadsSortPill",
        "beadsProjectSelect",
        "beadsFilterWrap",
        "beadsSearchInput",
        "beadsFullPageBtn",
        "openNewBeadModalBtn"
      ],
      overflow: ["syncBeadsPrsBtn", "refreshBeadsBtn"],
      iconOnly: ["beadsFullPageBtn"]
    };
  }

  /**
   * Idempotent write guard: counts real mutations vs skipped no-ops so the
   * sync pass can prove it converges (second pass mutates nothing).
   */
  function createWriteGuard() {
    var stats = { mutations: 0, skipped: 0 };
    function count(mutated) {
      if (mutated) stats.mutations++;
      else stats.skipped++;
      return mutated;
    }
    return {
      setClass: function (el, cls, on) {
        if (!el || !el.classList || typeof el.classList.contains !== "function") return count(false);
        var want = Boolean(on);
        if (el.classList.contains(cls) === want) return count(false);
        el.classList.toggle(cls, want);
        return count(true);
      },
      setText: function (el, text) {
        if (!el || el.textContent === text) return count(false);
        el.textContent = text;
        return count(true);
      },
      setAttr: function (el, name, value) {
        if (!el || typeof el.getAttribute !== "function") return count(false);
        if (el.getAttribute(name) === value) return count(false);
        el.setAttribute(name, value);
        return count(true);
      },
      setStyle: function (el, prop, value) {
        if (!el || !el.style) return count(false);
        if (el.style[prop] === value) return count(false);
        el.style[prop] = value;
        return count(true);
      },
      stats: function () { return { mutations: stats.mutations, skipped: stats.skipped }; }
    };
  }

  /* -----------------------------------------------------------------------
     DOM sync passes (every mutation pre-checked for idempotence)
     ----------------------------------------------------------------------- */

  function syncSessionRows() {
    if (typeof document === "undefined") return;
    var roots = [
      document.getElementById("sessionList"),
      document.getElementById("denLeadCard")
    ];
    for (var r = 0; r < roots.length; r++) {
      var root = roots[r];
      if (!root || !root.querySelectorAll) continue;
      var items = root.querySelectorAll(".session-item");
      for (var i = 0; i < items.length; i++) {
        var item = items[i];
        var row1 = item.querySelector(".session-row-1");
        if (!row1) continue;
        var time = item.querySelector(".session-time");
        if (!time || time.parentElement === row1) continue; // already moved
        var anchor = row1.querySelector(".row-actions");
        if (anchor) row1.insertBefore(time, anchor);
        else row1.appendChild(time);
      }
    }
  }

  function syncRailSignals() {
    if (typeof document === "undefined") return;
    var rail = document.getElementById("projectRailList");
    if (!rail || !rail.querySelectorAll) return;
    var tiles = rail.querySelectorAll(".rail-tile");
    for (var i = 0; i < tiles.length; i++) {
      var tile = tiles[i];
      var nodes = {
        inbox: tile.querySelector(".rail-inbox-badge"),
        alert: tile.querySelector(".rail-alert-dot"),
        running: tile.querySelector(".rail-running-dot")
      };
      var plan = computeRailSignalCap({
        hasInboxBadge: Boolean(nodes.inbox),
        hasAlertDot: Boolean(nodes.alert),
        hasRunningDot: Boolean(nodes.running)
      });
      for (var j = 0; j < RAIL_SIGNAL_KEYS.length; j++) {
        var key = RAIL_SIGNAL_KEYS[j];
        var node = nodes[key];
        if (!node || !node.classList) continue;
        var isKeeper = key === plan.keep;
        if (node.classList.contains("wd-w3-sig-hidden") === isKeeper) {
          node.classList.toggle("wd-w3-sig-hidden", !isKeeper);
        }
        var wantRight = isKeeper && plan.reposition;
        if (node.classList.contains("wd-w3-sig-right") !== wantRight) {
          node.classList.toggle("wd-w3-sig-right", wantRight);
        }
      }
    }
  }

  function syncHearthBar() {
    if (typeof document === "undefined") return;
    var card = document.getElementById("hearthCard");
    if (!card || !card.querySelector) return;
    var actions = card.querySelector(".hearth-thumb-wrap .hearth-overlay-actions");
    if (!actions) return; // not inside the artwork (moved) or not mounted
    card.appendChild(actions);
  }

  function syncInboxCopy() {
    if (typeof document === "undefined") return;
    var scope = document.getElementById("inboxStageBody") || document;
    if (!scope.querySelectorAll) return;
    var btns = scope.querySelectorAll('[data-inbox-action="toggle-review"]');
    for (var i = 0; i < btns.length; i++) {
      var btn = btns[i];
      // While withButtonBusy owns the label (spinner + text), leave it alone.
      if (btn.getAttribute && btn.getAttribute("aria-busy") === "true") continue;
      var next = normalizeInboxReadCopy(btn.textContent);
      if (next !== null && btn.textContent !== next) btn.textContent = next;
    }
    var all = document.getElementById("inboxMarkAllReadBtn");
    if (all) {
      var nextAll = normalizeInboxReadCopy(all.textContent);
      if (nextAll !== null && all.textContent !== nextAll) all.textContent = nextAll;
    }
  }

  function syncTasksToolbar() {
    if (typeof document === "undefined") return;
    var bar = document.getElementById("beadsToolbar");
    if (!bar) return;
    var wrap = bar.querySelector(".wd-w3-toolbar-more");
    if (!wrap) {
      wrap = document.createElement("span");
      wrap.className = "wd-w3-toolbar-more";
      var toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "wd-w3-toolbar-more-btn";
      toggle.textContent = "⋯";
      toggle.setAttribute("aria-haspopup", "menu");
      toggle.setAttribute("aria-expanded", "false");
      toggle.setAttribute("title", "More board actions");
      toggle.setAttribute("aria-label", "More board actions");
      var panel = document.createElement("span");
      panel.className = "wd-w3-toolbar-more-panel";
      panel.setAttribute("role", "menu");
      wrap.appendChild(toggle);
      wrap.appendChild(panel);
      if (bar.classList && !bar.classList.contains("wd-w3-rule4")) bar.classList.add("wd-w3-rule4");
      var newBead = document.getElementById("openNewBeadModalBtn");
      if (newBead && newBead.parentElement === bar) bar.insertBefore(wrap, newBead);
      else bar.appendChild(wrap);
    }
    var panelEl = wrap.querySelector(".wd-w3-toolbar-more-panel");
    if (!panelEl) return;
    var plan = computeTasksToolbarPlan();
    for (var i = 0; i < plan.overflow.length; i++) {
      var el = document.getElementById(plan.overflow[i]);
      if (el && el.parentElement === bar) panelEl.appendChild(el);
    }
    // Search field: shorten the placeholder and widen the flex basis so the
    // text never truncates (inline style on the element, guarded writes).
    var input = document.getElementById("beadsSearchInput");
    if (input) {
      if (input.placeholder !== "Search beads…") input.placeholder = "Search beads…";
      if (input.getAttribute("title") !== "Search beads, epics, agents, IDs") {
        input.setAttribute("title", "Search beads, epics, agents, IDs");
      }
      if (input.style.flex !== "1 1 220px") input.style.flex = "1 1 220px";
      if (input.style.minWidth !== "180px") input.style.minWidth = "180px";
    }
  }

  function syncMemoryCraft() {
    if (typeof document === "undefined") return;
    var view = document.getElementById("memoryView");
    if (!view || !view.querySelectorAll) return;
    var rows = view.querySelectorAll(".mem-doc-actions");
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      if (row.querySelector(".wd-w3-mem-toggle")) continue;
      var toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "wd-w3-mem-toggle";
      toggle.textContent = "⋯";
      toggle.setAttribute("aria-expanded", "false");
      toggle.setAttribute("title", "Reset & clear actions");
      toggle.setAttribute("aria-label", "Show reset and clear actions");
      row.appendChild(toggle);
    }
    var dangerBar = document.getElementById("memoryResetAllBar");
    if (dangerBar && !dangerBar.querySelector(".wd-w3-danger-toggle")) {
      var dangerToggle = document.createElement("button");
      dangerToggle.type = "button";
      dangerToggle.className = "wd-w3-danger-toggle";
      dangerToggle.textContent = "Danger Zone ⋯";
      dangerToggle.setAttribute("aria-expanded", "false");
      dangerToggle.setAttribute("title", "Bulk reset & clear actions");
      dangerToggle.setAttribute("aria-label", "Show bulk reset and clear actions");
      dangerBar.appendChild(dangerToggle);
    }
    var rulesHead = view.querySelector("#rulesMemCard .hermes-card-head");
    if (rulesHead && !rulesHead.querySelector(".wd-w3-rules-save")) {
      var save = document.createElement("button");
      save.type = "button";
      save.className = "btn-send wd-w3-rules-save";
      save.textContent = "Save & Sync";
      save.style.fontSize = "12px";
      save.style.padding = "4px 10px";
      save.style.marginLeft = "auto";
      save.setAttribute("title", "Sync the RULES.md standing rules ledger to all providers");
      save.setAttribute("aria-label", "Save and sync RULES.md");
      // Delegated: the existing global sync handler stays the single brain.
      save.addEventListener("click", function () {
        var sync = document.getElementById("syncMemoryBtn");
        if (sync && !sync.disabled) sync.click();
      });
      rulesHead.appendChild(save);
    }
  }

  function syncInspectorNaming() {
    if (typeof document === "undefined") return;
    // Only rewrites the known legacy copy; anything else is left alone.
    var label = document.querySelector(".hdr-drawer-label");
    if (label && label.textContent === "Panel") label.textContent = "Inspector";
    var hdrBtn = document.getElementById("hdrDrawerBtn");
    if (hdrBtn && hdrBtn.setAttribute) {
      if (hdrBtn.getAttribute("title") === "Toggle Workspace Panel (Ctrl+J)") {
        hdrBtn.setAttribute("title", "Toggle Inspector (Ctrl+J)");
      }
      if (hdrBtn.getAttribute("aria-label") === "Toggle Workspace Panel") {
        hdrBtn.setAttribute("aria-label", "Toggle Inspector");
      }
    }
    var drawer = document.getElementById("sideDrawer");
    if (drawer && drawer.getAttribute && drawer.getAttribute("aria-label") === "Workspace Panel") {
      drawer.setAttribute("aria-label", "Inspector");
    }
    var tabs = drawer && drawer.querySelector ? drawer.querySelector(".drawer-tabs") : null;
    if (tabs && tabs.getAttribute && tabs.getAttribute("aria-label") === "Workspace Panel Tabs") {
      tabs.setAttribute("aria-label", "Inspector Tabs");
    }
  }

  function syncProjectFooterAria() {
    if (typeof document === "undefined") return;
    var strips = document.querySelectorAll("#projectsView .project-metrics");
    for (var i = 0; i < strips.length; i++) {
      var strip = strips[i];
      var metrics = strip.querySelectorAll(".project-metric");
      var data = [];
      for (var j = 0; j < metrics.length; j++) {
        var span = metrics[j].querySelector("span");
        var strong = metrics[j].querySelector("strong");
        data.push({
          label: span ? span.textContent : "",
          value: strong ? strong.textContent : ""
        });
      }
      var text = formatProjectFooterStrip(data);
      if (!text) continue;
      if (strip.getAttribute("aria-label") !== text) strip.setAttribute("aria-label", text);
      if (strip.getAttribute("role") !== "group") strip.setAttribute("role", "group");
    }
  }

  function runSyncPass() {
    if (_syncing) return;
    _syncing = true;
    try {
      syncSessionRows();
      syncRailSignals();
      syncHearthBar();
      syncInboxCopy();
      syncTasksToolbar();
      syncMemoryCraft();
      syncInspectorNaming();
      syncProjectFooterAria();
    } finally {
      _syncing = false;
    }
  }

  function scheduleSync() {
    if (_rafPending) return;
    _rafPending = true;
    var flush = function () {
      _rafPending = false;
      runSyncPass();
    };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(flush);
    else setTimeout(flush, 16);
  }

  /* -----------------------------------------------------------------------
     Guarded observers + click delegation
     ----------------------------------------------------------------------- */

  function setupGuardedObservers() {
    if (_observersDone || typeof document === "undefined") return;
    _observersDone = true;
    if (typeof MutationObserver !== "function") return;
    var obs = new MutationObserver(function () { scheduleSync(); });
    var targets = [
      [document.getElementById("sessionList"), { childList: true }],
      [document.getElementById("denLeadCard"), { childList: true }],
      [document.getElementById("projectRailList"), { childList: true }],
      [document.getElementById("hearthCard"), { childList: true }],
      [document.getElementById("inboxStageBody"), { childList: true, subtree: true }],
      [document.getElementById("beadsToolbar"), { childList: true }],
      [document.getElementById("memoryView"), { childList: true, subtree: true }]
    ];
    for (var i = 0; i < targets.length; i++) {
      if (targets[i][0]) obs.observe(targets[i][0], targets[i][1]);
    }
    _observers.push(obs);
  }

  function closeToolbarMore(except) {
    if (typeof document === "undefined" || !document.querySelector) return;
    var openMore = document.querySelector(".wd-w3-toolbar-more.wd-w3-open");
    if (!openMore || openMore === except) return;
    openMore.classList.remove("wd-w3-open");
    var btn = openMore.querySelector(".wd-w3-toolbar-more-btn");
    if (btn) btn.setAttribute("aria-expanded", "false");
  }

  function setupClickDelegation() {
    if (_delegationDone || typeof document === "undefined") return;
    _delegationDone = true;
    document.addEventListener("click", function (ev) {
      var t = ev && ev.target;
      if (!t || typeof t.closest !== "function") return;

      var moreBtn = t.closest(".wd-w3-toolbar-more-btn");
      if (moreBtn) {
        var wrap = moreBtn.closest(".wd-w3-toolbar-more");
        if (wrap) {
          var open = wrap.classList.toggle("wd-w3-open");
          moreBtn.setAttribute("aria-expanded", open ? "true" : "false");
        }
        return;
      }

      // Clicking a moved control inside the overflow panel acts and closes.
      if (t.closest(".wd-w3-toolbar-more-panel")) {
        closeToolbarMore(null);
        return;
      }

      var memToggle = t.closest(".wd-w3-mem-toggle, .wd-w3-danger-toggle");
      if (memToggle) {
        var host = memToggle.closest(".mem-doc-actions, #memoryResetAllBar");
        if (host) {
          var memOpen = host.classList.toggle("wd-w3-open");
          memToggle.setAttribute("aria-expanded", memOpen ? "true" : "false");
        }
        closeToolbarMore(null);
        return;
      }

      closeToolbarMore(null);
    });
  }

  function init() {
    if (_initialized || typeof document === "undefined") return;
    _initialized = true;
    runSyncPass();
    setupGuardedObservers();
    setupClickDelegation();
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }

  return {
    // Pure helpers
    normalizeInboxReadCopy: normalizeInboxReadCopy,
    formatProjectFooterStrip: formatProjectFooterStrip,
    computeRailSignalCap: computeRailSignalCap,
    computeTasksToolbarPlan: computeTasksToolbarPlan,
    createWriteGuard: createWriteGuard,
    // Sync / lifecycle (browser)
    runSyncPass: runSyncPass,
    scheduleSync: scheduleSync,
    init: init,
    syncSessionRows: syncSessionRows,
    syncRailSignals: syncRailSignals,
    syncHearthBar: syncHearthBar,
    syncInboxCopy: syncInboxCopy,
    syncTasksToolbar: syncTasksToolbar,
    syncMemoryCraft: syncMemoryCraft,
    syncInspectorNaming: syncInspectorNaming,
    syncProjectFooterAria: syncProjectFooterAria,
    setupGuardedObservers: setupGuardedObservers
  };
});