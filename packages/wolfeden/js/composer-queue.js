/* Composer Queue Server Sync (wp-06a.32) — bridges the local message queue
 * (``state.messageQueues``) to the server-backed Smart Queue Triage
 * endpoints (wp-06a.6): ``GET/POST /api/sessions/<id>/queue``,
 * ``/batch-claim``, ``/<item_id>/defer`` and ``DELETE /<item_id>``.
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfeDenComposerQueue`` for the thin hooks in
 * packages/wolfeden/index.html (Monolith Freeze §22 — the host delegates
 * here instead of growing inline logic):
 *
 *   init(opts)                          inject {doc, fetchImpl, timeoutMs} + boot
 *   onThreadSwitch(threadId)            hydrate the server queue for a thread
 *   onCouncilView()                     council views own no session queue
 *   onLocalEnqueue(key, item)           mirror a local enqueue to the server
 *   onLocalRemove(key, item)            cancel the server mirror of a removal
 *   onLocalClear(key)                   cancel every server mirror of a clear
 *   onLocalDispatched(key, item)        an item left the queue -> cancel its mirror
 *   deferItem / undeferItem / batchClaim  direct server-queue operations
 *   retryMirror(threadId, localId)      retry a failed enqueue mirror
 *   renderBadges()                      synchronous paint (tests / manual)
 *   getState()                          deep-cloned module state (tests)
 *
 * Contract (wp-06a.32):
 *   - Row badges distinguish Batched (server status "claimed"), Deferred
 *     ("deferred"), "Syncing…" (enqueue mirror in flight) and "Not synced"
 *     (mirror failed -> Retry button). Callback-source items carry a
 *     Callback tag in the sync strip below the queued bar.
 *   - Optimistic mutations (remove / defer / undefer / claim) roll back and
 *     surface a one-line error when the server refuses.
 *   - Queued-bar rows are matched to server items by exact text (local
 *     ``item.message`` === server ``item.text``; the backend never trims),
 *     consumed in row order as a multiset.
 *   - Hydration always asks ``include_deferred=1&include_claimed=1`` so
 *     Batched and Deferred badges are visible; a per-thread sequence
 *     number drops stale responses.
 *   - All dynamic text goes through the internal escaper (zero XSS); defer
 *     times render in the browser's local timezone via Intl (never
 *     hardcoded) and degrade to the raw ISO string.
 *
 * CSS: packages/wolfeden/css/composer-queue.css (theme tokens only, linked
 * by the host page). tests/test_composer_queue_ui.py guards the contract.
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenComposerQueue = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const BAR_ID = "queuedMessagesBar";
  const STRIP_ID = "composerQueueSyncStrip";
  const SESSION_KEY_PREFIX = "session:";
  const DEFAULT_TIMEOUT_MS = 15000;
  const ONE_LINE_LEN = 180;

  // ---- module state (reset() clears every map; tests rely on this) ----
  let cfg = null;                 // {doc, fetchImpl, timeoutMs}
  let booted = false;
  let bootWaiting = false;
  let currentThreadId = "";       // session thread the bar belongs to ("" = none/council)
  let barEl = null;
  let stripEl = null;
  let observer = null;
  let renderQueued = false;
  let decorMap = new Map();       // row element -> decoration node (rebuilt per pass)
  const threads = {};             // threadId -> cache {items, counts, loadedAt, loading, error, lastError, lastClaim}
  const mirrors = {};             // threadId -> {localId: serverId}
  const pendingRows = {};         // threadId -> [{localId, text, state, error, at, source, deliveryMode, meta}]
  const pendingRefs = {};         // threadId -> {localId: hostItemRef}
  const inFlight = {};            // opKey -> true (get:/mirror:/cancel:/defer:/claim:/confirm:/transfer:)
  const flushingKeys = {};        // threadId -> true (non-destructive flush lock)
  let hostBridge = null;          // {getQueue, setQueue, saveKey, render, isBusy, dispatchSession, onShiftRotated}
  let storageSyncHandler = null;
  let storageSyncKey = "";
  let visibleServerIds = {};      // serverIds of rows decorated in this pass
  let hydrateSeq = {};            // threadId -> last hydrate sequence number
  let hydrateSeqNext = 1;

  // ---- small helpers ----

  function escFallback(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function oneLine(v) {
    const s = String(v == null ? "" : v).replace(/\s+/g, " ").trim();
    return s.length > ONE_LINE_LEN ? s.slice(0, ONE_LINE_LEN) + "…" : s;
  }

  // "session:<id>" -> id; anything else (council keys, null) -> "".
  function threadOfKey(key) {
    const s = String(key == null ? "" : key);
    if (s.indexOf(SESSION_KEY_PREFIX) !== 0) return "";
    return s.slice(SESSION_KEY_PREFIX.length).trim();
  }

  function queueUrl(tid) {
    return "/api/sessions/" + encodeURIComponent(String(tid || "")) + "/queue";
  }

  function findItemIndex(t, serverId) {
    if (!t || !Array.isArray(t.items)) return -1;
    for (let i = 0; i < t.items.length; i++) {
      if (String(t.items[i].id || "") === String(serverId)) return i;
    }
    return -1;
  }

  function cloneJson(v) {
    try {
      return JSON.parse(JSON.stringify(v));
    } catch (_) {
      return null;
    }
  }

  function currentDoc() {
    if (cfg && cfg.doc) return cfg.doc;
    if (root && typeof root.document !== "undefined" && root.document) return root.document;
    return null;
  }

  // Browser-local formatting only — the user's timezone decides, never a
  // hardcoded one. Bad/missing input degrades to the raw ISO string.
  function fmtLocal(isoStr) {
    if (isoStr == null || isoStr === "") return "";
    const raw = String(isoStr);
    try {
      const d = new Date(raw);
      if (isNaN(d.getTime())) return raw;
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit"
      }).format(d);
    } catch (_) {
      return raw;
    }
  }

  // ---- fetch wrapper (never rejects; always returns a result object) ----

  function doFetch(url, opts) {
    opts = opts || {};
    const method = String(opts.method || "GET").toUpperCase();
    const headers = { "Content-Type": "application/json" };
    const init = {
      method: method,
      headers: headers,
      credentials: "same-origin"
    };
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
      return Promise.resolve({ ok: false, status: 0, data: null, error: "fetch is unavailable", timedOut: false, aborted: false });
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
            return { ok: Boolean(res && res.ok), status: status, data: data, error: error, timedOut: false, aborted: false };
          })
          .catch(function () {
            return { ok: Boolean(res && res.ok) && status < 400, status: status, data: null, error: "invalid server response", timedOut: false, aborted: false };
          });
      })
      .catch(function (err) {
        if (timer != null && typeof clearTimeout === "function") clearTimeout(timer);
        const aborted = Boolean(err && (err.name === "AbortError" || err.code === 20));
        return {
          ok: false, status: 0, data: null,
          error: aborted ? "request timed out" : String((err && err.message) || err || "network error"),
          timedOut: aborted, aborted: aborted
        };
      });
  }

  // ---- thread cache accessors ----

  function getThread(tid) {
    if (!threads[tid]) {
      threads[tid] = {
        items: [],
        counts: { total: 0, queued: 0, deferred: 0, batched: 0, composer: 0, callbacks: 0 },
        loadedAt: 0,
        loading: false,
        error: "",
        lastError: "",
        lastClaim: null
      };
    }
    return threads[tid];
  }

  function getMirrors(tid) {
    if (!mirrors[tid]) mirrors[tid] = {};
    return mirrors[tid];
  }

  function getPending(tid) {
    if (!Array.isArray(pendingRows[tid])) pendingRows[tid] = [];
    return pendingRows[tid];
  }

  function removePending(tid, localId) {
    const pend = getPending(tid);
    for (let i = pend.length - 1; i >= 0; i--) {
      if (pend[i].localId === localId) pend.splice(i, 1);
    }
    if (pendingRefs[tid]) delete pendingRefs[tid][localId];
  }

  function setHostBridge(bridge) {
    hostBridge = (bridge && typeof bridge === "object") ? bridge : null;
  }

  function queueItemsMatch(a, b) {
    if (!a || !b) return false;
    if (a === b) return true;
    if (a.id && b.id && String(a.id) === String(b.id)) return true;
    if (a.client_msg_id && b.client_msg_id && String(a.client_msg_id) === String(b.client_msg_id)) return true;
    if (a.serverId && b.serverId && String(a.serverId) === String(b.serverId)) return true;
    return false;
  }

  function extractItemMeta(item) {
    const meta = {};
    if (!item || typeof item !== "object") return meta;
    if (item.client_msg_id) meta.client_msg_id = String(item.client_msg_id);
    if (item.rawMsg != null) meta.rawMsg = String(item.rawMsg);
    if (item.model) meta.model = String(item.model);
    if (item.effort) meta.effort = String(item.effort);
    if (item.permission_mode) meta.permission_mode = String(item.permission_mode);
    if (Array.isArray(item.attachments) && item.attachments.length) meta.attachments = item.attachments.slice();
    if (item.card_id) meta.card_id = item.card_id;
    if (item.cardKey) meta.cardKey = item.cardKey;
    if (item.decision_meta != null) meta.decision_meta = item.decision_meta;
    return meta;
  }

  function normalizeServerQueueItem(it) {
    const meta = (it && it.metadata && typeof it.metadata === "object") ? it.metadata : {};
    const srvId = String(it.id || "");
    const localId = String(meta.local_id || srvId);
    const text = String(it.text != null ? it.text : "");
    const createdAt = String(it.created_at || "");
    const parsedMs = createdAt ? Date.parse(createdAt) : NaN;
    const out = {
      id: localId,
      serverId: srvId,
      client_msg_id: String(meta.client_msg_id || srvId),
      rawMsg: meta.rawMsg != null ? String(meta.rawMsg) : text,
      message: text,
      model: meta.model ? String(meta.model) : "",
      effort: meta.effort ? String(meta.effort) : "",
      permission_mode: meta.permission_mode ? String(meta.permission_mode) : "",
      attachments: Array.isArray(meta.attachments) ? meta.attachments.slice() : [],
      delivery_mode: String(it.delivery_mode || "send_now"),
      status: String(it.status || "queued"),
      createdAt: createdAt,
      enqueuedAtMs: isNaN(parsedMs) ? Date.now() : parsedMs,
      dispatchFailed: Boolean(it.last_error),
      lastError: it.last_error ? String(it.last_error) : ""
    };
    if (meta.card_id) out.card_id = meta.card_id;
    if (meta.cardKey) out.cardKey = meta.cardKey;
    if (meta.decision_meta != null) out.decision_meta = meta.decision_meta;
    if (meta.source) out.source = String(meta.source);
    return out;
  }

  function syncHostQueueFromServer(tid) {
    if (!hostBridge || typeof hostBridge.setQueue !== "function") return;
    const key = SESSION_KEY_PREFIX + tid;
    const t = getThread(tid);
    const mir = getMirrors(tid);
    const existing = (typeof hostBridge.getQueue === "function" && Array.isArray(hostBridge.getQueue(key)))
      ? hostBridge.getQueue(key)
      : [];
    const activeStatuses = { queued: true, claimed: true, deferred: true };
    const projected = [];
    const seenIds = {};
    t.items.forEach(function (it) {
      if (!it || !it.id) return;
      if (String(it.source || "composer") !== "composer") return;
      const st = String(it.status || "queued");
      if (!activeStatuses[st]) return;
      const norm = normalizeServerQueueItem(it);
      // Carry over transient _dispatching flag if this item is actively in flight.
      for (let i = 0; i < existing.length; i++) {
        if (existing[i] && existing[i]._dispatching && queueItemsMatch(existing[i], norm)) {
          norm._dispatching = true;
          break;
        }
      }
      mir[norm.id] = norm.serverId;
      seenIds[norm.id] = true;
      seenIds[norm.serverId] = true;
      if (norm.client_msg_id) seenIds[norm.client_msg_id] = true;
      projected.push(norm);
    });
    // Preserve pending local items not yet present on the server.
    const pend = getPending(tid);
    const refs = pendingRefs[tid] || {};
    pend.forEach(function (p) {
      if (!p || !p.localId) return;
      const pMeta = (p.meta && typeof p.meta === "object") ? p.meta : {};
      if (seenIds[p.localId] || (pMeta.client_msg_id && seenIds[pMeta.client_msg_id])) return;
      let match = refs[p.localId] || null;
      if (!match) {
        for (let i = 0; i < existing.length; i++) {
          if (existing[i] && String(existing[i].id || "") === p.localId) {
            match = existing[i];
            break;
          }
        }
      }
      if (match) {
        projected.push(match);
      } else {
        projected.push({
          id: p.localId,
          client_msg_id: pMeta.client_msg_id || p.localId,
          rawMsg: pMeta.rawMsg != null ? pMeta.rawMsg : p.text,
          message: p.text,
          model: pMeta.model || "",
          effort: pMeta.effort || "",
          permission_mode: pMeta.permission_mode || "",
          attachments: Array.isArray(pMeta.attachments) ? pMeta.attachments.slice() : [],
          delivery_mode: p.deliveryMode || "send_now",
          status: "queued",
          createdAt: "",
          enqueuedAtMs: p.at || Date.now(),
          dispatchFailed: false,
          lastError: ""
        });
      }
      seenIds[p.localId] = true;
    });
    hostBridge.setQueue(key, projected);
    if (typeof hostBridge.saveKey === "function") hostBridge.saveKey(key, projected);
    if (typeof hostBridge.render === "function") hostBridge.render();
  }

  function hasPendingFifo(threadId, localList) {
    const tid = String(threadId == null ? "" : threadId).trim();
    if (tid && flushingKeys[tid]) return true;
    const list = Array.isArray(localList)
      ? localList
      : (tid && hostBridge && typeof hostBridge.getQueue === "function"
          ? hostBridge.getQueue(SESSION_KEY_PREFIX + tid)
          : null);
    if (Array.isArray(list)) {
      for (let i = 0; i < list.length; i++) {
        const it = list[i];
        if (it && String(it.status || "queued") !== "deferred" && String(it.delivery_mode || "send_now") !== "send_later") return true;
      }
    }
    if (!tid) return false;
    const pend = pendingRows[tid];
    if (Array.isArray(pend)) {
      for (let i = 0; i < pend.length; i++) {
        if (pend[i] && String(pend[i].deliveryMode || "send_now") !== "send_later") return true;
      }
    }
    const t = threads[tid];
    if (t && Array.isArray(t.items)) {
      for (let i = 0; i < t.items.length; i++) {
        const it = t.items[i];
        if (!it || String(it.source || "composer") !== "composer") continue;
        const st = String(it.status || "queued");
        if ((st === "queued" || st === "claimed") && String(it.delivery_mode || "send_now") !== "send_later") {
          return true;
        }
      }
    }
    return false;
  }

  function mergeSaveLocalStorage(lsKey, allQueues, touchedKey) {
    const ls = (root && root.localStorage)
      || (typeof globalThis !== "undefined" ? globalThis.localStorage : null);
    if (!ls || typeof ls.setItem !== "function") return null;
    let existing = {};
    try {
      const raw = JSON.parse(ls.getItem(lsKey) || "{}");
      if (raw && typeof raw === "object" && !Array.isArray(raw)) existing = raw;
    } catch (_) { existing = {}; }
    const next = Object.assign({}, existing);
    const src = (allQueues && typeof allQueues === "object" && !Array.isArray(allQueues)) ? allQueues : {};
    if (typeof touchedKey === "string" && touchedKey) {
      if (Array.isArray(src[touchedKey]) && src[touchedKey].length > 0) {
        next[touchedKey] = src[touchedKey];
      } else {
        delete next[touchedKey];
      }
    } else {
      Object.keys(src).forEach(function (k) {
        if (Array.isArray(src[k]) && src[k].length > 0) next[k] = src[k];
        else delete next[k];
      });
    }
    try {
      ls.setItem(lsKey, JSON.stringify(next, function (k, v) {
        return k === "_dispatching" ? undefined : v;
      }));
    } catch (_) { /* quota / private mode */ }
    return next;
  }

  function detachStorageSync() {
    if (storageSyncHandler && root && typeof root.removeEventListener === "function") {
      try { root.removeEventListener("storage", storageSyncHandler); } catch (_) { /* best-effort */ }
    }
    storageSyncHandler = null;
    storageSyncKey = "";
  }

  function installStorageSync(lsKey, onExternalChange) {
    detachStorageSync();
    const target = root;
    if (!target || typeof target.addEventListener !== "function") return function () {};
    storageSyncKey = String(lsKey || "");
    storageSyncHandler = function (ev) {
      if (!ev || (ev.key !== null && ev.key !== storageSyncKey)) return;
      let parsed = {};
      try {
        const raw = ev.newValue != null
          ? ev.newValue
          : (target.localStorage ? target.localStorage.getItem(storageSyncKey) : "{}");
        const obj = JSON.parse(raw || "{}");
        if (obj && typeof obj === "object" && !Array.isArray(obj)) parsed = obj;
      } catch (_) { parsed = {}; }
      if (typeof onExternalChange === "function") {
        try { onExternalChange(parsed, ev); } catch (_) { /* best-effort */ }
      }
    };
    target.addEventListener("storage", storageSyncHandler);
    return detachStorageSync;
  }

  function recomputeCounts(tid) {
    const t = getThread(tid);
    const counts = { total: t.items.length, queued: 0, deferred: 0, batched: 0, composer: 0, callbacks: 0 };
    t.items.forEach(function (it) {
      const status = String(it.status || "queued");
      if (status === "deferred") counts.deferred++;
      else if (status === "claimed") counts.batched++;
      else counts.queued++;
      if (String(it.source || "composer") === "callback") counts.callbacks++;
      else counts.composer++;
    });
    t.counts = counts;
  }

  function pruneMirrors(tid) {
    const t = getThread(tid);
    const mir = getMirrors(tid);
    const alive = {};
    t.items.forEach(function (it) { alive[String(it.id || "")] = true; });
    Object.keys(mir).forEach(function (lid) {
      if (!alive[String(mir[lid] || "")]) delete mir[lid];
    });
  }

  function mergeServerItem(tid, item) {
    if (!tid || !item || !item.id) return;
    const t = getThread(tid);
    const idx = findItemIndex(t, String(item.id));
    if (idx >= 0) t.items[idx] = item;
    else t.items.push(item);
    recomputeCounts(tid);
  }

  // ---- hydration ----

  function hydrate(threadId) {
    const tid = String(threadId == null ? "" : threadId).trim();
    if (!tid) return Promise.resolve(null);
    const t = getThread(tid);
    const seq = hydrateSeqNext++;
    hydrateSeq[tid] = seq;
    t.loading = true;
    scheduleRender();
    return doFetch(queueUrl(tid) + "?include_deferred=1&include_claimed=1", { method: "GET" })
      .then(function (res) {
        t.loading = false;
        if (hydrateSeq[tid] !== seq) return null; // a newer hydrate owns this thread
        if (!res.ok) {
          t.error = res.error || "Server queue sync failed";
          scheduleRender();
          return null;
        }
        const data = (res.data && typeof res.data === "object") ? res.data : {};
        t.items = Array.isArray(data.items)
          ? data.items.filter(function (it) { return it && typeof it === "object" && it.id; })
          : [];
        t.loadedAt = Date.now();
        t.error = "";
        pruneMirrors(tid);
        recomputeCounts(tid);
        syncHostQueueFromServer(tid);
        scheduleRender();
        return data;
      });
  }

  function onThreadSwitch(threadId) {
    const tid = String(threadId == null ? "" : threadId).trim();
    if (!tid) {
      currentThreadId = "";
      scheduleRender();
      return null;
    }
    currentThreadId = tid;
    scheduleRender(); // paint from cache immediately, then refresh
    return hydrate(tid);
  }

  // Council views render the same bar markup for council queues that the
  // server triage never sees — own no thread and strip stale decorations.
  function onCouncilView() {
    currentThreadId = "";
    decorMap.forEach(function (decor) {
      try { decor.innerHTML = ""; } catch (_) { /* best-effort */ }
    });
    visibleServerIds = {};
    scheduleRender();
  }

  // ---- local-queue mirroring ----

  function postEnqueue(tid, entry) {
    const fk = "mirror:" + tid + ":" + entry.localId;
    if (inFlight[fk]) return null;
    inFlight[fk] = true;
    const sendModeApi = (typeof window !== "undefined" && window.WolfeDenSendMode) ? window.WolfeDenSendMode : null;
    const selectedMode = entry.deliveryMode
      ? entry.deliveryMode
      : ((sendModeApi && typeof sendModeApi.getSelectedMode === "function")
          ? sendModeApi.getSelectedMode()
          : "send_now");
    const metadata = Object.assign({ local_id: entry.localId, source: entry.source || "composer" }, entry.meta || {});
    const body = {
      text: entry.text,
      sender: "human",
      priority: "normal",
      delivery_mode: selectedMode === "send_later" ? "send_later" : "send_now",
      metadata: metadata
    };
    return doFetch(queueUrl(tid), { method: "POST", body: JSON.stringify(body) })
      .then(function (res) {
        delete inFlight[fk];
        if (res.ok && res.data && res.data.item && res.data.item.id) {
          const srvId = String(res.data.item.id);
          const ref = (pendingRefs[tid] && pendingRefs[tid][entry.localId]) || null;
          let refStamped = false;
          if (ref && typeof ref === "object" && ref.serverId !== srvId) {
            ref.serverId = srvId;
            refStamped = true;
          }
          if (hostBridge && typeof hostBridge.getQueue === "function") {
            const key = SESSION_KEY_PREFIX + tid;
            const list = hostBridge.getQueue(key);
            if (Array.isArray(list)) {
              let changed = refStamped;
              for (let i = 0; i < list.length; i++) {
                if (list[i] && String(list[i].id || "") === entry.localId && list[i].serverId !== srvId) {
                  list[i].serverId = srvId;
                  changed = true;
                }
              }
              if (changed && typeof hostBridge.saveKey === "function") hostBridge.saveKey(key, list);
            }
          }
          removePending(tid, entry.localId);
          getMirrors(tid)[entry.localId] = srvId;
          mergeServerItem(tid, res.data.item);
        } else {
          entry.state = "failed";
          entry.error = res.error || "Server queue sync failed";
        }
        scheduleRender();
        return { ok: Boolean(res.ok), error: res.error || "", serverId: (res.ok && res.data && res.data.item && res.data.item.id) ? String(res.data.item.id) : "" };
      });
  }

  function onLocalEnqueue(key, item) {
    const tid = threadOfKey(key);
    if (!tid || !item || typeof item !== "object") return null;
    const localId = String(item.id || "");
    const text = String(item.message != null ? item.message : (item.rawMsg || ""));
    if (!localId || !String(text).trim()) return null;
    const pend = getPending(tid);
    for (let i = 0; i < pend.length; i++) {
      if (pend[i].localId === localId) return null; // already tracked
    }
    if (getMirrors(tid)[localId]) return null; // already mirrored
    const entry = {
      localId: localId,
      text: text,
      state: "syncing",
      error: "",
      at: Date.now(),
      source: String(item.source || "composer"),
      deliveryMode: item.delivery_mode === "send_later" ? "send_later" : (item.delivery_mode === "send_now" ? "send_now" : ""),
      meta: extractItemMeta(item)
    };
    if (!pendingRefs[tid]) pendingRefs[tid] = {};
    pendingRefs[tid][localId] = item;
    pend.push(entry);
    scheduleRender();
    return postEnqueue(tid, entry);
  }

  function retryMirror(threadId, localId) {
    const tid = String(threadId == null ? "" : threadId).trim();
    localId = String(localId == null ? "" : localId).trim();
    if (!tid || !localId) return null;
    const pend = getPending(tid);
    let entry = null;
    for (let i = 0; i < pend.length; i++) {
      if (pend[i].localId === localId) { entry = pend[i]; break; }
    }
    if (!entry) return null;
    entry.state = "syncing";
    entry.error = "";
    scheduleRender();
    return postEnqueue(tid, entry);
  }

  // Optimistic removal of one server item with rollback on failure.
  function cancelServerItem(tid, serverId, localId) {
    tid = String(tid == null ? "" : tid).trim();
    serverId = String(serverId == null ? "" : serverId);
    localId = String(localId == null ? "" : localId);
    if (!tid || !serverId) return null;
    const fk = "cancel:" + tid + ":" + serverId;
    if (inFlight[fk]) return null;
    inFlight[fk] = true;
    const t = getThread(tid);
    const idx = findItemIndex(t, serverId);
    const removed = idx >= 0 ? t.items.splice(idx, 1)[0] : null;
    const mir = getMirrors(tid);
    const hadMirror = Boolean(localId) && String(mir[localId] || "") === serverId;
    if (hadMirror) delete mir[localId];
    recomputeCounts(tid);
    scheduleRender();
    return doFetch(queueUrl(tid) + "/" + encodeURIComponent(serverId), { method: "DELETE" })
      .then(function (res) {
        delete inFlight[fk];
        if (!res.ok) {
          // Roll back: the UI must never claim a removal the server refused.
          if (removed) {
            const at = (idx >= 0 && idx <= t.items.length) ? idx : t.items.length;
            t.items.splice(at, 0, removed);
          }
          if (hadMirror && localId) mir[localId] = serverId;
          t.lastError = "Could not remove from the server queue ("
            + (res.error || "HTTP " + res.status) + ") — item restored";
          recomputeCounts(tid);
        } else {
          t.lastError = "";
        }
        scheduleRender();
        return { ok: Boolean(res.ok), rolledBack: Boolean(!res.ok && removed), error: res.error || "" };
      });
  }

  // The local copy of a row is gone (remove / edit-back / dispatch): drop the
  // sync tracking and cancel its server mirror.
  function onLocalRemove(key, item) {
    const tid = threadOfKey(key);
    if (!tid || !item || typeof item !== "object") return null;
    const localId = String(item.id || "");
    if (!localId) return null;
    removePending(tid, localId);
    const mir = getMirrors(tid);
    const serverId = String(mir[localId] || "");
    if (!serverId) {
      scheduleRender();
      return null;
    }
    return cancelServerItem(tid, serverId, localId);
  }

  function onLocalDispatched(key, item) {
    // Same semantics as a removal: the item left the local queue through
    // /reply, so its server mirror must not survive as a stale duplicate.
    return onLocalRemove(key, item);
  }

  function confirmServerItem(tid, serverId, localId) {
    tid = String(tid == null ? "" : tid).trim();
    serverId = String(serverId == null ? "" : serverId);
    localId = String(localId == null ? "" : localId);
    if (!tid || !serverId) return Promise.resolve({ ok: false, status: 0, error: "missing id" });
    const fk = "confirm:" + tid + ":" + serverId;
    if (inFlight[fk]) return Promise.resolve({ ok: false, status: 0, error: "already confirming" });
    inFlight[fk] = true;
    return doFetch(queueUrl(tid) + "/" + encodeURIComponent(serverId) + "/confirm", {
      method: "POST",
      body: JSON.stringify({})
    }).then(function (res) {
      delete inFlight[fk];
      if (res.ok) {
        const t = getThread(tid);
        const idx = findItemIndex(t, serverId);
        if (idx >= 0) t.items.splice(idx, 1);
        const mir = getMirrors(tid);
        if (localId && String(mir[localId] || "") === serverId) delete mir[localId];
        recomputeCounts(tid);
        scheduleRender();
      }
      return { ok: Boolean(res.ok), status: res.status, error: res.error || "" };
    });
  }

  function transferServerQueue(oldTid, targetTid) {
    oldTid = String(oldTid == null ? "" : oldTid).trim();
    targetTid = String(targetTid == null ? "" : targetTid).trim();
    if (!oldTid || !targetTid || oldTid === targetTid) {
      return Promise.resolve({ ok: false, status: 0, error: "invalid transfer target" });
    }
    const fk = "transfer:" + oldTid + ":" + targetTid;
    if (inFlight[fk]) return Promise.resolve({ ok: false, status: 0, error: "transfer in flight" });
    inFlight[fk] = true;
    return doFetch(queueUrl(oldTid) + "/transfer", {
      method: "POST",
      body: JSON.stringify({ target_thread_id: targetTid })
    }).then(function (res) {
      delete inFlight[fk];
      return { ok: Boolean(res.ok), status: res.status, data: res.data || null, error: res.error || "" };
    });
  }

  async function flushSessionQueue(threadId, opts) {
    const tid = String(threadId == null ? "" : threadId).trim();
    if (!tid || flushingKeys[tid]) return false;
    if (!hostBridge || typeof hostBridge.getQueue !== "function"
        || typeof hostBridge.setQueue !== "function"
        || typeof hostBridge.dispatchSession !== "function") {
      return false;
    }
    const key = SESSION_KEY_PREFIX + tid;
    const queue = hostBridge.getQueue(key);
    if (!Array.isArray(queue) || !queue.length) return false;
    const userInitiated = Boolean(opts && opts.userInitiated);
    let item = null;
    for (let i = 0; i < queue.length; i++) {
      const cand = queue[i];
      if (!cand) continue;
      if (!userInitiated && String(cand.delivery_mode || "send_now") === "send_later") continue;
      if (!userInitiated && cand.dispatchFailed) continue;
      item = cand;
      break;
    }
    if (!item) return false;
    if (userInitiated) {
      delete item.dispatchFailed;
      delete item.lastError;
    }
    flushingKeys[tid] = true;
    item._dispatching = true;
    if (typeof hostBridge.render === "function") hostBridge.render();
    let shouldHydrate = false;
    try {
      const res = await hostBridge.dispatchSession(tid, item);
      delete item._dispatching;
      const confirmed = res === true || Boolean(res && res.ok === true);
      if (confirmed) {
        const cur = Array.isArray(hostBridge.getQueue(key)) ? hostBridge.getQueue(key) : [];
        const next = cur.filter(function (x) { return !queueItemsMatch(x, item); });
        hostBridge.setQueue(key, next);
        if (typeof hostBridge.saveKey === "function") hostBridge.saveKey(key, next);
        const localId = String(item.id || "");
        const mir = getMirrors(tid);
        const serverId = String(item.serverId || mir[localId] || "");
        removePending(tid, localId);
        if (localId && mir[localId]) delete mir[localId];
        if (serverId) {
          try { await confirmServerItem(tid, serverId, localId); } catch (_) { /* best-effort */ }
        }
        return true;
      }
      if (res && res.rotatedTo) {
        const liveTid = String(res.rotatedTo).trim();
        if (liveTid && liveTid !== tid) {
          try { await transferServerQueue(tid, liveTid); } catch (_) { /* best-effort */ }
          const liveKey = SESSION_KEY_PREFIX + liveTid;
          const oldItems = (Array.isArray(hostBridge.getQueue(key)) ? hostBridge.getQueue(key).slice() : [item]);
          oldItems.forEach(function (x) { if (x) delete x._dispatching; });
          const liveExisting = Array.isArray(hostBridge.getQueue(liveKey)) ? hostBridge.getQueue(liveKey).slice() : [];
          const merged = oldItems.concat(liveExisting.filter(function (lx) {
            return !oldItems.some(function (ox) { return queueItemsMatch(ox, lx); });
          }));
          // Migrate mirrors & pending tracking to the live shift without deleting on server.
          const oldMir = getMirrors(tid);
          const liveMir = getMirrors(liveTid);
          Object.keys(oldMir).forEach(function (lid) {
            liveMir[lid] = oldMir[lid];
            delete oldMir[lid];
          });
          if (Array.isArray(pendingRows[tid]) && pendingRows[tid].length) {
            pendingRows[liveTid] = getPending(liveTid).concat(pendingRows[tid]);
            pendingRows[tid] = [];
          }
          if (pendingRefs[tid]) {
            if (!pendingRefs[liveTid]) pendingRefs[liveTid] = {};
            Object.keys(pendingRefs[tid]).forEach(function (lid) {
              pendingRefs[liveTid][lid] = pendingRefs[tid][lid];
            });
            delete pendingRefs[tid];
          }
          hostBridge.setQueue(key, []);
          if (typeof hostBridge.saveKey === "function") hostBridge.saveKey(key, []);
          hostBridge.setQueue(liveKey, merged);
          if (typeof hostBridge.saveKey === "function") hostBridge.saveKey(liveKey, merged);
          if (typeof hostBridge.onShiftRotated === "function") {
            hostBridge.onShiftRotated(tid, liveTid, merged);
          }
          return true;
        }
      }
      if (res && res.inFlight) {
        shouldHydrate = true;
        return false;
      }
      const curFail = Array.isArray(hostBridge.getQueue(key)) ? hostBridge.getQueue(key) : [];
      if (typeof hostBridge.saveKey === "function") hostBridge.saveKey(key, curFail);
      return false;
    } finally {
      delete item._dispatching;
      delete flushingKeys[tid];
      if (typeof hostBridge.render === "function") hostBridge.render();
      if (shouldHydrate) hydrate(tid);
    }
  }

  function onLocalClear(key) {
    const tid = threadOfKey(key);
    if (!tid) return null;
    pendingRows[tid] = [];
    const mir = getMirrors(tid);
    const jobs = [];
    Object.keys(mir).forEach(function (lid) {
      const p = cancelServerItem(tid, mir[lid], lid);
      if (p) jobs.push(p);
    });
    scheduleRender();
    return jobs.length ? Promise.all(jobs) : null;
  }

  // ---- defer / undefer ----

  function mutateDefer(tid, serverId, body) {
    const fk = "defer:" + tid + ":" + serverId;
    if (inFlight[fk]) return null;
    inFlight[fk] = true;
    const t = getThread(tid);
    const idx = findItemIndex(t, serverId);
    const prev = idx >= 0 ? {
      status: String(t.items[idx].status || ""),
      defer_reason: String(t.items[idx].defer_reason || ""),
      defer_until: String(t.items[idx].defer_until || "")
    } : null;
    // Optimistic view patch so the badge flips before the round-trip.
    if (idx >= 0) {
      const undefering = Boolean(body && body.undefer);
      t.items[idx].status = undefering ? "queued" : "deferred";
      if (!undefering) {
        if (body.defer_reason) t.items[idx].defer_reason = String(body.defer_reason);
        if (body.defer_until) t.items[idx].defer_until = String(body.defer_until);
      } else {
        delete t.items[idx].defer_reason;
        delete t.items[idx].defer_until;
      }
      recomputeCounts(tid);
    }
    scheduleRender();
    const url = queueUrl(tid) + "/" + encodeURIComponent(serverId) + "/defer";
    return doFetch(url, { method: "POST", body: JSON.stringify(body || {}) })
      .then(function (res) {
        delete inFlight[fk];
        if (res.ok) {
          t.lastError = "";
          if (res.data && res.data.item && res.data.item.id) mergeServerItem(tid, res.data.item);
          else if (idx >= 0 && prev) {
            // No item echoed back: restore the authoritative snapshot shape.
            t.items[idx].status = prev.status;
            t.items[idx].defer_reason = prev.defer_reason;
            t.items[idx].defer_until = prev.defer_until;
          }
        } else {
          if (idx >= 0 && prev) {
            t.items[idx].status = prev.status;
            t.items[idx].defer_reason = prev.defer_reason;
            t.items[idx].defer_until = prev.defer_until;
          }
          t.lastError = (body && body.undefer ? "Resume" : "Defer") + " failed — "
            + (res.error || "HTTP " + res.status);
          recomputeCounts(tid);
        }
        scheduleRender();
        return { ok: Boolean(res.ok), data: res.data || null, error: res.error || "" };
      });
  }

  function deferItem(threadId, serverId, opts) {
    const tid = String(threadId == null ? "" : threadId).trim();
    serverId = String(serverId == null ? "" : serverId);
    if (!tid || !serverId) return null;
    opts = (opts && typeof opts === "object") ? opts : {};
    const body = {};
    if (opts.reason) body.reason = String(opts.reason);
    if (opts.deferSeconds != null) body.defer_seconds = opts.deferSeconds;
    if (opts.deferUntil) body.defer_until = String(opts.deferUntil);
    return mutateDefer(tid, serverId, body);
  }

  function undeferItem(threadId, serverId) {
    const tid = String(threadId == null ? "" : threadId).trim();
    serverId = String(serverId == null ? "" : serverId);
    if (!tid || !serverId) return null;
    return mutateDefer(tid, serverId, { undefer: true });
  }

  function toggleDefer(tid, serverId) {
    tid = String(tid == null ? "" : tid).trim();
    serverId = String(serverId == null ? "" : serverId);
    if (!tid || !serverId) return null;
    const t = threads[tid];
    const idx = t ? findItemIndex(t, serverId) : -1;
    if (idx < 0) return hydrate(tid); // not in the synced view — refresh and retry
    if (String(t.items[idx].status || "") === "deferred") return undeferItem(tid, serverId);
    return deferItem(tid, serverId, {});
  }

  // ---- batch claim ----

  function batchClaim(threadId, opts) {
    const tid = String(threadId == null ? "" : threadId).trim();
    if (!tid) return null;
    const fk = "claim:" + tid;
    if (inFlight[fk]) return null;
    inFlight[fk] = true;
    opts = (opts && typeof opts === "object") ? opts : {};
    const body = {};
    if (Array.isArray(opts.itemIds) && opts.itemIds.length) {
      body.item_ids = opts.itemIds.map(function (x) { return String(x); });
    }
    if (opts.maxItems != null) body.max_items = opts.maxItems;
    if (opts.includeCallbacks) body.include_callbacks = true;
    const t = getThread(tid);
    scheduleRender();
    return doFetch(queueUrl(tid) + "/batch-claim", { method: "POST", body: JSON.stringify(body) })
      .then(function (res) {
        delete inFlight[fk];
        if (res.ok && res.data && typeof res.data === "object") {
          const claimedList = Array.isArray(res.data.claimed) ? res.data.claimed : [];
          claimedList.forEach(function (it) { mergeServerItem(tid, it); });
          t.lastClaim = {
            threadId: tid,
            at: Date.now(),
            claimedCount: Number(res.data.claimed_count || claimedList.length) || 0,
            combinedText: String(res.data.combined_text || "")
          };
          t.lastError = "";
        } else {
          t.lastError = "Batch claim failed — " + (res.error || "HTTP " + res.status);
        }
        scheduleRender();
        return { ok: Boolean(res.ok), data: res.data || null, error: res.error || "" };
      });
  }

  // ---- rendering ----

  function scheduleRender() {
    if (renderQueued) return;
    renderQueued = true;
    const run = function () {
      renderQueued = false;
      try {
        renderBadges();
      } catch (err) {
        try {
          if (root && root.console && root.console.error) {
            root.console.error("[composer-queue] render failed", err);
          }
        } catch (_) { /* never throw out of the observer */ }
      }
    };
    if (typeof setTimeout === "function") setTimeout(run, 0);
    else run();
  }

  function renderBadges() {
    const doc = currentDoc();
    if (!doc) return;
    if (!booted && !barEl) bootstrap();
    decorateBarRows();
    renderStrip();
  }

  function matchPool(pool, rowText) {
    for (let i = 0; i < pool.length; i++) {
      const p = pool[i];
      if (p.consumed) continue;
      const text = p.kind === "server"
        ? String(p.item.text || "")
        : String(p.entry.text || "");
      if (text === rowText) {
        p.consumed = true;
        return p;
      }
    }
    return null;
  }

  function deferTitle(it) {
    const parts = [];
    const reason = String((it && it.defer_reason) || "").trim();
    if (reason) parts.push("Reason: " + reason);
    const du = String((it && it.defer_until) || "").trim();
    if (du) parts.push("Until " + fmtLocal(du));
    if (!parts.length) parts.push("Held out of the dispatch queue");
    return parts.join(" · ");
  }

  function statusBadge(it, rowNum, labelNoun) {
    const status = String((it && it.status) || "queued");
    const e = escFallback;
    if (status === "claimed") {
      return '<span class="cq-badge cq-badge-batched" title="Claimed for combined batch delivery">Batched</span>';
    }
    if (status === "deferred") {
      return '<span class="cq-badge cq-badge-deferred" title="'
        + e(deferTitle(it)) + '">Deferred</span>';
    }
    return "";
  }

  function deferButton(tid, it, rowNum, prefix) {
    const status = String((it && it.status) || "queued");
    const deferred = status === "deferred";
    const label = deferred
      ? "Resume queued message " + rowNum + " (return it to the dispatch queue)"
      : "Defer queued message " + rowNum + " (hold it out of the dispatch queue)";
    const e = escFallback;
    return '<button type="button" class="cq-btn" data-' + prefix + '="1"'
      + ' data-cq-thread="' + e(tid) + '"'
      + ' data-cq-server="' + e(it && it.id) + '"'
      + ' aria-label="' + e(label) + '"'
      + ' title="' + e(label) + '">'
      + (deferred ? "Resume" : "Defer") + "</button>";
  }

  function buildRowDecorHtml(match, rowNum) {
    const e = escFallback;
    if (!match) return "";
    if (match.kind === "server") {
      return statusBadge(match.item, rowNum)
        + deferButton(currentThreadId, match.item, rowNum, "cq-defer");
    }
    const p = match.entry;
    if (p.state === "failed") {
      return '<span class="cq-badge cq-badge-unsynced" title="' + e(p.error || "Server queue sync failed") + '">Not synced</span>'
        + '<button type="button" class="cq-btn" data-cq-retry-mirror="1"'
        + ' data-cq-thread="' + e(currentThreadId) + '"'
        + ' data-cq-local="' + e(p.localId) + '"'
        + ' aria-label="Retry syncing queued message ' + rowNum + ' to the server queue"'
        + ' title="Retry server sync">Retry</button>';
    }
    return '<span class="cq-badge cq-badge-syncing" title="Mirroring this message to the server queue">Syncing…</span>';
  }

  function decorateBarRows() {
    if (!barEl || typeof barEl.querySelectorAll !== "function") return;
    const rows = [];
    const nodelist = barEl.querySelectorAll(".queued-item");
    const n = Number(nodelist && nodelist.length) || 0;
    for (let i = 0; i < n; i++) {
      const r = nodelist[i];
      if (r && typeof r === "object") rows.push(r);
    }
    const tid = currentThreadId || "";
    const t = tid ? threads[tid] : null;
    const serverPool = (t && Array.isArray(t.items) ? t.items : []).map(function (it) {
      return { kind: "server", item: it, consumed: false };
    });
    const pendingPool = tid ? getPending(tid).map(function (p) {
      return { kind: "pending", entry: p, consumed: false };
    }) : [];
    const nextDecor = new Map();
    const vis = {};
    rows.forEach(function (row, idx) {
      let textEl = null;
      if (typeof row.querySelector === "function") textEl = row.querySelector(".queued-text");
      let rowText = "";
      if (textEl && typeof textEl.getAttribute === "function") {
        rowText = String(textEl.getAttribute("title") || "");
      }
      let match = null;
      if (rowText) match = matchPool(serverPool, rowText) || matchPool(pendingPool, rowText);
      let decor = decorMap.get(row);
      if (decor && !(typeof row.contains === "function" && row.contains(decor))) decor = null;
      if (!match && !decor) return; // nothing to show, nothing to clean
      if (!decor) {
        const doc = currentDoc();
        if (!doc || typeof doc.createElement !== "function") return;
        decor = doc.createElement("span");
        decor.className = "cq-decor";
        if (typeof decor.setAttribute === "function") decor.setAttribute("data-cq-decor", "1");
        if (typeof row.appendChild === "function") row.appendChild(decor);
        else return;
      }
      nextDecor.set(row, decor);
      const html = buildRowDecorHtml(match, idx + 1);
      if (decor.__cqHtml !== html) {
        decor.innerHTML = html;
        decor.__cqHtml = html;
      }
      if (match && match.kind === "server") vis[String(match.item.id || "")] = true;
    });
    decorMap = nextDecor;
    visibleServerIds = {};
    visibleServerIds[tid] = vis;
  }

  function stripStatusHtml(t, pending) {
    let msg = "";
    let kind = "";
    const failed = pending.filter(function (p) { return p.state === "failed"; });
    if (t.error) {
      msg = t.error;
      kind = "cq-status-error";
    } else if (failed.length) {
      msg = failed.length + " message" + (failed.length === 1 ? "" : "s")
        + " not synced to the server queue — use Retry on the queued bar";
      kind = "cq-status-warn";
    } else if (t.lastError) {
      msg = t.lastError;
      kind = "cq-status-error";
    } else if (t.lastClaim && t.lastClaim.threadId && (t.counts.batched || 0) > 0) {
      msg = "Batch claimed — " + (t.lastClaim.claimedCount || 0)
        + " message" + (t.lastClaim.claimedCount === 1 ? "" : "s")
        + " batched for combined delivery";
      kind = "cq-status-ok";
    } else if (t.loading) {
      msg = "Syncing server queue…";
      kind = "";
    }
    if (!msg) return "";
    return '<div class="cq-strip-status ' + kind + '" role="status" aria-live="polite">'
      + escFallback(msg) + "</div>";
  }

  function stripRowHtml(tid, it, i) {
    const e = escFallback;
    const sid = String(it.id || "");
    const source = String(it.source || "composer");
    const isCallback = source === "callback";
    const text = String(it.text || "");
    let html = '<div class="cq-strip-row" data-cq-server="' + e(sid) + '">'
      + '<span class="cq-idx">#' + (i + 1) + "</span>"
      + (isCallback ? '<span class="cq-badge cq-badge-callback" title="Beta callback waiting in the server queue">Callback</span>' : "")
      + statusBadge(it, i + 1);
    html += '<span class="cq-text" title="' + e(text) + '">' + e(oneLine(text)) + "</span>";
    html += '<span class="cq-actions">'
      + deferButton(tid, it, i + 1, "cq-strip-defer");
    html += '<button type="button" class="cq-btn cq-btn-remove" data-cq-strip-remove="1"'
      + ' data-cq-thread="' + e(tid) + '"'
      + ' data-cq-server="' + e(sid) + '"'
      + ' aria-label="Remove ' + e(oneLine(text) || "queued item") + ' from the server queue"'
      + ' title="Remove from the server queue">×</button>';
    html += "</span></div>";
    return html;
  }

  function buildStripHtml(tid, t, pending) {
    const e = escFallback;
    const counts = t.counts || { queued: 0, batched: 0, deferred: 0 };
    const vis = visibleServerIds[tid] || {};
    const hidden = t.items.filter(function (it) {
      return !vis[String(it.id || "")];
    });
    let head = '<div class="cq-strip-head">'
      + '<span class="cq-strip-title">Server queue'
      + ' <span class="cq-strip-counts">&middot; ' + (counts.queued || 0) + " queued"
      + (counts.batched ? " &middot; " + counts.batched + " batched" : "")
      + (counts.deferred ? " &middot; " + counts.deferred + " deferred" : "")
      + "</span></span>"
      + '<span class="cq-strip-head-actions">';
    if (counts.queued) {
      head += '<button type="button" class="cq-btn cq-claim-btn" data-cq-claim="1"'
        + ' data-cq-thread="' + e(tid) + '"'
        + ' aria-label="Claim the next batch of queued messages for combined delivery"'
        + ' title="Claim queued messages as one combined batch">Claim batch</button>';
    }
    head += "</span></div>";
    const status = stripStatusHtml(t, pending);
    let rows = "";
    hidden.forEach(function (it, i) { rows += stripRowHtml(tid, it, i); });
    const list = rows ? '<div class="cq-strip-list">' + rows + "</div>" : "";
    return head + status + list;
  }

  function ensureStrip() {
    if (stripEl) return;
    const doc = currentDoc();
    if (!doc || typeof doc.createElement !== "function") return;
    if (!barEl && typeof doc.getElementById === "function") {
      barEl = doc.getElementById(BAR_ID);
    }
    const strip = doc.createElement("div");
    strip.id = STRIP_ID;
    strip.className = "cq-strip";
    if (strip.style) strip.style.display = "none";
    if (typeof strip.setAttribute === "function") {
      strip.setAttribute("role", "region");
      strip.setAttribute("aria-label", "Server queue sync for this thread");
    }
    if (barEl && typeof barEl.insertAdjacentElement === "function") {
      barEl.insertAdjacentElement("afterEnd", strip);
    } else if (barEl && barEl.parentNode && typeof barEl.parentNode.insertBefore === "function") {
      barEl.parentNode.insertBefore(strip, barEl.nextSibling || null);
    }
    if (typeof strip.addEventListener === "function") strip.addEventListener("click", onStripClick);
    stripEl = strip;
  }

  function renderStrip() {
    ensureStrip();
    if (!stripEl) return;
    const tid = currentThreadId || "";
    const t = tid ? threads[tid] : null;
    const pending = tid ? getPending(tid) : [];
    const failedPending = pending.filter(function (p) { return p.state === "failed"; });
    const show = Boolean(tid) && Boolean(t)
      && (t.items.length > 0 || t.error || t.lastError || t.loading || failedPending.length > 0);
    if (!show) {
      if (stripEl.style) stripEl.style.display = "none";
      return;
    }
    if (stripEl.style) stripEl.style.display = "flex";
    const html = buildStripHtml(tid, t, pending);
    if (stripEl.__cqHtml !== html) {
      stripEl.innerHTML = html;
      stripEl.__cqHtml = html;
    }
  }

  // ---- events (delegated; the host re-renders the bar wholesale) ----

  function attrOf(el, name) {
    if (el && typeof el.getAttribute === "function") return String(el.getAttribute(name) || "");
    return "";
  }

  function closestOf(target, selector) {
    if (!target || typeof target.closest !== "function") return null;
    try {
      return target.closest(selector);
    } catch (_) {
      return null;
    }
  }

  function onBarClick(ev) {
    const target = ev && ev.target;
    const deferBtn = closestOf(target, "[data-cq-defer]");
    if (deferBtn) {
      toggleDefer(attrOf(deferBtn, "data-cq-thread") || currentThreadId, attrOf(deferBtn, "data-cq-server"));
      return;
    }
    const retryBtn = closestOf(target, "[data-cq-retry-mirror]");
    if (retryBtn) {
      retryMirror(attrOf(retryBtn, "data-cq-thread"), attrOf(retryBtn, "data-cq-local"));
    }
  }

  function onStripClick(ev) {
    const target = ev && ev.target;
    const claimBtn = closestOf(target, "[data-cq-claim]");
    if (claimBtn) {
      batchClaim(attrOf(claimBtn, "data-cq-thread") || currentThreadId, {});
      return;
    }
    const deferBtn = closestOf(target, "[data-cq-strip-defer]");
    if (deferBtn) {
      toggleDefer(attrOf(deferBtn, "data-cq-thread") || currentThreadId, attrOf(deferBtn, "data-cq-server"));
      return;
    }
    const removeBtn = closestOf(target, "[data-cq-strip-remove]");
    if (removeBtn) {
      // Server-only item: no local mirror id to clean up.
      cancelServerItem(attrOf(removeBtn, "data-cq-thread") || currentThreadId, attrOf(removeBtn, "data-cq-server"), "");
    }
  }

  // ---- bootstrap / reset / init ----

  function bootstrap() {
    if (booted) return;
    const doc = currentDoc();
    if (!doc || typeof doc.getElementById !== "function") return;
    const bar = doc.getElementById(BAR_ID);
    if (!bar) {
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
    barEl = bar;
    ensureStrip();
    if (typeof bar.addEventListener === "function") bar.addEventListener("click", onBarClick);
    if (root && typeof root.MutationObserver === "function") {
      try {
        observer = new root.MutationObserver(function () { scheduleRender(); });
        if (typeof observer.observe === "function") {
          observer.observe(bar, { childList: true, subtree: true });
        }
      } catch (_) {
        observer = null;
      }
    }
  }

  function init(opts) {
    opts = (opts && typeof opts === "object") ? opts : {};
    if (Object.prototype.hasOwnProperty.call(opts, "host")) setHostBridge(opts.host);
    cfg = Object.assign({}, cfg || {}, opts);
    if (!cfg.timeoutMs) cfg.timeoutMs = DEFAULT_TIMEOUT_MS;
    if (!cfg.doc) cfg.doc = currentDoc();
    bootstrap();
    return api;
  }

  function reset() {
    detachStorageSync();
    hostBridge = null;
    if (observer && typeof observer.disconnect === "function") {
      try { observer.disconnect(); } catch (_) { /* best-effort */ }
    }
    observer = null;
    if (stripEl) {
      try {
        if (typeof stripEl.remove === "function") stripEl.remove();
      } catch (_) { /* best-effort */ }
      stripEl = null;
    }
    decorMap.forEach(function (decor) {
      try {
        if (decor && typeof decor.remove === "function") decor.remove();
      } catch (_) { /* best-effort */ }
    });
    decorMap = new Map();
    visibleServerIds = {};
    Object.keys(threads).forEach(function (k) { delete threads[k]; });
    Object.keys(mirrors).forEach(function (k) { delete mirrors[k]; });
    Object.keys(pendingRows).forEach(function (k) { delete pendingRows[k]; });
    Object.keys(pendingRefs).forEach(function (k) { delete pendingRefs[k]; });
    Object.keys(inFlight).forEach(function (k) { delete inFlight[k]; });
    Object.keys(flushingKeys).forEach(function (k) { delete flushingKeys[k]; });
    Object.keys(hydrateSeq).forEach(function (k) { delete hydrateSeq[k]; });
    hydrateSeqNext = 1;
    barEl = null;
    booted = false;
    bootWaiting = false;
    renderQueued = false;
    currentThreadId = "";
    cfg = null;
  }

  function getState() {
    return {
      currentThreadId: currentThreadId,
      booted: booted,
      threads: cloneJson(threads) || {},
      mirrors: cloneJson(mirrors) || {},
      pendingRows: cloneJson(pendingRows) || {},
      stripVisible: Boolean(stripEl && stripEl.style && stripEl.style.display && stripEl.style.display !== "none")
    };
  }

  const api = {
    init: init,
    reset: reset,
    isReady: function () { return booted; },
    setHostBridge: setHostBridge,
    onThreadSwitch: onThreadSwitch,
    onCouncilView: onCouncilView,
    onLocalEnqueue: onLocalEnqueue,
    onLocalRemove: onLocalRemove,
    onLocalClear: onLocalClear,
    onLocalDispatched: onLocalDispatched,
    hasPendingFifo: hasPendingFifo,
    flushSessionQueue: flushSessionQueue,
    mergeSaveLocalStorage: mergeSaveLocalStorage,
    installStorageSync: installStorageSync,
    transferServerQueue: transferServerQueue,
    confirmServerItem: confirmServerItem,
    deferItem: deferItem,
    undeferItem: undeferItem,
    batchClaim: batchClaim,
    retryMirror: retryMirror,
    renderBadges: renderBadges,
    getState: getState,
    getBarEl: function () { return barEl; },
    getStripEl: function () { return stripEl; },
    BAR_ID: BAR_ID,
    STRIP_ID: STRIP_ID
  };

  // Auto-boot in the browser (index.html parses the bar before this script).
  // Node tests require() the module without a document and init() explicitly.
  if (root && typeof root.document !== "undefined" && root.document
      && typeof root.document.getElementById === "function") {
    try { init({}); } catch (_) { /* best-effort */ }
  }

  return api;
});