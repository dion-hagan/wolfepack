/* Responsive Mobile Companion Shell logic (wp-kzl.8, M3-C).
 * Strictly createElement + textContent (no raw HTML injection sinks).
 * Supports:
 * - 5-tab iPhone bottom bar (<=767px) & iPad split-view (>=768px)
 * - Keyboard shortcuts: 1-5 tab switch, r refresh, / focus search, Escape close modal
 * - SSE Last-Event-ID reconnect with jittered exponential backoff (1s..30s cap),
 *   pausing while document.visibilityState === "hidden"
 * - Read-only offline cache with mandatory stale-age banner
 * - Tier-2 outbox FIFO replay with X-Idempotency-Key (Tier-3 synchronously forbidden)
 * - Contract version pinning banner via GET /api/mobile/contract
 * - Default-off opt-in notification preferences UI (Settings tab)
 * - Dark & Light theme toggle
 */
(function () {
  "use strict";

  var CLIENT_CONTRACT_VERSION = "1.0.0";
  var TABS = ["threads", "inbox", "approvals", "tasks", "settings"];
  var BACKOFF_STEPS_MS = [1000, 2000, 4000, 8000, 15000, 30000];
  var CACHE_KEY = "wolfeden_mobile_cache_v1";
  var OUTBOX_KEY = "wolfeden_mobile_outbox_v1";
  var LAST_EVENT_KEY = "wolfeden_mobile_last_event_id";
  var THEME_KEY = "wolfeden_theme";

  var DEFAULT_NOTIFICATION_PREFS = {
    enabled: false,
    incidents_p0: false,
    approvals_tier2: false,
    milestone_ships: false,
    quiet_hours_respect: true,
  };

  var TIER3_PREFIXES = [
    "/api/fleet/apply",
    "/api/fleet/policy",
    "/api/den-lead",
    "/api/server/restart",
    "/api/profiles",
    "/api/settings",
    "/api/secrets",
    "/api/lan-hub",
    "/api/mobile/pair/challenge",
    "/api/mobile/devices",
    "/api/janitor",
    "/api/billing",
    "/api/config",
    "/api/permissions",
  ];

  var state = {
    activeTab: "threads",
    selectedId: null,
    search: "",
    offline: false,
    cachedAt: null,
    lastEventId: readIntStorage(LAST_EVENT_KEY, 0),
    retryAttempt: 0,
    retryTimer: null,
    contractOk: true,
    contractMessage: "",
    notifPrefs: Object.assign({}, DEFAULT_NOTIFICATION_PREFS),
    items: {
      threads: [],
      inbox: [],
      approvals: [],
      tasks: [],
    },
  };

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function readStorage(key) {
    try {
      return window.localStorage ? window.localStorage.getItem(key) : null;
    } catch (e) {
      return null;
    }
  }

  function writeStorage(key, value) {
    try {
      if (window.localStorage) window.localStorage.setItem(key, value);
    } catch (e) {
      /* private mode */
    }
  }

  function readIntStorage(key, fallback) {
    var raw = readStorage(key);
    if (!raw) return fallback;
    var parsed = parseInt(raw, 10);
    return isNaN(parsed) || parsed < 0 ? fallback : parsed;
  }

  function readJsonStorage(key, fallback) {
    var raw = readStorage(key);
    if (!raw) return fallback;
    try {
      var parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : fallback;
    } catch (e) {
      return fallback;
    }
  }

  function writeJsonStorage(key, value) {
    try {
      writeStorage(key, JSON.stringify(value));
    } catch (e) {
      /* quota exceeded */
    }
  }

  function compareSemver(a, b) {
    var pa = String(a || "0.0.0").split(".").map(function (n) { return parseInt(n, 10) || 0; });
    var pb = String(b || "0.0.0").split(".").map(function (n) { return parseInt(n, 10) || 0; });
    for (var i = 0; i < 3; i += 1) {
      var diff = (pa[i] || 0) - (pb[i] || 0);
      if (diff !== 0) return diff < 0 ? -1 : 1;
    }
    return 0;
  }

  function isTier3Action(method, path) {
    var m = String(method || "").trim().toUpperCase();
    if (m === "DELETE") return true;
    var raw = String(path || "").trim();
    if (!raw || raw.charAt(0) !== "/") return true;
    var low = raw.toLowerCase();
    if (
      raw.indexOf("..") !== -1 ||
      raw.indexOf("\\") !== -1 ||
      low.indexOf("%2e") !== -1 ||
      low.indexOf("%2f") !== -1 ||
      low.indexOf("%5c") !== -1
    ) {
      return true;
    }
    var normalized = low.length > 1 ? low.replace(/\/+$/, "") : low;
    for (var i = 0; i < TIER3_PREFIXES.length; i += 1) {
      var pref = TIER3_PREFIXES[i];
      if (normalized === pref || normalized.indexOf(pref + "/") === 0) return true;
    }
    if (/^\/api\/projects\/[^/]+\/failover(?:\/|$)/.test(normalized)) return true;
    return false;
  }

  function loadOutbox() {
    var data = readJsonStorage(OUTBOX_KEY, []);
    return Array.isArray(data) ? data : [];
  }

  function saveOutbox(items) {
    writeJsonStorage(OUTBOX_KEY, Array.isArray(items) ? items : []);
  }

  function queueTier2Action(entry) {
    if (!entry || typeof entry !== "object") {
      throw new Error("invalid_outbox_entry");
    }
    var method = String(entry.method || "POST").trim().toUpperCase();
    var path = String(entry.path || "").trim();
    if (isTier3Action(method, path)) {
      throw new Error("mobile_tier3_forbidden");
    }
    var key = String(entry.idempotency_key || "").trim();
    if (!key) {
      key = "idem_" + String(Date.now()) + "_" + String(Math.floor(Math.random() * 1000000));
    }
    var outbox = loadOutbox();
    for (var i = 0; i < outbox.length; i += 1) {
      if (outbox[i] && outbox[i].idempotency_key === key) {
        return outbox[i];
      }
    }
    var record = {
      idempotency_key: key,
      method: method,
      path: path,
      body: entry.body && typeof entry.body === "object" ? entry.body : {},
      queued_at: Date.now(),
    };
    outbox.push(record);
    saveOutbox(outbox);
    return record;
  }

  function replayOutbox() {
    var outbox = loadOutbox();
    if (!outbox.length || typeof window.fetch !== "function") {
      return Promise.resolve({ replayed: 0, remaining: outbox.length });
    }
    var remaining = [];
    var replayed = 0;
    var chain = Promise.resolve();
    outbox.forEach(function (item) {
      chain = chain.then(function () {
        if (!item || isTier3Action(item.method, item.path)) {
          return;
        }
        return window.fetch(item.path, {
          method: item.method || "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Idempotency-Key": item.idempotency_key,
          },
          body: JSON.stringify(item.body || {}),
        }).then(function (resp) {
          if (resp && (resp.ok || (resp.status >= 400 && resp.status < 500))) {
            replayed += 1;
          } else {
            remaining.push(item);
          }
        }, function () {
          remaining.push(item);
        });
      });
    });
    return chain.then(function () {
      saveOutbox(remaining);
      return { replayed: replayed, remaining: remaining.length };
    });
  }

  function computeBackoffDelay(attempt, jitterFn) {
    var idx = Math.max(0, Math.min(attempt, BACKOFF_STEPS_MS.length - 1));
    var base = BACKOFF_STEPS_MS[idx];
    var rnd = typeof jitterFn === "function" ? jitterFn() : Math.random();
    var factor = 0.8 + (rnd * 0.4);
    return Math.round(base * factor);
  }

  function formatAge(cachedAtMs) {
    if (!cachedAtMs) return "0m";
    var diffMin = Math.max(0, Math.floor((Date.now() - cachedAtMs) / 60000));
    if (diffMin < 60) return String(diffMin) + "m";
    var hrs = Math.floor(diffMin / 60);
    return String(hrs) + "h";
  }

  function updateStaleBanner() {
    var banner = document.getElementById("mcStaleBanner");
    var text = document.getElementById("mcStaleBannerText");
    var conn = document.getElementById("mcConnStatus");
    if (!banner || !text) return;
    if (state.offline) {
      banner.hidden = false;
      text.textContent = "Offline · Showing cached data from " + formatAge(state.cachedAt) + " ago · Read-only";
      if (conn) {
        conn.textContent = "Offline";
        conn.classList.remove("is-live");
        conn.classList.add("is-offline");
      }
    } else {
      banner.hidden = true;
      if (conn) {
        conn.textContent = "Live";
        conn.classList.remove("is-offline");
        conn.classList.add("is-live");
      }
    }
  }

  function updateContractBanner() {
    var banner = document.getElementById("mcContractBanner");
    var text = document.getElementById("mcContractBannerText");
    if (!banner || !text) return;
    if (!state.contractOk) {
      banner.hidden = false;
      text.textContent = state.contractMessage || "Update required to connect to this WolfeDen server.";
    } else {
      banner.hidden = true;
    }
  }

  function saveSnapshotToCache() {
    var ts = Date.now();
    state.cachedAt = ts;
    writeJsonStorage(CACHE_KEY, {
      cached_at: ts,
      items: state.items,
    });
  }

  function loadSnapshotFromCache() {
    var cached = readJsonStorage(CACHE_KEY, null);
    if (!cached || typeof cached !== "object") return false;
    if (cached.items && typeof cached.items === "object") {
      state.items = Object.assign({ threads: [], inbox: [], approvals: [], tasks: [] }, cached.items);
    }
    if (typeof cached.cached_at === "number") {
      state.cachedAt = cached.cached_at;
    }
    return true;
  }

  function setOfflineState(isOffline, cachedAtMs) {
    state.offline = Boolean(isOffline);
    if (typeof cachedAtMs === "number") {
      state.cachedAt = cachedAtMs;
    } else if (state.offline && !state.cachedAt) {
      state.cachedAt = Date.now();
    }
    updateStaleBanner();
  }

  function setTheme(theme) {
    var next = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    if (next === "light") {
      document.documentElement.classList.add("theme-light");
    } else {
      document.documentElement.classList.remove("theme-light");
    }
    writeStorage(THEME_KEY, next);
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute("content", next === "light" ? "#f8f5ef" : "#0b0a09");
    }
    return next;
  }

  function toggleTheme() {
    var current = document.documentElement.getAttribute("data-theme") || "light";
    return setTheme(current === "light" ? "dark" : "light");
  }

  function openModal(title, body) {
    var backdrop = document.getElementById("mcModalBackdrop");
    var titleEl = document.getElementById("mcModalTitle");
    var bodyEl = document.getElementById("mcModalBody");
    if (!backdrop || !titleEl || !bodyEl) return;
    titleEl.textContent = String(title || "Notice");
    bodyEl.textContent = String(body || "");
    backdrop.hidden = false;
  }

  function closeModal() {
    var backdrop = document.getElementById("mcModalBackdrop");
    if (backdrop) backdrop.hidden = true;
  }

  function filteredItems(tab) {
    var list = state.items[tab] || [];
    var q = String(state.search || "").trim().toLowerCase();
    if (!q) return list;
    return list.filter(function (item) {
      var hay = (String(item.title || "") + " " + String(item.summary || "")).toLowerCase();
      return hay.indexOf(q) !== -1;
    });
  }

  function renderSettingsPane(listPane, detailPane) {
    clearNode(listPane);
    clearNode(detailPane);

    var head = el("div", "mc-section-head");
    head.appendChild(el("h2", "mc-section-title", "Notification Preferences"));
    head.appendChild(el("span", "mc-badge", "Default off"));
    listPane.appendChild(head);

    var prefDefs = [
      { key: "enabled", title: "Enable mobile notifications", desc: "Opt-in master switch (off by default)." },
      { key: "incidents_p0", title: "P0 incidents", desc: "Immediate alerts for critical incidents." },
      { key: "approvals_tier2", title: "Tier-2 approval requests", desc: "Notify when an approval waits for review." },
      { key: "milestone_ships", title: "Milestone ships", desc: "Low-noise summary when milestones land." },
      { key: "quiet_hours_respect", title: "Respect quiet hours", desc: "Suppress non-critical alerts during quiet hours." },
    ];

    var prefList = el("div", "mc-pref-list");
    prefDefs.forEach(function (def) {
      var row = el("label", "mc-pref-row");
      var textWrap = el("div", "mc-pref-label");
      textWrap.appendChild(el("span", "mc-pref-title", def.title));
      textWrap.appendChild(el("span", "mc-pref-desc", def.desc));

      var toggle = el("input", "mc-pref-toggle");
      toggle.type = "checkbox";
      toggle.setAttribute("data-pref-key", def.key);
      toggle.checked = Boolean(state.notifPrefs[def.key]);
      toggle.addEventListener("change", function () {
        var patch = {};
        patch[def.key] = Boolean(toggle.checked);
        state.notifPrefs[def.key] = Boolean(toggle.checked);
        if (typeof window.fetch === "function") {
          window.fetch("/api/mobile/notifications/prefs", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(patch),
          }).catch(function () {
            /* keep local UI state; offline banner will indicate status */
          });
        }
      });

      row.appendChild(textWrap);
      row.appendChild(toggle);
      prefList.appendChild(row);
    });
    listPane.appendChild(prefList);

    var detailCard = el("div", "mc-detail-card");
    detailCard.appendChild(el("h3", "mc-detail-title", "Companion Shell"));
    detailCard.appendChild(el("p", "mc-detail-meta", "Client contract v" + CLIENT_CONTRACT_VERSION + " · Tier-3 desktop-only"));
    detailCard.appendChild(el("p", "mc-detail-body", "Tier-3 destructive, secret, billing, and fleet policy actions are never queued or executable from mobile."));

    var actionRow = el("div", "mc-action-row");
    var themeBtn = el("button", "mc-btn", "Toggle Dark / Light");
    themeBtn.type = "button";
    themeBtn.addEventListener("click", function () {
      toggleTheme();
    });
    actionRow.appendChild(themeBtn);

    var replayBtn = el("button", "mc-btn", "Replay Outbox (" + String(loadOutbox().length) + ")");
    replayBtn.type = "button";
    replayBtn.addEventListener("click", function () {
      replayOutbox().then(function () { render(); });
    });
    actionRow.appendChild(replayBtn);
    detailCard.appendChild(actionRow);

    var shortcutTitle = el("h4", "mc-section-title", "Keyboard Shortcuts (iPad / Desktop)");
    shortcutTitle.style.marginTop = "16px";
    detailCard.appendChild(shortcutTitle);

    var ul = el("ul", "mc-shortcut-list");
    [
      "1–5: switch tab",
      "r: refresh live data",
      "/: focus search",
      "Esc: close modal",
    ].forEach(function (label) {
      ul.appendChild(el("li", null, label));
    });
    detailCard.appendChild(ul);
    detailPane.appendChild(detailCard);
  }

  function render() {
    var shell = document.getElementById("mcApp");
    var listPane = document.getElementById("mcListPane");
    var detailPane = document.getElementById("mcDetailPane");
    if (!shell || !listPane || !detailPane) return;

    shell.setAttribute("data-active-tab", state.activeTab);
    var tabButtons = document.querySelectorAll(".mc-tab-btn");
    tabButtons.forEach(function (btn) {
      var isActive = btn.getAttribute("data-tab") === state.activeTab;
      btn.classList.toggle("is-active", isActive);
      btn.setAttribute("aria-selected", isActive ? "true" : "false");
    });

    if (state.activeTab === "settings") {
      renderSettingsPane(listPane, detailPane);
      return;
    }

    clearNode(listPane);
    clearNode(detailPane);

    var head = el("div", "mc-section-head");
    var label = state.activeTab.charAt(0).toUpperCase() + state.activeTab.slice(1);
    head.appendChild(el("h2", "mc-section-title", label));
    listPane.appendChild(head);

    var items = filteredItems(state.activeTab);
    if (!items.length) {
      listPane.appendChild(el("div", "mc-empty", "No items in " + label + " yet."));
      var emptyDetail = el("div", "mc-detail-card");
      emptyDetail.appendChild(el("h3", "mc-detail-title", label));
      emptyDetail.appendChild(el("p", "mc-detail-body", "Select an item to inspect details. Read-only cache keeps your last snapshot available offline."));
      detailPane.appendChild(emptyDetail);
      return;
    }

    var selected = items.find(function (it) { return it.id === state.selectedId; }) || items[0];
    state.selectedId = selected.id;

    var cardList = el("div", "mc-card-list");
    items.forEach(function (item) {
      var btn = el("button", "mc-item-card" + (item.id === selected.id ? " is-selected" : ""));
      btn.type = "button";
      btn.appendChild(el("span", "mc-item-title", item.title || item.id));
      if (item.meta) btn.appendChild(el("span", "mc-item-meta", item.meta));
      btn.addEventListener("click", function () {
        state.selectedId = item.id;
        render();
      });
      cardList.appendChild(btn);
    });
    listPane.appendChild(cardList);

    var detail = el("div", "mc-detail-card");
    detail.appendChild(el("h3", "mc-detail-title", selected.title || selected.id));
    if (selected.meta) detail.appendChild(el("p", "mc-detail-meta", selected.meta));
    detail.appendChild(el("p", "mc-detail-body", selected.summary || ""));
    detailPane.appendChild(detail);
  }

  function switchTab(tabId) {
    if (TABS.indexOf(tabId) === -1) return false;
    state.activeTab = tabId;
    state.selectedId = null;
    render();
    return true;
  }

  function checkContract() {
    if (typeof window.fetch !== "function") return Promise.resolve();
    return window.fetch("/api/mobile/contract")
      .then(function (resp) { return resp && resp.ok ? resp.json() : null; })
      .then(function (data) {
        if (!data || !data.min_client_version) return;
        if (compareSemver(CLIENT_CONTRACT_VERSION, data.min_client_version) < 0) {
          state.contractOk = false;
          state.contractMessage = "Update required: client v" + CLIENT_CONTRACT_VERSION + " < minimum v" + String(data.min_client_version);
        } else {
          state.contractOk = true;
          state.contractMessage = "";
        }
        updateContractBanner();
      }, function () {
        /* offline handled separately */
      });
  }

  function fetchNotificationPrefs() {
    if (typeof window.fetch !== "function") return Promise.resolve();
    return window.fetch("/api/mobile/notifications/prefs")
      .then(function (resp) { return resp && resp.ok ? resp.json() : null; })
      .then(function (data) {
        if (data && data.prefs && typeof data.prefs === "object") {
          state.notifPrefs = Object.assign({}, DEFAULT_NOTIFICATION_PREFS, data.prefs);
          if (state.activeTab === "settings") render();
        }
      }, function () {
        /* keep default-off */
      });
  }

  function fetchReplay() {
    if (typeof window.fetch !== "function") return Promise.resolve();
    var url = "/api/mobile/events/replay?last_event_id=" + encodeURIComponent(String(state.lastEventId || 0));
    return window.fetch(url, {
      headers: { "Last-Event-ID": String(state.lastEventId || 0) },
    })
      .then(function (resp) {
        if (!resp || !resp.ok) throw new Error("replay_http_" + String(resp ? resp.status : 0));
        return resp.json();
      })
      .then(function (data) {
        state.retryAttempt = 0;
        setOfflineState(false);
        if (data && data.resync_required) {
          state.lastEventId = Number(data.latest_event_id || 0);
          writeStorage(LAST_EVENT_KEY, String(state.lastEventId));
          saveSnapshotToCache();
          render();
          return;
        }
        if (data && Array.isArray(data.events) && data.events.length) {
          data.events.forEach(function (ev) {
            if (ev && typeof ev.event_id === "number" && ev.event_id > state.lastEventId) {
              state.lastEventId = ev.event_id;
            }
          });
          writeStorage(LAST_EVENT_KEY, String(state.lastEventId));
        }
        saveSnapshotToCache();
        replayOutbox();
      }, function () {
        if (!state.cachedAt) loadSnapshotFromCache();
        setOfflineState(true, state.cachedAt || Date.now());
        scheduleReconnect();
      });
  }

  function clearRetryTimer() {
    if (state.retryTimer !== null) {
      window.clearTimeout(state.retryTimer);
      state.retryTimer = null;
    }
  }

  function scheduleReconnect() {
    clearRetryTimer();
    if (document.visibilityState === "hidden") return;
    var delay = computeBackoffDelay(state.retryAttempt);
    state.retryAttempt = Math.min(state.retryAttempt + 1, BACKOFF_STEPS_MS.length - 1);
    state.retryTimer = window.setTimeout(function () {
      state.retryTimer = null;
      fetchReplay();
    }, delay);
  }

  function refreshAll() {
    checkContract();
    fetchNotificationPrefs();
    return fetchReplay();
  }

  function bindEvents() {
    document.querySelectorAll(".mc-tab-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var tab = btn.getAttribute("data-tab");
        if (tab) switchTab(tab);
      });
    });

    var themeBtn = document.getElementById("mcThemeToggle");
    if (themeBtn) themeBtn.addEventListener("click", toggleTheme);

    var refreshBtn = document.getElementById("mcRefreshBtn");
    if (refreshBtn) refreshBtn.addEventListener("click", refreshAll);

    var searchEl = document.getElementById("mcSearchInput");
    if (searchEl) {
      searchEl.addEventListener("input", function () {
        state.search = searchEl.value || "";
        render();
      });
    }

    var closeBtn = document.getElementById("mcModalClose");
    if (closeBtn) closeBtn.addEventListener("click", closeModal);

    document.addEventListener("keydown", function (ev) {
      var target = ev.target;
      var inField = target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable);
      if (ev.key === "Escape") {
        closeModal();
        return;
      }
      if (inField || ev.metaKey || ev.ctrlKey || ev.altKey) return;
      if (ev.key >= "1" && ev.key <= "5") {
        var idx = parseInt(ev.key, 10) - 1;
        if (TABS[idx]) switchTab(TABS[idx]);
      } else if (ev.key === "r" || ev.key === "R") {
        refreshAll();
      } else if (ev.key === "/") {
        var input = document.getElementById("mcSearchInput");
        if (input) {
          ev.preventDefault();
          input.focus();
        }
      }
    });

    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "hidden") {
        clearRetryTimer();
      } else {
        state.retryAttempt = 0;
        refreshAll();
      }
    });

    window.addEventListener("online", function () {
      state.retryAttempt = 0;
      refreshAll();
    });

    window.addEventListener("offline", function () {
      setOfflineState(true, state.cachedAt || Date.now());
    });
  }

  function init() {
    loadSnapshotFromCache();
    bindEvents();
    updateStaleBanner();
    updateContractBanner();
    render();
    refreshAll();
  }

  window.WolfeDenMobileCompanion = {
    CLIENT_CONTRACT_VERSION: CLIENT_CONTRACT_VERSION,
    TABS: TABS.slice(),
    BACKOFF_STEPS_MS: BACKOFF_STEPS_MS.slice(),
    compareSemver: compareSemver,
    computeBackoffDelay: computeBackoffDelay,
    isTier3Action: isTier3Action,
    queueTier2Action: queueTier2Action,
    loadOutbox: loadOutbox,
    replayOutbox: replayOutbox,
    setOfflineState: setOfflineState,
    setTheme: setTheme,
    toggleTheme: toggleTheme,
    switchTab: switchTab,
    openModal: openModal,
    closeModal: closeModal,
    refreshAll: refreshAll,
    getState: function () { return state; },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
