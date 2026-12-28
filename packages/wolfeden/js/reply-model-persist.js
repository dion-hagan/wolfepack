/* Reply Model Persist (wp-06a.45) — saves a #replyModel / #replyEffort change
 * to the active thread's meta.json the moment it changes (brg_1be87628d9:
 * switching an Alpha thread from codex-gpt to Antigravity Neon used to leave
 * the stale "model" in meta.json, so the next Bridge dispatch re-routed back
 * to Codex until a message was sent).
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfeDenReplyModelPersist`` for the thin host wiring in
 * packages/wolfeden/index.html (Monolith Freeze §22 — the host only carries
 * the ``<script src="/js/reply-model-persist.js">`` tag; the module attaches
 * its own change listeners beside the host's existing ones):
 *
 *   init(opts)                       inject {doc, fetchImpl, timeoutMs, getState} + boot
 *   onComposerOptsChange(changedId)  persist one changed select ("replyModel"/"replyEffort")
 *   showCue(text, kind)              transient pill: "saved" | "cue" | "error"
 *   hideCue()                        dismiss the pill now
 *   isReady()                        whether init() booted the module
 *   reset()                          detach listeners, clear state (tests)
 *   getState()                       cloned module state (tests)
 *
 * Contract (wp-06a.45):
 *   - Idle harness/claude thread -> ``PATCH /api/sessions/<id>`` with only the
 *     field the user actually changed (an empty model select means "Keep
 *     current" and is never sent; an empty effort is the legal "Default"),
 *     then mirror the values onto the local ``state.sessions`` entry +
 *     ``state.activeMeta`` and fade a "Saved" pill after ~2s.
 *   - Busy thread (status running/queued/starting, or a reply in flight) ->
 *     no PATCH; a subtle "Applies on send" cue instead. The reply payload
 *     still carries the select values, and the spawn now persists them
 *     server-side (wp-06a.45 backend half).
 *   - Antigravity IDE transcripts are read-only (the server 409s): skipped.
 *   - A stale response (a newer change fired mid-flight) never overwrites the
 *     newer local mirror or pill.
 *   - Every failure path is swallowed: persistence must never throw or break
 *     sending.
 *
 * CSS: packages/wolfeden/css/reply-model-persist.css (theme tokens only,
 * linked by the host page). tests/test_reply_model_and_agy_meta_persist.py
 * guards the contract.
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenReplyModelPersist = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const SELECT_IDS = ["replyModel", "replyEffort"];
  const PILL_ID = "replyModelPersistPill";
  const PILL_CLASS = "rmp-pill";
  const KIND_CLASSES = { saved: "is-saved", cue: "is-cue", error: "is-error" };
  const DEFAULT_TIMEOUT_MS = 8000;
  const PILL_FADE_MS = 2000;          // visible duration before the fade starts
  const PILL_FADE_TRANSITION_MS = 260; // must match the CSS opacity transition
  const BUSY_STATUSES = ["running", "queued", "starting"];

  // ---- module state (reset() clears everything; tests rely on this) ----
  let cfg = null;                 // {doc, fetchImpl, timeoutMs, getState}
  let booted = false;
  const handlers = {};            // select id -> {el, fn} attached change listeners
  let pillEl = null;
  let pillShowTimer = null;
  let pillHideTimer = null;
  let patchSeq = 0;               // sequence guard so stale PATCH replies drop
  let lastPatch = null;           // {url, body, status, ok, error, at} last attempt
  let lastApplied = null;         // {activeId, payload} last locally mirrored change
  let pillState = { text: "", kind: "", visible: false };

  // ---- small helpers ----

  function docOf() {
    if (cfg && cfg.doc && typeof cfg.doc === "object") return cfg.doc;
    return (root && root.document && typeof root.document === "object") ? root.document : null;
  }

  function getSelect(id) {
    const d = docOf();
    if (!d || typeof d.getElementById !== "function") return null;
    try {
      const e = d.getElementById(id);
      return (e && typeof e === "object") ? e : null;
    } catch (_) { return null; }
  }

  function hostGetState() {
    if (cfg && typeof cfg.getState === "function") {
      try { return cfg.getState() || null; } catch (_) { return null; }
    }
    try {
      // `state` is the host page's top-level const (index.html inline script,
      // global lexical scope). A bare read is safe from a change event because
      // every script has run by then; the typeof guard covers the standalone /
      // Node case where no such binding exists at all.
      /* global state */
      return (typeof state !== "undefined" && state && typeof state === "object") ? state : null;
    } catch (_) { return null; }
  }

  function findSession(st, activeId) {
    if (!st || typeof st !== "object") return null;
    const am = st.activeMeta;
    if (am && typeof am === "object" && am.id === activeId) return am;
    if (Array.isArray(st.sessions)) {
      for (let i = 0; i < st.sessions.length; i++) {
        const s = st.sessions[i];
        if (s && typeof s === "object" && s.id === activeId) return s;
      }
    }
    return null;
  }

  function sourceOf(meta, activeId) {
    if (meta && typeof meta.source === "string" && meta.source.trim()) return meta.source.trim();
    const id = String(activeId || "");
    const i = id.indexOf(":");
    return i > 0 ? id.slice(0, i) : "";
  }

  function isBusy(st, meta) {
    if (st && st.replyInFlight) return true;
    const status = String((meta && meta.status) || "").trim().toLowerCase();
    return BUSY_STATUSES.indexOf(status) !== -1;
  }

  function resolveFetch() {
    if (cfg && typeof cfg.fetchImpl === "function") return cfg.fetchImpl;
    if (root && typeof root.fetch === "function") return root.fetch;
    if (typeof fetch === "function") return fetch;
    return null;
  }

  // ---- transient pill (css/reply-model-persist.css styles .rmp-pill) ----

  function ensurePill() {
    if (pillEl && typeof pillEl === "object") return pillEl;
    const d = docOf();
    if (!d || typeof d.createElement !== "function") return null;
    let pill = null;
    try {
      if (typeof d.getElementById === "function") {
        const existing = d.getElementById(PILL_ID);
        if (existing && typeof existing === "object") pill = existing;
      }
    } catch (_) {}
    if (!pill) {
      try { pill = d.createElement("span"); } catch (_) { return null; }
      if (!pill || typeof pill !== "object") return null;
      try { pill.id = PILL_ID; } catch (_) {}
      pill.className = PILL_CLASS;
      try {
        if (typeof pill.setAttribute === "function") {
          pill.setAttribute("role", "status");
          pill.setAttribute("aria-live", "polite");
        }
      } catch (_) {}
    }
    // Anchor: right after the Model select's <label> inside .composer-bar-left;
    // fall back to #composerControls, then <body>. Never throws.
    let placed = false;
    try {
      const modelEl = getSelect("replyModel");
      const label = (modelEl && typeof modelEl.closest === "function") ? modelEl.closest("label") : null;
      if (label && label.parentNode && typeof label.parentNode.insertBefore === "function") {
        const ref = (label.nextSibling === undefined) ? null : label.nextSibling;
        label.parentNode.insertBefore(pill, ref);
        placed = true;
      }
    } catch (_) {}
    if (!placed) {
      try {
        const controls = (typeof d.getElementById === "function") ? d.getElementById("composerControls") : null;
        if (controls && typeof controls.appendChild === "function") { controls.appendChild(pill); placed = true; }
      } catch (_) {}
    }
    if (!placed) {
      try {
        if (d.body && typeof d.body.appendChild === "function") { d.body.appendChild(pill); placed = true; }
      } catch (_) {}
    }
    if (!placed) return null;
    pillEl = pill;
    return pillEl;
  }

  function showCue(text, kind) {
    const txt = String(text == null ? "" : text);
    const k = Object.prototype.hasOwnProperty.call(KIND_CLASSES, kind) ? kind : "cue";
    pillState = { text: txt, kind: k, visible: true };
    const pill = ensurePill();
    if (!pill) return;
    try {
      pill.textContent = txt;
      pill.className = PILL_CLASS + " is-visible " + (KIND_CLASSES[k] || "");
    } catch (_) {}
    if (pillShowTimer) { clearTimeout(pillShowTimer); pillShowTimer = null; }
    if (pillHideTimer) { clearTimeout(pillHideTimer); pillHideTimer = null; }
    try {
      pillShowTimer = setTimeout(function () { hideCue(); }, PILL_FADE_MS);
    } catch (_) {}
  }

  function hideCue() {
    if (pillShowTimer) { clearTimeout(pillShowTimer); pillShowTimer = null; }
    pillState.visible = false;
    const pill = pillEl;
    if (!pill || typeof pill !== "object") return;
    try { pill.className = PILL_CLASS; } catch (_) {}
    if (pillHideTimer) clearTimeout(pillHideTimer);
    try {
      pillHideTimer = setTimeout(function () {
        pillHideTimer = null;
        try { if (pillEl && !pillState.visible) pillEl.textContent = ""; } catch (_) {}
      }, PILL_FADE_TRANSITION_MS);
    } catch (_) {}
  }

  // ---- local state mirror ----

  function applyLocal(st, activeId, payload) {
    try {
      if (!st || typeof st !== "object") return;
      if (Array.isArray(st.sessions)) {
        for (let i = 0; i < st.sessions.length; i++) {
          const s = st.sessions[i];
          if (s && typeof s === "object" && s.id === activeId) {
            if ("model" in payload) s.model = payload.model;
            if ("effort" in payload) s.effort = payload.effort;
          }
        }
      }
      const am = st.activeMeta;
      if (am && typeof am === "object" && am.id === activeId) {
        if ("model" in payload) am.model = payload.model;
        if ("effort" in payload) am.effort = payload.effort;
      }
    } catch (_) {}
  }

  // ---- the PATCH itself ----

  function buildPayload(changedId) {
    const payload = {};
    const wantModel = !changedId || changedId === "replyModel";
    const wantEffort = !changedId || changedId === "replyEffort";
    if (wantModel) {
      const modelEl = getSelect("replyModel");
      const v = (modelEl && typeof modelEl.value === "string") ? modelEl.value.trim() : "";
      // "" means "Keep current" on non-harness sources: nothing to persist.
      if (v) payload.model = v;
    }
    if (wantEffort) {
      const effortEl = getSelect("replyEffort");
      if (effortEl && typeof effortEl.value === "string") {
        // "" is the legal "Default" (the server clears the stored override).
        payload.effort = effortEl.value.trim();
      }
    }
    return payload;
  }

  async function persist(activeId, st, payload) {
    const seq = ++patchSeq;
    const url = "/api/sessions/" + encodeURIComponent(activeId);
    const body = JSON.stringify(payload);
    const f = resolveFetch();
    if (!f) {
      lastPatch = { url: url, body: body, status: 0, ok: false, error: "no_fetch", at: Date.now() };
      showCue("Not saved", "error");
      return lastPatch;
    }
    const opts = { method: "PATCH", headers: { "Content-Type": "application/json" }, body: body };
    const timeoutMs = (cfg && typeof cfg.timeoutMs === "number" && cfg.timeoutMs > 0)
      ? cfg.timeoutMs : DEFAULT_TIMEOUT_MS;
    let ctrl = null;
    try {
      if (typeof AbortController === "function") {
        ctrl = new AbortController();
        opts.signal = ctrl.signal;
      }
    } catch (_) { ctrl = null; }
    let timer = null;
    if (ctrl) {
      try {
        timer = setTimeout(function () { try { ctrl.abort(); } catch (_) {} }, timeoutMs);
      } catch (_) { timer = null; }
    }
    let res = null;
    let errorText = "";
    try {
      res = await f(url, opts);
    } catch (err) {
      errorText = (err && err.message) ? String(err.message) : "network error";
    }
    if (timer) { try { clearTimeout(timer); } catch (_) {} }
    let status = 0;
    let ok = false;
    if (res && typeof res === "object") {
      status = Number(res.status) || 0;
      ok = Boolean(res.ok);
      if (!ok && !errorText) {
        errorText = "HTTP " + status;
        try {
          if (typeof res.json === "function") {
            const data = await res.json();
            if (data && typeof data.error === "string" && data.error.trim()) errorText = data.error.trim();
          }
        } catch (_) {}
      }
    } else if (!errorText) {
      errorText = "empty response";
    }
    lastPatch = { url: url, body: body, status: status, ok: ok, error: errorText, at: Date.now() };
    if (seq !== patchSeq) return lastPatch;  // a newer change owns the UI now
    // Re-read the host state: the user may have switched threads mid-flight.
    const stNow = hostGetState() || st;
    if (ok) {
      // Only a server-accepted PATCH may mirror onto local state — a rejected
      // one must leave the UI showing what meta.json actually holds.
      applyLocal(stNow, activeId, payload);
      lastApplied = { activeId: activeId, payload: Object.assign({}, payload) };
    }
    const stillActive = String((stNow && stNow.activeId) || "").trim() === activeId;
    if (!stillActive) return lastPatch;
    if (ok) showCue("Saved", "saved");
    else showCue("Not saved", "error");
    return lastPatch;
  }

  // ---- public entry ----

  async function onComposerOptsChange(changedId) {
    try {
      const st = hostGetState();
      if (!st || typeof st !== "object") return { ok: false, reason: "no_state" };
      const activeId = String(st.activeId || "").trim();
      if (!activeId || st.activeCouncilId) return { ok: false, reason: "no_active_thread" };
      const meta = findSession(st, activeId);
      if (sourceOf(meta, activeId) === "antigravity") return { ok: false, reason: "read_only_source" };
      const payload = buildPayload(changedId);
      if (!Object.keys(payload).length) return { ok: false, reason: "nothing_to_persist" };
      if (isBusy(st, meta)) {
        showCue("Applies on send", "cue");
        return { ok: false, reason: "busy", payload: Object.assign({}, payload) };
      }
      await persist(activeId, st, payload);
      return { ok: true, activeId: activeId, payload: Object.assign({}, payload) };
    } catch (_) {
      return { ok: false, reason: "error" };
    }
  }

  // ---- boot / teardown ----

  function attachListeners() {
    SELECT_IDS.forEach(function (id) {
      if (handlers[id]) return;
      const sel = getSelect(id);
      if (!sel || typeof sel.addEventListener !== "function") return;
      const fn = function () {
        try {
          const p = onComposerOptsChange(id);
          if (p && typeof p.catch === "function") p.catch(function () {});
        } catch (_) {}
      };
      try {
        sel.addEventListener("change", fn);
        handlers[id] = { el: sel, fn: fn };
      } catch (_) {}
    });
  }

  function init(opts) {
    opts = (opts && typeof opts === "object") ? opts : {};
    cfg = Object.assign({}, cfg || {}, opts);
    if (!cfg.timeoutMs) cfg.timeoutMs = DEFAULT_TIMEOUT_MS;
    attachListeners();
    booted = true;
    return api;
  }

  function reset() {
    Object.keys(handlers).forEach(function (id) {
      const rec = handlers[id];
      try {
        if (rec && rec.el && typeof rec.el.removeEventListener === "function") {
          rec.el.removeEventListener("change", rec.fn);
        }
      } catch (_) {}
      delete handlers[id];
    });
    if (pillShowTimer) { clearTimeout(pillShowTimer); pillShowTimer = null; }
    if (pillHideTimer) { clearTimeout(pillHideTimer); pillHideTimer = null; }
    try { if (pillEl && typeof pillEl.remove === "function") pillEl.remove(); } catch (_) {}
    pillEl = null;
    patchSeq = 0;
    lastPatch = null;
    lastApplied = null;
    pillState = { text: "", kind: "", visible: false };
    booted = false;
    cfg = null;
  }

  function getState() {
    return {
      booted: booted,
      attachedIds: Object.keys(handlers),
      patchSeq: patchSeq,
      lastPatch: lastPatch ? Object.assign({}, lastPatch) : null,
      lastApplied: lastApplied
        ? { activeId: lastApplied.activeId, payload: Object.assign({}, lastApplied.payload) }
        : null,
      pill: { text: pillState.text, kind: pillState.kind, visible: pillState.visible },
      busyStatuses: BUSY_STATUSES.slice(),
    };
  }

  const api = {
    init: init,
    reset: reset,
    isReady: function () { return booted; },
    onComposerOptsChange: onComposerOptsChange,
    showCue: showCue,
    hideCue: hideCue,
    getState: getState,
    PILL_ID: PILL_ID,
    PILL_CLASS: PILL_CLASS,
    BUSY_STATUSES: BUSY_STATUSES.slice(),
  };

  // Auto-boot in the browser (index.html parses the composer before this
  // script). Node tests require() the module without a document and init()
  // explicitly.
  if (root && typeof root.document !== "undefined" && root.document
      && typeof root.document.getElementById === "function") {
    try { init({}); } catch (_) { /* best-effort */ }
  }

  return api;
});