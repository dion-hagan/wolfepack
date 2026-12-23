/* WolfeDen Team Den "+ New" action menu + Slack-authentic iOS edge-swipe sidebar
 * gestures (wp-m2a.6). Extracted from index.html by the Monolith Freeze
 * (CLAUDE.md §22): index.html keeps the thin menu markup and the boot wiring,
 * this module owns all of the behaviour. Browser-only — never required by the
 * Node test harnesses.
 *
 * window._wolfedenTeamDenBridge is defined later by the inline boot script, so
 * every bridge call is resolved lazily inside a handler, never at load time.
 * Exposes window.WolfeDenTeamDenNewMenu = { setNewActionMenuOpen,
 * isNewActionMenuOpen } so the inline global Escape handler can close the menu
 * before any other Escape target wins.
 */
(function () {
  "use strict";
  if (typeof document === "undefined") return;

  function byId(id) { return document.getElementById(id); }
  function bridge() { return window._wolfedenTeamDenBridge || null; }
  function isMobile() {
    const b = bridge();
    return Boolean(b && typeof b.isMobileLayout === "function" && b.isMobileLayout());
  }
  function collapseSidebarForMobile() {
    if (!isMobile()) return;
    const b = bridge();
    if (b && typeof b.setSidebarCollapsed === "function") b.setSidebarCollapsed(true, false);
  }

  // --- Unified "+ New" dropdown menu ---
  const menuWrap = byId("newActionMenuWrap");
  const menuBtn = byId("newActionMenuBtn");
  const menu = byId("newActionMenu");

  function setNewActionMenuOpen(open) {
    if (!menu || !menuBtn) return;
    const isOpen = Boolean(open);
    if (isOpen) menu.removeAttribute("hidden");
    else menu.setAttribute("hidden", "");
    menuBtn.setAttribute("aria-expanded", String(isOpen));
  }
  function isNewActionMenuOpen() {
    return Boolean(menu && !menu.hasAttribute("hidden"));
  }
  function closeNewMenu() { setNewActionMenuOpen(false); }
  window.WolfeDenTeamDenNewMenu = {
    setNewActionMenuOpen: setNewActionMenuOpen,
    isNewActionMenuOpen: isNewActionMenuOpen,
  };

  if (menuBtn) {
    menuBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      setNewActionMenuOpen(!isNewActionMenuOpen());
    });
  }
  document.addEventListener("click", function (ev) {
    if (!isNewActionMenuOpen()) return;
    if (menuWrap && menuWrap.contains(ev.target)) return;
    closeNewMenu();
  });

  // Tapping "+ New Agent" closes the menu and collapses the mobile drawer; the
  // inline handler registered later in index.html still opens the modal itself.
  const openNewModalBtn = byId("openNewModal");
  if (openNewModalBtn) {
    openNewModalBtn.addEventListener("click", function () {
      closeNewMenu();
      collapseSidebarForMobile();
    });
  }
  const channelBtn = byId("newMenuChannelBtn");
  if (channelBtn) {
    channelBtn.addEventListener("click", function () {
      closeNewMenu();
      collapseSidebarForMobile();
      if (document.documentElement.getAttribute("data-layout") !== "team-den") {
        if (window.WolfeDenLayout && typeof window.WolfeDenLayout.setLayoutMode === "function") {
          try { window.WolfeDenLayout.setLayoutMode("team-den"); } catch (_) {}
        }
        if (window.WolfeDenTeamDenPhase2 && typeof window.WolfeDenTeamDenPhase2.handleLayoutModeChanged === "function") {
          try { window.WolfeDenTeamDenPhase2.handleLayoutModeChanged(document, bridge(), window); } catch (_) {}
        }
      }
      const mount = window.__WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__ || window._wolfedenTeamDenChannelsMount;
      if (mount && typeof mount.newChannel === "function") {
        mount.newChannel();
      }
    });
  }
  const councilBtn = byId("newMenuCouncilBtn");
  if (councilBtn) councilBtn.addEventListener("click", function () {
    closeNewMenu();
    collapseSidebarForMobile();
    const b = bridge();
    if (b && typeof b.openCouncilModal === "function") b.openCouncilModal();
  });

  // Slack-authentic iOS edge swipe gestures (passive-safe, ignores code/inputs).
  (function wireMobileSidebarEdgeSwipe() {
    let swipeStartX = 0;
    let swipeStartY = 0;
    let swipeLastX = 0;
    let swipeLastY = 0;
    let swipeActive = false;
    let swipeWasCollapsed = true;
    let swipeInSidebarOrBackdrop = false;
    const IGNORE_SEL = "pre, code, .table-wrap, input, textarea, select, [contenteditable='true']";

    document.addEventListener("touchstart", function (ev) {
      swipeActive = false;
      if (!isMobile() || !ev.touches || ev.touches.length !== 1) return;
      const target = ev.target;
      if (target && typeof target.closest === "function" && target.closest(IGNORE_SEL)) return;
      const t = ev.touches[0];
      const appRoot = byId("appRoot");
      const appSidebar = byId("appSidebar");
      const sidebarBackdrop = byId("sidebarBackdrop");
      swipeStartX = t.clientX;
      swipeStartY = t.clientY;
      swipeLastX = t.clientX;
      swipeLastY = t.clientY;
      swipeWasCollapsed = Boolean(appRoot && appRoot.classList.contains("sidebar-collapsed"));
      swipeInSidebarOrBackdrop = Boolean(
        (appSidebar && appSidebar.contains(target))
        || (sidebarBackdrop && sidebarBackdrop.contains(target))
      );
      if (swipeWasCollapsed && swipeStartX <= 32) {
        swipeActive = true;
      } else if (!swipeWasCollapsed && swipeInSidebarOrBackdrop) {
        swipeActive = true;
      }
    }, { passive: true });

    document.addEventListener("touchmove", function (ev) {
      if (!swipeActive || !ev.touches || ev.touches.length !== 1) return;
      swipeLastX = ev.touches[0].clientX;
      swipeLastY = ev.touches[0].clientY;
    }, { passive: true });

    document.addEventListener("touchend", function () {
      if (!swipeActive) return;
      swipeActive = false;
      if (!isMobile()) return;
      const b = bridge();
      if (!b || typeof b.setSidebarCollapsed !== "function") return;
      const dx = swipeLastX - swipeStartX;
      const dy = swipeLastY - swipeStartY;
      if (Math.abs(dx) <= Math.abs(dy) * 1.4) return;
      if (swipeWasCollapsed && swipeStartX <= 32 && dx >= 48) {
        b.setSidebarCollapsed(false, false);
      } else if (!swipeWasCollapsed && swipeInSidebarOrBackdrop && dx <= -48) {
        b.setSidebarCollapsed(true, false);
      }
    }, { passive: true });
  })();
})();