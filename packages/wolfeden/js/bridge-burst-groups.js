/* Bridge Burst Groups (wp-06a.28) — collapses runs of consecutive
 * same-sender messages into one collapsible burst card.
 *
 * Two hosts are grouped (Monolith Freeze §22 — the page only carries the
 * thin <link>/<script> boot tags; all logic lives here):
 *
 *   1. Thread stream (#threadInner): consecutive .msg-agent[data-agent-message]
 *      children written by the same sender (Bridge dispatch/reply acks,
 *      callbacks, mentions, agent updates) collapse into one "Name · N updates"
 *      card, collapsed by default, 1-click expand/collapse.
 *   2. Project Bridge drawer (#bridgeSubPane): consecutive .bridge-msg-card
 *      entries from the same @handle collapse the same way, previewing the
 *      newest subject.
 *
 * A single (non-consecutive) message is never touched: runs of one stay
 * byte-identical in the DOM, with their copy/link buttons and keyboard flow
 * intact (the burst header is a real <button> with aria-expanded /
 * aria-controls; the original nodes move, they are never rebuilt).
 *
 * Display names are resolved live: the module fetches GET /api/alphas once at
 * boot (and on refreshRoster) and prefers the roster display name for a
 * sender handle over stale legacy strings baked into message envelopes
 * (e.g. a renamed Alpha still showing an old handle-name on Bridge cards).
 * Thread cards whose .msg-sender-name drifts from the roster name for their
 * handle are corrected in place (textContent only).
 *
 * Safety: every dynamic value (names, counts, previews) is assigned via
 * textContent on elements built with createElement — there is no raw HTML
 * string assembly anywhere in this module, so XSS is impossible by
 * construction. No dates or timezones are rendered (timestamps stay with the
 * host cards).
 *
 * Passes are signature-guarded: a MutationObserver on document.body schedules
 * a debounced pass; a pass recomputes a structural signature of each host and
 * skips all DOM work when nothing changed, so the observer can never loop on
 * the module's own unwrap/rewrap mutations. Expanded bursts are remembered
 * across passes by a stable run key (sender + first-item fingerprint), so a
 * new message landing in an open burst keeps it open.
 *
 * Exposes ``window.WolfeDenBridgeBurstGroups``:
 *
 *   init(opts)                    inject {doc, fetchImpl, roster, debounceMs} + boot
 *   reset()                       tear down state (tests)
 *   isReady()                     booted flag
 *   applyAll()                    synchronous pass over both hosts (tests / manual)
 *   applyTo(container, kind)      synchronous pass over one host ("thread"|"bridge")
 *   refreshRoster()               re-fetch /api/alphas and re-pass
 *   resolveSenderName(handle, fb) roster-first display-name resolution
 *   getState()                    deep-cloned module state (tests)
 *
 * CSS: packages/wolfeden/css/bridge-burst-groups.css (theme tokens only,
 * linked by the host page). tests/test_bridge_burst_groups_ui.py guards the
 * contract.
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenBridgeBurstGroups = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const THREAD_INNER_ID = "threadInner";
  const BRIDGE_SUBPANE_ID = "bridgeSubPane";
  const BURST_CLASS = "bbg-burst";
  const HEADER_CLASS = "bbg-burst-header";
  const ITEMS_CLASS = "bbg-burst-items";
  const MSG_CLASS = "msg-agent";
  const MSG_ATTR = "data-agent-message";
  const CARD_CLASS = "bridge-msg-card";
  const META_CLASS = "msg-agent-meta";
  const NAME_CLASS = "msg-sender-name";
  const HANDLE_RE = /@\s*([A-Za-z0-9_.-]+)/;
  const SUBJECT_STYLE_RE = /font-weight:\s*700/;
  const PREVIEW_MAX_LEN = 140;
  const DEFAULT_DEBOUNCE_MS = 150;

  // ---- module state (reset() clears everything; tests rely on this) ----
  let cfg = null;              // {doc, fetchImpl, debounceMs}
  let booted = false;
  let observer = null;
  let pendingTimer = null;
  let inPass = false;
  let uid = 0;
  let roster = {};             // lower(handle-or-name) -> live display name
  const lastSigs = {};         // "thread"|"bridge" -> structural signature of the last pass
  const openKeys = new Map();  // burst key -> true (expanded across re-passes)

  // ---- tiny DOM helpers (fake-DOM safe: zero raw-HTML assembly anywhere, no
  // classList.force assumptions beyond add/remove/contains/toggle, children
  // read as arrays) ----

  function doc() {
    return (cfg && cfg.doc) || null;
  }

  function childList(el) {
    if (!el || !el.children) return [];
    return Array.prototype.slice.call(el.children);
  }

  function hasClass(el, cls) {
    if (!el) return false;
    return String(el.className || "").split(/\s+/).indexOf(cls) !== -1;
  }

  function getAttr(el, name) {
    if (!el || typeof el.getAttribute !== "function") return null;
    const v = el.getAttribute(name);
    return v === undefined ? null : v;
  }

  function textOf(el) {
    if (!el) return "";
    return String(el.textContent == null ? "" : el.textContent);
  }

  function isMsgEl(el) {
    return hasClass(el, MSG_CLASS) && getAttr(el, MSG_ATTR) === "1";
  }

  function isCardEl(el) {
    return hasClass(el, CARD_CLASS);
  }

  function isBurstEl(el) {
    return hasClass(el, BURST_CLASS);
  }

  function collectDeep(rootEl, predicate, out) {
    out = out || [];
    for (const child of childList(rootEl)) {
      if (predicate(child)) out.push(child);
      else collectDeep(child, predicate, out);
    }
    return out;
  }

  function burstItemsOf(burst) {
    const box = burst && typeof burst.querySelector === "function"
      ? burst.querySelector("." + ITEMS_CLASS)
      : null;
    return box ? childList(box) : [];
  }

  // ---- sender identity ----

  function threadSenderKey(el) {
    const meta = typeof el.querySelector === "function" ? el.querySelector("." + META_CLASS) : null;
    const metaMatch = textOf(meta).match(HANDLE_RE);
    if (metaMatch) return "h:" + metaMatch[1].toLowerCase();
    const nameEl = typeof el.querySelector === "function" ? el.querySelector("." + NAME_CLASS) : null;
    const nameText = textOf(nameEl).trim();
    if (nameText) return "n:" + nameText.toLowerCase();
    return null; // anonymous: never group
  }

  function bridgeSenderKey(card) {
    let rowText = "";
    for (const child of childList(card)) {
      const jump = typeof child.querySelector === "function" ? child.querySelector("[data-jump-thread]") : null;
      if (jump || textOf(child).indexOf("→") !== -1) {
        rowText = textOf(child);
        break;
      }
    }
    if (!rowText) rowText = textOf(card);
    const m = rowText.match(HANDLE_RE);
    if (m) return "h:" + m[1].toLowerCase();
    return null; // anonymous: never group
  }

  function senderKeyOf(el, kind) {
    return kind === "bridge" ? bridgeSenderKey(el) : threadSenderKey(el);
  }

  function handleOfKey(key) {
    return typeof key === "string" && key.indexOf("h:") === 0 ? key.slice(2) : "";
  }

  // ---- live display-name resolution (roster first, stale strings last) ----

  function humanize(handle) {
    return String(handle || "")
      .split(/[-_.\s]+/)
      .filter(Boolean)
      .map(function (w) { return w.charAt(0).toUpperCase() + w.slice(1); })
      .join(" ");
  }

  function normalizeRosterHandle(raw) {
    return String(raw || "").trim().replace(/^@+/, "").toLowerCase();
  }

  function resolveSenderName(handle, fallback) {
    const key = normalizeRosterHandle(handle);
    if (key && roster[key]) return roster[key];
    const fb = String(fallback == null ? "" : fallback).trim();
    if (fb) return fb;
    return humanize(key);
  }

  function seedRoster(list) {
    roster = {};
    if (!Array.isArray(list)) return;
    for (const alpha of list) {
      if (!alpha || typeof alpha !== "object") continue;
      const handle = normalizeRosterHandle(alpha.handle);
      const name = String(alpha.name || "").trim();
      if (!name) continue;
      if (handle) roster[handle] = name;
      const nameKey = handle ? name.toLowerCase() : "";
      if (nameKey && !roster[nameKey]) roster[nameKey] = name;
    }
  }

  function fetchImpl() {
    if (cfg && typeof cfg.fetchImpl === "function") return cfg.fetchImpl;
    if (root && typeof root.fetch === "function") return root.fetch.bind(root);
    return null;
  }

  function refreshRoster() {
    const f = fetchImpl();
    if (!f) return Promise.resolve(0);
    let p;
    try {
      p = f("/api/alphas");
    } catch (_) {
      return Promise.resolve(0);
    }
    return Promise.resolve(p)
      .then(function (res) {
        if (!res || res.ok === false || typeof res.json !== "function") return null;
        return res.json();
      })
      .then(function (data) {
        if (!data || !Array.isArray(data.alphas)) return 0;
        seedRoster(data.alphas);
        // Names changed without a DOM change: force the next pass to rebuild.
        lastSigs.thread = null;
        lastSigs.bridge = null;
        applyAll();
        return data.alphas.length;
      })
      .catch(function () { return 0; });
  }

  // ---- content extraction (previews + stable fingerprints) ----

  function msgContentText(el) {
    const parts = [];
    for (const child of childList(el)) {
      if (typeof child.matches === "function"
          && (child.matches(".msg-role") || child.matches(".msg-agent-details"))) continue;
      parts.push(textOf(child));
    }
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function cardSubjectText(card) {
    for (const child of childList(card)) {
      const st = getAttr(child, "style");
      if (st && SUBJECT_STYLE_RE.test(st)) return textOf(child);
    }
    return "";
  }

  function truncatePreview(text) {
    const t = String(text || "").replace(/\s+/g, " ").trim();
    if (!t) return "";
    return t.length > PREVIEW_MAX_LEN ? t.slice(0, PREVIEW_MAX_LEN) + "…" : t;
  }

  function previewOfLast(kind, lastItem) {
    const raw = kind === "bridge" ? cardSubjectText(lastItem) : msgContentText(lastItem);
    return truncatePreview(raw);
  }

  // fp for signatures: the last item fingerprints its live text length (a
  // streaming message updates its burst preview); older items fingerprint
  // their child count (structure only — history text never changes).
  function fingerprintOf(el, isLast) {
    if (isLast) return "T" + textOf(el).length;
    return "C" + (el && el.children ? el.children.length : 0);
  }

  // Stable key for remembering expanded state across passes: the run's first
  // item is history, so its text is immutable and the key never drifts.
  function runKeyOf(kind, items) {
    const first = items[0];
    if (!first) return "";
    const key = senderKeyOf(first, kind) || "?";
    const t = textOf(first);
    return key + ":" + t.length + ":" + t.slice(0, 32);
  }

  // ---- burst construction (createElement + textContent only) ----

  function makeSpan(cls, text) {
    const d = doc();
    const span = d.createElement("span");
    span.className = cls;
    if (text) span.textContent = text;
    return span;
  }

  function setOpen(burst, open) {
    const header = typeof burst.querySelector === "function" ? burst.querySelector("." + HEADER_CLASS) : null;
    if (open) burst.classList.add("is-open");
    else burst.classList.remove("is-open");
    if (header) header.setAttribute("aria-expanded", open ? "true" : "false");
  }

  function buildBurst(kind, items) {
    const d = doc();
    const senderKey = senderKeyOf(items[0], kind) || "?";
    const lastItem = items[items.length - 1];

    // Display name: roster first; thread cards fall back to their own
    // .msg-sender-name, bridge cards fall back to the humanized handle.
    let displayName;
    if (kind === "bridge") {
      displayName = resolveSenderName(handleOfKey(senderKey), "");
    } else {
      const nameEl = typeof lastItem.querySelector === "function" ? lastItem.querySelector("." + NAME_CLASS) : null;
      displayName = resolveSenderName(handleOfKey(senderKey), textOf(nameEl).trim());
    }

    const burst = d.createElement("div");
    burst.className = BURST_CLASS;
    burst.setAttribute("data-bbg-kind", kind);
    burst.setAttribute("data-bbg-sender", senderKey);
    burst.setAttribute("data-bbg-count", String(items.length));

    const header = d.createElement("button");
    header.className = HEADER_CLASS;
    header.type = "button";
    const itemsId = "bbg-items-" + (++uid);
    header.setAttribute("aria-expanded", "false");
    header.setAttribute("aria-controls", itemsId);

    const initial = Array.from(displayName)[0] ? Array.from(displayName)[0].toUpperCase() : "A";
    const avatarEl = makeSpan("bbg-burst-avatar", initial);
    avatarEl.setAttribute("aria-hidden", "true");
    const avatarHandle = handleOfKey(senderKey);
    if (avatarHandle) avatarEl.setAttribute("data-alpha-handle", avatarHandle);
    header.appendChild(avatarEl);
    header.appendChild(makeSpan("bbg-burst-name", displayName));
    header.appendChild(makeSpan("bbg-burst-meta", items.length + " updates"));
    const preview = truncatePreview(previewOfLast(kind, lastItem));
    if (preview) header.appendChild(makeSpan("bbg-burst-preview", preview));
    header.appendChild(makeSpan("bbg-burst-chevron", "▸")).setAttribute("aria-hidden", "true");

    const itemsBox = d.createElement("div");
    itemsBox.className = ITEMS_CLASS;
    itemsBox.setAttribute("id", itemsId);

    burst.appendChild(header);
    burst.appendChild(itemsBox);

    header.addEventListener("click", function () {
      setOpen(burst, !burst.classList.contains("is-open"));
    });

    return { root: burst, header: header, itemsBox: itemsBox, senderKey: senderKey };
  }

  // ---- walk + signature ----
  // Slots: M = raw item, R = existing burst (items listed), X = thread-only
  // run breaker (any non-message element between messages).

  function walkSlots(container, kind) {
    const slots = [];
    const flatItems = [];
    function pushItem(el) {
      flatItems.push(el);
      slots.push({ type: "M", el: el, key: senderKeyOf(el, kind) });
    }
    function pushBurst(burst) {
      const items = burstItemsOf(burst);
      for (const it of items) flatItems.push(it);
      slots.push({ type: "R", el: burst, items: items.map(function (it) { return { el: it, key: senderKeyOf(it, kind) }; }) });
    }
    if (kind === "bridge") {
      (function visit(node) {
        for (const child of childList(node)) {
          if (isBurstEl(child)) pushBurst(child);
          else if (isCardEl(child)) pushItem(child);
          else visit(child);
        }
      })(container);
    } else {
      for (const child of childList(container)) {
        if (isMsgEl(child)) pushItem(child);
        else if (isBurstEl(child)) pushBurst(child);
        else slots.push({ type: "X" });
      }
    }
    const lastEl = flatItems.length ? flatItems[flatItems.length - 1] : null;
    return slots.map(function (s) {
      if (s.type === "R") {
        return "R[" + s.items.map(function (it) {
          return it.key + ":" + fingerprintOf(it.el, it.el === lastEl);
        }).join(",") + "]";
      }
      if (s.type === "M") return "M:" + s.key + ":" + fingerprintOf(s.el, s.el === lastEl);
      return "X";
    }).join("|");
  }

  // ---- unwrap / rewrap ----

  function unwrapAll(container) {
    const bursts = collectDeep(container, isBurstEl, []);
    for (let i = bursts.length - 1; i >= 0; i--) {
      const burst = bursts[i];
      const parent = burst.parentNode;
      const items = burstItemsOf(burst);
      if (!parent) continue;
      if (burst.classList.contains("is-open")) {
        const sender = getAttr(burst, "data-bbg-sender") || "?";
        if (items.length) {
          const t = textOf(items[0]);
          openKeys.set(sender + ":" + t.length + ":" + t.slice(0, 32), true);
        }
      }
      for (const it of items) parent.insertBefore(it, burst);
      if (typeof parent.removeChild === "function") parent.removeChild(burst);
      else burst.remove();
    }
  }

  function computeRuns(container, kind) {
    const runs = [];
    let current = null;
    function flush() {
      if (current && current.items.length >= 2) runs.push(current);
      current = null;
    }
    if (kind === "bridge") {
      let lastParent = null;
      for (const card of collectDeep(container, isCardEl, [])) {
        const key = bridgeSenderKey(card);
        if (key && key === (current ? current.key : null) && card.parentNode === lastParent) {
          current.items.push(card);
        } else {
          flush();
          current = key ? { key: key, items: [card] } : null;
        }
        lastParent = card.parentNode;
      }
      flush();
      return runs;
    }
    for (const child of childList(container)) {
      if (isMsgEl(child)) {
        const key = threadSenderKey(child);
        if (key && current && key === current.key) current.items.push(child);
        else {
          flush();
          current = key ? { key: key, items: [child] } : null;
        }
      } else {
        flush(); // every non-message element breaks the run
      }
    }
    flush();
    return runs;
  }

  function wrapRuns(container, kind, runs) {
    for (const run of runs) {
      const first = run.items[0];
      const parent = first && first.parentNode;
      if (!parent || typeof parent.insertBefore !== "function") continue;
      const built = buildBurst(kind, run.items);
      parent.insertBefore(built.root, first);
      for (const it of run.items) built.itemsBox.appendChild(it);
      if (openKeys.has(runKeyOf(kind, run.items))) setOpen(built.root, true);
    }
  }

  // Roster-first correction of stale sender names on thread cards (Bridge
  // cards carry no display-name text of their own — their burst headers
  // resolve live already).
  function normalizeSenderNames(container) {
    for (const msg of collectDeep(container, isMsgEl, [])) {
      const key = threadSenderKey(msg);
      const handle = handleOfKey(key);
      if (!handle || !roster[handle]) continue;
      const nameEl = typeof msg.querySelector === "function" ? msg.querySelector("." + NAME_CLASS) : null;
      if (nameEl && textOf(nameEl) !== roster[handle]) nameEl.textContent = roster[handle];
    }
  }

  // ---- passes ----

  function applyTo(container, kind) {
    const d = doc();
    if (!d || !container) return { changed: false, skipped: false };
    kind = kind || (container.id === BRIDGE_SUBPANE_ID ? "bridge" : "thread");
    const before = walkSlots(container, kind);
    if (before && lastSigs[kind] === before) return { changed: false, skipped: true, kind: kind };
    unwrapAll(container);
    const runs = computeRuns(container, kind);
    wrapRuns(container, kind, runs);
    if (kind !== "bridge") normalizeSenderNames(container);
    lastSigs[kind] = walkSlots(container, kind);
    return { changed: true, skipped: false, kind: kind, runs: runs.length };
  }

  function applyAll() {
    const d = doc();
    if (!booted || !d) return { thread: null, bridge: null };
    inPass = true;
    try {
      const threadEl = typeof d.getElementById === "function" ? d.getElementById(THREAD_INNER_ID) : null;
      const bridgeEl = typeof d.getElementById === "function" ? d.getElementById(BRIDGE_SUBPANE_ID) : null;
      return {
        thread: threadEl ? applyTo(threadEl, "thread") : null,
        bridge: bridgeEl ? applyTo(bridgeEl, "bridge") : null
      };
    } finally {
      inPass = false;
    }
  }

  function schedulePass() {
    if (inPass || pendingTimer != null) return;
    const ms = cfg && typeof cfg.debounceMs === "number" ? cfg.debounceMs : DEFAULT_DEBOUNCE_MS;
    pendingTimer = setTimeout(function () {
      pendingTimer = null;
      applyAll();
    }, ms);
  }

  function startObserver() {
    const d = doc();
    if (!d || !d.body || typeof MutationObserver === "undefined" || !MutationObserver) return;
    try {
      observer = new MutationObserver(function () { schedulePass(); });
      observer.observe(d.body, { childList: true, subtree: true });
    } catch (_) {
      observer = null;
    }
  }

  // ---- lifecycle ----

  function init(opts) {
    opts = opts || {};
    cfg = {
      doc: opts.doc || (root && root.document) || null,
      fetchImpl: typeof opts.fetchImpl === "function" ? opts.fetchImpl : null,
      debounceMs: typeof opts.debounceMs === "number" ? opts.debounceMs : DEFAULT_DEBOUNCE_MS
    };
    booted = true;
    if (Array.isArray(opts.roster)) seedRoster(opts.roster);
    else refreshRoster();
    startObserver();
  }

  function reset() {
    if (observer && typeof observer.disconnect === "function") {
      try { observer.disconnect(); } catch (_) { /* already gone */ }
    }
    if (pendingTimer != null) {
      try { clearTimeout(pendingTimer); } catch (_) { /* not a timer */ }
    }
    observer = null;
    pendingTimer = null;
    inPass = false;
    uid = 0;
    roster = {};
    openKeys.clear();
    for (const k of Object.keys(lastSigs)) delete lastSigs[k];
    cfg = null;
    booted = false;
  }

  function getState() {
    return {
      booted: booted,
      rosterCount: Object.keys(roster).length,
      openCount: openKeys.size,
      uid: uid,
      sigs: JSON.parse(JSON.stringify(lastSigs))
    };
  }

  const api = {
    init: init,
    reset: reset,
    isReady: function () { return booted; },
    applyAll: applyAll,
    applyTo: applyTo,
    refreshRoster: refreshRoster,
    resolveSenderName: resolveSenderName,
    getState: getState,
    THREAD_INNER_ID: THREAD_INNER_ID,
    BRIDGE_SUBPANE_ID: BRIDGE_SUBPANE_ID,
    BURST_CLASS: BURST_CLASS,
    HEADER_CLASS: HEADER_CLASS,
    ITEMS_CLASS: ITEMS_CLASS
  };

  // Auto-boot in the browser (index.html parses #threadInner before this
  // script). Node tests require() the module with no global document, so the
  // auto-init stays dormant and scenarios call init({doc, fetchImpl}).
  if (root && typeof root.document !== "undefined" && root.document
      && typeof root.document.getElementById === "function") {
    try { init({}); } catch (_) { /* best-effort */ }
  }

  return api;
});