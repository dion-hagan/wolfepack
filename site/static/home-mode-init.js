(function () {
  var STORAGE_KEY = "wolfepack-home-mode";
  var TECH_HASHES = {
    "#benchmarks": true,
    "#architecture": true,
    "#waitlist": true,
    "#early-access": true,
    "#essay-start": true
  };
  var CRAWLER_RE = /Googlebot|bingbot|DuckDuckBot|Slackbot|Twitterbot|facebookexternalhit|LinkedInBot|Applebot/i;

  function normalizeMode(raw) {
    if (!raw) return null;
    var val = String(raw).toLowerCase().trim();
    if (val === "human" || val === "1") return "human";
    if (val === "nerd" || val === "builder" || val === "0") return "nerd";
    return null;
  }

  function readQueryMode() {
    try {
      var search = window.location.search || "";
      if (!search) return null;
      var params = new URLSearchParams(search);
      return normalizeMode(params.get("mode"));
    } catch (_err) {
      return null;
    }
  }

  function resolveInitialMode() {
    var queryMode = readQueryMode();
    if (queryMode) {
      window.__wolfepackHomeModeSource = "query";
      try {
        window.localStorage.setItem(STORAGE_KEY, queryMode);
      } catch (_err) {
        /* ignore storage errors */
      }
      return queryMode;
    }

    var hash = (window.location.hash || "").toLowerCase();
    if (hash && TECH_HASHES[hash]) {
      window.__wolfepackHomeModeSource = "hash";
      return "nerd";
    }

    try {
      var ua = navigator.userAgent || "";
      if (!navigator.webdriver && CRAWLER_RE.test(ua)) {
        window.__wolfepackHomeModeSource = "crawler";
        return "nerd";
      }
    } catch (_err) {
      /* ignore UA errors */
    }

    try {
      var saved = normalizeMode(window.localStorage.getItem(STORAGE_KEY));
      if (saved) {
        window.__wolfepackHomeModeSource = "saved";
        return saved;
      }
    } catch (_err) {
      /* ignore storage errors */
    }

    window.__wolfepackHomeModeSource = "undecided";
    return "undecided";
  }

  var resolved = resolveInitialMode();
  document.documentElement.setAttribute("data-home-mode", resolved);
})();
