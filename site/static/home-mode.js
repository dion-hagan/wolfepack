(function () {
  var STORAGE_KEY = "wolfepack-home-mode";
  var TOAST_DURATION_MS = 10000;
  var INITIAL_TOAST_DELAY_MS = 700;
  var TECH_HASHES = {
    "#benchmarks": true,
    "#architecture": true,
    "#waitlist": true,
    "#early-access": true,
    "#essay-start": true
  };

  function normalizeMode(raw) {
    if (!raw) return null;
    var val = String(raw).toLowerCase().trim();
    if (val === "human" || val === "1") return "human";
    if (val === "nerd" || val === "builder" || val === "0") return "nerd";
    return null;
  }

  function saveMode(mode) {
    try {
      window.localStorage.setItem(STORAGE_KEY, mode);
    } catch (_err) {
      /* ignore storage errors */
    }
  }

  function initHomeModeSorter() {
    var root = document.documentElement;
    var doorway = document.getElementById("home-mode-doorway");
    var panelHuman = document.getElementById("home-mode-human");
    var panelNerd = document.getElementById("home-mode-nerd");
    var switcher = document.getElementById("home-mode-switcher");
    var toast = document.getElementById("home-mode-toast");
    var toastTitle = document.getElementById("home-mode-toast-title");
    var toastSub = document.getElementById("home-mode-toast-sub");
    var toastCta = document.getElementById("home-mode-toast-cta");
    var toastClose = document.getElementById("home-mode-toast-close");

    if (!doorway || !panelHuman || !panelNerd || !switcher) return;

    var currentMode = root.getAttribute("data-home-mode") || "undecided";
    var pendingTarget = null;
    var timerId = null;
    var delayId = null;
    var remainingMs = TOAST_DURATION_MS;
    var startedAt = 0;
    var paused = false;
    var animToggle = false;
    var toastOpen = false;

    function clearTimers() {
      if (delayId !== null) {
        clearTimeout(delayId);
        delayId = null;
      }
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    }

    function hideToast() {
      clearTimers();
      toastOpen = false;
      paused = false;
      if (!toast) return;
      toast.classList.remove("is-open", "is-paused", "is-drain-a", "is-drain-b");
      toast.setAttribute("aria-hidden", "true");
    }

    function startBarAnimation() {
      if (!toast) return;
      toast.classList.remove("is-paused", "is-drain-a", "is-drain-b");
      void toast.offsetWidth;
      animToggle = !animToggle;
      toast.classList.add(animToggle ? "is-drain-a" : "is-drain-b");
    }

    function scheduleHide(ms) {
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
      startedAt = Date.now();
      remainingMs = ms;
      timerId = setTimeout(hideToast, ms);
    }

    function showToast(title, sub, ctaLabel, targetMode, delayMs) {
      if (!toast || !toastTitle || !toastSub || !toastCta) return;
      clearTimers();
      pendingTarget = targetMode;
      var openNow = function () {
        toastTitle.textContent = title;
        toastSub.textContent = sub;
        toastCta.textContent = ctaLabel;
        toast.setAttribute("aria-hidden", "false");
        toast.classList.add("is-open");
        toastOpen = true;
        paused = false;
        startBarAnimation();
        scheduleHide(TOAST_DURATION_MS);
      };
      if (delayMs > 0) {
        delayId = setTimeout(openNow, delayMs);
      } else {
        openNow();
      }
    }

    function pauseToast() {
      if (!toast || !toastOpen || paused) return;
      paused = true;
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
      remainingMs = Math.max(0, remainingMs - (Date.now() - startedAt));
      toast.classList.add("is-paused");
    }

    function resumeToast() {
      if (!toast || !toastOpen || !paused) return;
      paused = false;
      toast.classList.remove("is-paused");
      scheduleHide(Math.max(50, remainingMs));
    }

    function syncDom(mode) {
      currentMode = mode;
      root.setAttribute("data-home-mode", mode);
      var showDoorway = mode === "undecided";
      doorway.hidden = !showDoorway;
      doorway.setAttribute("aria-hidden", showDoorway ? "false" : "true");

      var isHuman = mode === "human";
      panelHuman.hidden = !isHuman;
      panelNerd.hidden = isHuman;

      var buttons = switcher.querySelectorAll("[data-home-mode-btn]");
      for (var i = 0; i < buttons.length; i++) {
        var btn = buttons[i];
        var active = btn.getAttribute("data-home-mode-btn") === mode;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      }

      if (showDoorway) {
        document.body.classList.add("hm-doorway-open");
      } else {
        document.body.classList.remove("hm-doorway-open");
      }
    }

    function focusActiveHeading(mode) {
      var panel = mode === "human" ? panelHuman : panelNerd;
      var heading = panel.querySelector("h1");
      if (!heading) return;
      if (!heading.hasAttribute("tabindex")) {
        heading.setAttribute("tabindex", "-1");
      }
      try {
        heading.focus({ preventScroll: true });
      } catch (_err) {
        heading.focus();
      }
    }

    function showModeToast(mode, isBoomerang, delayMs) {
      var other = mode === "human" ? "nerd" : "human";
      if (!isBoomerang) {
        if (mode === "human") {
          showToast(
            "Reading the Human cut.",
            "Curious what the Nerds built under the hood?",
            "Peek at Nerd \u2192",
            other,
            delayMs
          );
        } else {
          showToast(
            "Welcome, Nerd.",
            "Want the Human cut you can text your friends?",
            "Switch to Human \u2192",
            other,
            delayMs
          );
        }
      } else if (mode === "nerd") {
        showToast(
          "Switched to Nerd.",
          "Too many acronyms already?",
          "Go back? \u21a9",
          other,
          0
        );
      } else {
        showToast(
          "Switched to Human.",
          "Miss your blinking cursors?",
          "Go back? \u21a9",
          other,
          0
        );
      }
    }

    function applyMode(nextMode, options) {
      var normalized = normalizeMode(nextMode);
      if (!normalized) return;
      var opts = options || {};
      var isBoomerang = Boolean(opts.boomerang);
      var shouldPersist = opts.persist !== false;
      var shouldToast = opts.toast !== false;
      var toastDelay = typeof opts.delayMs === "number" ? opts.delayMs : INITIAL_TOAST_DELAY_MS;
      var moveFocus = Boolean(opts.focusHeading);
      var scrollTop = Boolean(opts.scrollTop);

      syncDom(normalized);
      if (shouldPersist) saveMode(normalized);
      if (scrollTop) {
        try {
          window.scrollTo({ top: 0, behavior: "auto" });
        } catch (_err) {
          window.scrollTo(0, 0);
        }
      }
      if (moveFocus) focusActiveHeading(normalized);
      if (shouldToast) showModeToast(normalized, isBoomerang, toastDelay);
    }

    // Initial state sync from home-mode-init.js
    var source = window.__wolfepackHomeModeSource || "undecided";
    syncDom(currentMode);
    if (source === "query" && (currentMode === "human" || currentMode === "nerd")) {
      showModeToast(currentMode, false, INITIAL_TOAST_DELAY_MS);
    }

    // Doorway tile picks
    var pickTiles = doorway.querySelectorAll("[data-pick-mode]");
    for (var t = 0; t < pickTiles.length; t++) {
      pickTiles[t].addEventListener("click", function (ev) {
        var tile = ev.currentTarget;
        var mode = tile.getAttribute("data-pick-mode");
        applyMode(mode, {
          boomerang: false,
          persist: true,
          toast: true,
          delayMs: INITIAL_TOAST_DELAY_MS,
          focusHeading: true,
          scrollTop: true
        });
      });
    }

    // Header switcher pill
    switcher.addEventListener("click", function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest("[data-home-mode-btn]") : null;
      if (!btn) return;
      var target = btn.getAttribute("data-home-mode-btn");
      if (target && target !== currentMode) {
        applyMode(target, {
          boomerang: true,
          persist: true,
          toast: true,
          delayMs: 0,
          focusHeading: true,
          scrollTop: true
        });
      }
    });

    // Inline switch buttons (e.g., Human view calm footer invite)
    var inlineSwitches = document.querySelectorAll("[data-switch-home-mode]");
    for (var s = 0; s < inlineSwitches.length; s++) {
      inlineSwitches[s].addEventListener("click", function (ev) {
        var target = ev.currentTarget.getAttribute("data-switch-home-mode");
        if (target && target !== currentMode) {
          applyMode(target, {
            boomerang: true,
            persist: true,
            toast: true,
            delayMs: 0,
            focusHeading: true,
            scrollTop: true
          });
        }
      });
    }

    // Toast actions & pause-on-hover / focus-within
    if (toastCta) {
      toastCta.addEventListener("click", function () {
        if (pendingTarget) {
          applyMode(pendingTarget, {
            boomerang: true,
            persist: true,
            toast: true,
            delayMs: 0,
            focusHeading: true,
            scrollTop: true
          });
        }
      });
    }
    if (toastClose) {
      toastClose.addEventListener("click", hideToast);
    }
    if (toast) {
      toast.addEventListener("mouseenter", pauseToast);
      toast.addEventListener("mouseleave", resumeToast);
      toast.addEventListener("focusin", pauseToast);
      toast.addEventListener("focusout", resumeToast);
    }

    // Keyboard shortcuts while doorway is open: 1 -> Human, 0 -> Nerd, Escape -> Nerd
    document.addEventListener("keydown", function (ev) {
      if (doorway.hidden) return;
      if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
      var tag = ev.target && ev.target.tagName ? ev.target.tagName.toLowerCase() : "";
      if (tag === "input" || tag === "textarea" || tag === "select") return;
      if (ev.key === "1") {
        ev.preventDefault();
        applyMode("human", {
          boomerang: false,
          persist: true,
          toast: true,
          delayMs: INITIAL_TOAST_DELAY_MS,
          focusHeading: true,
          scrollTop: true
        });
      } else if (ev.key === "0") {
        ev.preventDefault();
        applyMode("nerd", {
          boomerang: false,
          persist: true,
          toast: true,
          delayMs: INITIAL_TOAST_DELAY_MS,
          focusHeading: true,
          scrollTop: true
        });
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        applyMode("nerd", {
          boomerang: false,
          persist: true,
          toast: false,
          focusHeading: true,
          scrollTop: false
        });
      }
    });

    // Deep-link hash navigation always exposes the technical view
    window.addEventListener("hashchange", function () {
      var h = (window.location.hash || "").toLowerCase();
      if (h && TECH_HASHES[h] && currentMode !== "nerd") {
        applyMode("nerd", {
          boomerang: false,
          persist: true,
          toast: false,
          focusHeading: false,
          scrollTop: false
        });
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initHomeModeSorter);
  } else {
    initHomeModeSorter();
  }
})();
