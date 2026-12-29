/* WolfeDen Sidebar Impeccable Polish (wp-l4a.7 / CEO request brg_c66424e02a)
 * Progressive A11y, keyboard, and image-performance enhancer for the left
 * sidebar and project rail. Zero innerHTML/outerHTML/document.write sinks.
 */
(function () {
  "use strict";

  var SIDEBAR_LABEL = "Threads and pack navigation";
  var RAIL_LABEL = "Projects";
  var SEARCH_LABEL = "Filter threads by agent, task, or model";
  var OBSERVE_ATTR = "data-sb-impeccable-bound";
  var _observer = null;
  var _rafId = null;

  function setMissingAttr(el, attr, value) {
    if (!el || typeof el.getAttribute !== "function") return;
    var cur = el.getAttribute(attr);
    if (!cur || !String(cur).trim()) {
      el.setAttribute(attr, value);
    }
  }

  function enhanceLandmarksAndControls(doc) {
    var sidebar = doc.getElementById("sidebar") || doc.getElementById("appSidebar");
    if (sidebar) {
      setMissingAttr(sidebar, "aria-label", SIDEBAR_LABEL);
    }

    var rail = doc.getElementById("projectRail");
    if (rail) {
      setMissingAttr(rail, "role", "navigation");
      setMissingAttr(rail, "aria-label", RAIL_LABEL);
    }

    var searchInput = doc.getElementById("searchInput");
    if (searchInput) {
      setMissingAttr(searchInput, "aria-label", SEARCH_LABEL);
    }

    var fallbacks = [
      ["tdFiltersResetBtn", "Clear active filters"],
      ["openRecallBtn", "Open cross-session transcript recall"],
      ["openCmdPalette", "Open command palette"],
      ["packViewModeBtn", "Toggle isolated pack threads and all threads"],
      ["archiveFilterBtn", "Toggle archived threads and councils"],
      ["favFilterBtn", "Show favorite threads only"],
      ["threadsInboxPeekStrip", "Open Inbox outputs waiting for review"]
    ];
    for (var i = 0; i < fallbacks.length; i += 1) {
      var el = doc.getElementById(fallbacks[i][0]);
      if (el) setMissingAttr(el, "aria-label", fallbacks[i][1]);
    }
  }

  function syncSectionToggleAria(toggle) {
    if (!toggle) return;
    var section = toggle.closest ? toggle.closest(".td-sidebar-section") : null;
    var isCollapsed = false;
    if (section) {
      isCollapsed =
        section.classList.contains("is-collapsed") ||
        section.classList.contains("collapsed") ||
        section.getAttribute("data-collapsed") === "true";
      var body = section.querySelector(".td-sidebar-section-body, .td-sidebar-section-list");
      if (body && (body.hidden || body.style.display === "none")) {
        isCollapsed = true;
      }
    }
    var explicit = toggle.getAttribute("aria-expanded");
    if (explicit !== "true" && explicit !== "false") {
      toggle.setAttribute("aria-expanded", isCollapsed ? "false" : "true");
    }
  }

  function bindSectionToggle(toggle) {
    if (!toggle) return;
    syncSectionToggleAria(toggle);

    if (toggle.getAttribute(OBSERVE_ATTR) === "1") return;
    toggle.setAttribute(OBSERVE_ATTR, "1");

    var tag = (toggle.tagName || "").toLowerCase();
    if (tag !== "button" && tag !== "a") {
      setMissingAttr(toggle, "role", "button");
      setMissingAttr(toggle, "tabindex", "0");
    }

    toggle.addEventListener("click", function () {
      var cur = toggle.getAttribute("aria-expanded");
      if (cur === "true" || cur === "false") {
        // Defer one microtask so host collapse handler can update DOM first.
        var schedule = typeof window.queueMicrotask === "function"
          ? window.queueMicrotask
          : function (fn) { window.setTimeout(fn, 0); };
        schedule(function () {
          var section = toggle.closest ? toggle.closest(".td-sidebar-section") : null;
          if (!section) return;
          var body = section.querySelector(".td-sidebar-section-body, .td-sidebar-section-list");
          var collapsed =
            section.classList.contains("is-collapsed") ||
            section.classList.contains("collapsed") ||
            section.getAttribute("data-collapsed") === "true" ||
            (body && (body.hidden || body.style.display === "none"));
          toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
        });
      }
    });

    toggle.addEventListener("keydown", function (ev) {
      if (!ev) return;
      var key = ev.key;
      if (key === "Enter" || key === " " || key === "Spacebar") {
        var elTag = (toggle.tagName || "").toLowerCase();
        if (elTag !== "button") {
          ev.preventDefault();
          toggle.click();
        }
      }
    });
  }

  function enhanceAvatarsAndImages(root) {
    if (!root || typeof root.querySelectorAll !== "function") return;

    var imgs = root.querySelectorAll("img.aspfp-img");
    for (var i = 0; i < imgs.length; i += 1) {
      var img = imgs[i];
      if (!img.getAttribute("loading")) img.setAttribute("loading", "lazy");
      if (!img.getAttribute("decoding")) img.setAttribute("decoding", "async");
    }

    var rings = root.querySelectorAll(".td-avatar-wrap .td-presence-ring");
    for (var j = 0; j < rings.length; j += 1) {
      setMissingAttr(rings[j], "aria-hidden", "true");
    }
  }

  function enhanceSidebarTree(doc) {
    var root = doc.getElementById("sidebar") || doc.getElementById("appSidebar") || doc;
    var toggles = root.querySelectorAll(".td-sidebar-section-toggle");
    for (var i = 0; i < toggles.length; i += 1) {
      bindSectionToggle(toggles[i]);
    }
    enhanceAvatarsAndImages(root);
  }

  function apply(doc) {
    var d = doc || (typeof document !== "undefined" ? document : null);
    if (!d) return false;
    enhanceLandmarksAndControls(d);
    enhanceSidebarTree(d);
    return true;
  }

  function scheduleApply(doc) {
    if (_rafId !== null) return;
    var r = typeof window.requestAnimationFrame === "function"
      ? window.requestAnimationFrame
      : function (fn) { return window.setTimeout(fn, 16); };
    _rafId = r(function () {
      _rafId = null;
      apply(doc);
    });
  }

  function startObserver(doc) {
    if (_observer || typeof MutationObserver === "undefined") return;
    var target = doc.getElementById("sidebar") || doc.getElementById("appSidebar") || doc.body;
    if (!target) return;
    _observer = new MutationObserver(function (mutations) {
      for (var i = 0; i < mutations.length; i += 1) {
        if (mutations[i].addedNodes && mutations[i].addedNodes.length > 0) {
          scheduleApply(doc);
          return;
        }
      }
    });
    _observer.observe(target, { childList: true, subtree: true });
  }

  function init() {
    if (typeof document === "undefined") return;
    apply(document);
    startObserver(document);
  }

  if (typeof window !== "undefined") {
    window.WolfeDenSidebarImpeccable = {
      version: "1.0.0",
      apply: apply
    };
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }
})();
