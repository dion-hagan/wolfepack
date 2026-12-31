/* ==========================================================================
 * onboarding-pfp-banner.js — Den Lead portrait live-swap + success banner (wp-gwn.1)
 * ==========================================================================
 * Zero external dependencies. Lazy-loaded by onboarding-wizard.js right after
 * the Welcome Forge queues the async ``pfp.generate`` job (Monolith Freeze:
 * index.html stays untouched — the wizard injects this <script> at runtime).
 *
 * Public API:
 *   window.WolfeDenOnboardingPfpBanner = { watch, resumePending, clearPending }
 *
 * Behaviour contract:
 *   - ``watch(pfpJob)`` subscribes to the job's SSE stream
 *     (``/api/jobs/<id>/stream?until_done=1``) and, on ``job.succeeded``,
 *     live-swaps every Den Lead avatar <img> (``.den-lead-avatar`` /
 *     ``[data-den-lead-avatar]``) to the cache-busted portrait URL and
 *     renders a non-blocking, dismissible success banner with a
 *     ``#settings-pfp`` deep link.
 *   - ``failed`` / ``cancelled`` / ``dead_letter`` — or an unavailable
 *     stream — quietly keep the pronoun-emoji PFP fallback: no error wall.
 *   - The pending job is mirrored in sessionStorage so it survives the
 *     Shift 1 redirect and page reloads; ``resumePending()`` re-watches it.
 *
 * Security / XSS contract:
 *   - ZERO innerHTML / outerHTML / insertAdjacentHTML / document.write.
 *   - All dynamic text is rendered exclusively via textContent / setAttribute.
 * ========================================================================== */
(function (root, factory) {
  "use strict";
  var api = factory(root);
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.WolfeDenOnboardingPfpBanner = api;
  }
})(typeof window !== "undefined" ? window : globalThis, function (global) {
  "use strict";

  var PENDING_STORAGE_KEY = "wolfeden_onboarding_pfp_job";
  var SETTINGS_HASH = "#settings-pfp";
  var SETTINGS_SECTION_ID = "sec-alpha-self-pfp";
  var SETTINGS_URL_DEFAULT = "/" + SETTINGS_HASH;
  var BANNER_ID = "wdPfpSuccessBanner";
  var AVATAR_SELECTORS = [
    ".aspfp-img",
    ".aspfp-user-img",
    "#denLeadCard .session-avatar img",
    "#denLeadCard img[data-avatar-handle]",
    ".den-lead-avatar",
    "[data-den-lead-avatar]"
  ];
  var TERMINAL_QUIET_EVENTS = ["job.failed", "job.cancelled", "job.dead_letter"];
  var QUIET_STATUSES = { failed: true, cancelled: true, dead_letter: true };
  var DEFAULT_POLL_INTERVAL_MS = 2000;
  var DEFAULT_MAX_POLL_ATTEMPTS = 30;
  var boundHashWindows = typeof WeakSet === "function" ? new WeakSet() : null;

  /* ------------------------------------------------------------------------
   * Environment resolution (opts win over globals; every access guarded)
   * ------------------------------------------------------------------------ */
  function resolveEnv(opts) {
    var o = opts && typeof opts === "object" ? opts : {};
    var win = o.window || global || {};
    var doc = o.document || (win && win.document) ||
      (typeof document !== "undefined" ? document : null);
    var storage = o.sessionStorage || (win && win.sessionStorage) || null;
    var esCtor = o.EventSource || (win && win.EventSource) ||
      (typeof EventSource !== "undefined" ? EventSource : null);
    var fetchImpl = o.fetch || (win && win.fetch) ||
      (typeof fetch !== "undefined" ? fetch : null);
    return { o: o, win: win, doc: doc, storage: storage, esCtor: esCtor, fetchImpl: fetchImpl };
  }

  function parseEventData(ev) {
    if (!ev || typeof ev.data !== "string") return null;
    try {
      var parsed = JSON.parse(ev.data);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_) {
      return null;
    }
  }

  /* ------------------------------------------------------------------------
   * Same-origin relative URL validation
   * ------------------------------------------------------------------------ */
  function sanitizeSameOriginUrl(raw, fallback) {
    if (typeof raw !== "string") return fallback;
    var val = raw.trim();
    if (!val) return fallback;
    if (/[\x00-\x1f\x7f\\]/.test(val)) return fallback;
    if (val.charAt(0) !== "/" || val.charAt(1) === "/") return fallback;
    return val;
  }

  /* ------------------------------------------------------------------------
   * pfp_job normalisation
   * ------------------------------------------------------------------------ */
  function normalizePfpJob(pfpJob) {
    if (!pfpJob || typeof pfpJob !== "object") return null;
    var status = String(pfpJob.status || "").trim().toLowerCase();
    if (status !== "queued" && status !== "pending" && status !== "running") return null;
    function text(key) {
      return typeof pfpJob[key] === "string" ? pfpJob[key].trim() : "";
    }
    var jobId = text("job_id");
    var handle = text("handle");
    var streamFallback = jobId ? "/api/jobs/" + encodeURIComponent(jobId) + "/stream" : "";
    var streamUrl = sanitizeSameOriginUrl(pfpJob.stream_url, streamFallback);
    if (!streamUrl) return null;
    var avatarFallback = handle ? "/api/alphas/" + encodeURIComponent(handle) + "/avatar" : "";
    var avatarUrl = sanitizeSameOriginUrl(pfpJob.avatar_url, avatarFallback);
    var settingsUrl = sanitizeSameOriginUrl(pfpJob.settings_url, SETTINGS_URL_DEFAULT);
    return {
      job_id: jobId,
      stream_url: streamUrl,
      status: status,
      fallback_emoji: text("fallback_emoji"),
      settings_url: settingsUrl,
      handle: handle,
      name: text("name"),
      avatar_url: avatarUrl
    };
  }

  /* ------------------------------------------------------------------------
   * Pending-job sessionStorage mirror (survives the Shift 1 redirect)
   * ------------------------------------------------------------------------ */
  function persistPending(job, env) {
    try {
      if (env.storage && typeof env.storage.setItem === "function") {
        env.storage.setItem(PENDING_STORAGE_KEY, JSON.stringify(job));
      }
    } catch (_) {}
  }

  function readPendingRaw(env) {
    try {
      if (env.storage && typeof env.storage.getItem === "function") {
        var raw = env.storage.getItem(PENDING_STORAGE_KEY);
        return raw ? String(raw) : null;
      }
    } catch (_) {}
    return null;
  }

  function clearPending(env) {
    try {
      if (env.storage && typeof env.storage.removeItem === "function") {
        env.storage.removeItem(PENDING_STORAGE_KEY);
      }
    } catch (_) {}
  }

  /* ------------------------------------------------------------------------
   * Avatar live-swap (cache-busted ?v=<ts>)
   * ------------------------------------------------------------------------ */
  function avatarSrcFor(job, env) {
    var fallback = job && job.handle
      ? "/api/alphas/" + encodeURIComponent(job.handle) + "/avatar"
      : "";
    var base = sanitizeSameOriginUrl(job && job.avatar_url, fallback);
    if (!base) return "";
    var bust = String((env.o && env.o.cacheBust) || Date.now());
    return base + (base.indexOf("?") >= 0 ? "&" : "?") + "v=" + encodeURIComponent(bust);
  }

  function normalizeHandle(raw) {
    return String(raw || "").trim().replace(/^@/, "").toLowerCase();
  }

  function imgMatchesJobHandle(node, jobHandle) {
    if (!jobHandle) return true;
    var attrHandle = "";
    try {
      if (typeof node.getAttribute === "function") {
        attrHandle = node.getAttribute("data-aspfp-img-handle") ||
          node.getAttribute("data-avatar-handle") ||
          node.getAttribute("data-epfp-handle") ||
          "";
      }
    } catch (_) {}
    var norm = normalizeHandle(attrHandle);
    if (!norm) return true;
    return norm === jobHandle;
  }

  function invokeAvatarRefreshHooks(job, src, env) {
    var win = env && env.win;
    if (!win) return;
    try {
      if (typeof win.WolfeDenAvatarRefresh === "function") {
        win.WolfeDenAvatarRefresh(job && job.handle, src);
      }
    } catch (_) {}
    try {
      if (win.WolfeDenAlphaSelfPfp && typeof win.WolfeDenAlphaSelfPfp.refresh === "function") {
        win.WolfeDenAlphaSelfPfp.refresh();
      }
    } catch (_) {}
    try {
      if (win.WolfeDenEmojiPfp && typeof win.WolfeDenEmojiPfp.refreshAll === "function") {
        win.WolfeDenEmojiPfp.refreshAll();
      }
    } catch (_) {}
  }

  function markAvatarContainer(node) {
    try {
      var parent = node && node.parentNode;
      if (!parent || !parent.classList || typeof parent.classList.add !== "function") return;
      var ptag = String(parent.tagName || "").toUpperCase();
      if (ptag === "BODY" || ptag === "HTML" || ptag === "HEAD") return;
      parent.classList.add("has-aspfp-img");
    } catch (_) {}
  }

  function swapAvatars(job, env) {
    var src = avatarSrcFor(job, env);
    if (!src || !env.doc) return 0;
    var jobHandle = normalizeHandle(job && job.handle);
    var nodes = [];
    for (var i = 0; i < AVATAR_SELECTORS.length; i += 1) {
      try {
        if (typeof env.doc.querySelectorAll === "function") {
          var found = env.doc.querySelectorAll(AVATAR_SELECTORS[i]);
          var len = found && typeof found.length === "number" ? found.length : 0;
          for (var j = 0; j < len; j += 1) {
            if (nodes.indexOf(found[j]) < 0) nodes.push(found[j]);
          }
        }
      } catch (_) {}
    }
    var swapped = 0;
    for (var k = 0; k < nodes.length; k += 1) {
      var node = nodes[k];
      if (!node) continue;
      var tag = String(node.tagName || "").toUpperCase();
      if (tag && tag !== "IMG") continue;
      if (!imgMatchesJobHandle(node, jobHandle)) continue;
      try {
        node.setAttribute("src", src);
      } catch (_) {}
      markAvatarContainer(node);
      swapped += 1;
      if (typeof env.o.onAvatarSwap === "function") {
        try { env.o.onAvatarSwap(src, node); } catch (_) {}
      }
    }
    invokeAvatarRefreshHooks(job, src, env);
    return swapped;
  }

  /* ------------------------------------------------------------------------
   * Success banner (dark/light-safe via WolfeDen CSS vars; dismissible)
   * ------------------------------------------------------------------------ */
  var BANNER_STYLE =
    "position:fixed;right:16px;bottom:16px;z-index:10000;display:flex;align-items:center;gap:10px;" +
    "max-width:380px;padding:12px 14px;background:var(--surface,#231e1a);color:var(--text,#f3ece2);" +
    "border:1px solid var(--border,#383029);border-left:3px solid var(--ok,#6bc48c);border-radius:10px;" +
    "box-shadow:0 8px 24px rgba(0,0,0,0.28);font:13px/1.45 system-ui,-apple-system,sans-serif;";
  var BANNER_TEXT_STYLE = "flex:1;min-width:0;";
  var BANNER_LINK_STYLE =
    "color:var(--accent,#e89c52);font-weight:600;text-decoration:underline;cursor:pointer;white-space:nowrap;";
  var BANNER_DISMISS_STYLE =
    "background:transparent;border:none;color:var(--text,#f3ece2);opacity:0.7;cursor:pointer;" +
    "font-size:16px;line-height:1;padding:2px 4px;";

  function bannerMessage(job) {
    if (job && job.name) return job.name + "'s portrait is ready.";
    return "Your Den Lead's portrait is ready.";
  }

  function findExternalSettingsJumpButton(doc) {
    if (!doc) return null;
    var bannerEl = null;
    try {
      if (typeof doc.getElementById === "function") bannerEl = doc.getElementById(BANNER_ID);
    } catch (_) {}
    var sel = '[data-settings-jump="' + SETTINGS_SECTION_ID + '"]';
    var candidates = [];
    try {
      if (typeof doc.querySelectorAll === "function") {
        var found = doc.querySelectorAll(sel);
        var len = found && typeof found.length === "number" ? found.length : 0;
        for (var i = 0; i < len; i += 1) candidates.push(found[i]);
      } else if (typeof doc.querySelector === "function") {
        var single = doc.querySelector(sel);
        if (single) candidates.push(single);
      }
    } catch (_) {}
    for (var j = 0; j < candidates.length; j += 1) {
      var cand = candidates[j];
      if (!cand) continue;
      if (bannerEl && typeof bannerEl.contains === "function" && bannerEl.contains(cand)) continue;
      if (bannerEl && cand === bannerEl) continue;
      if (cand.classList && typeof cand.classList.contains === "function" &&
          cand.classList.contains("wd-pfp-banner-link")) continue;
      return cand;
    }
    return null;
  }

  function jumpToSettings(env, opts) {
    var shouldUpdateHash = !(opts && opts.updateHash === false);
    if (typeof env.o.onSettingsJump === "function") {
      try { env.o.onSettingsJump(SETTINGS_HASH, SETTINGS_SECTION_ID); return; } catch (_) {}
    }
    if (shouldUpdateHash) {
      try {
        var loc = (env.win && env.win.location) ||
          (typeof location !== "undefined" ? location : null);
        if (loc) loc.hash = SETTINGS_HASH;
      } catch (_) {}
    }
    var navBtn = findExternalSettingsJumpButton(env.doc);
    var clickedNav = false;
    if (navBtn && typeof navBtn.click === "function") {
      try {
        navBtn.click();
        clickedNav = true;
      } catch (_) {}
    }
    if (!clickedNav) {
      try {
        if (env.win && typeof env.win._switchView === "function") {
          env.win._switchView("settings");
        }
      } catch (_) {}
      try {
        var target = env.doc && typeof env.doc.getElementById === "function"
          ? env.doc.getElementById(SETTINGS_SECTION_ID)
          : null;
        if (target && typeof target.scrollIntoView === "function") {
          target.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      } catch (_) {}
    }
  }

  function isSettingsPfpHash(win) {
    try {
      var loc = (win && win.location) || (typeof location !== "undefined" ? location : null);
      return Boolean(loc && String(loc.hash || "").trim() === SETTINGS_HASH);
    } catch (_) {
      return false;
    }
  }

  function installHashRoute(win, doc) {
    if (!win || typeof win.addEventListener !== "function") return false;
    if (boundHashWindows && boundHashWindows.has(win)) return false;
    if (boundHashWindows) boundHashWindows.add(win);

    function routeIfMatch() {
      if (!isSettingsPfpHash(win)) return;
      var activeDoc = doc || (win && win.document) ||
        (typeof document !== "undefined" ? document : null);
      jumpToSettings({ o: {}, win: win, doc: activeDoc }, { updateHash: false });
    }

    win.addEventListener("hashchange", routeIfMatch);

    if (isSettingsPfpHash(win)) {
      var activeDoc = doc || (win && win.document) ||
        (typeof document !== "undefined" ? document : null);
      if (activeDoc && activeDoc.readyState === "loading" &&
          typeof activeDoc.addEventListener === "function") {
        activeDoc.addEventListener("DOMContentLoaded", routeIfMatch, { once: true });
      } else {
        routeIfMatch();
      }
    }
    return true;
  }

  function renderBanner(job, env) {
    var doc = env.doc;
    if (!doc || typeof doc.createElement !== "function") return null;
    try {
      if (typeof doc.getElementById === "function" && doc.getElementById(BANNER_ID)) {
        return doc.getElementById(BANNER_ID);
      }
    } catch (_) {}
    var banner = doc.createElement("div");
    banner.setAttribute("id", BANNER_ID);
    banner.setAttribute("class", "wd-pfp-banner");
    banner.setAttribute("role", "status");
    banner.setAttribute("style", BANNER_STYLE);

    var text = doc.createElement("span");
    text.setAttribute("class", "wd-pfp-banner-text");
    text.setAttribute("style", BANNER_TEXT_STYLE);
    text.textContent = bannerMessage(job);

    var link = doc.createElement("a");
    link.setAttribute("class", "wd-pfp-banner-link");
    link.setAttribute("href", SETTINGS_HASH);
    link.setAttribute("data-settings-jump", SETTINGS_SECTION_ID);
    link.setAttribute("style", BANNER_LINK_STYLE);
    link.textContent = "Open Settings";
    link.addEventListener("click", function (ev) {
      if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
      jumpToSettings(env);
    });

    var dismiss = doc.createElement("button");
    dismiss.setAttribute("class", "wd-pfp-banner-dismiss");
    dismiss.setAttribute("type", "button");
    dismiss.setAttribute("aria-label", "Dismiss");
    dismiss.setAttribute("style", BANNER_DISMISS_STYLE);
    dismiss.textContent = "×";
    dismiss.addEventListener("click", function () {
      try {
        if (banner.parentNode && typeof banner.parentNode.removeChild === "function") {
          banner.parentNode.removeChild(banner);
        }
      } catch (_) {}
    });

    banner.appendChild(text);
    banner.appendChild(link);
    banner.appendChild(dismiss);

    var host = doc.body || null;
    if (!host && typeof doc.getElementsByTagName === "function") {
      var bodies = doc.getElementsByTagName("body");
      host = bodies && bodies.length ? bodies[0] : null;
    }
    if (host && typeof host.appendChild === "function") host.appendChild(banner);
    return banner;
  }

  /* ------------------------------------------------------------------------
   * Watch: SSE stream with a polling fallback; settle once, then clean up
   * ------------------------------------------------------------------------ */
  function watch(pfpJob, opts) {
    var env = resolveEnv(opts);
    installHashRoute(env.win, env.doc);
    var job = normalizePfpJob(pfpJob);
    if (!job) return null;
    persistPending(job, env);

    var state = { stopped: false, settled: false, es: null, pollTimer: null, attempts: 0 };
    var pollInterval = Number(env.o.pollIntervalMs);
    if (!(pollInterval > 0)) pollInterval = DEFAULT_POLL_INTERVAL_MS;
    var maxAttempts = Number(env.o.maxPollAttempts);
    if (!(maxAttempts > 0)) maxAttempts = DEFAULT_MAX_POLL_ATTEMPTS;

    function cleanup() {
      state.stopped = true;
      if (state.es) {
        try {
          if (typeof state.es.close === "function") state.es.close();
        } catch (_) {}
        state.es = null;
      }
      if (state.pollTimer !== null) {
        try {
          var win = env.win;
          if (win && typeof win.clearTimeout === "function") win.clearTimeout(state.pollTimer);
        } catch (_) {}
        state.pollTimer = null;
      }
    }

    function settle(outcome) {
      if (state.settled) return;
      state.settled = true;
      cleanup();
      clearPending(env);
      if (outcome === "succeeded") {
        swapAvatars(job, env);
        renderBanner(job, env);
      }
      if (typeof env.o.onSettled === "function") {
        try { env.o.onSettled(outcome, job); } catch (_) {}
      }
    }

    function jobStatusFrom(name, data) {
      var j = data && data.job && typeof data.job === "object" ? data.job : null;
      return j ? String(j.status || "") : "";
    }

    function handleFrame(name, data) {
      if (state.settled || state.stopped) return;
      var status = jobStatusFrom(name, data);
      if (name === "job.succeeded" || (name === "snapshot" && status === "succeeded")) {
        settle("succeeded");
        return;
      }
      if (TERMINAL_QUIET_EVENTS.indexOf(name) >= 0 ||
          (name === "snapshot" && QUIET_STATUSES[status])) {
        settle("quiet");
      }
    }

    function schedulePoll() {
      if (state.settled || state.stopped) return;
      var win = env.win;
      var schedule = win && typeof win.setTimeout === "function"
        ? win.setTimeout
        : (typeof setTimeout === "function" ? setTimeout : null);
      if (!schedule) { settle("quiet"); return; }
      try {
        state.pollTimer = schedule(pollOnce, pollInterval);
      } catch (_) {
        settle("quiet");
      }
    }

    function pollOnce() {
      state.pollTimer = null;
      if (state.settled || state.stopped) return;
      state.attempts += 1;
      if (state.attempts > maxAttempts) { settle("quiet"); return; }
      if (!env.fetchImpl || !job.job_id) { settle("quiet"); return; }
      var url = "/api/jobs/" + encodeURIComponent(job.job_id);
      var result;
      try {
        result = env.fetchImpl(url, { method: "GET" });
      } catch (_) {
        schedulePoll();
        return;
      }
      Promise.resolve(result).then(function (resp) {
        if (state.settled || state.stopped) return null;
        var httpStatus = resp && typeof resp.status === "number" ? resp.status : 0;
        if (httpStatus === 401 || httpStatus === 404) {
          settle("quiet");
          return null;
        }
        var textFn = resp && typeof resp.text === "function" ? resp.text() : Promise.resolve("{}");
        return Promise.resolve(textFn).then(function (txt) {
          if (state.settled || state.stopped) return;
          var data = null;
          try { data = txt ? JSON.parse(txt) : null; } catch (_) { data = null; }
          var j = data && data.job && typeof data.job === "object" ? data.job : null;
          var status = j ? String(j.status || "") : "";
          if (status === "succeeded") settle("succeeded");
          else if (QUIET_STATUSES[status]) settle("quiet");
          else schedulePoll();
        });
      }).catch(function () {
        schedulePoll();
      });
    }

    function startPolling() {
      if (state.settled || state.stopped || state.pollTimer !== null) return;
      schedulePoll();
    }

    if (env.esCtor) {
      try {
        var url = job.stream_url + (job.stream_url.indexOf("?") >= 0 ? "&" : "?") + "until_done=1";
        var es = new env.esCtor(url);
        state.es = es;
        es.addEventListener("snapshot", function (ev) { handleFrame("snapshot", parseEventData(ev)); });
        es.addEventListener("job.succeeded", function (ev) { handleFrame("job.succeeded", parseEventData(ev)); });
        for (var t = 0; t < TERMINAL_QUIET_EVENTS.length; t += 1) {
          (function (eventName) {
            es.addEventListener(eventName, function (ev) { handleFrame(eventName, parseEventData(ev)); });
          })(TERMINAL_QUIET_EVENTS[t]);
        }
        es.onerror = function () {
          // The stream is unusable (server down, proxy buffering, ...): fall
          // back to polling the job row instead of leaking a dead connection.
          if (state.settled || state.stopped) return;
          try {
            if (state.es && typeof state.es.close === "function") state.es.close();
          } catch (_) {}
          state.es = null;
          startPolling();
        };
      } catch (_) {
        startPolling();
      }
    } else {
      startPolling();
    }

    return {
      stop: function () {
        if (!state.settled) cleanup();
      }
    };
  }

  function resumePending(opts) {
    var env = resolveEnv(opts);
    installHashRoute(env.win, env.doc);
    var raw = readPendingRaw(env);
    if (raw === null) return null;
    var pending = null;
    try {
      pending = JSON.parse(raw);
    } catch (_) {
      pending = null;
    }
    var job = pending && typeof pending === "object" ? normalizePfpJob(pending) : null;
    if (!job) {
      // Garbage or a stale ``skipped`` descriptor: drop it so the next boot
      // does not keep re-parsing dead state.
      clearPending(env);
      return null;
    }
    return watch(job, opts);
  }

  if (global && typeof global.document !== "undefined") {
    installHashRoute(global, global.document);
  }

  return {
    watch: watch,
    resumePending: resumePending,
    clearPending: function (opts) {
      clearPending(resolveEnv(opts));
    },
    _internal: {
      PENDING_STORAGE_KEY: PENDING_STORAGE_KEY,
      SETTINGS_HASH: SETTINGS_HASH,
      SETTINGS_SECTION_ID: SETTINGS_SECTION_ID,
      BANNER_ID: BANNER_ID,
      AVATAR_SELECTORS: AVATAR_SELECTORS.slice(),
      sanitizeSameOriginUrl: sanitizeSameOriginUrl,
      normalizePfpJob: normalizePfpJob,
      avatarSrcFor: avatarSrcFor,
      bannerMessage: bannerMessage,
      jumpToSettings: jumpToSettings,
      installHashRoute: installHashRoute,
      renderBanner: renderBanner,
      swapAvatars: swapAvatars
    }
  };
});
