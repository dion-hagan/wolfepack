/* ==========================================================================
   responsive-shell.js — Unified responsive shell helpers (wp-06a.25)
   ==========================================================================
   Companion to css/responsive-shell.css. Builds the safe-area five-tab
   bottom bar and the project-rail drawer backdrop, and keeps the compact
   composer's controls bottom sheet in sync across breakpoint changes.

   Design constraints honoured here:
   - No DOM IDs are moved or renamed. The rail drawer re-styles the existing
     #projectRail in place; the bottom bar and backdrop are the only new
     elements (#mobileBottomBar, #railDrawerBackdrop).
   - Page navigation reuses the shell's own wiring: bottom-bar page tabs
     dispatch a click on the matching #navTabs .nav-tab button so switchView,
     the hash route, aria state and the keepMobileSidebar logic all stay
     untouched (inline shell JS in index.html is not modified).
   - The composer sheet reuses the existing #composerOptsToggle ->
     .composer-wrap.controls-open toggle (width-agnostic inline JS,
     untouched). The inline resize handler strips .controls-open above
     640px; a MutationObserver + next-frame shim in this module re-applies
     it when the removal came from a resize inside the portrait band (phone
     rotation 390 -> 844), so the sheet survives 640px crossings. Nothing
     here assumes listener registration order against the inline shell.
   - Rail drawer and sidebar drawer are mutually exclusive (via
     window._wolfedenTeamDenBridge when present).
   - Pure, defensive, zero fetches, zero live-state mutation. Every DOM
     lookup is guarded; the module no-ops when the shell markup is absent.
   - UMD-ish tail so tests can require() the pure helpers in Node.
   ========================================================================== */
(function () {
  "use strict";

  var root = typeof window !== "undefined" ? window
    : (typeof globalThis !== "undefined" ? globalThis : {});

  /* Unified breakpoint: Phone (<=767) + iPad Portrait (768-1024) share the
     drawer/bottom-bar/sheet shell; iPad Landscape (1025-1239) and Desktop
     (>=1240) keep the static three-column layout. */
  var PORTRAIT_MAX_WIDTH = 1024;

  /* Five-tab composition (design call within the approved wp-06a.25 scope:
     the Bead mandates a "five-tab bottom bar" but does not enumerate tabs;
     Threads/Inbox/Command/Settings mirror the sidebar #navTabs pages and
     Projects opens the rail drawer, matching the rail's primary action). */
  var BOTTOM_BAR_PAGES = [
    { id: "threads", label: "Threads" },
    { id: "inbox", label: "Inbox" },
    { id: "command", label: "Command" },
    { id: "projects", label: "Projects", railToggle: true },
    { id: "settings", label: "Settings" }
  ];

  function isPortraitWidth(width) {
    return typeof width === "number" && width <= PORTRAIT_MAX_WIDTH;
  }

  /* ---- iOS keyboard / visualViewport + PWA capability helpers (brg_3abff486f0) ---- */

  var KEYBOARD_THRESHOLD_PX = 120;

  function computeKeyboardOffset(innerHeight, visualViewport) {
    if (typeof innerHeight !== "number" || !visualViewport) return 0;
    var vh = typeof visualViewport.height === "number" ? visualViewport.height : innerHeight;
    var vt = typeof visualViewport.offsetTop === "number" ? visualViewport.offsetTop : 0;
    var delta = Math.round(innerHeight - vh - vt);
    return delta >= KEYBOARD_THRESHOLD_PX ? delta : 0;
  }

  function detectPwaCapabilities(w, nav) {
    var scope = w || null;
    var n = nav || (scope && scope.navigator) || null;
    var secureContext = !!(scope && scope.isSecureContext);
    var isTop = true;
    try {
      if (scope && scope.self && scope.top) isTop = scope.self === scope.top;
    } catch (_) {
      isTop = false;
    }
    var serviceWorker = !!(n && "serviceWorker" in n);
    var pushManager = !!(scope && "PushManager" in scope);
    var notifications = !!(scope && "Notification" in scope);
    var ua = n && typeof n.userAgent === "string" ? n.userAgent : "";
    var platform = n && typeof n.platform === "string" ? n.platform : "";
    var maxTouchPoints = n && typeof n.maxTouchPoints === "number" ? n.maxTouchPoints : 0;
    var ios = /iPhone|iPad|iPod/i.test(ua) || (platform === "MacIntel" && maxTouchPoints > 1);
    var standalone = false;
    try {
      if (n && n.standalone === true) standalone = true;
      else if (scope && typeof scope.matchMedia === "function") {
        var mq = scope.matchMedia("(display-mode: standalone)");
        standalone = !!(mq && mq.matches);
      }
    } catch (_) {
      standalone = false;
    }
    var swEligible = secureContext && serviceWorker && isTop;
    var webPushSupported = secureContext && serviceWorker && pushManager && notifications && (!ios || standalone);
    var reason = "ready";
    if (!secureContext) reason = "insecure_context";
    else if (ios && !standalone) reason = "ios_install_required";
    else if (!serviceWorker || !pushManager || !notifications) reason = "unsupported";
    return {
      secureContext: secureContext,
      serviceWorker: serviceWorker,
      pushManager: pushManager,
      notifications: notifications,
      standalone: standalone,
      ios: ios,
      swEligible: swEligible,
      webPushSupported: webPushSupported,
      insecureLanFallback: !secureContext,
      reason: reason
    };
  }

  function registerServiceWorkerIfEligible(w, nav) {
    var caps = detectPwaCapabilities(w, nav);
    var n = nav || (w && w.navigator) || null;
    if (!caps.swEligible || !n || !n.serviceWorker || typeof n.serviceWorker.register !== "function") {
      return Promise.resolve({
        ok: false,
        registered: false,
        reason: caps.secureContext ? "unsupported" : "insecure_context",
        capabilities: caps
      });
    }
    try {
      return Promise.resolve(n.serviceWorker.register("/sw.js")).then(
        function () {
          return { ok: true, registered: true, reason: "registered", capabilities: caps };
        },
        function () {
          return { ok: false, registered: false, reason: "register_failed", capabilities: caps };
        }
      );
    } catch (_) {
      return Promise.resolve({ ok: false, registered: false, reason: "register_failed", capabilities: caps });
    }
  }

  function requestPushOptIn(w, nav) {
    var caps = detectPwaCapabilities(w, nav);
    if (!caps.webPushSupported) {
      return Promise.resolve({
        ok: false,
        permission: (w && w.Notification && w.Notification.permission) || "unsupported",
        reason: caps.reason,
        capabilities: caps
      });
    }
    if (!w || !w.Notification || typeof w.Notification.requestPermission !== "function") {
      return Promise.resolve({
        ok: false,
        permission: "unsupported",
        reason: "unsupported",
        capabilities: caps
      });
    }
    try {
      return Promise.resolve(w.Notification.requestPermission()).then(
        function (perm) {
          var granted = perm === "granted";
          return {
            ok: granted,
            permission: perm || "default",
            reason: granted ? "granted" : "permission_" + (perm || "default"),
            capabilities: caps
          };
        },
        function () {
          return { ok: false, permission: "denied", reason: "permission_error", capabilities: caps };
        }
      );
    } catch (_) {
      return Promise.resolve({ ok: false, permission: "denied", reason: "permission_error", capabilities: caps });
    }
  }

  /* ---- module state (populated by init) ---- */
  var win = null;
  var doc = null;
  var initialised = false;
  var els = {
    appRoot: null,
    navTabs: null,
    rail: null,
    composerWrap: null,
    optsToggle: null,
    bar: null,
    backdrop: null
  };
  var railOpen = false;
  /* Sheet-open tracking is order-independent: a MutationObserver on
     .composer-wrap records when .controls-open is removed (the inline
     resize handler strips it above 640px); the resize shim re-applies it
     on the next frame when the removal came from that resize burst. */
  var sheetRemovedAt = 0;
  var SHEET_REMOVAL_WINDOW_MS = 250;

  /* ---- PWA bootstrap state (wired by init; reviewer brg_a1bd85494e: no dead
     helper exports). pwaCaps caches the startup capability snapshot; pwaSwState
     records the last service-worker registration outcome. ----
     init() runs the capability gate once so the published "fails closed"
     behaviour (iOS addendum brg_3abff486f0, FAQ, /guide) is live code. The
     generated worker (routes_static._SERVICE_WORKER_JS) is a no-cache
     pass-through — install skipWaiting, activate clients.claim, empty fetch
     handler — so registering it in an eligible secure context is inert by
     construction; it only makes the app installable. Push is NEVER requested
     automatically: requestPushOptIn stays an explicit opt-in API for a future
     notification-settings control. */
  var pwaCaps = null;
  var pwaSwState = null;

  function getPwaCapabilities() {
    if (!pwaCaps) pwaCaps = detectPwaCapabilities(win, null);
    return pwaCaps;
  }

  function getPwaSwState() {
    return pwaSwState;
  }

  function bootstrapPwa() {
    pwaCaps = detectPwaCapabilities(win, null);
    if (pwaCaps.swEligible) {
      registerServiceWorkerIfEligible(win, null).then(function (res) {
        pwaSwState = res;
      });
    } else {
      /* Fail closed: insecure context, non-top frame or missing SW API —
         record why, register nothing, prompt for nothing. */
      pwaSwState = {
        ok: false,
        registered: false,
        reason: pwaCaps.reason,
        capabilities: pwaCaps
      };
    }
    return pwaCaps;
  }

  function bridge() {
    return win && win._wolfedenTeamDenBridge ? win._wolfedenTeamDenBridge : null;
  }

  function sidebarIsCollapsed() {
    var b = bridge();
    if (b && typeof b.isSidebarCollapsed === "function") {
      try { return !!b.isSidebarCollapsed(); } catch (_) { /* fall through */ }
    }
    return !!(els.appRoot && els.appRoot.classList.contains("sidebar-collapsed"));
  }

  function closeSidebarDrawer() {
    var b = bridge();
    if (b && typeof b.setSidebarCollapsed === "function") {
      try { b.setSidebarCollapsed(true, false); } catch (_) { /* best effort */ }
    }
    if (doc && doc.body && doc.body.classList) doc.body.classList.remove("mobile-sidebar-open");
  }

  function closeSheet() {
    if (!els.composerWrap) return;
    els.composerWrap.classList.remove("controls-open");
    if (els.optsToggle) els.optsToggle.setAttribute("aria-expanded", "false");
  }

  /* ---- bottom bar ---- */

  function syncBottomBarActive() {
    if (!els.bar) return;
    var page = null;
    if (railOpen) {
      page = "projects";
    } else if (els.navTabs) {
      var active = els.navTabs.querySelector(".nav-tab.active");
      if (active) page = active.getAttribute("data-page") || active.getAttribute("data-view") || null;
    }
    var tabs = els.bar.querySelectorAll(".mobile-bottom-tab");
    for (var i = 0; i < tabs.length; i++) {
      var tab = tabs[i];
      var id = tab.getAttribute("data-bottom-page");
      var isActive = id === page;
      if (isActive) {
        tab.classList.add("active");
        tab.setAttribute("aria-current", "page");
      } else {
        tab.classList.remove("active");
        tab.removeAttribute("aria-current");
      }
      if (tab.hasAttribute("data-rail-toggle")) {
        tab.setAttribute("aria-expanded", railOpen ? "true" : "false");
      }
    }
  }

  function buildBottomBar() {
    if (!doc || !doc.body || !doc.createElement) return null;
    if (doc.getElementById("mobileBottomBar")) return doc.getElementById("mobileBottomBar");
    var bar = doc.createElement("nav");
    bar.id = "mobileBottomBar";
    bar.className = "mobile-bottom-bar";
    bar.setAttribute("aria-label", "Primary mobile navigation");
    for (var i = 0; i < BOTTOM_BAR_PAGES.length; i++) {
      var page = BOTTOM_BAR_PAGES[i];
      var btn = doc.createElement("button");
      btn.type = "button";
      btn.className = "mobile-bottom-tab";
      btn.setAttribute("data-bottom-page", page.id);
      btn.setAttribute("aria-label", page.label);
      if (page.railToggle) {
        btn.setAttribute("data-rail-toggle", "1");
        btn.setAttribute("aria-expanded", "false");
        btn.setAttribute("aria-controls", "projectRail");
      }
      btn.textContent = page.label;
      bar.appendChild(btn);
    }
    bar.addEventListener("click", onBarClick);
    doc.body.appendChild(bar);
    return bar;
  }

  function buildRailBackdrop() {
    if (!doc || !doc.body || !doc.createElement) return null;
    if (doc.getElementById("railDrawerBackdrop")) return doc.getElementById("railDrawerBackdrop");
    var backdrop = doc.createElement("div");
    backdrop.id = "railDrawerBackdrop";
    backdrop.className = "rail-drawer-backdrop";
    backdrop.addEventListener("click", function () { closeRailDrawer(); });
    doc.body.appendChild(backdrop);
    return backdrop;
  }

  function onBarClick(ev) {
    var target = ev && ev.target;
    var tab = target && target.closest ? target.closest(".mobile-bottom-tab") : null;
    if (!tab || !els.bar || !els.bar.contains(tab)) return;
    if (tab.hasAttribute("data-rail-toggle")) {
      toggleRailDrawer();
      return;
    }
    navigatePage(tab.getAttribute("data-bottom-page"));
  }

  /* ---- navigation ---- */

  function navigatePage(id) {
    if (!id) return false;
    if (railOpen) closeRailDrawer();
    closeSheet();
    if (els.navTabs) {
      var navTab = els.navTabs.querySelector('.nav-tab[data-page="' + id + '"]');
      if (navTab && typeof navTab.click === "function") {
        navTab.click();
        return true;
      }
    }
    var b = bridge();
    if (b && typeof b.switchView === "function") {
      try { b.switchView(id); return true; } catch (_) { /* best effort */ }
    }
    return false;
  }

  /* ---- project rail drawer ---- */

  function openRailDrawer() {
    if (!els.appRoot || !win) return false;
    if (!isPortraitWidth(win.innerWidth)) return false;
    if (railOpen) return true;
    railOpen = true;
    els.appRoot.classList.add("rail-drawer-open");
    if (els.backdrop) els.backdrop.classList.add("open");
    closeSheet();
    if (!sidebarIsCollapsed()) closeSidebarDrawer();
    syncBottomBarActive();
    return true;
  }

  function closeRailDrawer() {
    if (!els.appRoot) return;
    railOpen = false;
    els.appRoot.classList.remove("rail-drawer-open");
    if (els.backdrop) els.backdrop.classList.remove("open");
    syncBottomBarActive();
  }

  function toggleRailDrawer() {
    if (railOpen) closeRailDrawer();
    else openRailDrawer();
  }

  /* ---- composer sheet sync ---- */

  function watchSheetClass() {
    if (!win || !win.MutationObserver || !els.composerWrap) return;
    var mo = new win.MutationObserver(function (muts) {
      for (var i = 0; i < muts.length; i++) {
        var oldClass = muts[i].oldValue || "";
        var nowClass = els.composerWrap.className || "";
        if (oldClass.indexOf("controls-open") !== -1 && nowClass.indexOf("controls-open") === -1) {
          sheetRemovedAt = Date.now();
        }
      }
    });
    mo.observe(els.composerWrap, { attributes: true, attributeFilter: ["class"], attributeOldValue: true });
  }

  function onResize() {
    if (!win || !els.composerWrap) return;
    var width = win.innerWidth;
    if (!isPortraitWidth(width) || width <= 640) return;
    /* The inline resize handler strips .controls-open whenever
       innerWidth > 640, but inside the portrait band the sheet must survive
       that crossing (phone rotation, window resize). The re-apply runs on
       the next animation frame — after every resize listener and the
       MutationObserver microtask have run — and only while the removal is
       recent, so a user-closed sheet is never resurrected. */
    var reapply = function () {
      if (!win || !els.composerWrap) return;
      if (!isPortraitWidth(win.innerWidth)) return;
      if (Date.now() - sheetRemovedAt > SHEET_REMOVAL_WINDOW_MS) return;
      if (!els.composerWrap.classList.contains("controls-open")) {
        els.composerWrap.classList.add("controls-open");
        if (els.optsToggle) els.optsToggle.setAttribute("aria-expanded", "true");
      }
    };
    if (win.requestAnimationFrame) win.requestAnimationFrame(reapply);
    else setTimeout(reapply, 0);
  }

  /* ---- mutual exclusion watchers ---- */

  function watchBand() {
    if (!win || !win.matchMedia) return;
    var mq = win.matchMedia("(max-width: " + PORTRAIT_MAX_WIDTH + "px)");
    var onChange = function () {
      if (!mq.matches) closeRailDrawer();
    };
    if (typeof mq.addEventListener === "function") mq.addEventListener("change", onChange);
    else if (typeof mq.addListener === "function") mq.addListener(onChange);
  }

  function watchSidebar() {
    if (!win || !win.MutationObserver || !els.appRoot) return;
    var mo = new win.MutationObserver(function (muts) {
      if (!railOpen || !els.appRoot) return;
      for (var i = 0; i < muts.length; i++) {
        var oldClass = muts[i].oldValue || "";
        var nowClass = els.appRoot.className || "";
        /* sidebar-collapsed was removed => the sidebar drawer just opened
           while the rail drawer is open => close the rail. */
        if (oldClass.indexOf("sidebar-collapsed") !== -1 && nowClass.indexOf("sidebar-collapsed") === -1) {
          closeRailDrawer();
          return;
        }
      }
    });
    mo.observe(els.appRoot, { attributes: true, attributeFilter: ["class"] });
  }

  function watchNavTabs() {
    if (!win || !win.MutationObserver || !els.navTabs) return;
    var scheduled = false;
    var mo = new win.MutationObserver(function () {
      if (scheduled) return;
      scheduled = true;
      var run = function () { scheduled = false; syncBottomBarActive(); };
      if (win.requestAnimationFrame) win.requestAnimationFrame(run);
      else setTimeout(run, 0);
    });
    mo.observe(els.navTabs, { subtree: true, attributes: true, attributeFilter: ["class"] });
  }

  function watchVisualViewport() {
    if (!win || !doc || !win.visualViewport || typeof win.visualViewport.addEventListener !== "function") return;
    var vv = win.visualViewport;
    var sync = function () {
      var offset = computeKeyboardOffset(win.innerHeight, vv);
      if (doc.documentElement && doc.documentElement.style && typeof doc.documentElement.style.setProperty === "function") {
        doc.documentElement.style.setProperty("--wp-kb-offset", offset + "px");
      }
      if (doc.body && doc.body.classList) {
        doc.body.classList.toggle("wp-kb-open", offset > 0);
      }
    };
    vv.addEventListener("resize", sync);
    vv.addEventListener("scroll", sync);
    sync();
  }

  /* ---- Escape ---- */

  var OVERLAY_OPEN_SELECTOR =
    ".modal-backdrop.open, .composer-ac-popover.open, .hdr-more-menu.open, " +
    ".hdr-telemetry-popover.open, .composer-attach-popover.open, .composer-cwd-popover.open, " +
    ".row-menu.open, .quick-add-dir-bar.open, .proj-drawer.open, .fleet-whatif-drawer.open, " +
    "[role='menu'].open, [role='listbox'].open, [role='dialog'].open";

  function onKeydown(ev) {
    if (!ev || ev.key !== "Escape" || !doc) return;
    /* Modals and popovers own Escape while they are open (same overlay list
       the inline shell uses); never steal it from them. */
    if (doc.querySelector && doc.querySelector(OVERLAY_OPEN_SELECTOR)) return;
    if (railOpen) { closeRailDrawer(); return; }
    if (els.composerWrap && els.composerWrap.classList.contains("controls-open")) closeSheet();
  }

  /* ---- init ---- */

  function init(w, d) {
    if (initialised) return;
    if (!w || !d || typeof d.getElementById !== "function") return;
    win = w;
    doc = d;
    els.appRoot = d.getElementById("appRoot");
    els.navTabs = d.getElementById("navTabs");
    els.rail = d.getElementById("projectRail");
    els.composerWrap = d.querySelector ? d.querySelector(".composer-wrap") : null;
    els.optsToggle = d.getElementById("composerOptsToggle");
    if (!els.appRoot || !els.rail) return; /* shell markup missing — no-op */
    initialised = true;
    els.bar = buildBottomBar();
    els.backdrop = buildRailBackdrop();
    syncBottomBarActive();
    watchSheetClass();
    watchBand();
    watchSidebar();
    watchNavTabs();
    watchVisualViewport();
    /* PWA capability gate: run once at startup (see bootstrapPwa above).
       Inert no-cache worker in an eligible secure context; nothing registered
       or prompted anywhere else. */
    bootstrapPwa();
    if (typeof w.addEventListener === "function") {
      w.addEventListener("resize", onResize);
      /* Capture phase: this runs before the inline shell's own document
         keydown handlers, so the overlay guard below sees modal/popover
         state before they start closing and never steals their Escape. */
      d.addEventListener("keydown", onKeydown, true);
    }
  }

  var api = {
    PORTRAIT_MAX_WIDTH: PORTRAIT_MAX_WIDTH,
    KEYBOARD_THRESHOLD_PX: KEYBOARD_THRESHOLD_PX,
    BOTTOM_BAR_PAGES: BOTTOM_BAR_PAGES,
    isPortraitWidth: isPortraitWidth,
    computeKeyboardOffset: computeKeyboardOffset,
    detectPwaCapabilities: detectPwaCapabilities,
    registerServiceWorkerIfEligible: registerServiceWorkerIfEligible,
    requestPushOptIn: requestPushOptIn,
    bootstrapPwa: bootstrapPwa,
    getPwaCapabilities: getPwaCapabilities,
    getPwaSwState: getPwaSwState,
    init: init,
    openRailDrawer: openRailDrawer,
    closeRailDrawer: closeRailDrawer,
    toggleRailDrawer: toggleRailDrawer,
    isRailDrawerOpen: function () { return railOpen; },
    closeSheet: closeSheet,
    navigatePage: navigatePage,
    syncBottomBarActive: syncBottomBarActive
  };

  if (typeof module !== "undefined" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  root.WolfeDenResponsiveShell = api;

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () { init(root, document); });
    } else {
      init(root, document);
    }
  }
})();