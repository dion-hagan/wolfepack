/* WolfeDen shared async UX primitives (wp-fat.7).
 *
 * Self-contained browser module (UMD: also loadable in Node for unit tests) that
 * centralises the frontend async patterns shared across WolfeDen views:
 *
 *   - apiFetchJson()              fetch wrapper with default timeouts (8s reads /
 *                                 15s writes), external-signal chaining, and
 *                                 structured never-rejecting results for every
 *                                 failure kind (timeout / aborted / http /
 *                                 not_found / parse / network).
 *   - withButtonBusy()            double-click guard + spinner + optional container
 *                                 lock for mutating buttons, with a guaranteed
 *                                 finally restore of content and disabled state.
 *   - createMonotonicLoader()     request-token + AbortController pairing so rapid
 *                                 tab/filter/detail loads never paint stale data.
 *   - createSingleFlightPoller()  single-flight + document.hidden pause wrapper for
 *                                 periodic refresh callbacks.
 *   - showAsyncToast()            accessible toast in #rotationToastHost (deduped).
 *   - renderAsyncStatusBanner()   inline Dark+Light WCAG AA status/timeout/retry
 *                                 banner that never wipes sibling stale data.
 *   - renderStagedProgressBanner()/updateStagedJob()  SSE-driven staged progress
 *                                 (Accepted -> Running -> Complete/Failed).
 *   - setHeaderLoading()          subtle header loading pill without hiding content.
 *
 * Styles for the async-* classes are injected once on first DOM render so the
 * module stays self-contained (no index.html CSS dependency). No top-level code
 * touches the DOM, so the file is safe to load in Node.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenAsyncUX = api;
    // Convenience aliases so inline handlers can call the two hot helpers bare.
    root.apiFetchJson = api.apiFetchJson;
    root.withButtonBusy = api.withButtonBusy;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  /* ------------------------------------------------------------------ *
   * Timeout defaults. Tests can tighten these with setDefaultTimeouts()
   * (e.g. { readMs: 300 }) instead of waiting out the real defaults.
   * ------------------------------------------------------------------ */
  const DEFAULT_READ_TIMEOUT_MS = 8000;
  const DEFAULT_WRITE_TIMEOUT_MS = 15000;
  const timeoutDefaults = { readMs: DEFAULT_READ_TIMEOUT_MS, writeMs: DEFAULT_WRITE_TIMEOUT_MS };

  function getDefaultTimeouts() {
    return { readMs: timeoutDefaults.readMs, writeMs: timeoutDefaults.writeMs };
  }

  function setDefaultTimeouts(next) {
    const o = next && typeof next === "object" ? next : {};
    if (typeof o.readMs === "number" && isFinite(o.readMs) && o.readMs >= 0) timeoutDefaults.readMs = o.readMs;
    if (typeof o.writeMs === "number" && isFinite(o.writeMs) && o.writeMs >= 0) timeoutDefaults.writeMs = o.writeMs;
    return getDefaultTimeouts();
  }

  const MUTATING_METHODS = { POST: 1, PUT: 1, PATCH: 1, DELETE: 1 };

  function isMutatingMethod(method) {
    return Object.prototype.hasOwnProperty.call(MUTATING_METHODS, String(method || "GET").toUpperCase());
  }

  function formatSeconds(ms) {
    const s = Math.round(Number(ms) / 100) / 10;
    return s % 1 === 0 ? String(Math.round(s)) : String(s);
  }

  function timeoutMessage(ms) {
    return "Request timed out after " + formatSeconds(ms) + "s — check server health and retry.";
  }

  /* ------------------------------------------------------------------ *
   * Structured apiFetchJson results. apiFetchJson never rejects; every
   * failure path resolves to one of these shapes.
   * ------------------------------------------------------------------ */
  function okResult(status, data) {
    return { ok: true, status: status, data: data, error: "", errorKind: "", timedOut: false, aborted: false };
  }

  function timeoutResult(ms) {
    return { ok: false, status: 0, data: null, error: timeoutMessage(ms), errorKind: "timeout", timedOut: true, aborted: false };
  }

  function abortResult() {
    return { ok: false, status: 0, data: null, error: "Request cancelled", errorKind: "aborted", timedOut: false, aborted: true };
  }

  function networkResult(err) {
    return {
      ok: false,
      status: 0,
      data: null,
      error: (err && err.message) || "Network error — unable to reach WolfeDen server.",
      errorKind: "network",
      timedOut: false,
      aborted: false,
    };
  }

  function parseResult(status) {
    return { ok: false, status: status, data: null, error: "Invalid JSON response from server.", errorKind: "parse", timedOut: false, aborted: false };
  }

  function httpResult(status, parsed) {
    return {
      ok: false,
      status: status,
      data: parsed,
      error: (parsed && (parsed.error || parsed.message)) || ("HTTP " + status),
      errorKind: status === 404 ? "not_found" : "http",
      code: (parsed && parsed.code) || "",
      timedOut: false,
      aborted: false,
    };
  }

  function resolveFetchImpl(explicit) {
    if (typeof explicit === "function") return explicit;
    if (typeof window !== "undefined" && typeof window.fetch === "function") return window.fetch;
    if (typeof globalThis !== "undefined" && typeof globalThis.fetch === "function") return globalThis.fetch;
    return null;
  }

  const FETCH_INIT_EXTENSIONS = { timeoutMs: 1, fetchImpl: 1, scheduleTimer: 1, clearTimer: 1 };

  function buildFetchInit(o, signal) {
    const init = {};
    const keys = Object.keys(o);
    for (let i = 0; i < keys.length; i += 1) {
      const k = keys[i];
      if (Object.prototype.hasOwnProperty.call(FETCH_INIT_EXTENSIONS, k)) continue;
      init[k] = o[k];
    }
    if (signal !== undefined && signal !== null) init.signal = signal;
    return init;
  }

  /**
   * fetch JSON with a default timeout and a structured, never-rejecting result.
   *
   * @param {string} url
   * @param {object} [opts] RequestInit plus extensions: timeoutMs (number; the
   *   third argument wins when both are given; 0 disables the timeout),
   *   fetchImpl, signal (external AbortSignal, chained to the internal one and
   *   its listener removed in finally), scheduleTimer / clearTimer (test hooks).
   * @param {number} [timeoutMs] overrides opts.timeoutMs and the method default.
   * @returns {Promise<object>} { ok, status, data, error, errorKind, timedOut, aborted, code? }
   */
  async function apiFetchJson(url, opts, timeoutMs) {
    const o = opts && typeof opts === "object" ? opts : {};
    const method = String(o.method || "GET").toUpperCase();
    const fetchImpl = resolveFetchImpl(o.fetchImpl);
    if (!fetchImpl) {
      return networkResult(new Error("Fetch API unavailable in this environment."));
    }

    let effTimeoutMs;
    if (typeof timeoutMs === "number" && isFinite(timeoutMs)) effTimeoutMs = timeoutMs;
    else if (typeof o.timeoutMs === "number" && isFinite(o.timeoutMs)) effTimeoutMs = o.timeoutMs;
    else effTimeoutMs = isMutatingMethod(method) ? timeoutDefaults.writeMs : timeoutDefaults.readMs;

    const externalSignal = o.signal && typeof o.signal.addEventListener === "function" ? o.signal : null;
    if (externalSignal && externalSignal.aborted) return abortResult();

    const scheduleTimer = typeof o.scheduleTimer === "function" ? o.scheduleTimer : function (cb, ms) { return setTimeout(cb, ms); };
    const clearTimer = typeof o.clearTimer === "function" ? o.clearTimer : function (t) { clearTimeout(t); };

    const hasAc = typeof AbortController === "function";
    const ac = hasAc ? new AbortController() : null;
    let timedOut = false;
    let timer = null;
    let onExternalAbort = null;

    if (ac) {
      if (externalSignal) {
        onExternalAbort = function () { try { ac.abort(); } catch (_) {} };
        externalSignal.addEventListener("abort", onExternalAbort);
      }
      if (effTimeoutMs > 0) {
        timer = scheduleTimer(function () {
          timedOut = true;
          try { ac.abort(); } catch (_) {}
        }, effTimeoutMs);
      }
    }

    try {
      const effectiveSignal = ac ? ac.signal : (externalSignal || o.signal);
      const res = await fetchImpl(url, buildFetchInit(o, effectiveSignal));
      // The timeout still guards the body read: aborting mid-body rejects
      // res.text(), which is classified below.
      let text;
      try {
        text = await res.text();
      } catch (err) {
        if (timedOut) return timeoutResult(effTimeoutMs);
        if ((externalSignal && externalSignal.aborted) || (ac && ac.signal && ac.signal.aborted)) return abortResult();
        return networkResult(err);
      }

      const trimmed = String(text || "").trim();
      if (!res.ok) {
        let parsed = null;
        if (trimmed) {
          try { parsed = JSON.parse(trimmed); } catch (_) { parsed = null; }
        }
        return httpResult(res.status, parsed);
      }
      if (res.status === 204 || !trimmed) return okResult(res.status, {});
      let parsed;
      try {
        parsed = JSON.parse(trimmed);
      } catch (_) {
        return parseResult(res.status);
      }
      return okResult(res.status, parsed);
    } catch (err) {
      if (timedOut) return timeoutResult(effTimeoutMs);
      if ((externalSignal && externalSignal.aborted) || (ac && ac.signal && ac.signal.aborted)) return abortResult();
      return networkResult(err);
    } finally {
      if (timer != null) { try { clearTimer(timer); } catch (_) {} }
      if (externalSignal && onExternalAbort) {
        try { externalSignal.removeEventListener("abort", onExternalAbort); } catch (_) {}
      }
    }
  }

  /* ------------------------------------------------------------------ *
   * withButtonBusy — double-click guard for mutating buttons.
   * ------------------------------------------------------------------ */
  const busyEls = typeof WeakSet === "function" ? new WeakSet() : null;

  function isElementBusy(el) {
    if (!el || typeof el !== "object") return false;
    if (busyEls && busyEls.has(el)) return true;
    try {
      if (typeof el.getAttribute === "function" && el.getAttribute("aria-busy") === "true") return true;
      if (el.dataset && el.dataset.asyncBusy === "1") return true;
    } catch (_) {}
    return false;
  }

  /**
   * Run fn(signal) with the button locked busy; guarantees a finally restore of
   * content, aria-busy, dataset, class and disabled state (button + lockContainer
   * siblings honour their prior disabled states, unless keepDisabledOnSuccess).
   *
   * @param {HTMLElement} el button to guard
   * @param {function(AbortSignal|undefined):Promise<*>} fn the async action
   * @param {object} [opts] busyLabel, timeoutMs (default writeMs; 0 disables),
   *   lockContainer + lockSelector, toastOnError (default true), onError,
   *   keepDisabledOnSuccess.
   * @returns {Promise<*>} fn's resolved value, { ok:false, skipped:true } when
   *   already busy, or a structured { ok:false, error, thrown:true } on throw.
   *   Never rejects.
   */
  async function withButtonBusy(el, fn, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    if (typeof fn !== "function") {
      return { ok: false, skipped: true, error: "withButtonBusy: fn must be a function." };
    }
    if (!el) return { ok: false, skipped: true };
    if (isElementBusy(el)) return { ok: false, skipped: true };

    const domOk = typeof el.setAttribute === "function" && typeof el.removeAttribute === "function";
    const hasDataset = domOk && el.dataset && typeof el.dataset === "object";
    const hasDom = typeof document !== "undefined" && typeof document.createElement === "function";

    if (busyEls) busyEls.add(el);

    const prevDisabled = domOk ? Boolean(el.disabled) : false;
    let originalHtml = "";
    let originalText = "";

    if (domOk) {
      try { originalHtml = typeof el.innerHTML === "string" ? el.innerHTML : ""; } catch (_) { originalHtml = ""; }
      try { originalText = typeof el.textContent === "string" ? el.textContent : ""; } catch (_) { originalText = ""; }
      try {
        el.disabled = true;
        el.setAttribute("aria-busy", "true");
        if (hasDataset) el.dataset.asyncBusy = "1";
        if (el.classList && typeof el.classList.add === "function") el.classList.add("is-async-busy");
      } catch (_) {}
      if (hasDom) {
        try {
          ensureAsyncStyles();
          el.textContent = "";
          const spin = document.createElement("span");
          spin.className = "async-btn-spinner";
          spin.setAttribute("aria-hidden", "true");
          el.appendChild(spin);
          const label = (o.busyLabel != null && o.busyLabel !== "") ? String(o.busyLabel) : String(originalText || "");
          if (label) el.appendChild(document.createTextNode(label));
        } catch (_) {}
      }
    }

    // Optional container lock: disable sibling buttons (e.g. a whole row) during
    // the run; their prior disabled states are restored in finally.
    const lockedSiblings = [];
    const lockEl = (o.lockContainer && typeof o.lockContainer.querySelectorAll === "function") ? o.lockContainer : null;
    if (lockEl) {
      const sel = String(o.lockSelector || "button, [role='button']");
      let nodes = [];
      try { nodes = lockEl.querySelectorAll(sel); } catch (_) { nodes = []; }
      for (let i = 0; i < nodes.length; i += 1) {
        const sib = nodes[i];
        if (!sib || sib === el) continue;
        let wasDisabled = false;
        try { wasDisabled = Boolean(sib.disabled); } catch (_) {}
        lockedSiblings.push({ node: sib, wasDisabled: wasDisabled });
        try { sib.disabled = true; } catch (_) {}
      }
    }

    // Hard timeout handed to fn as an AbortSignal AND raced against fn() so
    // even a handler that ignores signal can never permanently lock the button.
    const tMs = (typeof o.timeoutMs === "number" && isFinite(o.timeoutMs)) ? o.timeoutMs : timeoutDefaults.writeMs;
    const ac = (tMs > 0 && typeof AbortController === "function") ? new AbortController() : null;
    let selfTimedOut = false;
    let timer = null;

    let res;
    let thrown = null;
    try {
      const fnPromise = Promise.resolve().then(function () {
        return fn(ac ? ac.signal : undefined);
      });
      if (tMs > 0) {
        // Prevent unhandled rejection if fnPromise rejects after timeout wins the race.
        fnPromise.catch(function () {});
        const timeoutPromise = new Promise(function (resolve) {
          timer = setTimeout(function () {
            selfTimedOut = true;
            if (ac) { try { ac.abort(); } catch (_) {} }
            resolve({
              ok: false,
              status: 0,
              data: null,
              error: timeoutMessage(tMs),
              errorKind: "timeout",
              timedOut: true,
              aborted: false,
            });
          }, tMs);
        });
        res = await Promise.race([fnPromise, timeoutPromise]);
      } else {
        res = await fnPromise;
      }
    } catch (err) {
      thrown = err instanceof Error ? err : new Error(String(err == null ? "Async action failed" : err));
    } finally {
      if (timer != null) { try { clearTimeout(timer); } catch (_) {} }
      if (busyEls) busyEls.delete(el);
      const resOk = !selfTimedOut && !thrown && !(res && typeof res === "object" && res.ok === false);
      const keepDisabled = Boolean(o.keepDisabledOnSuccess) && resOk;
      if (domOk) {
        try { el.innerHTML = originalHtml; } catch (_) {}
        try {
          el.removeAttribute("aria-busy");
          if (hasDataset) delete el.dataset.asyncBusy;
          if (el.classList && typeof el.classList.remove === "function") el.classList.remove("is-async-busy");
          el.disabled = keepDisabled ? true : prevDisabled;
        } catch (_) {}
      }
      for (let i = 0; i < lockedSiblings.length; i += 1) {
        const entry = lockedSiblings[i];
        try { entry.node.disabled = keepDisabled ? true : entry.wasDisabled; } catch (_) {}
      }
    }

    // Error surfacing: surface all non-skipped failures (including timeouts and
    // unexpected aborts) unless the caller explicitly opted into silentOnAbort.
    if (selfTimedOut || thrown || (res && typeof res === "object" && res.ok === false && !res.skipped)) {
      let errMsg;
      if (selfTimedOut) errMsg = timeoutMessage(tMs);
      else if (thrown) errMsg = String(thrown.message || thrown);
      else errMsg = String(res.error || ("HTTP " + (res.status || 0)));
      const silent = Boolean(o.silentOnAbort) && !selfTimedOut && res && typeof res === "object" && res.aborted === true;
      if (!silent) {
        if (typeof o.onError === "function") {
          try { o.onError(errMsg, thrown ? null : res); } catch (_) {}
        }
        if (o.toastOnError !== false) {
          showAsyncToast(errMsg, { kind: "error" });
        }
      }
    }

    if (thrown) {
      return {
        ok: false,
        status: 0,
        data: null,
        error: String(thrown.message || thrown),
        errorKind: "throw",
        timedOut: selfTimedOut,
        aborted: false,
        thrown: true,
        skipped: false,
      };
    }
    return res;
  }

  /* ------------------------------------------------------------------ *
   * createMonotonicLoader — request tokens + abort for tab/filter/detail
   * loads. A newer next() supersedes (and aborts) the previous request so a
   * slow stale response can never paint over fresher data.
   * ------------------------------------------------------------------ */
  function createMonotonicLoader(name) {
    let curSeq = 0;
    let activeAc = null;

    function safeAbort() {
      if (activeAc) { try { activeAc.abort(); } catch (_) {} }
      activeAc = null;
    }

    return {
      name: String(name == null ? "loader" : name),
      next: function () {
        safeAbort(); // supersede any previous in-flight request
        curSeq += 1;
        const mySeq = curSeq;
        const ac = (typeof AbortController === "function") ? new AbortController() : null;
        const myAc = ac;
        activeAc = ac;
        return {
          seq: mySeq,
          signal: ac ? ac.signal : undefined,
          isCurrent: function () { return mySeq === curSeq; },
          finish: function () { if (mySeq === curSeq && activeAc === myAc) activeAc = null; },
        };
      },
      abort: function () {
        safeAbort();
        curSeq += 1; // late settlements of the aborted request are ignored
      },
      isCurrent: function (seq) { return seq === curSeq; },
      inFlight: function () { return activeAc !== null; },
      currentSeq: function () { return curSeq; },
    };
  }

  /* ------------------------------------------------------------------ *
   * createSingleFlightPoller — wraps a periodic callback with a single-flight
   * lock and a document.hidden pause (deferred ticks replay via
   * resumeIfHidden(), e.g. from a visibilitychange listener).
   * ------------------------------------------------------------------ */
  function createSingleFlightPoller(fn, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const pauseWhenHidden = o.pauseWhenHidden !== false;
    let inFlight = false;
    let dirtyWhileHidden = false;
    let runs = 0;
    let skippedInFlight = 0;
    let skippedHidden = 0;

    function docHidden() {
      return typeof document !== "undefined" && document.hidden === true;
    }

    function tick(arg) {
      if (inFlight) {
        skippedInFlight += 1;
        return Promise.resolve({ ok: false, skipped: true, reason: "in-flight" });
      }
      if (pauseWhenHidden && docHidden()) {
        dirtyWhileHidden = true;
        skippedHidden += 1;
        return Promise.resolve({ ok: false, skipped: true, reason: "hidden" });
      }
      inFlight = true;
      runs += 1;
      return Promise.resolve()
        .then(function () { return fn(arg); })
        .then(function (res) {
          inFlight = false;
          return res;
        }, function (err) {
          inFlight = false;
          // The poller never rejects: a throwing callback becomes a structured
          // failure so setInterval-style callers stay stable.
          return {
            ok: false,
            error: String((err && err.message) || err || "Poll tick failed"),
            errorKind: "throw",
            thrown: true,
            skipped: false,
          };
        });
    }

    function resumeIfHidden() {
      if (!dirtyWhileHidden) return Promise.resolve({ ok: false, skipped: true, reason: "clean" });
      if (docHidden()) return Promise.resolve({ ok: false, skipped: true, reason: "hidden" });
      dirtyWhileHidden = false;
      return tick();
    }

    return {
      tick: tick,
      resumeIfHidden: resumeIfHidden,
      stats: function () {
        return {
          runs: runs,
          skippedInFlight: skippedInFlight,
          skippedHidden: skippedHidden,
          inFlight: inFlight,
          dirtyWhileHidden: dirtyWhileHidden,
        };
      },
    };
  }

  /* ------------------------------------------------------------------ *
   * Injected stylesheet for the async-* classes (once, lazily, on first
   * DOM render). Theme variables keep it WCAG AA in both Dark and Light.
   * ------------------------------------------------------------------ */
  const ASYNC_UX_STYLE_ID = "wolfeden-async-ux-styles";
  let stylesInjected = false;

  const ASYNC_UX_CSS = [
    ".async-btn-spinner{display:inline-block;width:12px;height:12px;margin-right:6px;vertical-align:-2px;border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:asyncUXSpin .7s linear infinite;opacity:.85}",
    "@keyframes asyncUXSpin{to{transform:rotate(360deg)}}",
    ".is-async-busy{opacity:.72;cursor:progress}",
    ".rotation-toast.async-toast-error{border-left-color:var(--danger,#e47470)}",
    ".rotation-toast.async-toast-warn{border-left-color:var(--warn,#e8b85c)}",
    ".rotation-toast.async-toast-ok{border-left-color:var(--ok,#6bc48c)}",
    ".async-toast-retry{flex:0 0 auto;align-self:center;padding:3px 10px;border-radius:8px;border:1px solid var(--border-strong,#4a3f35);background:var(--hover,transparent);color:var(--text);font-size:11.5px;cursor:pointer}",
    ".async-toast-retry:hover{border-color:var(--claude,#e89c52)}",
    ".async-timeout-banner{display:flex;align-items:flex-start;gap:10px;padding:9px 12px;margin:0 0 10px;border-radius:10px;border:1px solid var(--border-strong,#4a3f35);border-left:3px solid var(--danger,#e47470);background:rgba(228,116,112,.10);color:var(--text);font-size:12.5px;line-height:1.45}",
    ".async-timeout-banner.is-warn{border-left-color:var(--warn,#e8b85c);background:rgba(232,184,92,.10)}",
    ".async-timeout-banner.is-ok{border-left-color:var(--ok,#6bc48c);background:rgba(107,196,140,.10)}",
    ".async-banner-body{flex:1 1 auto;min-width:0}",
    ".async-banner-title{font-weight:600;margin-bottom:2px}",
    ".async-banner-message{word-break:break-word}",
    ".async-banner-actions{flex:0 0 auto;display:flex;gap:6px;align-items:center}",
    ".async-banner-retry,.async-banner-dismiss{padding:3px 10px;border-radius:8px;border:1px solid var(--border-strong,#4a3f35);background:var(--elevated,#2c2520);color:var(--text);font-size:11.5px;cursor:pointer}",
    ".async-banner-retry:hover,.async-banner-dismiss:hover{border-color:var(--claude,#e89c52)}",
    ".async-staged-banner{display:flex;flex-direction:column;gap:4px;padding:9px 12px;margin:0 0 10px;border-radius:10px;border:1px solid var(--border-strong,#4a3f35);border-left:3px solid var(--claude,#e89c52);background:var(--elevated,#2c2520);color:var(--text);font-size:12.5px;line-height:1.45}",
    ".async-staged-banner[data-stage=\"failed\"]{border-left-color:var(--danger,#e47470)}",
    ".async-staged-banner[data-stage=\"complete\"]{border-left-color:var(--ok,#6bc48c)}",
    ".async-staged-head{display:flex;align-items:center;gap:8px}",
    ".async-staged-label{font-weight:600;flex:1 1 auto;min-width:0}",
    ".async-staged-steps{display:flex;gap:6px;align-items:center;flex-wrap:wrap}",
    ".async-staged-step{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:999px;border:1px solid var(--border-strong,#4a3f35);font-size:11px;color:var(--muted)}",
    ".async-staged-step::before{content:\"\";width:7px;height:7px;border-radius:50%;background:currentColor;opacity:.45}",
    ".async-staged-step[data-step-state=\"done\"]{color:var(--ok,#6bc48c);border-color:var(--ok,#6bc48c)}",
    ".async-staged-step[data-step-state=\"done\"]::before{opacity:1}",
    ".async-staged-step[data-step-state=\"active\"]{color:var(--text);border-color:var(--claude,#e89c52);font-weight:600}",
    ".async-staged-step[data-step-state=\"active\"]::before{background:var(--claude,#e89c52);opacity:1;animation:asyncUXPulse 1.1s ease-in-out infinite}",
    ".async-staged-step.is-failed{color:var(--danger,#e47470);border-color:var(--danger,#e47470);font-weight:600}",
    ".async-staged-step.is-failed::before{background:var(--danger,#e47470);opacity:1;animation:none}",
    "@keyframes asyncUXPulse{0%,100%{opacity:1}50%{opacity:.35}}",
    ".async-staged-detail{color:var(--muted);font-size:11.5px;word-break:break-word}",
    ".is-async-loading{position:relative}",
    ".async-header-spinner{display:inline-flex;align-items:center;margin-left:8px;padding:2px 9px;border-radius:999px;border:1px solid var(--border-strong,#4a3f35);background:var(--elevated,#2c2520);color:var(--muted);font-size:11px;vertical-align:middle}",
  ].join("\n");

  function ensureAsyncStyles() {
    if (stylesInjected) return;
    if (typeof document === "undefined" || !document.head) return;
    try {
      if (document.getElementById(ASYNC_UX_STYLE_ID)) { stylesInjected = true; return; }
      const style = document.createElement("style");
      style.id = ASYNC_UX_STYLE_ID;
      style.textContent = ASYNC_UX_CSS;
      document.head.appendChild(style);
      stylesInjected = true;
    } catch (_) {}
  }

  /* ------------------------------------------------------------------ *
   * showAsyncToast — accessible toast in #rotationToastHost, deduped for 2s
   * per identical message. opts: kind ("error"|"warn"|"ok"), retryFn,
   * durationMs (default 9000 error / 6000 warn|ok).
   * ------------------------------------------------------------------ */
  const toastSeen = new Map();
  const TOAST_DEDUP_MS = 2000;

  function getToastHost() {
    if (typeof document === "undefined" || !document.body) return null;
    let host = document.getElementById("rotationToastHost");
    if (!host) {
      host = document.createElement("div");
      host.id = "rotationToastHost";
      host.className = "rotation-toast-host";
      host.setAttribute("aria-live", "polite");
      document.body.appendChild(host);
    }
    return host;
  }

  function normalizeKind(kind) {
    const k = String(kind == null ? "error" : kind);
    return ["error", "warn", "ok"].indexOf(k) >= 0 ? k : "error";
  }

  function showAsyncToast(message, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const text = String(message == null ? "" : message);
    if (!text || typeof document === "undefined") return null;
    try {
      const kind = normalizeKind(o.kind);
      const now = Date.now();
      const seen = toastSeen.get(text);
      if (seen && (now - seen) < TOAST_DEDUP_MS) return null;
      toastSeen.set(text, now);
      if (toastSeen.size > 64) {
        toastSeen.forEach(function (ts, key) {
          if ((now - ts) >= TOAST_DEDUP_MS) toastSeen.delete(key);
        });
      }

      ensureAsyncStyles();
      const host = getToastHost();
      if (!host) return null;

      const toast = document.createElement("div");
      toast.className = "rotation-toast async-toast-" + kind;
      toast.setAttribute("role", kind === "error" ? "alert" : "status");

      const textEl = document.createElement("div");
      textEl.className = "rotation-toast-text";
      textEl.textContent = text;
      toast.appendChild(textEl);

      let removed = false;
      function removeToast() {
        if (removed) return;
        removed = true;
        if (toast.parentNode) toast.parentNode.removeChild(toast);
      }

      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "rotation-toast-close";
      closeBtn.setAttribute("aria-label", "Dismiss");
      closeBtn.textContent = "×";
      closeBtn.addEventListener("click", removeToast);
      toast.appendChild(closeBtn);

      if (typeof o.retryFn === "function") {
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "async-toast-retry";
        retryBtn.textContent = "Retry";
        retryBtn.addEventListener("click", function () {
          removeToast();
          try { o.retryFn(); } catch (_) {}
        });
        toast.insertBefore(retryBtn, closeBtn);
      }

      host.appendChild(toast);
      const durationMs = (typeof o.durationMs === "number" && o.durationMs >= 0)
        ? o.durationMs
        : (kind === "error" ? 9000 : 6000);
      if (durationMs > 0) setTimeout(removeToast, durationMs);
      return toast;
    } catch (_) {
      return null;
    }
  }

  /* ------------------------------------------------------------------ *
   * renderAsyncStatusBanner — inline status/timeout/retry banner that is
   * upserted as a child of containerEl so sibling stale data stays intact.
   * ------------------------------------------------------------------ */
  function findOwnedBannerChild(containerEl, className, bannerId) {
    const kids = containerEl.children || [];
    let firstMatch = null;
    for (let i = 0; i < kids.length; i += 1) {
      const k = kids[i];
      if (!k || !k.classList || !k.classList.contains(className)) continue;
      if (bannerId) {
        if (k.getAttribute("data-async-banner-id") === bannerId) return k;
      } else if (!firstMatch) {
        firstMatch = k;
      }
    }
    return bannerId ? null : firstMatch;
  }

  function removeChildEl(el) {
    if (el && el.parentNode) el.parentNode.removeChild(el);
  }

  function renderAsyncStatusBanner(containerEl, opts) {
    if (!containerEl || typeof containerEl.querySelector !== "function" || typeof document === "undefined") return null;
    const o = opts && typeof opts === "object" ? opts : null;
    const bannerId = o && o.id != null ? String(o.id) : "";
    const existing = findOwnedBannerChild(containerEl, "async-timeout-banner", bannerId);

    if (!o || !o.visible) {
      removeChildEl(existing);
      return null;
    }

    ensureAsyncStyles();
    let banner = existing;
    if (!banner) {
      banner = document.createElement("div");
      banner.className = "async-timeout-banner";
      if (bannerId) banner.setAttribute("data-async-banner-id", bannerId);
      // Prepend so the banner sits above stale list/KPI content, which we
      // deliberately never touch.
      if (containerEl.firstChild) containerEl.insertBefore(banner, containerEl.firstChild);
      else containerEl.appendChild(banner);
    }
    banner.setAttribute("role", "alert");
    const kind = normalizeKind(o.kind);
    if (banner.classList) {
      banner.classList.toggle("is-warn", kind === "warn");
      banner.classList.toggle("is-ok", kind === "ok");
    }

    // Rebuild only this banner's own content.
    banner.textContent = "";
    const body = document.createElement("div");
    body.className = "async-banner-body";
    if (o.title != null && String(o.title) !== "") {
      const titleEl = document.createElement("div");
      titleEl.className = "async-banner-title";
      titleEl.textContent = String(o.title);
      body.appendChild(titleEl);
    }
    if (o.message != null && String(o.message) !== "") {
      const msgEl = document.createElement("div");
      msgEl.className = "async-banner-message";
      msgEl.textContent = String(o.message);
      body.appendChild(msgEl);
    }
    banner.appendChild(body);

    const actions = document.createElement("div");
    actions.className = "async-banner-actions";
    if (typeof o.onRetry === "function") {
      const retryBtn = document.createElement("button");
      retryBtn.type = "button";
      retryBtn.className = "async-banner-retry";
      retryBtn.setAttribute("data-async-retry", "1");
      retryBtn.textContent = o.retryLabel != null ? String(o.retryLabel) : "Retry";
      retryBtn.addEventListener("click", function () {
        try { o.onRetry(); } catch (_) {}
      });
      actions.appendChild(retryBtn);
    }
    const dismissBtn = document.createElement("button");
    dismissBtn.type = "button";
    dismissBtn.className = "async-banner-dismiss";
    dismissBtn.setAttribute("data-async-dismiss", "1");
    dismissBtn.textContent = o.dismissLabel != null ? String(o.dismissLabel) : "Dismiss";
    dismissBtn.addEventListener("click", function () {
      removeChildEl(banner);
      if (typeof o.onDismiss === "function") {
        try { o.onDismiss(); } catch (_) {}
      }
    });
    actions.appendChild(dismissBtn);
    banner.appendChild(actions);
    return banner;
  }

  /* ------------------------------------------------------------------ *
   * renderStagedProgressBanner / updateStagedJob — SSE-driven staged
   * progress (Accepted -> Running -> Complete/Failed) with a small registry
   * so live handlers can patch a job by id.
   * ------------------------------------------------------------------ */
  const stagedJobRegistry = new Map();
  const STAGED_AUTO_DISMISS_MS = 3000;

  function mergeStageOpts(base, patch) {
    const out = {};
    const bk = Object.keys(base || {});
    for (let i = 0; i < bk.length; i += 1) out[bk[i]] = base[bk[i]];
    const pk = Object.keys(patch || {});
    for (let j = 0; j < pk.length; j += 1) {
      if (patch[pk[j]] !== undefined) out[pk[j]] = patch[pk[j]];
    }
    return out;
  }

  function renderStagedProgressBanner(containerEl, opts) {
    if (!containerEl || typeof containerEl.querySelector !== "function" || typeof document === "undefined") return null;
    const o = opts && typeof opts === "object" ? opts : {};
    const jobId = o.jobId != null ? String(o.jobId) : "";
    const rawStage = String(o.stage == null ? "accepted" : o.stage).toLowerCase();
    const stage = ["accepted", "running", "complete", "failed"].indexOf(rawStage) >= 0 ? rawStage : "accepted";

    if (!o.visible) {
      removeChildEl(findOwnedBannerChild(containerEl, "async-staged-banner", jobId));
      if (jobId) {
        const prevEntry = stagedJobRegistry.get(jobId);
        if (prevEntry && prevEntry.timer) clearTimeout(prevEntry.timer);
        stagedJobRegistry.delete(jobId);
      }
      return null;
    }

    // Registry entry so updateStagedJob(jobId, patch) can drive live updates.
    let entry = jobId ? stagedJobRegistry.get(jobId) : null;
    if (jobId) {
      if (entry && entry.timer) { clearTimeout(entry.timer); entry.timer = null; }
      entry = { containerEl: containerEl, opts: mergeStageOpts(entry ? entry.opts : {}, o), timer: null };
      stagedJobRegistry.set(jobId, entry);
    }

    ensureAsyncStyles();
    let banner = findOwnedBannerChild(containerEl, "async-staged-banner", jobId);
    if (!banner) {
      banner = document.createElement("div");
      banner.className = "async-staged-banner";
      if (jobId) banner.setAttribute("data-async-banner-id", jobId);
      if (containerEl.firstChild) containerEl.insertBefore(banner, containerEl.firstChild);
      else containerEl.appendChild(banner);
    }
    banner.setAttribute("data-stage", stage);
    banner.setAttribute("aria-live", "polite");

    // Rebuild only this banner's own content.
    banner.textContent = "";
    const head = document.createElement("div");
    head.className = "async-staged-head";
    if (o.label != null && String(o.label) !== "") {
      const labelEl = document.createElement("div");
      labelEl.className = "async-staged-label";
      labelEl.textContent = String(o.label);
      head.appendChild(labelEl);
    }
    const dismissBtn = document.createElement("button");
    dismissBtn.type = "button";
    dismissBtn.className = "async-banner-dismiss";
    dismissBtn.setAttribute("aria-label", "Dismiss progress banner");
    dismissBtn.textContent = "Dismiss";
    dismissBtn.addEventListener("click", function () {
      if (entry && entry.timer) clearTimeout(entry.timer);
      if (jobId) stagedJobRegistry.delete(jobId);
      removeChildEl(banner);
      if (typeof o.onDismiss === "function") {
        try { o.onDismiss(); } catch (_) {}
      }
    });
    head.appendChild(dismissBtn);
    banner.appendChild(head);

    const stepsEl = document.createElement("div");
    stepsEl.className = "async-staged-steps";
    const currentIdx = stage === "accepted" ? 0 : (stage === "running" ? 1 : 2);
    const stepDefs = [
      { key: "accepted", label: "Accepted" },
      { key: "running", label: "Running" },
      { key: "complete", label: stage === "failed" ? "Failed" : "Complete" },
    ];
    for (let i = 0; i < stepDefs.length; i += 1) {
      const stepEl = document.createElement("span");
      stepEl.className = "async-staged-step";
      stepEl.setAttribute("data-step", stepDefs[i].key);
      const state = i < currentIdx ? "done" : (i === currentIdx ? "active" : "pending");
      stepEl.setAttribute("data-step-state", state);
      if (stage === "failed" && i === 2) stepEl.classList.add("is-failed");
      stepEl.textContent = stepDefs[i].label;
      stepsEl.appendChild(stepEl);
    }
    banner.appendChild(stepsEl);

    if (o.detail != null && String(o.detail) !== "") {
      const detailEl = document.createElement("div");
      detailEl.className = "async-staged-detail";
      detailEl.textContent = String(o.detail);
      banner.appendChild(detailEl);
    }

    // Optional auto-dismiss once the job completes.
    if (entry && stage === "complete" && o.autoDismissOnComplete) {
      const bannerRef = banner;
      const jobKey = jobId;
      entry.timer = setTimeout(function () {
        removeChildEl(bannerRef);
        if (jobKey) stagedJobRegistry.delete(jobKey);
      }, STAGED_AUTO_DISMISS_MS);
    }
    return banner;
  }

  function updateStagedJob(jobId, patch) {
    const key = String(jobId == null ? "" : jobId);
    if (!key) return null;
    const entry = stagedJobRegistry.get(key);
    if (!entry) return null;
    entry.opts = mergeStageOpts(entry.opts, patch || {});
    return renderStagedProgressBanner(entry.containerEl, entry.opts);
  }

  /* ------------------------------------------------------------------ *
   * setHeaderLoading — subtle loading pill on any view header without
   * hiding stale content.
   * ------------------------------------------------------------------ */
  function findDirectChildByClass(parent, className) {
    const kids = parent.children || [];
    for (let i = 0; i < kids.length; i += 1) {
      if (kids[i] && kids[i].classList && kids[i].classList.contains(className)) return kids[i];
    }
    return null;
  }

  function setHeaderLoading(el, isLoading) {
    if (!el || typeof el.setAttribute !== "function" || typeof document === "undefined") return;
    try {
      if (isLoading) {
        ensureAsyncStyles();
        if (el.classList) el.classList.add("is-async-loading");
        if (!findDirectChildByClass(el, "async-header-spinner")) {
          const pill = document.createElement("span");
          pill.className = "async-header-spinner";
          pill.setAttribute("role", "status");
          const spin = document.createElement("span");
          spin.className = "async-btn-spinner";
          spin.setAttribute("aria-hidden", "true");
          pill.appendChild(spin);
          pill.appendChild(document.createTextNode("Loading"));
          el.appendChild(pill);
        }
      } else {
        if (el.classList) el.classList.remove("is-async-loading");
        removeChildEl(findDirectChildByClass(el, "async-header-spinner"));
      }
    } catch (_) {}
  }

  /* ------------------------------------------------------------------ *
   * Optimistic reply matching helpers (wp-06a.34).
   * Pure functions shared with index.html and Node unit tests so
   * "timeout"/"failed" optimistic bubbles reconcile reliably even when
   * the server prepends runtime banners ([Pulse:], [Project Inbox:],
   * [Channels:], [WolfeDen Maintenance Mode...]) or continuity preambles.
   * ------------------------------------------------------------------ */
  const OPTIMISTIC_BANNER_RE = /^(?:\[Pulse:[^\r\n\]]*\]|\[Project Inbox:[^\]]*\]|\[Channels:[^\]]*\]|\[\s*(?:WolfeDen\s+)?Maintenance Mode[^\]]*\])(?:[ \t]*\r?\n|[ \t]+|$)/i;

  function stripOptimisticTurnPrefixes(rawText) {
    let text = String(rawText == null ? "" : rawText);
    while (text) {
      const trimmedLead = text.replace(/^\s+/, "");
      const m = trimmedLead.match(OPTIMISTIC_BANNER_RE);
      if (!m) return trimmedLead;
      text = trimmedLead.slice(m[0].length);
    }
    return text;
  }

  function normalizeOptimisticText(text) {
    return String(text == null ? "" : text).replace(/\s+/g, " ").trim();
  }

  function matchOptimisticReplyItem(entry, serverItem) {
    if (!entry || !serverItem || serverItem.kind !== "user") return false;
    const entryCid = String(entry.clientMsgId || entry.client_msg_id || "").trim();
    const itemCid = String(serverItem.client_msg_id || serverItem.clientMsgId || "").trim();
    if (entryCid && itemCid && entryCid === itemCid) return true;

    const rawServer = String(serverItem.text || "");
    const normFull = normalizeOptimisticText(rawServer);
    const strippedServer = stripOptimisticTurnPrefixes(rawServer);
    const normStripped = normalizeOptimisticText(strippedServer);
    if (!normFull && !normStripped) return false;

    const candidates = [];
    const normMsg = normalizeOptimisticText(entry.message || "");
    if (normMsg) candidates.push(normMsg);
    const normRaw = normalizeOptimisticText(entry.rawMsg || "");
    if (normRaw && candidates.indexOf(normRaw) === -1) candidates.push(normRaw);

    for (let i = 0; i < candidates.length; i += 1) {
      const cand = candidates[i];
      if (normFull === cand || normStripped === cand) return true;
      // Match server-wrapped prompts (e.g. continuity / rotation preambles ending in User/New message).
      if (cand.length >= 2) {
        if (normStripped.endsWith(" " + cand) || normFull.endsWith(" " + cand)) return true;
        if (strippedServer.trim().endsWith("\n" + cand)) return true;
      }
    }
    return false;
  }

  const api = {
    DEFAULT_READ_TIMEOUT_MS: DEFAULT_READ_TIMEOUT_MS,
    DEFAULT_WRITE_TIMEOUT_MS: DEFAULT_WRITE_TIMEOUT_MS,
    getDefaultTimeouts: getDefaultTimeouts,
    setDefaultTimeouts: setDefaultTimeouts,
    apiFetchJson: apiFetchJson,
    withButtonBusy: withButtonBusy,
    createMonotonicLoader: createMonotonicLoader,
    createSingleFlightPoller: createSingleFlightPoller,
    showAsyncToast: showAsyncToast,
    renderAsyncStatusBanner: renderAsyncStatusBanner,
    renderStagedProgressBanner: renderStagedProgressBanner,
    updateStagedJob: updateStagedJob,
    setHeaderLoading: setHeaderLoading,
    ensureAsyncStyles: ensureAsyncStyles,
    stripOptimisticTurnPrefixes: stripOptimisticTurnPrefixes,
    matchOptimisticReplyItem: matchOptimisticReplyItem,
  };

  return api;
});