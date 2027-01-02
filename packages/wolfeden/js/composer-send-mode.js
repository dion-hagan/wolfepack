/* Unified Up Next Queue & Honest Busy Composer UI (wp-ef7.3 — Stage 3 of wp-ef7).
 *
 * Supersedes the composer-only tray / misleading busy "Send Now | Send Later"
 * toggle with:
 *   1. Unified server-ordered Up Next Queue (#composerSendModeTray) displaying
 *      human (`You`), Bridge (`Bridge · @handle`), Beta (`Beta · <name>`), and
 *      routine outbox (`Child update`) items from `data.items`, with a hairline
 *      "Held — won't auto-send" divider, mono ranks (#1/#2/—), restrained row
 *      actions (`⚡ Send Now` / `Resume` primary; `Hold`, `Edit` for q_*, `×`
 *      secondary; mobile `···` overflow), Pointer-event drag-and-drop (`⋮⋮`),
 *      and keyboard `Alt+ArrowUp`/`Alt+ArrowDown` reordering persisted via
 *      `POST /api/sessions/<id>/queue/reorder` with optimistic rollback.
 *   2. Honest Busy Composer Action Bar (#composerActionMorph): visually retires
 *      #composerSendModeSeg via `.sr-only` (keeping it & every legacy ID
 *      mounted), shows `Send` when idle, `■ Stop` when busy without a draft,
 *      and compact `■ Stop` + `Queue #N` (safe Enter default) + ember
 *      `⚡ Send Now` (`Ctrl/Cmd+Shift+Enter`, calls
 *      `POST /api/sessions/<id>/interrupt`) when busy with a draft.
 *
 * Zero DOM deletion, zero HTML-string rendering paths, zero edits to index.html.
 * Exposes `window.WolfeDenSendMode` with all legacy helpers preserved.
 *
 * CSS: packages/wolfeden/css/composer-send-mode.css (theme tokens only).
 * Tests: tests/test_wp_ef7_3_unified_queue_ui.py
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
  const INTERRUPT_BTN_ID = "composerInterruptSendBtn";
  const LIVE_ANNOUNCE_ID = "composerQueueLiveAnnounce";
  const MODE_LS_KEY = "wolfeden_composer_send_mode";
  const DEFAULT_TIMEOUT_MS = 15000;
  const INTERRUPT_TIMEOUT_MS = 25000;
  const MAX_TEXT_LEN = 32000;
  const PREVIEW_LEN = 180;
  const HYDRATE_DEBOUNCE_MS = 1200;
  const SEND_NOW = "send_now";
  const SEND_LATER = "send_later";
  const HELD_DIVIDER_TEXT = "Held — won't auto-send";
  const REORDER_ROLLBACK_MSG = "Couldn't reorder queue — restored server order";
  const INTERRUPT_STOP_LABEL = "Stopping turn & sending…";

  // Mirrors queue_triage.DELIVERY_STATE_LABELS (backend stays authoritative).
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
  let selectedMode = SEND_NOW;    // legacy split-affordance selection
  let items = [];                 // unified server items (data.items, server order)
  let errorText = "";             // one-line tray status ("" = none)
  let hasRetry = false;           // show Retry button beside errorText
  let lastFailedAction = null;    // closure to retry failed reorder/interrupt
  let editingId = "";             // item id currently inline-edited ("" = none)
  let editDraft = "";
  let editError = "";
  let mutatingId = "";            // item id with an in-flight PATCH/DELETE/reorder
  let interrupting = false;       // mid-turn interrupt request in flight
  let interruptingId = "";        // queued item id being interrupted ("" = fresh draft)
  let openOverflowId = "";        // mobile `···` sheet expanded row id
  let collapsedMobile = false;    // mobile tray collapse state (defaults expanded)
  let hydrating = false;
  let lastHydrateAt = 0;
  let lastAutoHydrateAt = 0;
  let hydrateSeq = 0;
  let dragState = null;           // active pointer drag state
  let focusGripId = "";           // restore focus to moved grip after keyboard reorder
  let announceSeq = 0;

  let trayEl = null;
  let segEl = null;
  let cueEl = null;
  let interruptBtnEl = null;
  let liveAnnounceEl = null;
  let trayTitleEl = null;
  let trayCountsEl = null;
  let trayHintEl = null;
  let trayStatusWrapEl = null;
  let trayStatusEl = null;
  let trayRetryBtnEl = null;
  let trayRefreshBtnEl = null;
  let trayCollapseBtnEl = null;
  let trayListEl = null;
  let morphEl = null;
  let replyInputEl = null;
  let replySendEl = null;
  let stopBtnEl = null;
  let savedSendLabel = "";
  let savedStopLabel = "";
  let stopBtnObserver = null;
  let replySendObserver = null;
  let barObserver = null;

  // ---- pure helpers (exported; DOM-free so Node tests can require this file) ----

  function normalizeDeliveryMode(raw) {
    const s = String(raw == null ? "" : raw).trim().toLowerCase();
    return s === SEND_LATER ? SEND_LATER : SEND_NOW;
  }

  function toggleDeliveryMode(raw) {
    return normalizeDeliveryMode(raw) === SEND_NOW ? SEND_LATER : SEND_NOW;
  }

  // Mirrors queue_triage._compute_delivery_state.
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

  function buildReorderUrl(tid) {
    return buildQueueUrl(tid) + "/reorder";
  }

  function buildInterruptUrl(tid) {
    return "/api/sessions/" + encodeURIComponent(String(tid == null ? "" : tid)) + "/interrupt";
  }

  function buildSendNowUrl(tid, itemId) {
    return buildItemUrl(tid, itemId) + "/send-now";
  }

  // Server composer items carry q_* ids.
  function isComposerItem(item) {
    const it = (item && typeof item === "object") ? item : {};
    const id = String(it.id == null ? "" : it.id);
    if (id.indexOf("q_") !== 0) return false;
    return String(it.source == null ? "composer" : it.source) !== "callback";
  }

  function isItemLocked(item) {
    const state = deriveDeliveryState(item);
    return state === "delivering" || state === "delivered" || state === "cancelled";
  }

  function isItemHeld(item) {
    const it = (item && typeof item === "object") ? item : {};
    const state = deriveDeliveryState(it);
    if (state === "delivering" || state === "delivered" || state === "cancelled") return false;
    return state === "held_send_later" || String(it.status || "").toLowerCase() === "deferred";
  }

  function isItemEditable(item) {
    const it = (item && typeof item === "object") ? item : {};
    if (typeof it.can_edit === "boolean") return it.can_edit;
    return isComposerItem(it);
  }

  function canInterruptSend(item) {
    const it = (item && typeof item === "object") ? item : {};
    if (typeof it.can_interrupt_send === "boolean") return it.can_interrupt_send;
    const id = String(it.id == null ? "" : it.id);
    return isComposerItem(it) || id.indexOf("cb_") === 0;
  }

  function classifySource(item) {
    const it = (item && typeof item === "object") ? item : {};
    const declaredKind = String(it.source_kind == null ? "" : it.source_kind).trim().toLowerCase();
    const declaredLabel = String(it.source_label == null ? "" : it.source_label).trim();
    const id = String(it.id == null ? "" : it.id);
    const src = String(it.source == null ? "" : it.source).trim().toLowerCase();
    const sender = String(it.sender == null ? "" : it.sender).trim().toLowerCase();
    const meta = (it.sender_meta && typeof it.sender_meta === "object") ? it.sender_meta : {};

    let kind = declaredKind;
    if (!kind) {
      if (isComposerItem(it)) kind = "human";
      else if (id.indexOf("ob_") === 0 || src === "outbox") kind = "outbox";
      else if (
        sender.indexOf("bridge") === 0
        || String(meta.kind || "").toLowerCase().indexOf("bridge") === 0
        || Boolean(meta.bridge_id || meta.from_handle || meta.from_project_slug)
      ) kind = "bridge";
      else kind = "beta_callback";
    }

    let label = declaredLabel;
    if (!label) {
      if (kind === "human") label = "You";
      else if (kind === "bridge") {
        const handle = String(meta.from_handle || meta.handle || "").trim().replace(/^@+/, "");
        const proj = String(meta.from_project_slug || meta.project || "").trim().replace(/^#+/, "");
        if (handle) label = "Bridge · @" + handle;
        else if (proj) label = "Bridge · #" + proj;
        else label = "Bridge";
      } else if (kind === "outbox") {
        label = "Child update";
      } else {
        const name = String(meta.beta_label || meta.name || it.agent || it.label || "").trim();
        if (name && name.toLowerCase() !== "beta") {
          label = /^beta[\s·]/i.test(name) ? name : ("Beta · " + name);
        } else {
          label = "Beta";
        }
      }
    }

    const cls = kind === "human" ? "src-human" : kind === "bridge" ? "src-bridge" : "src-beta";
    return { kind: kind, label: label, cls: cls };
  }

  function oneLine(v, n) {
    const limit = Number(n) > 0 ? Number(n) : PREVIEW_LEN;
    const s = String(v == null ? "" : v).replace(/\s+/g, " ").trim();
    return s.length > limit ? s.slice(0, limit) + "…" : s;
  }

  function threadOfKey(key) {
    const s = String(key == null ? "" : key);
    if (s.indexOf("session:") !== 0) return "";
    return s.slice("session:".length).trim();
  }

  function partitionItems(list) {
    const arr = Array.isArray(list) ? list : [];
    const ready = [];
    const held = [];
    for (let i = 0; i < arr.length; i++) {
      const it = arr[i];
      if (!it || typeof it !== "object" || !it.id) continue;
      if (isItemHeld(it)) held.push(it);
      else ready.push(it);
    }
    return { ready: ready, held: held };
  }

  function nextQueuePosition(list) {
    const parts = partitionItems(list);
    return parts.ready.length + 1;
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

  // Calm human summary for Up Next tray header (never emits raw q_/cb_/ob_ IDs).
  function buildUnifiedSummary(list) {
    const parts = partitionItems(list);
    const ready = parts.ready;
    const held = parts.held;
    let humanRank = 0;
    let bridgeCount = 0;
    let betaCount = 0;
    let outboxCount = 0;
    for (let i = 0; i < ready.length; i++) {
      const src = classifySource(ready[i]);
      if (src.kind === "human" && !humanRank) humanRank = i + 1;
      if (src.kind === "bridge") bridgeCount++;
      else if (src.kind === "beta_callback") betaCount++;
      else if (src.kind === "outbox") outboxCount++;
    }
    const segs = [];
    if (humanRank > 0) segs.push("You're #" + humanRank);
    if (bridgeCount) segs.push(bridgeCount + " Bridge");
    if (betaCount) segs.push(betaCount + " Beta");
    if (outboxCount) segs.push(outboxCount + (outboxCount === 1 ? " update" : " updates"));
    if (held.length) segs.push(held.length + " held");
    return segs.join(" · ");
  }

  // Pure reorder calculator: handles moving within ready, within held, or
  // across the Held divider (emitting resume_ids / hold_ids atomically).
  function computeReorderPayload(list, movedId, targetId, position, targetSection) {
    const parts = partitionItems(list);
    const ready = parts.ready.slice();
    const held = parts.held.slice();
    const mid = String(movedId || "");
    const tid = String(targetId || "");
    if (!mid) return null;

    let movedItem = null;
    let wasHeld = false;
    let fromIdx = -1;
    for (let i = 0; i < ready.length; i++) {
      if (String(ready[i].id) === mid) { movedItem = ready[i]; fromIdx = i; wasHeld = false; break; }
    }
    if (!movedItem) {
      for (let i = 0; i < held.length; i++) {
        if (String(held[i].id) === mid) { movedItem = held[i]; fromIdx = i; wasHeld = true; break; }
      }
    }
    if (!movedItem || isItemLocked(movedItem)) return null;
    if (tid === mid && !targetSection) return null;

    if (wasHeld) held.splice(fromIdx, 1);
    else ready.splice(fromIdx, 1);

    let destHeld = wasHeld;
    if (targetSection === "held") destHeld = true;
    else if (targetSection === "ready") destHeld = false;
    else if (tid) {
      if (ready.some(function (it) { return String(it.id) === tid; })) destHeld = false;
      else if (held.some(function (it) { return String(it.id) === tid; })) destHeld = true;
    }

    const destArr = destHeld ? held : ready;
    let insertIdx = destArr.length;
    if (tid) {
      const idx = destArr.findIndex(function (it) { return String(it.id) === tid; });
      if (idx >= 0) insertIdx = position === "before" ? idx : idx + 1;
    } else if (position === "before") {
      insertIdx = 0;
    }

    const cloneMoved = Object.assign({}, movedItem);
    const resumeIds = [];
    const holdIds = [];
    if (wasHeld && !destHeld) {
      cloneMoved.status = "queued";
      cloneMoved.delivery_mode = SEND_NOW;
      cloneMoved.delivery_state = "queued_next_turn";
      cloneMoved.delivery_label = DELIVERY_LABELS.queued_next_turn;
      resumeIds.push(mid);
    } else if (!wasHeld && destHeld) {
      cloneMoved.status = "deferred";
      cloneMoved.delivery_mode = SEND_LATER;
      cloneMoved.delivery_state = "held_send_later";
      cloneMoved.delivery_label = DELIVERY_LABELS.held_send_later;
      holdIds.push(mid);
    }

    destArr.splice(insertIdx, 0, cloneMoved);
    const nextItems = ready.concat(held);
    const itemIds = nextItems.map(function (it) { return String(it.id); });

    const origIds = parts.ready.concat(parts.held).map(function (it) { return String(it.id); });
    const changed = resumeIds.length > 0 || holdIds.length > 0 || itemIds.some(function (id, i) { return id !== origIds[i]; });
    if (!changed) return null;

    return {
      item_ids: itemIds,
      resume_ids: resumeIds,
      hold_ids: holdIds,
      nextItems: nextItems,
      destHeld: destHeld,
      newRank: destHeld ? 0 : (insertIdx + 1),
      readyCount: ready.length,
    };
  }

  // ---- DOM helpers (createElement + textContent only; zero HTML-string paths) ----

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

  function announce(msg) {
    if (!liveAnnounceEl || !msg) return;
    // Slight suffix toggle when identical consecutive announcements happen.
    announceSeq++;
    const text = String(msg) + (announceSeq % 2 === 0 ? "\u200B" : "");
    liveAnnounceEl.textContent = text;
  }

  function buildSeg(doc) {
    const seg = makeEl(doc, "div", "wd-sm-seg sr-only");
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

  function buildInterruptBtn(doc) {
    const btn = makeEl(doc, "button", "wd-uq-interrupt-btn", "⚡ Send Now");
    btn.id = INTERRUPT_BTN_ID;
    btn.type = "button";
    btn.setAttribute("data-wd-sm-composer-action", "interrupt-send");
    btn.title = "Interrupt current turn and send immediately (Ctrl+Shift+Enter)";
    btn.setAttribute("aria-label", "Interrupt current turn and send immediately");
    if (btn.style) btn.style.display = "none";
    return btn;
  }

  function buildTray(doc) {
    const tray = makeEl(doc, "div", "wd-sm-tray wd-uq-tray");
    tray.id = TRAY_ID;
    tray.setAttribute("role", "region");
    tray.setAttribute("aria-label", "Up Next Queue");

    const head = makeEl(doc, "div", "wd-sm-tray-head");
    const headLeft = makeEl(doc, "span", "wd-uq-head-left");
    trayTitleEl = makeEl(doc, "span", "wd-sm-tray-title", "");
    trayCountsEl = makeEl(doc, "span", "wd-sm-tray-counts", "");
    headLeft.appendChild(trayTitleEl);
    headLeft.appendChild(trayCountsEl);

    const headActions = makeEl(doc, "span", "wd-sm-tray-head-actions");
    trayHintEl = makeEl(doc, "span", "wd-uq-hint", "Drag ⋮⋮ or Alt+↑/↓");
    trayRefreshBtnEl = makeEl(doc, "button", "wd-sm-btn wd-sm-refresh wd-uq-refresh", "Refresh");
    trayRefreshBtnEl.type = "button";
    trayRefreshBtnEl.setAttribute("data-wd-sm-action", "refresh");
    trayRefreshBtnEl.setAttribute("aria-label", "Refresh queue");
    trayCollapseBtnEl = makeEl(doc, "button", "wd-sm-btn wd-uq-collapse-btn", "▾");
    trayCollapseBtnEl.type = "button";
    trayCollapseBtnEl.setAttribute("data-wd-sm-action", "collapse");
    trayCollapseBtnEl.setAttribute("aria-expanded", "true");
    trayCollapseBtnEl.setAttribute("aria-label", "Collapse Up Next queue");
    headActions.appendChild(trayHintEl);
    headActions.appendChild(trayRefreshBtnEl);
    headActions.appendChild(trayCollapseBtnEl);
    head.appendChild(headLeft);
    head.appendChild(headActions);

    trayStatusWrapEl = makeEl(doc, "div", "wd-uq-status-wrap");
    trayStatusEl = makeEl(doc, "span", "wd-sm-tray-status", "");
    trayStatusEl.setAttribute("role", "status");
    trayRetryBtnEl = makeEl(doc, "button", "wd-sm-btn wd-uq-retry-btn", "Retry");
    trayRetryBtnEl.type = "button";
    trayRetryBtnEl.setAttribute("data-wd-sm-action", "retry");
    trayStatusWrapEl.appendChild(trayStatusEl);
    trayStatusWrapEl.appendChild(trayRetryBtnEl);

    trayListEl = makeEl(doc, "div", "wd-sm-list");
    liveAnnounceEl = makeEl(doc, "span", "sr-only", "");
    liveAnnounceEl.id = LIVE_ANNOUNCE_ID;
    liveAnnounceEl.setAttribute("aria-live", "polite");

    tray.appendChild(head);
    tray.appendChild(trayStatusWrapEl);
    tray.appendChild(trayListEl);
    tray.appendChild(liveAnnounceEl);
    return tray;
  }

  function buildDivider(doc) {
    const div = makeEl(doc, "div", "wd-uq-divider", HELD_DIVIDER_TEXT);
    div.setAttribute("data-wd-sm-section-divider", "held");
    div.setAttribute("role", "separator");
    return div;
  }

  function buildRow(doc, item, opts) {
    const o = (opts && typeof opts === "object") ? opts : {};
    const it = (item && typeof item === "object") ? item : {};
    const itemId = String(it.id == null ? "" : it.id);
    const badge = formatDeliveryBadge(it);
    const held = isItemHeld(it);
    const locked = isItemLocked(it);
    const editable = isItemEditable(it);
    const canSendNow = canInterruptSend(it);
    const src = classifySource(it);
    const rowBusy = typeof o.isBusy === "boolean" ? o.isBusy : busy;
    const isRowInterrupting = Boolean(o.interrupting) || (interrupting && interruptingId === itemId);
    const inFlight = (Boolean(mutatingId) && mutatingId === itemId) || interrupting;
    const rankNum = Number(o.rank) > 0 ? Number(o.rank) : 0;

    let rowCls = "wd-sm-row wd-uq-row";
    if (held) rowCls += " is-held";
    if (isRowInterrupting) rowCls += " is-interrupting";
    if (rankNum === 1 && !held) rowCls += " is-first";
    if (badge.state === "failed" || String(it.status || "").toLowerCase() === "failed") rowCls += " is-error";

    const row = makeEl(doc, "div", rowCls);
    row.setAttribute("data-wd-sm-id", itemId);
    row.setAttribute("data-wd-sm-source", src.kind);
    row.setAttribute("data-wd-sm-section", held ? "held" : "ready");
    if (typeof row.tabIndex === "number" || !locked) row.setAttribute("tabindex", locked ? "-1" : "0");

    // Zone 1: Drag grip + Rank + Source Tag
    const gripBtn = makeEl(doc, "button", "wd-uq-grip", "⋮⋮");
    gripBtn.type = "button";
    gripBtn.setAttribute("data-wd-sm-grip", "1");
    gripBtn.setAttribute("aria-label", "Drag or press Alt+Up/Down to reorder");
    gripBtn.title = "Drag or press Alt+Up/Down to reorder";
    if (locked || inFlight) gripBtn.disabled = true;

    const rankText = held ? "—" : (rankNum > 0 ? ("#" + rankNum) : "•");
    const rankEl = makeEl(
      doc,
      "span",
      "wd-uq-rank" + (rankNum === 1 && !held ? " is-first" : "") + (held ? " is-held" : ""),
      rankText
    );
    const srcEl = makeEl(doc, "span", "wd-uq-source " + src.cls, src.label);

    // Zone 2: Preview + state badge (non-obvious pills visible; plain queued sr-only)
    const textEl = makeEl(doc, "span", "wd-sm-text", oneLine(it.text));
    textEl.title = String(it.text == null ? "" : it.text);
    const badgeCls = "wd-sm-badge is-" + badge.tone + (badge.state === "queued_next_turn" ? " sr-only" : "");
    const badgeEl = makeEl(doc, "span", badgeCls, badge.label);

    // Zone 3: Restrained actions (max 1 contextual primary + quiet secondary)
    const actions = makeEl(doc, "span", "wd-sm-actions");

    if (held) {
      const resumeBtn = makeEl(doc, "button", "wd-sm-btn wd-sm-btn-toggle is-sendnow wd-uq-btn-resume", "Resume");
      resumeBtn.type = "button";
      resumeBtn.setAttribute("data-wd-sm-action", "toggle");
      resumeBtn.title = "Return this item to the active queue";
      if (locked || inFlight) resumeBtn.disabled = true;
      actions.appendChild(resumeBtn);
    } else if (rowBusy && canSendNow && !locked) {
      const nowLabel = isRowInterrupting ? "Interrupting…" : "⚡ Send Now";
      const sendNowBtn = makeEl(doc, "button", "wd-sm-btn wd-uq-btn-now", nowLabel);
      sendNowBtn.type = "button";
      sendNowBtn.setAttribute("data-wd-sm-action", "send-now");
      sendNowBtn.title = "Interrupt current turn and send immediately";
      if (inFlight) sendNowBtn.disabled = true;
      actions.appendChild(sendNowBtn);
    }

    if (editable) {
      const editBtn = makeEl(doc, "button", "wd-sm-btn wd-uq-secondary wd-uq-desktop-act", "Edit");
      editBtn.type = "button";
      editBtn.setAttribute("data-wd-sm-action", "edit");
      editBtn.title = "Edit this queued message";
      if (locked || inFlight) editBtn.disabled = true;
      actions.appendChild(editBtn);
    }

    if (!held) {
      const holdBtn = makeEl(doc, "button", "wd-sm-btn wd-sm-btn-toggle is-hold wd-uq-secondary wd-uq-desktop-act", "Hold");
      holdBtn.type = "button";
      holdBtn.setAttribute("data-wd-sm-action", "toggle");
      holdBtn.title = "Hold this item — won't auto-send until resumed";
      if (locked || inFlight) holdBtn.disabled = true;
      actions.appendChild(holdBtn);
    }

    const rmBtn = makeEl(doc, "button", "wd-sm-btn wd-sm-btn-remove wd-uq-secondary wd-uq-desktop-act", "×");
    rmBtn.type = "button";
    rmBtn.setAttribute("data-wd-sm-action", "remove");
    rmBtn.setAttribute("aria-label", editable ? "Remove queued message" : "Dismiss queued item");
    rmBtn.title = editable ? "Remove from queue" : "Dismiss from queue";
    if (inFlight) rmBtn.disabled = true;
    actions.appendChild(rmBtn);

    // Mobile overflow trigger (`···`)
    const overflowBtn = makeEl(doc, "button", "wd-sm-btn wd-uq-overflow-btn", "···");
    overflowBtn.type = "button";
    overflowBtn.setAttribute("data-wd-sm-action", "overflow");
    overflowBtn.setAttribute("aria-label", "More queue item actions");
    overflowBtn.setAttribute("aria-expanded", openOverflowId === itemId ? "true" : "false");
    actions.appendChild(overflowBtn);

    row.appendChild(gripBtn);
    row.appendChild(rankEl);
    row.appendChild(srcEl);
    row.appendChild(textEl);
    row.appendChild(badgeEl);
    row.appendChild(actions);

    if (openOverflowId && openOverflowId === itemId) {
      const sheet = makeEl(doc, "div", "wd-uq-overflow-sheet");
      sheet.setAttribute("role", "menu");
      if (!locked) {
        const upBtn = makeEl(doc, "button", "wd-sm-btn", "↑ Move Up");
        upBtn.type = "button";
        upBtn.setAttribute("data-wd-sm-action", "move-up");
        upBtn.setAttribute("role", "menuitem");
        if (inFlight) upBtn.disabled = true;
        const dnBtn = makeEl(doc, "button", "wd-sm-btn", "↓ Move Down");
        dnBtn.type = "button";
        dnBtn.setAttribute("data-wd-sm-action", "move-down");
        dnBtn.setAttribute("role", "menuitem");
        if (inFlight) dnBtn.disabled = true;
        sheet.appendChild(upBtn);
        sheet.appendChild(dnBtn);
      }
      if (editable) {
        const mEdit = makeEl(doc, "button", "wd-sm-btn", "Edit");
        mEdit.type = "button";
        mEdit.setAttribute("data-wd-sm-action", "edit");
        mEdit.setAttribute("role", "menuitem");
        if (locked || inFlight) mEdit.disabled = true;
        sheet.appendChild(mEdit);
      }
      if (!held && !locked) {
        const mHold = makeEl(doc, "button", "wd-sm-btn wd-sm-btn-toggle is-hold", "Hold");
        mHold.type = "button";
        mHold.setAttribute("data-wd-sm-action", "toggle");
        mHold.setAttribute("role", "menuitem");
        if (inFlight) mHold.disabled = true;
        sheet.appendChild(mHold);
      }
      const mRm = makeEl(doc, "button", "wd-sm-btn wd-sm-btn-remove", editable ? "Remove" : "Dismiss");
      mRm.type = "button";
      mRm.setAttribute("data-wd-sm-action", "remove");
      mRm.setAttribute("role", "menuitem");
      if (inFlight) mRm.disabled = true;
      sheet.appendChild(mRm);
      row.appendChild(sheet);
    }

    return row;
  }

  function buildEditRow(doc, item) {
    const it = (item && typeof item === "object") ? item : {};
    const row = makeEl(doc, "div", "wd-sm-row wd-uq-row is-editing");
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

  // ---- fetch ----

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
      const ms = Number(opts.timeoutMs) || Number(cfg && cfg.timeoutMs) || DEFAULT_TIMEOUT_MS;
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
      renderComposerBar();
      renderTray();
    } finally {
      _syncing = false;
    }
  }

  function hasDraftText() {
    if (!replyInputEl) return false;
    return String(replyInputEl.value == null ? "" : replyInputEl.value).trim().length > 0;
  }

  function renderSeg() {
    if (!segEl) return;
    // Visually retire legacy Send Now | Send Later toggle while keeping DOM mounted.
    setClass(segEl, "sr-only", true);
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

  function renderComposerBar() {
    if (!morphEl) return;
    const draft = hasDraftText();
    const showHonestBusy = Boolean(busy && draft && !interrupting);
    const showInterrupting = Boolean(interrupting && !interruptingId);

    setClass(morphEl, "wd-uq-busy-draft", showHonestBusy || showInterrupting);
    setClass(morphEl, "wd-uq-interrupting", showInterrupting);

    if (interruptBtnEl) {
      if (showInterrupting) {
        if (interruptBtnEl.style) interruptBtnEl.style.display = "inline-flex";
        interruptBtnEl.disabled = true;
        interruptBtnEl.setAttribute("aria-busy", "true");
        clearChildren(interruptBtnEl);
        const doc = currentDoc();
        if (doc) {
          const sp = makeEl(doc, "span", "wd-uq-spinner", "");
          sp.setAttribute("aria-hidden", "true");
          interruptBtnEl.appendChild(sp);
          interruptBtnEl.appendChild(doc.createTextNode ? doc.createTextNode(" " + INTERRUPT_STOP_LABEL) : makeEl(doc, "span", "", INTERRUPT_STOP_LABEL));
        } else {
          interruptBtnEl.textContent = INTERRUPT_STOP_LABEL;
        }
      } else if (showHonestBusy) {
        if (interruptBtnEl.style) interruptBtnEl.style.display = "inline-flex";
        interruptBtnEl.disabled = false;
        interruptBtnEl.removeAttribute("aria-busy");
        if (interruptBtnEl.textContent !== "⚡ Send Now") interruptBtnEl.textContent = "⚡ Send Now";
      } else {
        if (interruptBtnEl.style) interruptBtnEl.style.display = "none";
        interruptBtnEl.disabled = false;
        interruptBtnEl.removeAttribute("aria-busy");
      }
    }

    if (stopBtnEl) {
      if (showHonestBusy || showInterrupting) {
        if (!savedStopLabel) savedStopLabel = stopBtnEl.textContent || "■ Stop";
        if (stopBtnEl.textContent !== "■") stopBtnEl.textContent = "■";
        stopBtnEl.setAttribute("aria-label", "Stop active turn");
        stopBtnEl.title = "Stop active turn";
        stopBtnEl.disabled = Boolean(showInterrupting);
      } else {
        if (savedStopLabel) {
          if (stopBtnEl.textContent === "■") stopBtnEl.textContent = savedStopLabel;
          savedStopLabel = "";
        }
        stopBtnEl.disabled = false;
      }
    }

    if (replySendEl) {
      if (showHonestBusy || showInterrupting) {
        const cur = String(replySendEl.textContent || "");
        if (!savedSendLabel && cur.indexOf("Queue #") !== 0) savedSendLabel = cur || "Send";
        const qLabel = "Queue #" + nextQueuePosition(items);
        if (replySendEl.textContent !== qLabel) replySendEl.textContent = qLabel;
        setClass(replySendEl, "wd-uq-queue-btn", true);
        replySendEl.title = "Queue message safely at next slot (Enter)";
        replySendEl.disabled = Boolean(showInterrupting);
      } else {
        setClass(replySendEl, "wd-uq-queue-btn", false);
        if (savedSendLabel && String(replySendEl.textContent || "").indexOf("Queue #") === 0) {
          replySendEl.textContent = savedSendLabel;
          savedSendLabel = "";
        }
        replySendEl.disabled = false;
      }
    }
  }

  function renderTray() {
    const doc = currentDoc();
    if (!doc || !trayEl || !trayListEl) return;
    const hasItems = Boolean(String(threadId || "").trim()) && items.length > 0;
    const hasErr = Boolean(errorText);
    const visible = hasItems || (Boolean(String(threadId || "").trim()) && hasErr);
    setClass(trayEl, "is-visible", visible);
    setClass(trayEl, "has-error", hasErr);
    setClass(trayEl, "is-collapsed-mobile", collapsedMobile);
    if (!visible) {
      clearChildren(trayListEl);
      return;
    }

    const title = "Up Next (" + items.length + ")";
    if (trayTitleEl && trayTitleEl.textContent !== title) trayTitleEl.textContent = title;
    const summary = buildUnifiedSummary(items);
    if (trayCountsEl && trayCountsEl.textContent !== summary) trayCountsEl.textContent = summary;

    const status = String(errorText || "");
    if (trayStatusEl && trayStatusEl.textContent !== status) trayStatusEl.textContent = status;
    if (trayStatusWrapEl) setClass(trayStatusWrapEl, "is-visible", Boolean(status));
    if (trayRetryBtnEl) trayRetryBtnEl.style.display = hasRetry && Boolean(lastFailedAction) ? "inline-flex" : "none";
    if (trayCollapseBtnEl) {
      trayCollapseBtnEl.textContent = collapsedMobile ? "▸" : "▾";
      trayCollapseBtnEl.setAttribute("aria-expanded", collapsedMobile ? "false" : "true");
    }

    const parts = partitionItems(items);
    const appendItems = function (parent) {
      for (let i = 0; i < parts.ready.length; i++) {
        const it = parts.ready[i];
        const id = String(it.id == null ? "" : it.id);
        parent.appendChild(id && id === editingId
          ? buildEditRow(doc, it)
          : buildRow(doc, it, { rank: i + 1, isBusy: busy }));
      }
      if (parts.held.length > 0) {
        parent.appendChild(buildDivider(doc));
        for (let j = 0; j < parts.held.length; j++) {
          const hit = parts.held[j];
          const hid = String(hit.id == null ? "" : hit.id);
          parent.appendChild(hid && hid === editingId
            ? buildEditRow(doc, hit)
            : buildRow(doc, hit, { rank: 0, isBusy: busy }));
        }
      }
    };

    if (typeof doc.createDocumentFragment === "function") {
      const frag = doc.createDocumentFragment();
      appendItems(frag);
      clearChildren(trayListEl);
      trayListEl.appendChild(frag);
    } else {
      clearChildren(trayListEl);
      appendItems(trayListEl);
    }

    restoreEditFocus(doc);
    if (focusGripId && typeof trayEl.querySelector === "function") {
      const targetId = focusGripId;
      focusGripId = "";
      const row = trayEl.querySelector('[data-wd-sm-id="' + targetId.replace(/"/g, "") + '"]');
      const grip = row && typeof row.querySelector === "function" ? row.querySelector("[data-wd-sm-grip]") : null;
      if (grip && typeof grip.focus === "function") {
        try { grip.focus({ preventScroll: true }); } catch (_) {
          try { grip.focus(); } catch (_) { /* best-effort */ }
        }
      }
    }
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

  function setError(msg, retryFn) {
    errorText = String(msg || "");
    hasRetry = typeof retryFn === "function";
    lastFailedAction = hasRetry ? retryFn : null;
  }

  function clearError() {
    errorText = "";
    hasRetry = false;
    lastFailedAction = null;
  }

  function extractUnifiedItems(data) {
    const d = (data && typeof data === "object") ? data : {};
    if (Array.isArray(d.items)) {
      return d.items.filter(function (it) { return it && typeof it === "object" && it.id; });
    }
    const merged = [];
    if (Array.isArray(d.composer)) {
      for (let i = 0; i < d.composer.length; i++) {
        if (d.composer[i] && typeof d.composer[i] === "object" && d.composer[i].id) merged.push(d.composer[i]);
      }
    }
    if (Array.isArray(d.callbacks)) {
      for (let j = 0; j < d.callbacks.length; j++) {
        if (d.callbacks[j] && typeof d.callbacks[j] === "object" && d.callbacks[j].id) merged.push(d.callbacks[j]);
      }
    }
    return merged;
  }

  function hydrate(force, preserveError) {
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
    const url = buildQueueUrl(tid) + "?include_deferred=1&include_claimed=1&include_outbox=1";
    return doFetch(url, { method: "GET" })
      .then(function (res) {
        if (seq === hydrateSeq) hydrating = false;
        if (seq !== hydrateSeq || tid !== String(threadId || "").trim()) return null;
        if (!res.ok) {
          if (!preserveError) setError(res.error || "Queue sync failed", function () { hydrate(true); });
          scheduleRender();
          return null;
        }
        const data = (res.data && typeof res.data === "object") ? res.data : {};
        items = extractUnifiedItems(data);
        if (!preserveError) clearError();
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
    if (openOverflowId === String(itemId)) openOverflowId = "";
  }

  function applyReorder(plan, viaKeyboard) {
    const tid = String(threadId || "").trim();
    if (!tid || !plan || mutatingId || interrupting) return Promise.resolve(null);
    const prevItems = items.slice();
    items = plan.nextItems;
    mutatingId = plan.item_ids[0] || "__reorder__";
    clearError();
    if (viaKeyboard) {
      if (plan.destHeld) announce("Moved to Held — won't auto-send");
      else announce("Moved to #" + plan.newRank + " of " + plan.readyCount);
    }
    scheduleRender();

    return doFetch(buildReorderUrl(tid), {
      method: "POST",
      body: JSON.stringify({
        item_ids: plan.item_ids,
        resume_ids: plan.resume_ids,
        hold_ids: plan.hold_ids,
      }),
    }).then(function (res) {
      mutatingId = "";
      if (res.ok) {
        if (res.data && Array.isArray(res.data.items)) {
          items = extractUnifiedItems(res.data);
        }
        clearError();
      } else {
        items = prevItems;
        setError(REORDER_ROLLBACK_MSG, function () { applyReorder(plan, false); });
        hydrate(true, true);
      }
      scheduleRender();
      return res;
    });
  }

  function moveItemByStep(itemId, dir, viaKeyboard) {
    const parts = partitionItems(items);
    const ready = parts.ready;
    const held = parts.held;
    const rIdx = ready.findIndex(function (it) { return String(it.id) === itemId; });
    const hIdx = held.findIndex(function (it) { return String(it.id) === itemId; });
    let plan = null;
    if (rIdx >= 0) {
      if (dir < 0 && rIdx > 0) {
        plan = computeReorderPayload(items, itemId, String(ready[rIdx - 1].id), "before", "ready");
      } else if (dir > 0) {
        if (rIdx < ready.length - 1) {
          plan = computeReorderPayload(items, itemId, String(ready[rIdx + 1].id), "after", "ready");
        } else {
          // Cross the Held divider into Held!
          plan = computeReorderPayload(items, itemId, "", "before", "held");
        }
      }
    } else if (hIdx >= 0) {
      if (dir < 0) {
        if (hIdx > 0) {
          plan = computeReorderPayload(items, itemId, String(held[hIdx - 1].id), "before", "held");
        } else {
          // Cross the Held divider back into Ready!
          plan = computeReorderPayload(items, itemId, "", "after", "ready");
        }
      } else if (dir > 0 && hIdx < held.length - 1) {
        plan = computeReorderPayload(items, itemId, String(held[hIdx + 1].id), "after", "held");
      }
    }
    if (!plan) return null;
    if (viaKeyboard) focusGripId = itemId;
    return applyReorder(plan, viaKeyboard);
  }

  function sendQueuedItemNow(itemId) {
    const tid = String(threadId || "").trim();
    const idx = findItemIndex(itemId);
    if (!tid || idx < 0 || mutatingId || interrupting) return Promise.resolve(null);
    const item = items[idx];
    if (isItemLocked(item) || !canInterruptSend(item)) return Promise.resolve(null);
    interrupting = true;
    interruptingId = String(itemId);
    openOverflowId = "";
    clearError();
    scheduleRender();

    return doFetch(buildSendNowUrl(tid, itemId), {
      method: "POST",
      timeoutMs: INTERRUPT_TIMEOUT_MS,
      body: JSON.stringify({ interrupt: true }),
    }).then(function (res) {
      interrupting = false;
      interruptingId = "";
      if (res.ok) {
        removeItemLocal(itemId);
        clearError();
        hydrate(true);
      } else {
        setError(res.error || "Could not interrupt and send item", function () { sendQueuedItemNow(itemId); });
        hydrate(true, true);
      }
      scheduleRender();
      return res;
    });
  }

  function sendDraftInterrupt() {
    const tid = String(threadId || "").trim();
    if (!tid || interrupting) return Promise.resolve(null);
    const doc = currentDoc();
    const rawMsg = replyInputEl ? String(replyInputEl.value == null ? "" : replyInputEl.value).trim() : "";
    if (!rawMsg) return Promise.resolve(null);

    const modelEl = doc && typeof doc.getElementById === "function" ? doc.getElementById("replyModel") : null;
    const effortEl = doc && typeof doc.getElementById === "function" ? doc.getElementById("replyEffort") : null;
    const permEl = doc && typeof doc.getElementById === "function" ? doc.getElementById("replyPermMode") : null;
    const cwdEl = doc && typeof doc.getElementById === "function" ? doc.getElementById("replyCwd") : null;

    const payload = {
      message: rawMsg,
      client_msg_id: "cmsg_" + Date.now() + "_" + Math.random().toString(16).slice(2, 10),
    };
    if (modelEl && modelEl.value) payload.model = String(modelEl.value);
    if (effortEl && effortEl.value) payload.effort = String(effortEl.value);
    if (permEl && permEl.value) payload.permission_mode = String(permEl.value);
    if (cwdEl && String(cwdEl.value || "").trim()) payload.cwd = String(cwdEl.value).trim();

    interrupting = true;
    interruptingId = "";
    clearError();
    scheduleRender();

    return doFetch(buildInterruptUrl(tid), {
      method: "POST",
      timeoutMs: INTERRUPT_TIMEOUT_MS,
      body: JSON.stringify(payload),
    }).then(function (res) {
      interrupting = false;
      if (res.ok) {
        if (replyInputEl) {
          replyInputEl.value = "";
          if (typeof replyInputEl.dispatchEvent === "function") {
            try {
              const Ev = (root && root.Event) || Event;
              replyInputEl.dispatchEvent(new Ev("input", { bubbles: true }));
            } catch (_) { /* best-effort */ }
          }
        }
        clearError();
        hydrate(true);
      } else {
        // Keep the user's draft intact on failure!
        setError(res.error || "Couldn't interrupt turn — draft kept", function () { sendDraftInterrupt(); });
      }
      scheduleRender();
      return res;
    });
  }

  function startEdit(item) {
    editingId = String(item.id == null ? "" : item.id);
    editDraft = String(item.text == null ? "" : item.text);
    editError = "";
    openOverflowId = "";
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
    if (!tid || !itemId || mutatingId || interrupting) return;
    mutatingId = itemId;
    editError = "";
    scheduleRender();
    patchItem(tid, itemId, { prompt: v.value }).then(function (res) {
      mutatingId = "";
      if (res.ok && res.data && res.data.item && res.data.item.id) {
        replaceItem(res.data.item);
        editingId = "";
        editDraft = "";
        clearError();
      } else {
        editingId = "";
        editDraft = "";
        editError = "";
        setError(res.error || "Could not save the message", null);
        hydrate(true, true);
      }
      scheduleRender();
    });
  }

  function toggleMode(itemId) {
    const tid = String(threadId || "").trim();
    const idx = findItemIndex(itemId);
    if (!tid || idx < 0 || mutatingId || interrupting) return;
    const item = items[idx];
    if (isItemLocked(item)) return;
    const held = isItemHeld(item);
    openOverflowId = "";

    // For non-composer items (cb_* / ob_*), route Hold/Resume through /reorder!
    if (!isComposerItem(item)) {
      const plan = computeReorderPayload(
        items,
        String(itemId),
        "",
        held ? "after" : "before",
        held ? "ready" : "held"
      );
      if (plan) applyReorder(plan, false);
      return;
    }

    const next = held ? SEND_NOW : SEND_LATER;
    mutatingId = String(item.id == null ? "" : item.id);
    scheduleRender();
    patchItem(tid, mutatingId, { delivery_mode: next }).then(function (res) {
      mutatingId = "";
      if (res.ok && res.data && res.data.item && res.data.item.id) {
        replaceItem(res.data.item);
        clearError();
      } else {
        setError(res.error || "Could not update the delivery mode", null);
        hydrate(true, true);
      }
      scheduleRender();
    });
  }

  function removeItemById(itemId) {
    const tid = String(threadId || "").trim();
    const idx = findItemIndex(itemId);
    if (!tid || idx < 0 || mutatingId || interrupting) return;
    mutatingId = String(items[idx].id == null ? "" : items[idx].id);
    openOverflowId = "";
    scheduleRender();
    deleteItem(tid, mutatingId).then(function (res) {
      mutatingId = "";
      if (res.ok) {
        removeItemLocal(itemId);
        clearError();
      } else {
        setError(res.error || "Could not remove the message", null);
        hydrate(true, true);
      }
      scheduleRender();
    });
  }

  // ---- Pointer-event drag-and-drop (`⋮⋮` grip, touch-action: none) ----

  function clearDropIndicators() {
    if (!trayListEl || typeof trayListEl.querySelectorAll !== "function") return;
    const rows = trayListEl.querySelectorAll(".is-drop-before, .is-drop-after, .is-dragging");
    for (let i = 0; i < rows.length; i++) {
      setClass(rows[i], "is-drop-before", false);
      setClass(rows[i], "is-drop-after", false);
      setClass(rows[i], "is-dragging", false);
    }
  }

  function findDropTargetAtY(clientY) {
    if (!trayListEl || typeof trayListEl.querySelectorAll !== "function") return null;
    const nodes = trayListEl.querySelectorAll(".wd-sm-row, .wd-uq-divider");
    for (let i = 0; i < nodes.length; i++) {
      const node = nodes[i];
      if (typeof node.getBoundingClientRect !== "function") continue;
      const rect = node.getBoundingClientRect();
      if (clientY >= rect.top - 4 && clientY <= rect.bottom + 4) {
        if (node.getAttribute("data-wd-sm-section-divider") === "held") {
          return { el: node, targetId: "", position: "before", section: "held" };
        }
        const mid = rect.top + rect.height / 2;
        const pos = clientY < mid ? "before" : "after";
        const tid = String(node.getAttribute("data-wd-sm-id") || "");
        const sec = String(node.getAttribute("data-wd-sm-section") || "ready");
        return { el: node, targetId: tid, position: pos, section: sec };
      }
    }
    return null;
  }

  function onTrayPointerDown(ev) {
    if (!ev || (ev.pointerType === "mouse" && ev.button !== 0)) return;
    const target = ev.target;
    if (!target || typeof target.closest !== "function") return;
    const grip = target.closest("[data-wd-sm-grip]");
    if (!grip || grip.disabled || mutatingId || interrupting) return;
    const row = grip.closest("[data-wd-sm-id]");
    if (!row) return;
    const itemId = String(row.getAttribute("data-wd-sm-id") || "");
    if (!itemId) return;

    dragState = {
      itemId: itemId,
      pointerId: ev.pointerId,
      startY: Number(ev.clientY) || 0,
      targetId: "",
      position: "after",
      section: String(row.getAttribute("data-wd-sm-section") || "ready"),
      moved: false,
    };
    setClass(row, "is-dragging", true);
    if (typeof grip.setPointerCapture === "function" && ev.pointerId != null) {
      try { grip.setPointerCapture(ev.pointerId); } catch (_) { /* best-effort */ }
    }
    if (typeof ev.preventDefault === "function") ev.preventDefault();
  }

  function onTrayPointerMove(ev) {
    if (!dragState || !ev) return;
    if (ev.pointerId != null && dragState.pointerId != null && ev.pointerId !== dragState.pointerId) return;
    const y = Number(ev.clientY) || 0;
    if (Math.abs(y - dragState.startY) > 4) dragState.moved = true;

    const nodes = trayListEl && typeof trayListEl.querySelectorAll === "function"
      ? trayListEl.querySelectorAll(".is-drop-before, .is-drop-after")
      : [];
    for (let i = 0; i < nodes.length; i++) {
      setClass(nodes[i], "is-drop-before", false);
      setClass(nodes[i], "is-drop-after", false);
    }

    const hit = findDropTargetAtY(y);
    if (!hit) return;
    dragState.targetId = hit.targetId;
    dragState.position = hit.position;
    dragState.section = hit.section;
    setClass(hit.el, hit.position === "before" ? "is-drop-before" : "is-drop-after", true);
  }

  function onTrayPointerUp(ev) {
    if (!dragState) return;
    if (ev && ev.pointerId != null && dragState.pointerId != null && ev.pointerId !== dragState.pointerId) return;
    const ds = dragState;
    dragState = null;
    clearDropIndicators();
    if (!ds.moved) return;
    const plan = computeReorderPayload(items, ds.itemId, ds.targetId, ds.position, ds.section);
    if (plan) applyReorder(plan, false);
  }

  function onTrayPointerCancel() {
    if (!dragState) return;
    dragState = null;
    clearDropIndicators();
  }

  // ---- tray + seg + composer event delegation ----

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
    if (hit.action === "retry") {
      if (typeof lastFailedAction === "function") {
        const fn = lastFailedAction;
        clearError();
        fn();
      } else {
        refresh();
      }
      return;
    }
    if (hit.action === "collapse") {
      collapsedMobile = !collapsedMobile;
      scheduleRender();
      return;
    }
    if (!String(threadId || "").trim()) return;
    if (hit.action === "overflow") {
      openOverflowId = openOverflowId === hit.itemId ? "" : hit.itemId;
      scheduleRender();
      return;
    }
    if (hit.action === "move-up") { openOverflowId = ""; moveItemByStep(hit.itemId, -1, true); return; }
    if (hit.action === "move-down") { openOverflowId = ""; moveItemByStep(hit.itemId, 1, true); return; }
    if (hit.action === "send-now") { sendQueuedItemNow(hit.itemId); return; }
    if (hit.action === "edit") {
      const idx = findItemIndex(hit.itemId);
      if (idx < 0 || mutatingId || interrupting) return;
      if (isItemLocked(items[idx]) || !isItemEditable(items[idx])) return;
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
    if (!ev) return;
    const t = ev.target;
    if (isEditInput(t)) {
      if (ev.key === "Escape") {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        cancelEdit();
        return;
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        saveEdit();
      }
      return;
    }
    // Keyboard reorder: Alt+ArrowUp / Alt+ArrowDown on a row or its grip.
    if (ev.altKey && (ev.key === "ArrowUp" || ev.key === "ArrowDown")) {
      const row = t && typeof t.closest === "function" ? t.closest("[data-wd-sm-id]") : null;
      const itemId = row ? String(row.getAttribute("data-wd-sm-id") || "") : "";
      if (!itemId) return;
      if (typeof ev.preventDefault === "function") ev.preventDefault();
      moveItemByStep(itemId, ev.key === "ArrowUp" ? -1 : 1, true);
    }
  }

  function onSegClick(ev) {
    const target = ev && ev.target;
    if (!target || typeof target.closest !== "function") return;
    const btn = target.closest("[data-wd-sm-mode]");
    if (!btn) return;
    setMode(btn.getAttribute("data-wd-sm-mode"));
  }

  function onInterruptBtnClick(ev) {
    if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
    if (!busy || !hasDraftText() || interrupting) return;
    sendDraftInterrupt();
  }

  function onReplyInputEvent() {
    scheduleRender();
  }

  function onReplyKeyDownCapture(ev) {
    if (!ev) return;
    // Ctrl+Shift+Enter / Cmd+Shift+Enter -> real mid-turn interrupt!
    // Plain Enter is NOT intercepted so it safely queues (Queue #N).
    if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && ev.key === "Enter") {
      if (busy && hasDraftText() && !interrupting) {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        if (typeof ev.stopPropagation === "function") ev.stopPropagation();
        sendDraftInterrupt();
      }
    }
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
    const rSend = doc.getElementById("replySend");
    if (rSend && !replySendObserver) {
      try {
        replySendObserver = new MO(function () {
          if (_syncing) return;
          scheduleRender();
        });
        replySendObserver.observe(rSend, { attributes: true, attributeFilter: ["class", "style"] });
      } catch (_) { replySendObserver = null; }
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
    interruptBtnEl = buildInterruptBtn(doc);
    if (typeof interruptBtnEl.addEventListener === "function") {
      interruptBtnEl.addEventListener("click", onInterruptBtnClick);
    }
    if (typeof morph.appendChild === "function") morph.appendChild(interruptBtnEl);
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
      trayEl.addEventListener("pointerdown", onTrayPointerDown);
      trayEl.addEventListener("pointermove", onTrayPointerMove);
      trayEl.addEventListener("pointerup", onTrayPointerUp);
      trayEl.addEventListener("pointercancel", onTrayPointerCancel);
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
    morphEl = morph;
    replyInputEl = input;
    replySendEl = doc.getElementById("replySend");
    stopBtnEl = doc.getElementById("composerStopBtn");

    installSeg(doc, morph);
    installTray(doc, box);
    installObservers(doc);
    installHooks();
    if (typeof input.addEventListener === "function") {
      input.addEventListener("input", onReplyInputEvent);
      input.addEventListener("keydown", onReplyKeyDownCapture, true);
    }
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
      openOverflowId = "";
      clearError();
      mutatingId = "";
      interrupting = false;
      interruptingId = "";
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
    openOverflowId = "";
    clearError();
    mutatingId = "";
    interrupting = false;
    interruptingId = "";
    lastAutoHydrateAt = 0;
    hydrate(true);
    scheduleRender();
  }

  function reset() {
    if (stopBtnObserver && typeof stopBtnObserver.disconnect === "function") {
      try { stopBtnObserver.disconnect(); } catch (_) { /* best-effort */ }
    }
    if (replySendObserver && typeof replySendObserver.disconnect === "function") {
      try { replySendObserver.disconnect(); } catch (_) { /* best-effort */ }
    }
    if (barObserver && typeof barObserver.disconnect === "function") {
      try { barObserver.disconnect(); } catch (_) { /* best-effort */ }
    }
    stopBtnObserver = null;
    replySendObserver = null;
    barObserver = null;
    if (replyInputEl && typeof replyInputEl.removeEventListener === "function") {
      try { replyInputEl.removeEventListener("input", onReplyInputEvent); } catch (_) { /* best-effort */ }
      try { replyInputEl.removeEventListener("keydown", onReplyKeyDownCapture, true); } catch (_) { /* best-effort */ }
    }
    if (segEl) { try { if (typeof segEl.remove === "function") segEl.remove(); } catch (_) { /* best-effort */ } }
    if (interruptBtnEl) { try { if (typeof interruptBtnEl.remove === "function") interruptBtnEl.remove(); } catch (_) { /* best-effort */ } }
    if (trayEl) { try { if (typeof trayEl.remove === "function") trayEl.remove(); } catch (_) { /* best-effort */ } }
    segEl = null;
    interruptBtnEl = null;
    liveAnnounceEl = null;
    trayEl = null;
    cueEl = null;
    trayTitleEl = null;
    trayCountsEl = null;
    trayHintEl = null;
    trayStatusWrapEl = null;
    trayStatusEl = null;
    trayRetryBtnEl = null;
    trayRefreshBtnEl = null;
    trayCollapseBtnEl = null;
    trayListEl = null;
    morphEl = null;
    replyInputEl = null;
    replySendEl = null;
    stopBtnEl = null;
    savedSendLabel = "";
    savedStopLabel = "";
    threadId = "";
    busy = false;
    selectedMode = SEND_NOW;
    items = [];
    clearError();
    editingId = "";
    editDraft = "";
    editError = "";
    mutatingId = "";
    interrupting = false;
    interruptingId = "";
    openOverflowId = "";
    collapsedMobile = false;
    dragState = null;
    focusGripId = "";
    hydrating = false;
    renderQueued = false;
    _syncing = false;
    lastHydrateAt = 0;
    lastAutoHydrateAt = 0;
    hydrateSeq = 0;
    booted = false;
    bootWaiting = false;
    cfg = null;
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
      interrupting: interrupting,
      interruptingId: interruptingId,
      error: errorText,
      items: cloned,
      nextQueuePosition: nextQueuePosition(items),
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
    sendDraftInterrupt: sendDraftInterrupt,
    sendQueuedItemNow: sendQueuedItemNow,
    moveItemByStep: moveItemByStep,
    formatDeliveryBadge: formatDeliveryBadge,
    deriveDeliveryState: deriveDeliveryState,
    normalizeDeliveryMode: normalizeDeliveryMode,
    toggleDeliveryMode: toggleDeliveryMode,
    validateEditDraft: validateEditDraft,
    describeBusyCue: describeBusyCue,
    buildQueueUrl: buildQueueUrl,
    buildItemUrl: buildItemUrl,
    buildReorderUrl: buildReorderUrl,
    buildInterruptUrl: buildInterruptUrl,
    buildSendNowUrl: buildSendNowUrl,
    isComposerItem: isComposerItem,
    isItemHeld: isItemHeld,
    isItemEditable: isItemEditable,
    canInterruptSend: canInterruptSend,
    classifySource: classifySource,
    partitionItems: partitionItems,
    nextQueuePosition: nextQueuePosition,
    buildUnifiedSummary: buildUnifiedSummary,
    computeReorderPayload: computeReorderPayload,
    oneLine: oneLine,
    threadOfKey: threadOfKey,
    buildCountsText: buildCountsText,
    buildRow: buildRow,
    getState: getState,
    getTrayEl: function () { return trayEl; },
    getSegEl: function () { return segEl; },
    getInterruptBtnEl: function () { return interruptBtnEl; },
    TRAY_ID: TRAY_ID,
    SEG_ID: SEG_ID,
    CUE_ID: CUE_ID,
    INTERRUPT_BTN_ID: INTERRUPT_BTN_ID,
    LIVE_ANNOUNCE_ID: LIVE_ANNOUNCE_ID,
    SEND_NOW: SEND_NOW,
    SEND_LATER: SEND_LATER,
    MAX_TEXT_LEN: MAX_TEXT_LEN,
    MODE_LS_KEY: MODE_LS_KEY,
    DELIVERY_LABELS: DELIVERY_LABELS,
  };

  if (root && typeof root.document !== "undefined" && root.document
      && typeof root.document.getElementById === "function") {
    try { init({}); } catch (_) { /* best-effort */ }
  }

  return api;
});
