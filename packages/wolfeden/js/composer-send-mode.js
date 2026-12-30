/* Composer Send Now / Send Later delivery UI (wp-06a.43 Slice 2) — the
 * authoritative queued-message tray + composer split-mode affordance wired to
 * the Slice 1 delivery API: ``GET/POST /api/sessions/<id>/queue``,
 * ``PATCH /api/sessions/<id>/queue/<item_id>`` and
 * ``DELETE /api/sessions/<id>/queue/<item_id>`` (packages/wolfeden/queue_triage*.py).
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfeDenSendMode`` for the two-line host wiring in
 * packages/wolfeden/index.html (Monolith Freeze §22 — no inline logic grows):
 *
 *   init(opts)                          inject {doc, fetchImpl, timeoutMs, threadId} + boot
 *   onThreadSwitch(threadId)            hydrate the delivery tray for a thread
 *   refresh()                           force a re-hydrate of the current thread
 *   setMode(mode) / getSelectedMode()   the Send Now / Send Later split affordance
 *   syncBusy()                          recompute the busy cue (idempotent)
 *   getState()                          deep-cloned module state (tests)
 *
 * Pure helpers (DOM-free, Node-testable):
 *   formatDeliveryBadge(item)           plain-English {state, label, tone}
 *   deriveDeliveryState(item)           mirrors queue_triage._compute_delivery_state
 *   normalizeDeliveryMode(raw)          'send_now' | 'send_later'
 *   toggleDeliveryMode(mode)            the opposite mode
 *   validateEditDraft(raw)              inline-edit validator {ok, error, value}
 *   describeBusyCue(isBusy, mode)       the cue label beside the Send button
 *   buildQueueUrl(tid) / buildItemUrl(tid, itemId)
 *   isComposerItem(item) / oneLine(v) / threadOfKey(key) / buildCountsText(list)
 *   buildRow(doc, item)                 DOM row builder (injected document)
 *
 * Contract (wp-06a.43 Slice 2):
 *   - The split affordance is injected as the FIRST child of
 *     .composer-action-morph (beside #composerStopBtn / #replySend) and the
 *     tray card is injected immediately before .composer-box. No existing
 *     mounted composer node (IDs like #replyInput, #replySend,
 *     #queuedMessagesBar) is ever removed, replaced or re-parented.
 *   - The busy cue reads #composerStopBtn's inline display (the host toggles
 *     it in syncComposerActionMorph): idle -> "Sends immediately", busy +
 *     Send Now -> "Sending on next turn", busy + Send Later ->
 *     "Held (Send Later)".
 *   - Every dynamic string is assigned through textContent / .value / .title /
 *     setAttribute on createElement nodes. This module has ZERO HTML-string
 *     rendering paths, so queued text can never execute as markup.
 *   - Row actions (Edit / Save / Cancel / Hold / Send Now / Remove / Refresh)
 *     delegate through one click listener keyed on [data-wd-sm-action].
 *     Save validates the draft, then PATCHes {"prompt": ...}; the toggle
 *     PATCHes {"delivery_mode": ...}; Remove DELETEs the item. Server refusals
 *     surface as a one-line tray status and a re-hydrate.
 *   - When the selected mode is send_later and the host mirrors a local
 *     enqueue (WolfeDenComposerQueue.onLocalEnqueue), the mirrored server
 *     item is best-effort PATCHed to send_later through an idempotent
 *     wrapper; the host path always runs first and is never broken.
 *   - MutationObserver discipline: the #composerStopBtn observer uses an
 *     explicit attributeFilter (["style"]); the #queuedMessagesBar observer
 *     is childList/subtree only and re-hydrates debounced. Renders batch on
 *     requestAnimationFrame and the _syncing flag blocks re-entrant passes.
 *
 * CSS: packages/wolfeden/css/composer-send-mode.css (theme tokens only,
 * linked by the host page).
 * tests/test_wp_06a_43_send_now_later_ui.py guards the contract.
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenSendMode = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const TRAY_ID = "composerSendModeTray";
  const SEG_ID = "composerSendModeSeg";
  const CUE_ID = "composerSendModeCue";
  const MODE_LS_KEY = "wolfeden_composer_send_mode";
  const DEFAULT_TIMEOUT_MS = 15000;
  const MAX_TEXT_LEN = 32000;
  const PREVIEW_LEN = 180;
  const HYDRATE_DEBOUNCE_MS = 1200;
  const SEND_NOW = "send_now";
  const SEND_LATER = "send_later";

  // Mirrors queue_triage.DELIVERY_STATE_LABELS (backend stays the source of
  // truth; the server sends delivery_label on every item and this is only the
  // fallback when a label is missing).
  const DELIVERY_LABELS = {
    queued_next_turn: "Sending on next turn",
    held_send_later: "Held (Send Later)",
    delivering: "Sending now...",
    delivered: "Delivered",
    cancelled: "Cancelled",
  };
  const TONE_BY_STATE = {
    queued_next_turn: "next",
    held_send_later: "held",
    delivering: "busy",
    delivered: "muted",
    cancelled: "muted",
  };

  // ---- module state (reset() clears every field; tests rely on this) ----
  let cfg = null;                 // {doc, fetchImpl, timeoutMs}
  let booted = false;
  let bootWaiting = false;
  let _syncing = false;           // re-entrancy guard for render passes
  let renderQueued = false;
  let threadId = "";              // session thread the tray belongs to ("" = none)
  let busy = false;               // agent busy (Stop button visible)
  let selectedMode = SEND_NOW;    // split-affordance selection for the next enqueue
  let items = [];                 // server composer items (display dicts, server order)
  let errorText = "";             // one-line tray status ("" = none)
  let editingId = "";             // item id currently inline-edited ("" = none)
  let editDraft = "";
  let editError = "";
  let mutatingId = "";            // item id with an in-flight PATCH/DELETE ("" = none)
  let hydrating = false;
  let lastHydrateAt = 0;
  let lastAutoHydrateAt = 0;
  let hydrateSeq = 0;
  let trayEl = null;
  let segEl = null;
  let cueEl = null;
  let trayTitleEl = null;
  let trayCountsEl = null;
  let trayStatusEl = null;
  let trayListEl = null;
  let stopBtnObserver = null;
  let barObserver = null;

  // ---- pure helpers (exported; DOM-free so Node tests can require this file) ----

  function normalizeDeliveryMode(raw) {
    const s = String(raw == null ? "" : raw).trim().toLowerCase();
    return s === SEND_LATER ? SEND_LATER : SEND_NOW;
  }

  function toggleDeliveryMode(raw) {
    return normalizeDeliveryMode(raw) === SEND_NOW ? SEND_LATER : SEND_NOW;
  }

  // Mirrors queue_triage._compute_delivery_state: cancelled/delivered/claimed
  // win, then deferred status or send_later mode, then next-turn queueing.
  function deriveDeliveryState(item) {
    const it = (item && typeof item === "object") ? item : {};
    const declared = String(it.delivery_state == null ? "" : it.delivery_state).trim();
    if (declared) return declared;
    const status = String(it.status == null ? "" : it.status).trim().toLowerCase();
    if (status === "cancelled") return "cancelled";
    if (status === "delivered") return "delivered";
    if (status === "claimed") return "delivering";
    if (status === "deferred" || normalizeDeliveryMode(it.delivery_mode) === SEND_LATER) {
      return "held_send_later";
    }
    return "queued_next_turn";
  }

  function formatDeliveryBadge(item) {
    const it = (item && typeof item === "object") ? item : {};
    const state = deriveDeliveryState(it);
    const label = String(it.delivery_label == null ? "" : it.delivery_label).trim()
      || DELIVERY_LABELS[state]
      || "Queued";
    const tone = TONE_BY_STATE[state] || "muted";
    return { state: state, label: label, tone: tone };
  }

  function describeBusyCue(isBusy, mode) {
    if (!isBusy) return { label: "Sends immediately", tone: "idle" };
    if (normalizeDeliveryMode(mode) === SEND_LATER) return { label: "Held (Send Later)", tone: "held" };
    return { label: "Sending on next turn", tone: "next" };
  }

  function validateEditDraft(raw) {
    const s = String(raw == null ? "" : raw);
    const v = s.trim();
    if (!v) return { ok: false, error: "Message is empty — write something or cancel.", value: s };
    if (v.length > MAX_TEXT_LEN) {
      return { ok: false, error: "Message is too long (max " + MAX_TEXT_LEN + " characters).", value: s };
    }
    return { ok: true, error: "", value: v };
  }

  function buildQueueUrl(tid) {
    return "/api/sessions/" + encodeURIComponent(String(tid == null ? "" : tid)) + "/queue";
  }

  function buildItemUrl(tid, itemId) {
    return buildQueueUrl(tid) + "/" + encodeURIComponent(String(itemId == null ? "" : itemId));
  }

  // Server composer items carry q_* ids (callbacks cb_*, outbox ob_* are not
  // editable through the PATCH/DELETE composer contract and stay out of the tray).
  function isComposerItem(item) {
    const it = (item && typeof item === "object") ? item : {};
    const id = String(it.id == null ? "" : it.id);
    if (id.indexOf("q_") !== 0) return false;
    return String(it.source == null ? "composer" : it.source) !== "callback";
  }

  function oneLine(v, n) {
    const limit = Number(n) > 0 ? Number(n) : PREVIEW_LEN;
    const s = String(v == null ? "" : v).replace(/\s+/g, " ").trim();
    return s.length > limit ? s.slice(0, limit) + "…" : s;
  }

  // "session:<id>" -> id; anything else (council keys, null) -> "".
  function threadOfKey(key) {
    const s = String(key == null ? "" : key);
    if (s.indexOf("session:") !== 0) return "";
    return s.slice("session:".length).trim();
  }

  function buildCountsText(list) {
    const arr = Array.isArray(list) ? list : [];
    let next = 0;
    let held = 0;
    let sending = 0;
    for (let i = 0; i < arr.length; i++) {
      const tone = formatDeliveryBadge(arr[i]).tone;
      if (tone === "next") next++;
      else if (tone === "held") held++;
      else if (tone === "busy") sending++;
    }
    const parts = [];
    if (next) parts.push(next + " sending on next turn");
    if (held) parts.push(held + " held");
    if (sending) parts.push(sending + " sending now");
    return parts.join(" · ");
  }

  // ---- DOM builders (createElement + textContent only; zero HTML-string paths) ----

  function currentDoc() {
    if (cfg && cfg.doc && typeof cfg.doc.getElementById === "function") return cfg.doc;
    if (root && typeof root.document !== "undefined" && root.document
        && typeof root.document.getElementById === "function") {
      return root.document;
    }
    return null;
  }

  function makeEl(doc, tag, cls, text) {
    const node = doc.createElement(tag);
    if (cls) node.className = cls;
    if (text != null && text !== "") node.textContent = String(text);
    return node;
  }

  function setClass(el, name, on) {
    if (!el) return;
    if (el.classList && typeof el.classList.toggle === "function") {
      el.classList.toggle(name, Boolean(on));
      return;
    }
    const parts = String(el.className || "").split(/\s+/).filter(Boolean);
    const has = parts.indexOf(name) >= 0;
    if (on && !has) parts.push(name);
    if (!on && has) parts.splice(parts.indexOf(name), 1);
    const next = parts.join(" ");
    if (next !== String(el.className || "")) el.className = next;
  }

  function clearChildren(node) {
    if (!node) return;
    if (typeof node.replaceChildren === "function") {
      try { node.replaceChildren(); return; } catch (_) { /* fall through */ }
    }
    while (node.firstChild) {
      if (typeof node.removeChild !== "function") break;
      node.removeChild(node.firstChild);
    }
  }

  function buildSeg(doc) {
    const seg = makeEl(doc, "div", "wd-sm-seg");
    seg.id = SEG_ID;
    seg.setAttribute("role", "group");
    seg.setAttribute("aria-label", "Delivery mode for messages queued while the agent is busy");
    cueEl = makeEl(doc, "span", "wd-sm-cue", "");
    cueEl.id = CUE_ID;
    const nowBtn = makeEl(doc, "button", "wd-sm-seg-btn is-active", "Send Now");
    nowBtn.type = "button";
    nowBtn.setAttribute("data-wd-sm-mode", SEND_NOW);
    nowBtn.setAttribute("aria-pressed", "true");
    const laterBtn = makeEl(doc, "button", "wd-sm-seg-btn", "Send Later");
    laterBtn.type = "button";
    laterBtn.setAttribute("data-wd-sm-mode", SEND_LATER);
    laterBtn.setAttribute("aria-pressed", "false");
    seg.appendChild(cueEl);
    seg.appendChild(nowBtn);
    seg.appendChild(laterBtn);
    return seg;
  }

  function buildTray(doc) {
    const tray = makeEl(doc, "div", "wd-sm-tray");
    tray.id = TRAY_ID;
    const head = makeEl(doc, "div", "wd-sm-tray-head");
    trayTitleEl = makeEl(doc, "span", "wd-sm-tray-title", "");
    trayCountsEl = makeEl(doc, "span", "wd-sm-tray-counts", "");
    const refreshBtn = makeEl(doc, "button", "wd-sm-btn wd-sm-refresh", "Refresh");
    refreshBtn.type = "button";
    refreshBtn.setAttribute("data-wd-sm-action", "refresh");
    const headActions = makeEl(doc, "span", "wd-sm-tray-head-actions");
    headActions.appendChild(refreshBtn);
    head.appendChild(trayTitleEl);
    head.appendChild(trayCountsEl);
    head.appendChild(headActions);
    trayStatusEl = makeEl(doc, "span", "wd-sm-tray-status", "");
    trayStatusEl.setAttribute("role", "status");
    trayListEl = makeEl(doc, "div", "wd-sm-list");
    tray.appendChild(head);
    tray.appendChild(trayStatusEl);
    tray.appendChild(trayListEl);
    return tray;
  }

  function buildRow(doc, item) {
    const it = (item && typeof item === "object") ? item : {};
    const itemId = String(it.id == null ? "" : it.id);
    const badge = formatDeliveryBadge(it);
    const row = makeEl(doc, "div", "wd-sm-row");
    row.setAttribute("data-wd-sm-id", itemId);
    const badgeEl = makeEl(doc, "span", "wd-sm-badge is-" + badge.tone, badge.label);
    const textEl = makeEl(doc, "span", "wd-sm-text", oneLine(it.text));
    textEl.title = String(it.text == null ? "" : it.text);
    const actions = makeEl(doc, "span", "wd-sm-actions");

    const inFlight = Boolean(mutatingId) && mutatingId === itemId;
    // queue_triage.update_item refuses claimed/delivered/cancelled items, so
    // Edit and the mode toggle lock while an item is delivering. Remove stays
    // available (cancel_item accepts any composer item) unless a mutation of
    // this row is already in flight.
    const locked = badge.state === "delivering" || badge.state === "delivered" || badge.state === "cancelled";

    const editBtn = makeEl(doc, "button", "wd-sm-btn", "Edit");
    editBtn.type = "button";
    editBtn.setAttribute("data-wd-sm-action", "edit");
    editBtn.title = "Edit this queued message";
    if (locked || inFlight) editBtn.disabled = true;

    const curMode = normalizeDeliveryMode(it.delivery_mode);
    const holdMode = curMode !== SEND_LATER;
    const togBtn = makeEl(
      doc,
      "button",
      "wd-sm-btn wd-sm-btn-toggle " + (holdMode ? "is-hold" : "is-sendnow"),
      holdMode ? "Hold" : "Send Now"
    );
    togBtn.type = "button";
    togBtn.setAttribute("data-wd-sm-action", "toggle");
    togBtn.title = holdMode
      ? "Hold this message until you promote it (Send Later)"
      : "Send this message on the next turn (Send Now)";
    if (locked || inFlight) togBtn.disabled = true;

    const rmBtn = makeEl(doc, "button", "wd-sm-btn wd-sm-btn-remove", "×");
    rmBtn.type = "button";
    rmBtn.setAttribute("data-wd-sm-action", "remove");
    rmBtn.setAttribute("aria-label", "Remove queued message");
    rmBtn.title = "Remove from queue";
    if (inFlight) rmBtn.disabled = true;

    actions.appendChild(editBtn);
    actions.appendChild(togBtn);
    actions.appendChild(rmBtn);
    row.appendChild(badgeEl);
    row.appendChild(textEl);
    row.appendChild(actions);
    return row;
  }

  function buildEditRow(doc, item) {
    const it = (item && typeof item === "object") ? item : {};
    const row = makeEl(doc, "div", "wd-sm-row is-editing");
    row.setAttribute("data-wd-sm-id", String(it.id == null ? "" : it.id));
    const ta = doc.createElement("textarea");
    ta.className = "wd-sm-edit-input";
    ta.rows = 3;
    ta.value = String(editDraft == null ? "" : editDraft);
    ta.setAttribute("aria-label", "Edit queued message");
    row.appendChild(ta);
    const actions = makeEl(doc, "span", "wd-sm-edit-actions");
    const saveBtn = makeEl(doc, "button", "wd-sm-btn wd-sm-btn-save", "Save");
    saveBtn.type = "button";
    saveBtn.setAttribute("data-wd-sm-action", "save");
    const cancelBtn = makeEl(doc, "button", "wd-sm-btn", "Cancel");
    cancelBtn.type = "button";
    cancelBtn.setAttribute("data-wd-sm-action", "cancel");
    const errEl = makeEl(doc, "span", "wd-sm-edit-error", String(editError || ""));
    actions.appendChild(saveBtn);
    actions.appendChild(cancelBtn);
    actions.appendChild(errEl);
    row.appendChild(actions);
    return row;
  }

  // ---- fetch (same discipline as js/composer-queue.js) ----

  function doFetch(url, opts) {
    opts = opts || {};
    const method = String(opts.method || "GET").toUpperCase();
    const headers = { "Content-Type": "application/json" };
    const init = { method: method, headers: headers, credentials: "same-origin" };
    if (opts.body != null) init.body = String(opts.body);
    let controller = null;
    let timer = null;
    if (typeof AbortController === "function") {
      controller = new AbortController();
      init.signal = controller.signal;
      const ms = Number(cfg && cfg.timeoutMs) || DEFAULT_TIMEOUT_MS;
      if (ms > 0 && typeof setTimeout === "function") {
        timer = setTimeout(function () {
          try { controller.abort(); } catch (_) { /* best-effort */ }
        }, ms);
      }
    }
    const fetchImpl = (cfg && cfg.fetchImpl)
      || (root && typeof root.fetch === "function" ? root.fetch : null);
    if (!fetchImpl) {
      return Promise.resolve({ ok: false, status: 0, data: null, error: "fetch is unavailable", timedOut: false });
    }
    return Promise.resolve()
      .then(function () { return fetchImpl(url, init); })
      .then(function (res) {
        if (timer != null && typeof clearTimeout === "function") clearTimeout(timer);
        const status = Number(res && res.status) || 0;
        return (typeof res.json === "function" ? res.json() : Promise.resolve(null))
          .then(function (data) {
            let error = "";
            if (!res || !res.ok) {
              error = (data && typeof data === "object" && data.error)
                ? String(data.error)
                : ("HTTP " + status);
            }
            return { ok: Boolean(res && res.ok), status: status, data: data, error: error, timedOut: false };
          })
          .catch(function () {
            return { ok: Boolean(res && res.ok) && status < 400, status: status, data: null, error: "invalid server response", timedOut: false };
          });
      })
      .catch(function (err) {
        if (timer != null && typeof clearTimeout === "function") clearTimeout(timer);
        const aborted = Boolean(err && (err.name === "AbortError" || err.code === 20));
        return {
          ok: false, status: 0, data: null,
          error: aborted ? "request timed out" : String((err && err.message) || err || "network error"),
          timedOut: aborted,
        };
      });
  }

  // ---- render (rAF-batched, _syncing-guarded, idempotent writes) ----

  function scheduleRender() {
    if (_syncing || renderQueued) return;
    renderQueued = true;
    let scheduled = false;
    if (root && typeof root.requestAnimationFrame === "function") {
      try {
        root.requestAnimationFrame(function () { renderQueued = false; renderAll(); });
        scheduled = true;
      } catch (_) { /* fall through */ }
    }
    if (!scheduled && typeof setTimeout === "function") {
      setTimeout(function () { renderQueued = false; renderAll(); }, 0);
      scheduled = true;
    }
    if (!scheduled) {
      renderQueued = false;
      renderAll();
    }
  }

  function renderAll() {
    if (_syncing) return;
    _syncing = true;
    try {
      renderSeg();
      renderTray();
    } finally {
      _syncing = false;
    }
  }

  function renderSeg() {
    if (!segEl) return;
    const cue = describeBusyCue(busy, selectedMode);
    if (cueEl) {
      if (cueEl.textContent !== cue.label) cueEl.textContent = cue.label;
      const want = "wd-sm-cue" + (cue.tone === "next" ? " is-next" : cue.tone === "held" ? " is-held" : "");
      if (cueEl.className !== want) cueEl.className = want;
    }
    const btns = typeof segEl.querySelectorAll === "function"
      ? segEl.querySelectorAll("[data-wd-sm-mode]")
      : [];
    for (let i = 0; i < btns.length; i++) {
      const b = btns[i];
      const active = normalizeDeliveryMode(b.getAttribute("data-wd-sm-mode")) === selectedMode;
      const wantCls = "wd-sm-seg-btn" + (active ? " is-active" : "");
      if (b.className !== wantCls) b.className = wantCls;
      const pressed = active ? "true" : "false";
      if (b.getAttribute("aria-pressed") !== pressed) b.setAttribute("aria-pressed", pressed);
    }
  }

  function renderTray() {
    const doc = currentDoc();
    if (!doc || !trayEl || !trayListEl) return;
    const visible = Boolean(String(threadId || "").trim()) && items.length > 0;
    setClass(trayEl, "is-visible", visible);
    if (!visible) {
      clearChildren(trayListEl);
      return;
    }
    const title = "Queued messages (" + items.length + ")";
    if (trayTitleEl && trayTitleEl.textContent !== title) trayTitleEl.textContent = title;
    const counts = buildCountsText(items);
    if (trayCountsEl && trayCountsEl.textContent !== counts) trayCountsEl.textContent = counts;
    const status = String(errorText || "");
    if (trayStatusEl && trayStatusEl.textContent !== status) trayStatusEl.textContent = status;

    if (typeof doc.createDocumentFragment === "function") {
      const frag = doc.createDocumentFragment();
      for (let i = 0; i < items.length; i++) {
        const it = items[i];
        const id = String(it.id == null ? "" : it.id);
        frag.appendChild(id && id === editingId ? buildEditRow(doc, it) : buildRow(doc, it));
      }
      clearChildren(trayListEl);
      trayListEl.appendChild(frag);
    } else {
      clearChildren(trayListEl);
      for (let i = 0; i < items.length; i++) {
        const it = items[i];
        const id = String(it.id == null ? "" : it.id);
        trayListEl.appendChild(id && id === editingId ? buildEditRow(doc, it) : buildRow(doc, it));
      }
    }
    restoreEditFocus(doc);
  }

  function restoreEditFocus(doc) {
    if (!editingId || !trayEl || typeof trayEl.querySelector !== "function") return;
    const ta = trayEl.querySelector(".wd-sm-edit-input");
    if (!ta || typeof ta.focus !== "function") return;
    const active = doc.activeElement;
    const tag = active && active.tagName ? String(active.tagName).toUpperCase() : "";
    if (!tag || tag === "BODY") {
      try { ta.focus({ preventScroll: true }); } catch (_) {
        try { ta.focus(); } catch (_) { /* best-effort */ }
      }
    }
  }

  // ---- data (hydration + mutations) ----

  function hydrate(force) {
    const tid = String(threadId || "").trim();
    if (!tid) return Promise.resolve(null);
    const doc = currentDoc();
    if (!doc) return Promise.resolve(null);
    const now = Date.now();
    if (!force) {
      if (hydrating) return Promise.resolve(null);
      if (now - lastAutoHydrateAt < HYDRATE_DEBOUNCE_MS) return Promise.resolve(null);
      lastAutoHydrateAt = now;
    }
    hydrating = true;
    lastHydrateAt = now;
    const seq = ++hydrateSeq;
    const url = buildQueueUrl(tid) + "?include_deferred=1&include_claimed=1";
    return doFetch(url, { method: "GET" })
      .then(function (res) {
        if (seq === hydrateSeq) hydrating = false;
        if (seq !== hydrateSeq || tid !== String(threadId || "").trim()) return null; // a newer hydrate or thread owns the tray
        if (!res.ok) {
          errorText = res.error || "Queue sync failed";
          scheduleRender();
          return null;
        }
        const data = (res.data && typeof res.data === "object") ? res.data : {};
        let list = Array.isArray(data.composer) ? data.composer : [];
        if (!Array.isArray(data.composer) && Array.isArray(data.items)) {
          list = data.items.filter(isComposerItem);
        }
        items = list.filter(function (it) { return it && typeof it === "object" && it.id; });
        errorText = "";
        scheduleRender();
        return data;
      })
      .catch(function () {
        hydrating = false;
        return null;
      });
  }

  function refresh() {
    return hydrate(true);
  }

  function patchItem(tid, itemId, body) {
    const t = String(tid == null ? "" : tid).trim();
    const id = String(itemId == null ? "" : itemId);
    if (!t || !id) return Promise.resolve({ ok: false, status: 0, data: null, error: "missing ids" });
    return doFetch(buildItemUrl(t, id), { method: "PATCH", body: JSON.stringify(body || {}) });
  }

  function deleteItem(tid, itemId) {
    const t = String(tid == null ? "" : tid).trim();
    const id = String(itemId == null ? "" : itemId);
    if (!t || !id) return Promise.resolve({ ok: false, status: 0, data: null, error: "missing ids" });
    return doFetch(buildItemUrl(t, id), { method: "DELETE" });
  }

  function findItemIndex(itemId) {
    for (let i = 0; i < items.length; i++) {
      if (String(items[i].id == null ? "" : items[i].id) === String(itemId)) return i;
    }
    return -1;
  }

  function replaceItem(item) {
    if (!item || !item.id) return false;
    const idx = findItemIndex(item.id);
    if (idx >= 0) {
      items[idx] = item;
      return true;
    }
    return false;
  }

  function removeItemLocal(itemId) {
    const next = [];
    for (let i = 0; i < items.length; i++) {
      if (String(items[i].id == null ? "" : items[i].id) !== String(itemId)) next.push(items[i]);
    }
    items = next;
    if (editingId === String(itemId)) {
      editingId = "";
      editDraft = "";
      editError = "";
    }
  }

  function startEdit(item) {
    editingId = String(item.id == null ? "" : item.id);
    editDraft = String(item.text == null ? "" : item.text);
    editError = "";
    scheduleRender();
  }

  function cancelEdit() {
    editingId = "";
    editDraft = "";
    editError = "";
    scheduleRender();
  }

  function saveEdit() {
    const v = validateEditDraft(editDraft);
    if (!v.ok) {
      editError = v.error;
      scheduleRender();
      return;
    }
    const itemId = editingId;
    const tid = String(threadId || "").trim();
    if (!tid || !itemId || mutatingId) return;
    mutatingId = itemId;
    editError = "";
    scheduleRender();
    patchItem(tid, itemId, { prompt: v.value }).then(function (res) {
      mutatingId = "";
      if (res.ok && res.data && res.data.item && res.data.item.id) {
        replaceItem(res.data.item);
        editingId = "";
        editDraft = "";
        errorText = "";
      } else {
        editingId = "";
        editDraft = "";
        editError = "";
        errorText = res.error || "Could not save the message";
        hydrate(true);
      }
      scheduleRender();
    });
  }

  function toggleMode(itemId) {
    const tid = String(threadId || "").trim();
    const idx = findItemIndex(itemId);
    if (!tid || idx < 0 || mutatingId) return;
    const item = items[idx];
    const badge = formatDeliveryBadge(item);
    if (badge.state === "delivering" || badge.state === "delivered" || badge.state === "cancelled") return;
    const next = toggleDeliveryMode(item.delivery_mode);
    mutatingId = String(item.id == null ? "" : item.id);
    scheduleRender();
    patchItem(tid, mutatingId, { delivery_mode: next }).then(function (res) {
      mutatingId = "";
      if (res.ok && res.data && res.data.item && res.data.item.id) {
        replaceItem(res.data.item);
        errorText = "";
      } else {
        errorText = res.error || "Could not update the delivery mode";
        hydrate(true);
      }
      scheduleRender();
    });
  }

  function removeItemById(itemId) {
    const tid = String(threadId || "").trim();
    const idx = findItemIndex(itemId);
    if (!tid || idx < 0 || mutatingId) return;
    mutatingId = String(items[idx].id == null ? "" : items[idx].id);
    scheduleRender();
    deleteItem(tid, mutatingId).then(function (res) {
      mutatingId = "";
      if (res.ok) {
        removeItemLocal(itemId);
        errorText = "";
      } else {
        errorText = res.error || "Could not remove the message";
        hydrate(true);
      }
      scheduleRender();
    });
  }

  // ---- tray + seg event delegation ----

  function actionOf(target) {
    if (!target || typeof target.closest !== "function") return null;
    const btn = target.closest("[data-wd-sm-action]");
    if (!btn) return null;
    return {
      action: String(btn.getAttribute("data-wd-sm-action") || ""),
      itemId: (function () {
        const row = typeof btn.closest === "function" ? btn.closest("[data-wd-sm-id]") : null;
        return row ? String(row.getAttribute("data-wd-sm-id") || "") : "";
      })(),
    };
  }

  function onTrayClick(ev) {
    const hit = actionOf(ev && ev.target);
    if (!hit) return;
    if (hit.action === "refresh") { refresh(); return; }
    if (!String(threadId || "").trim()) return;
    if (hit.action === "edit") {
      const idx = findItemIndex(hit.itemId);
      if (idx < 0 || mutatingId) return;
      const badge = formatDeliveryBadge(items[idx]);
      if (badge.state === "delivering" || badge.state === "delivered" || badge.state === "cancelled") return;
      startEdit(items[idx]);
      return;
    }
    if (hit.action === "save") { saveEdit(); return; }
    if (hit.action === "cancel") { cancelEdit(); return; }
    if (hit.action === "toggle") { toggleMode(hit.itemId); return; }
    if (hit.action === "remove") { removeItemById(hit.itemId); return; }
  }

  function isEditInput(target) {
    if (!target) return false;
    let cls = "";
    try { cls = String(target.className || ""); } catch (_) { cls = ""; }
    return cls.indexOf("wd-sm-edit-input") >= 0;
  }

  function onTrayInput(ev) {
    const t = ev && ev.target;
    if (!isEditInput(t)) return;
    editDraft = String(t.value == null ? "" : t.value);
  }

  function onTrayKeyDown(ev) {
    const t = ev && ev.target;
    if (!isEditInput(t)) return;
    if (ev.key === "Escape") {
      if (typeof ev.preventDefault === "function") ev.preventDefault();
      cancelEdit();
      return;
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
      if (typeof ev.preventDefault === "function") ev.preventDefault();
      saveEdit();
    }
  }

  function onSegClick(ev) {
    const target = ev && ev.target;
    if (!target || typeof target.closest !== "function") return;
    const btn = target.closest("[data-wd-sm-mode]");
    if (!btn) return;
    setMode(btn.getAttribute("data-wd-sm-mode"));
  }

  function setMode(mode) {
    const m = normalizeDeliveryMode(mode);
    if (m !== selectedMode) {
      selectedMode = m;
      saveModePref(m);
    }
    scheduleRender();
  }

  function getSelectedMode() {
    return normalizeDeliveryMode(selectedMode);
  }

  function loadModePref() {
    try {
      const ls = root && root.localStorage;
      if (!ls || typeof ls.getItem !== "function") return;
      const v = ls.getItem(MODE_LS_KEY);
      if (v != null) selectedMode = normalizeDeliveryMode(v);
    } catch (_) { /* best-effort */ }
  }

  function saveModePref(mode) {
    try {
      const ls = root && root.localStorage;
      if (ls && typeof ls.setItem === "function") ls.setItem(MODE_LS_KEY, String(mode));
    } catch (_) { /* best-effort */ }
  }

  // ---- busy cue (Stop button visibility, observed with an explicit filter) ----

  function computeBusy() {
    const doc = currentDoc();
    if (!doc || typeof doc.getElementById !== "function") return false;
    const btn = doc.getElementById("composerStopBtn");
    if (!btn) return false;
    const inline = btn.style ? String(btn.style.display || "") : "";
    if (inline) return inline !== "none";
    if (typeof btn.offsetParent !== "undefined" && btn.offsetParent === null) return false;
    return true;
  }

  function syncBusy() {
    const b = computeBusy();
    if (b === busy) return;
    busy = b;
    scheduleRender();
  }

  function onBarMutated() {
    if (_syncing) return;
    if (!String(threadId || "").trim()) return;
    const now = Date.now();
    if (now - lastAutoHydrateAt < HYDRATE_DEBOUNCE_MS) return;
    hydrate(false);
  }

  function installObservers(doc) {
    const MO = root && typeof root.MutationObserver === "function" ? root.MutationObserver : null;
    if (!MO || typeof doc.getElementById !== "function") return;
    const stopBtn = doc.getElementById("composerStopBtn");
    if (stopBtn && !stopBtnObserver) {
      try {
        stopBtnObserver = new MO(function () { syncBusy(); });
        stopBtnObserver.observe(stopBtn, { attributes: true, attributeFilter: ["style"] });
      } catch (_) { stopBtnObserver = null; }
    }
    const bar = doc.getElementById("queuedMessagesBar");
    if (bar && !barObserver) {
      try {
        barObserver = new MO(function () { onBarMutated(); });
        barObserver.observe(bar, { childList: true, subtree: true });
      } catch (_) { barObserver = null; }
    }
  }

  // ---- host hooks (idempotent wrappers around WolfeDenComposerQueue) ----

  function mirrorServerId(tid, localId) {
    try {
      const cq = root && root.WolfeDenComposerQueue;
      if (!cq || typeof cq.getState !== "function") return "";
      const st = cq.getState();
      const m = st && st.mirrors ? st.mirrors[tid] : null;
      return m && m[localId] ? String(m[localId]) : "";
    } catch (_) {
      return "";
    }
  }

  // Best-effort: hold the server mirror of a local enqueue when the user has
  // Send Later selected. Never blocks or breaks the host enqueue path.
  function holdMirroredItem(tid, localId) {
    const serverId = mirrorServerId(tid, localId);
    if (!tid || !serverId) return;
    patchItem(tid, serverId, { delivery_mode: SEND_LATER }).then(function (res) {
      if (res && res.ok) refresh();
    }).catch(function () { /* best-effort */ });
  }

  function installHooks() {
    const cq = root && root.WolfeDenComposerQueue;
    if (!cq || typeof cq !== "object") return;
    if (typeof cq.onThreadSwitch === "function" && !cq.onThreadSwitch.__wdSendModeSwitch) {
      const origSwitch = cq.onThreadSwitch;
      const wrappedSwitch = function () {
        const res = origSwitch.apply(this, arguments);
        try { onThreadSwitch(arguments[0]); } catch (_) { /* never break the host */ }
        return res;
      };
      wrappedSwitch.__wdSendModeSwitch = true;
      cq.onThreadSwitch = wrappedSwitch;
    }
    if (typeof cq.onLocalEnqueue === "function" && !cq.onLocalEnqueue.__wdSendModeHold) {
      const origEnqueue = cq.onLocalEnqueue;
      const wrappedEnqueue = function () {
        const res = origEnqueue.apply(this, arguments);
        try {
          if (res && typeof res.then === "function") {
            const tid = threadOfKey(String(arguments[0] == null ? "" : arguments[0]));
            const localId = String((arguments[1] && arguments[1].id) || "");
            if (tid && localId) {
              return res.then(function (r) {
                try {
                  if (r && r.ok && normalizeDeliveryMode(selectedMode) === SEND_LATER) {
                    holdMirroredItem(tid, localId);
                  }
                } catch (_) { /* never break the host */ }
                return r;
              });
            }
          }
        } catch (_) { /* never break the host */ }
        return res;
      };
      wrappedEnqueue.__wdSendModeHold = true;
      cq.onLocalEnqueue = wrappedEnqueue;
    }
  }

  // ---- bootstrap / lifecycle ----

  function installSeg(doc, morph) {
    segEl = buildSeg(doc);
    if (typeof segEl.addEventListener === "function") segEl.addEventListener("click", onSegClick);
    if (typeof morph.insertBefore === "function") {
      try { morph.insertBefore(segEl, morph.firstChild); } catch (_) { morph.appendChild(segEl); }
    } else if (typeof morph.appendChild === "function") {
      morph.appendChild(segEl);
    }
  }

  function installTray(doc, box) {
    trayEl = buildTray(doc);
    const parent = box && box.parentNode;
    if (parent && typeof parent.insertBefore === "function") {
      try { parent.insertBefore(trayEl, box); } catch (_) { parent.appendChild(trayEl); }
    }
    if (trayEl && typeof trayEl.addEventListener === "function") {
      trayEl.addEventListener("click", onTrayClick);
      trayEl.addEventListener("keydown", onTrayKeyDown);
      trayEl.addEventListener("input", onTrayInput);
    }
  }

  function bootstrap() {
    if (booted) return;
    const doc = currentDoc();
    if (!doc || typeof doc.getElementById !== "function") return;
    const input = doc.getElementById("replyInput");
    const morph = typeof doc.querySelector === "function" ? doc.querySelector(".composer-action-morph") : null;
    const box = typeof doc.querySelector === "function" ? doc.querySelector(".composer-box") : null;
    if (!input || !morph || !box) {
      if (!bootWaiting && typeof doc.addEventListener === "function") {
        bootWaiting = true;
        doc.addEventListener("DOMContentLoaded", function () {
          bootWaiting = false;
          bootstrap();
        });
      }
      return;
    }
    booted = true;
    installSeg(doc, morph);
    installTray(doc, box);
    installObservers(doc);
    installHooks();
    loadModePref();
    syncBusy();
    renderAll();
  }

  function init(opts) {
    opts = (opts && typeof opts === "object") ? opts : {};
    cfg = Object.assign({}, cfg || {}, opts);
    if (!cfg.timeoutMs) cfg.timeoutMs = DEFAULT_TIMEOUT_MS;
    if (!cfg.doc) cfg.doc = currentDoc();
    bootstrap();
    const tid = String(opts.threadId == null ? "" : opts.threadId).trim();
    if (tid) onThreadSwitch(tid);
    return api;
  }

  function onThreadSwitch(rawTid) {
    const tid = String(rawTid == null ? "" : rawTid).trim();
    if (!tid) {
      threadId = "";
      items = [];
      editingId = "";
      editDraft = "";
      editError = "";
      errorText = "";
      mutatingId = "";
      scheduleRender();
      return;
    }
    if (tid === threadId && booted) {
      refresh();
      return;
    }
    threadId = tid;
    items = [];
    editingId = "";
    editDraft = "";
    editError = "";
    errorText = "";
    mutatingId = "";
    lastAutoHydrateAt = 0;
    hydrate(true);
    scheduleRender();
  }

  function reset() {
    if (stopBtnObserver && typeof stopBtnObserver.disconnect === "function") {
      try { stopBtnObserver.disconnect(); } catch (_) { /* best-effort */ }
    }
    if (barObserver && typeof barObserver.disconnect === "function") {
      try { barObserver.disconnect(); } catch (_) { /* best-effort */ }
    }
    stopBtnObserver = null;
    barObserver = null;
    if (segEl) {
      try { if (typeof segEl.remove === "function") segEl.remove(); } catch (_) { /* best-effort */ }
    }
    if (trayEl) {
      try { if (typeof trayEl.remove === "function") trayEl.remove(); } catch (_) { /* best-effort */ }
    }
    segEl = null;
    trayEl = null;
    cueEl = null;
    trayTitleEl = null;
    trayCountsEl = null;
    trayStatusEl = null;
    trayListEl = null;
    threadId = "";
    busy = false;
    selectedMode = SEND_NOW;
    items = [];
    errorText = "";
    editingId = "";
    editDraft = "";
    editError = "";
    mutatingId = "";
    hydrating = false;
    renderQueued = false;
    _syncing = false;
    lastHydrateAt = 0;
    lastAutoHydrateAt = 0;
    hydrateSeq = 0;
    booted = false;
    bootWaiting = false;
    cfg = null;
    // Host wrappers stay installed (idempotently flagged); with threadId ""
    // they are inert no-ops.
  }

  function getState() {
    let cloned = [];
    try {
      cloned = JSON.parse(JSON.stringify(items)) || [];
    } catch (_) {
      cloned = [];
    }
    return {
      booted: booted,
      threadId: threadId,
      busy: busy,
      selectedMode: getSelectedMode(),
      editingId: editingId,
      mutatingId: mutatingId,
      error: errorText,
      items: cloned,
      trayVisible: Boolean(trayEl && trayEl.className && String(trayEl.className).indexOf("is-visible") >= 0),
    };
  }

  const api = {
    init: init,
    reset: reset,
    isReady: function () { return booted; },
    onThreadSwitch: onThreadSwitch,
    refresh: refresh,
    setMode: setMode,
    getSelectedMode: getSelectedMode,
    syncBusy: syncBusy,
    formatDeliveryBadge: formatDeliveryBadge,
    deriveDeliveryState: deriveDeliveryState,
    normalizeDeliveryMode: normalizeDeliveryMode,
    toggleDeliveryMode: toggleDeliveryMode,
    validateEditDraft: validateEditDraft,
    describeBusyCue: describeBusyCue,
    buildQueueUrl: buildQueueUrl,
    buildItemUrl: buildItemUrl,
    isComposerItem: isComposerItem,
    oneLine: oneLine,
    threadOfKey: threadOfKey,
    buildCountsText: buildCountsText,
    buildRow: buildRow,
    getState: getState,
    getTrayEl: function () { return trayEl; },
    getSegEl: function () { return segEl; },
    TRAY_ID: TRAY_ID,
    SEG_ID: SEG_ID,
    CUE_ID: CUE_ID,
    SEND_NOW: SEND_NOW,
    SEND_LATER: SEND_LATER,
    MAX_TEXT_LEN: MAX_TEXT_LEN,
    MODE_LS_KEY: MODE_LS_KEY,
    DELIVERY_LABELS: DELIVERY_LABELS,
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