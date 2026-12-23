/* WolfeDen Live Comms Tree + Top-4 Closing Soon widget (wp-06a.36)
 *
 * Mounts into the Performance view (#performanceView) as a second lens:
 *  - #perfLensSwitch (segmented "Activity" | "Comms Tree" control in the page
 *    head) toggles between the existing Live Agent Activity Tree card and the
 *    two comms cards (#commsTreeCard + the separate #commsClosingSoonCard).
 *  - Consumes the read-only GET /api/comms-tree?project_id=... endpoint
 *    (schema comms_tree.v1). One fetch feeds both cards. A bounded 15s
 *    refresh runs only while the comms lens is visible and the tab is in the
 *    foreground; project switches (via _wolfedenTeamDenBridge.getActiveProjectId)
 *    re-point the view and abort/ignore stale in-flight requests.
 *
 * All DOM is built with createElement/textContent (no innerHTML, no inline
 * script in index.html). Pure helpers are exported (UMD, same pattern as
 * four-page-shell.js) so Node unit tests can exercise tree building and ETA
 * formatting without a DOM. The module stays dormant when its index.html
 * hooks are absent.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenCommsTree = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const ENDPOINT = "/api/comms-tree";
  const SCHEMA_VERSION = "comms_tree.v1";
  const REFRESH_MS = 15000;
  const CLOSING_MAX = 4;

  const TERMINAL_STATUSES = [
    "done", "completed", "finished", "stopped", "partial",
    "error", "failed", "timed_out", "cancelled", "canceled", "archived",
  ];
  const TIER_RANK = { den_lead: 0, alpha: 1, beta: 2, reviewer: 3, pup: 4 };
  const TIER_LABELS = { den_lead: "Den Lead", alpha: "Alpha", beta: "Beta", reviewer: "Reviewer", pup: "Pup" };
  const EDGE_KINDS = ["delegation", "callback", "bridge", "channel"];

  // -----------------------------------------------------------------------
  // Pure helpers (Node-safe, no DOM)
  // -----------------------------------------------------------------------

  function isLiveStatus(status) {
    const s = String(status || "").trim().toLowerCase();
    if (!s) return false;
    return TERMINAL_STATUSES.indexOf(s) === -1;
  }

  function tierRank(tier) {
    const t = String(tier || "").trim().toLowerCase();
    return Object.prototype.hasOwnProperty.call(TIER_RANK, t) ? TIER_RANK[t] : 9;
  }

  function tierLabel(tier) {
    const t = String(tier || "").trim().toLowerCase();
    return Object.prototype.hasOwnProperty.call(TIER_LABELS, t) ? TIER_LABELS[t] : "Agent";
  }

  function statusTone(status) {
    const s = String(status || "").trim().toLowerCase();
    if (!s) return "unknown";
    if (s === "blocked") return "warn";
    if (TERMINAL_STATUSES.indexOf(s) !== -1 || s === "closed") {
      return (s === "done" || s === "completed" || s === "closed") ? "done" : "danger";
    }
    if (s === "running" || s === "active" || s === "in_progress" || s === "working" || s === "streaming") return "live";
    return "idle";
  }

  function safeClassToken(value, fallback) {
    const t = String(value || "").trim().toLowerCase().replace(/[^a-z0-9_-]/g, "").slice(0, 24);
    return t || (fallback || "x");
  }

  /**
   * Build the renderable hierarchy from a comms_tree.v1 payload.
   * Handles missing parents (orphan -> top level), self-parents and cycles
   * (back links broken + flagged, closed components promoted to roots) so
   * every node renders exactly once and the DOM tree can never loop.
   */
  function buildTreeModel(payload) {
    const nodes = (payload && Array.isArray(payload.nodes)) ? payload.nodes : [];
    const edges = (payload && Array.isArray(payload.edges)) ? payload.edges : [];
    const byId = {};
    const order = [];

    nodes.forEach(function (n) {
      if (!n || typeof n !== "object") return;
      const id = String(n.id || "").trim();
      if (!id || Object.prototype.hasOwnProperty.call(byId, id)) return;
      byId[id] = {
        id: id,
        ref: n,
        parentId: String(n.parent_id || "").trim() || null,
        tier: String(n.tier || "").trim().toLowerCase(),
        label: String(n.label || "").trim() || id,
        children: [],
        orphan: false,
        cycle: false,
        depth: 0,
      };
      order.push(id);
    });

    // Structural child links: self-parent and unknown-parent nodes never link.
    order.forEach(function (id) {
      const node = byId[id];
      const pid = node.parentId;
      if (!pid) return;
      if (pid === id) { node.cycle = true; return; }
      const parent = byId[pid];
      if (!parent) { node.orphan = true; return; }
      parent.children.push(node);
    });

    function cmpNodes(a, b) {
      const tr = tierRank(a.tier) - tierRank(b.tier);
      if (tr) return tr;
      const la = a.label.toLowerCase();
      const lb = b.label.toLowerCase();
      if (la !== lb) return la < lb ? -1 : 1;
      if (a.id === b.id) return 0;
      return a.id < b.id ? -1 : 1;
    }

    // Roots: parentless or orphaned nodes.
    const roots = [];
    order.forEach(function (id) {
      const node = byId[id];
      if (!node.parentId || node.orphan) roots.push(node);
    });
    roots.sort(cmpNodes);

    // Iterative color DFS from the roots. A child link pointing at a node
    // still on the current path (gray) is a back edge: break it and flag the
    // target so rendering can never loop.
    const color = {}; // id -> 1 (on stack) | 2 (done)

    function dfsFrom(rootNode) {
      color[rootNode.id] = 1;
      const stack = [{ node: rootNode, childIndex: 0 }];
      while (stack.length) {
        const frame = stack[stack.length - 1];
        const node = frame.node;
        if (frame.childIndex >= node.children.length) {
          color[node.id] = 2;
          stack.pop();
          continue;
        }
        const kid = node.children[frame.childIndex];
        frame.childIndex += 1;
        if (!kid) continue;
        const kc = color[kid.id] || 0;
        if (kc === 1) {
          // Back edge kid -> node (node is an ancestor on this path): break it.
          node.children.splice(frame.childIndex - 1, 1);
          kid.cycle = true;
        } else if (kc === 0) {
          color[kid.id] = 1;
          stack.push({ node: kid, childIndex: 0 });
        }
      }
    }

    roots.forEach(function (r) { if (!color[r.id]) dfsFrom(r); });

    // Closed cycle components (every member's parent is inside the component)
    // are never reached from a root: promote them deterministically, breaking
    // one structural link each, and DFS the rest of the component.
    const remaining = order.filter(function (id) { return !color[id]; })
      .map(function (id) { return byId[id]; });
    remaining.sort(cmpNodes);
    remaining.forEach(function (node) {
      if (color[node.id]) return;
      const parent = node.parentId ? byId[node.parentId] : null;
      if (parent && parent !== node && !color[parent.id]) {
        parent.children = parent.children.filter(function (c) { return c.id !== node.id; });
      }
      node.cycle = true;
      roots.push(node);
      dfsFrom(node);
    });
    roots.sort(cmpNodes);

    // Depths (iterative; roots are 0).
    const queue = roots.slice();
    roots.forEach(function (r) { r.depth = 0; });
    while (queue.length) {
      const node = queue.shift();
      node.children.forEach(function (kid) {
        kid.depth = node.depth + 1;
        queue.push(kid);
      });
    }

    // Edge metadata per node, aggregated by kind.
    const edgesByNode = {};
    let validEdges = 0;
    edges.forEach(function (e) {
      if (!e || typeof e !== "object") return;
      let kind = String(e.kind || "").trim().toLowerCase();
      if (EDGE_KINDS.indexOf(kind) === -1) kind = "";
      const from = String(e.from || "").trim();
      const to = String(e.to || "").trim();
      const hasFrom = Boolean(from) && Object.prototype.hasOwnProperty.call(byId, from);
      const hasTo = Boolean(to) && to !== from && Object.prototype.hasOwnProperty.call(byId, to);
      if (!kind || (!hasFrom && !hasTo)) return;
      validEdges += 1;
      const active = Boolean(e.active);
      const ts = (e.timestamp == null) ? "" : String(e.timestamp);
      const label = String(e.label || "").trim();

      function touch(id, dir) {
        if (!edgesByNode[id]) edgesByNode[id] = { byKind: {} };
        const slot = edgesByNode[id].byKind;
        if (!slot[kind]) {
          slot[kind] = { kind: kind, count: 0, active: 0, inbound: 0, outbound: 0, latestTs: "", latestLabel: "" };
        }
        const rec = slot[kind];
        rec.count += 1;
        if (active) rec.active += 1;
        if (dir === "in") rec.inbound += 1; else rec.outbound += 1;
        if (ts >= rec.latestTs) {
          rec.latestTs = ts;
          if (label) rec.latestLabel = label;
        }
      }
      if (hasFrom) touch(from, "out");
      if (hasTo) touch(to, "in");
    });

    let liveCount = 0;
    order.forEach(function (id) {
      if (isLiveStatus(byId[id].ref && byId[id].ref.status)) liveCount += 1;
    });

    return {
      roots: roots,
      byId: byId,
      order: order,
      edgesByNode: edgesByNode,
      stats: { nodes: order.length, edges: validEdges, live: liveCount },
    };
  }

  function parseIsoDate(value) {
    if (value == null) return null;
    const s = String(value).trim();
    if (!s) return null;
    const dt = new Date(s);
    if (isNaN(dt.getTime())) return null;
    return dt;
  }

  function round1(n) {
    return String(Math.round(n * 10) / 10);
  }

  /**
   * Format an ETA ISO string in the browser's local time zone via
   * Intl.DateTimeFormat, plus a short relative hint. Returns null when the
   * value is missing or unparseable (callers then omit the ETA line).
   */
  function formatEtaLocal(iso, now) {
    const dt = parseIsoDate(iso);
    if (!dt) return null;
    const base = (now instanceof Date && !isNaN(now.getTime())) ? now : new Date();
    let text;
    try {
      text = new Intl.DateTimeFormat(undefined, {
        weekday: "short", month: "short", day: "numeric",
        hour: "numeric", minute: "2-digit",
      }).format(dt);
    } catch (_) {
      text = dt.toTimeString().slice(0, 16);
    }
    const diffMs = dt.getTime() - base.getTime();
    let rel = "";
    let overdue = false;
    if (diffMs < 0) {
      overdue = true;
      const pastMin = Math.round(-diffMs / 60000);
      rel = pastMin < 90
        ? " (was due ~" + pastMin + " min ago)"
        : " (was due ~" + round1(pastMin / 60) + " h ago)";
    } else if (diffMs < 48 * 3600000) {
      const min = Math.round(diffMs / 60000);
      rel = min < 90 ? " (in ~" + min + " min)" : " (in ~" + round1(min / 60) + " h)";
    }
    return { text: text, rel: rel, overdue: overdue };
  }

  function formatClockLocal(d) {
    try {
      return new Intl.DateTimeFormat(undefined, {
        hour: "numeric", minute: "2-digit", second: "2-digit",
      }).format(d);
    } catch (_) {
      return String((d && d.toTimeString) ? d.toTimeString().slice(0, 8) : "");
    }
  }

  /** Headline for a closing_soon row: human feature name only, never a raw id. */
  function featureHeadline(item) {
    const name = String((item && item.feature_name) || "").trim();
    if (name) return name;
    return "Untitled work item";
  }

  // -----------------------------------------------------------------------
  // Browser runtime (all DOM access below is guarded; the factory itself is
  // Node-safe so unit tests can import the pure helpers above).
  // -----------------------------------------------------------------------

  const state = {
    mounted: false,
    lens: "activity",       // "activity" | "comms"
    projectId: null,        // last project id fetched for ("" = no selection)
    payload: null,
    phase: "idle",          // idle | loading | ready | error | no-project
    error: "",
    lastFetchAt: 0,
    seq: 0,                 // request sequence; late responses with an old seq are ignored
    inFlight: null,         // { controller, pid, seq }
    timer: null,
    observer: null,
    collapsed: {},          // node id -> true when the user collapsed it
    focusId: "",            // treeitem id to keep focus/roving tabindex on
    model: null,
    els: null,
  };

  function isBrowser() {
    return typeof window !== "undefined" && typeof document !== "undefined";
  }

  function byId(id) {
    return document.getElementById(id);
  }

  function span(className, text) {
    const s = document.createElement("span");
    if (className) s.className = className;
    if (text != null) s.textContent = text;
    return s;
  }

  function div(className) {
    const d = document.createElement("div");
    if (className) d.className = className;
    return d;
  }

  function clearEl(node) {
    if (!node) return;
    if (typeof node.replaceChildren === "function") { node.replaceChildren(); return; }
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function setHidden(node, hidden) {
    if (!node) return;
    node.hidden = Boolean(hidden);
  }

  function mount() {
    if (state.mounted || !isBrowser()) return;
    const card = byId("commsTreeCard");
    const closing = byId("commsClosingSoonCard");
    const switchWrap = byId("perfLensSwitch");
    if (!card || !closing || !switchWrap) return; // index.html hooks absent: stay dormant
    state.els = {
      performanceView: byId("performanceView"),
      activityCard: byId("perfActivityTreeCard"),
      card: card,
      closing: closing,
      switchWrap: switchWrap,
      lensBtns: Array.prototype.slice.call(switchWrap.querySelectorAll("[data-comms-lens]")),
      treeState: byId("commsTreeState"),
      treeBody: byId("commsTreeBody"),
      treeSummary: byId("commsTreeSummary"),
      treeUpdated: byId("commsTreeUpdatedAt"),
      closingBody: byId("commsClosingSoonBody"),
      refreshBtn: byId("commsTreeRefreshBtn"),
    };
    wireLensSwitch();
    wireTreeInteraction();
    if (state.els.refreshBtn) {
      state.els.refreshBtn.addEventListener("click", function () { requestFetch(true); });
    }
    state.mounted = true;
    observeVisibility();
    evaluateVisibility();
  }

  // --- lens switch ---------------------------------------------------------

  function wireLensSwitch() {
    state.els.switchWrap.addEventListener("click", function (ev) {
      const t = ev.target;
      if (!t || typeof t.closest !== "function") return;
      const btn = t.closest("[data-comms-lens]");
      if (!btn || !state.els.switchWrap.contains(btn)) return;
      ev.preventDefault();
      setLens(String(btn.getAttribute("data-comms-lens") || "") === "comms" ? "comms" : "activity");
    });
  }

  function setLens(lens) {
    if (state.lens === lens) return;
    state.lens = lens;
    const comms = lens === "comms";
    const e = state.els;
    setHidden(e.card, !comms);
    setHidden(e.closing, !comms);
    setHidden(e.activityCard, comms);
    for (let i = 0; i < e.lensBtns.length; i += 1) {
      const b = e.lensBtns[i];
      const active = String(b.getAttribute("data-comms-lens") || "") === lens;
      if (b.classList) b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", active ? "true" : "false");
    }
    evaluateVisibility();
  }

  // --- visibility + bounded refresh ------------------------------------------

  function perfViewOpen() {
    const pv = state.els && state.els.performanceView;
    return Boolean(pv && pv.classList && pv.classList.contains("open"));
  }

  function isVisible() {
    if (state.lens !== "comms") return false;
    if (!perfViewOpen()) return false;
    if (typeof document.hidden === "boolean" && document.hidden) return false;
    return true;
  }

  function evaluateVisibility() {
    if (!state.mounted) return;
    if (isVisible()) {
      startTimer();
      onShow();
    } else {
      stopTimer();
      abortInFlight();
    }
  }

  function onShow() {
    syncProject();
    if (!state.inFlight) requestFetch(false);
  }

  function observeVisibility() {
    const pv = state.els.performanceView;
    if (pv && typeof MutationObserver === "function") {
      state.observer = new MutationObserver(function () { evaluateVisibility(); });
      state.observer.observe(pv, { attributes: true, attributeFilter: ["class"] });
    }
    if (typeof document.addEventListener === "function") {
      document.addEventListener("visibilitychange", function () { evaluateVisibility(); });
    }
  }

  function startTimer() {
    if (state.timer || typeof setInterval !== "function") return;
    state.timer = setInterval(onTick, REFRESH_MS);
  }

  function stopTimer() {
    if (state.timer && typeof clearInterval === "function") clearInterval(state.timer);
    state.timer = null;
  }

  function onTick() {
    if (!isVisible()) {
      stopTimer();
      abortInFlight();
      return;
    }
    if (typeof document.hidden === "boolean" && document.hidden) return;
    syncProject();
    if (!state.inFlight) requestFetch(false);
  }

  function abortInFlight() {
    const inf = state.inFlight;
    state.seq += 1; // invalidate any late response
    state.inFlight = null;
    if (inf && inf.controller && typeof inf.controller.abort === "function") {
      try { inf.controller.abort(); } catch (_) { /* already done */ }
    }
  }

  // --- project resolution (race-safe) -----------------------------------------

  function bridgeNow() {
    const g = (typeof window !== "undefined") ? window : null;
    return (g && g._wolfedenTeamDenBridge) || null;
  }

  /** null = bridge not reachable yet (never treated as a switch, per wp-m2a.3). */
  function resolveProjectId() {
    const br = bridgeNow();
    if (!br || typeof br.getActiveProjectId !== "function") return null;
    try {
      return String(br.getActiveProjectId() || "").trim();
    } catch (_) {
      return null;
    }
  }

  function currentPid() {
    const pid = resolveProjectId();
    if (pid !== null) return pid;
    return (state.projectId == null) ? "" : String(state.projectId);
  }

  function syncProject() {
    const pid = resolveProjectId();
    if (pid === null) return false;
    if (state.projectId !== null && pid === state.projectId) return false;
    // First resolution or a real switch: point everything at the new project.
    state.projectId = pid;
    abortInFlight(); // a stale response for the old project must never render
    state.payload = null;
    state.error = "";
    if (pid) {
      state.phase = "loading";
      render();
      requestFetch(true);
    } else {
      state.phase = "no-project";
      render();
    }
    return true;
  }

  // --- fetching ----------------------------------------------------------------

  function requestFetch(force) {
    if (!state.mounted || state.inFlight) return; // never stack duplicate fetches
    const pid = currentPid();
    if (!pid) {
      if (state.projectId === null || state.projectId === "") {
        if (state.phase !== "no-project") {
          state.projectId = pid;
          state.phase = "no-project";
          render();
        }
      }
      return;
    }
    if (!force && state.phase === "ready" && state.payload
        && (Date.now() - state.lastFetchAt) < REFRESH_MS) {
      return; // fresh enough
    }
    doFetch(pid);
  }

  function doFetch(pid) {
    const seq = ++state.seq;
    const controller = (typeof AbortController === "function") ? new AbortController() : null;
    state.inFlight = { controller: controller, pid: pid, seq: seq };
    if (!state.payload) {
      state.phase = "loading";
      state.error = "";
      render();
    }
    const url = ENDPOINT + "?project_id=" + encodeURIComponent(pid);
    fetchJson(url, controller ? controller.signal : undefined).then(function (res) {
      if (seq !== state.seq) return; // superseded by a newer request
      if (state.inFlight && state.inFlight.seq === seq) state.inFlight = null;
      if (res.aborted) return;
      if (!res.ok) {
        let msg = res.error || ("HTTP " + res.status);
        if (res.status === 401) msg = "Sign-in required — reload WolfeDen to refresh your session.";
        else if (res.status === 404) msg = "Project not found — select a different project.";
        state.phase = "error";
        state.error = msg;
        render();
        return;
      }
      const data = res.data;
      if (!data || data.ok !== true || String(data.schema_version || "") !== SCHEMA_VERSION) {
        state.phase = "error";
        state.error = "Unexpected response from " + ENDPOINT + ".";
        render();
        return;
      }
      if (String(data.project_id || "") !== String(pid)) return; // project raced mid-flight
      state.payload = data;
      state.phase = "ready";
      state.error = "";
      state.lastFetchAt = Date.now();
      render();
    }, function (err) {
      if (seq !== state.seq) return;
      if (state.inFlight && state.inFlight.seq === seq) state.inFlight = null;
      state.phase = "error";
      state.error = (err && err.message) || "Network error reaching the server.";
      render();
    });
  }

  /**
   * Structured fetch contract mirroring js/visual-inbox.js (plain same-origin
   * fetch; the human session cookie authenticates, same as every other
   * WolfeDen API module). Never throws: every failure resolves to a result.
   */
  function fetchJson(url, signal) {
    if (typeof fetch !== "function") {
      return Promise.resolve({ ok: false, status: 0, data: null, error: "Network error — unable to reach WolfeDen server.", errorKind: "network", aborted: false });
    }
    const init = {
      method: "GET",
      headers: { Accept: "application/json" },
      credentials: "same-origin",
      cache: "no-store",
    };
    if (signal) init.signal = signal;
    return Promise.resolve().then(function () { return fetch(url, init); }).then(function (res) {
      return res.text().then(function (text) {
        let parsed = null;
        const trimmed = String(text || "").trim();
        if (trimmed) {
          try { parsed = JSON.parse(trimmed); } catch (_) { parsed = null; }
        }
        if (res.ok) {
          if (!trimmed) return { ok: false, status: res.status, data: null, error: "Empty response from server.", errorKind: "parse", aborted: false };
          if (parsed === null) return { ok: false, status: res.status, data: null, error: "Invalid JSON response from server.", errorKind: "parse", aborted: false };
          return { ok: true, status: res.status, data: parsed, error: "", errorKind: "", aborted: false };
        }
        return {
          ok: false,
          status: res.status,
          data: parsed,
          error: (parsed && (parsed.error || parsed.message)) || ("HTTP " + res.status),
          errorKind: res.status === 404 ? "not_found" : (res.status === 401 ? "auth" : "http"),
          aborted: false,
        };
      }, function () {
        return { ok: false, status: 0, data: null, error: "Could not read the server response.", errorKind: "parse", aborted: false };
      });
    }).catch(function (err) {
      if (signal && signal.aborted) {
        return { ok: false, status: 0, data: null, error: "Request cancelled", errorKind: "aborted", aborted: true };
      }
      return { ok: false, status: 0, data: null, error: (err && err.message) || "Network error — unable to reach WolfeDen server.", errorKind: "network", aborted: false };
    });
  }

  // --- tree interaction (mouse + keyboard) -------------------------------------

  function wireTreeInteraction() {
    const body = state.els.treeBody;
    if (!body) return;
    body.addEventListener("click", function (ev) {
      const t = ev.target;
      if (!t || typeof t.closest !== "function") return;
      const li = t.closest("[data-comms-node]");
      if (!li || !body.contains(li)) return;
      // Never hijack clicks on real interactive descendants (the twisty is
      // the one button that should toggle).
      if (t.closest("a, button") && !(t.closest("button") && t.closest("button").classList.contains("comms-twisty"))) return;
      ev.preventDefault();
      if (directChildrenUl(li)) {
        toggleCollapse(li);
      } else {
        state.focusId = String(li.getAttribute("data-comms-node") || "");
        updateRovingTabindex();
        try { li.focus(); } catch (_) { /* focus not essential */ }
      }
    });
    body.addEventListener("keydown", onTreeKeydown);
  }

  function directChildrenUl(li) {
    if (!li || !li.children) return null;
    for (let i = 0; i < li.children.length; i += 1) {
      const c = li.children[i];
      if (c.tagName === "UL" && c.classList && c.classList.contains("comms-children")) return c;
    }
    return null;
  }

  function parentItem(li) {
    if (!li || !li.parentElement) return null;
    const ul = li.parentElement;
    if (!ul.parentElement) return null;
    const p = ul.parentElement;
    return (p.getAttribute && p.getAttribute("role") === "treeitem") ? p : null;
  }

  function firstChildItem(li) {
    const ul = directChildrenUl(li);
    if (!ul) return null;
    for (let i = 0; i < ul.children.length; i += 1) {
      const c = ul.children[i];
      if (c.getAttribute && c.getAttribute("role") === "treeitem") return c;
    }
    return null;
  }

  function visibleItems() {
    const body = state.els && state.els.treeBody;
    if (!body) return [];
    const all = body.querySelectorAll("[role='treeitem']");
    const out = [];
    for (let i = 0; i < all.length; i += 1) {
      const li = all[i];
      let hidden = false;
      let p = li.parentElement;
      while (p && p !== body) {
        if (p.classList && p.classList.contains("comms-collapsed")) { hidden = true; break; }
        p = p.parentElement;
      }
      if (!hidden) out.push(li);
    }
    return out;
  }

  function setCollapsed(li, collapsed) {
    if (!li) return;
    if (collapsed) li.classList.add("comms-collapsed");
    else li.classList.remove("comms-collapsed");
    li.setAttribute("aria-expanded", collapsed ? "false" : "true");
    const twisty = li.querySelector(".comms-twisty");
    if (twisty) twisty.textContent = collapsed ? "▸" : "▾";
  }

  function toggleCollapse(li) {
    if (!li || !directChildrenUl(li)) return;
    const id = String(li.getAttribute("data-comms-node") || "");
    const collapsed = !(li.classList && li.classList.contains("comms-collapsed"));
    setCollapsed(li, collapsed);
    if (id) {
      if (collapsed) state.collapsed[id] = true;
      else delete state.collapsed[id];
      state.focusId = id;
    }
    updateRovingTabindex();
  }

  function focusNodeId(id) {
    const body = state.els && state.els.treeBody;
    if (!body || !id) return false;
    const items = body.querySelectorAll("[data-comms-node]");
    for (let i = 0; i < items.length; i += 1) {
      if (items[i].getAttribute("data-comms-node") === id) {
        state.focusId = id;
        updateRovingTabindex();
        try { items[i].focus(); } catch (_) { return false; }
        return true;
      }
    }
    return false;
  }

  function updateRovingTabindex() {
    const body = state.els && state.els.treeBody;
    if (!body) return;
    const items = visibleItems();
    let target = null;
    if (state.focusId) {
      for (let i = 0; i < items.length; i += 1) {
        if (items[i].getAttribute("data-comms-node") === state.focusId) { target = items[i]; break; }
      }
    }
    if (!target && items.length) target = items[0];
    for (let j = 0; j < items.length; j += 1) {
      items[j].setAttribute("tabindex", items[j] === target ? "0" : "-1");
    }
  }

  function onTreeKeydown(ev) {
    const t = ev.target;
    if (!t || typeof t.closest !== "function") return;
    const current = t.closest("[role='treeitem']");
    if (!current) return;
    const key = ev.key;
    const items = visibleItems();
    const idx = items.indexOf(current);
    let handled = true;

    if (key === "ArrowDown") {
      if (idx >= 0 && idx < items.length - 1) focusNodeId(items[idx + 1].getAttribute("data-comms-node"));
      else handled = false;
    } else if (key === "ArrowUp") {
      if (idx > 0) focusNodeId(items[idx - 1].getAttribute("data-comms-node"));
      else handled = false;
    } else if (key === "Home") {
      if (items.length) focusNodeId(items[0].getAttribute("data-comms-node"));
      else handled = false;
    } else if (key === "End") {
      if (items.length) focusNodeId(items[items.length - 1].getAttribute("data-comms-node"));
      else handled = false;
    } else if (key === "ArrowRight") {
      const hasKids = Boolean(directChildrenUl(current));
      const collapsed = current.classList && current.classList.contains("comms-collapsed");
      if (hasKids && collapsed) {
        setCollapsed(current, false);
        const id = current.getAttribute("data-comms-node");
        if (id) { delete state.collapsed[id]; state.focusId = id; }
        updateRovingTabindex();
      } else if (hasKids) {
        const kid = firstChildItem(current);
        if (kid) focusNodeId(kid.getAttribute("data-comms-node"));
        else handled = false;
      } else {
        handled = false;
      }
    } else if (key === "ArrowLeft") {
      const hasKids = Boolean(directChildrenUl(current));
      const collapsed = current.classList && current.classList.contains("comms-collapsed");
      if (hasKids && !collapsed) {
        setCollapsed(current, true);
        const id = current.getAttribute("data-comms-node");
        if (id) { state.collapsed[id] = true; state.focusId = id; }
        updateRovingTabindex();
      } else {
        const p = parentItem(current);
        if (p) focusNodeId(p.getAttribute("data-comms-node"));
        else handled = false;
      }
    } else if (key === "Enter" || key === " " || key === "Spacebar") {
      if (directChildrenUl(current)) toggleCollapse(current);
      else handled = false;
    } else {
      handled = false;
    }
    if (handled) {
      ev.preventDefault();
      ev.stopPropagation();
    }
  }

  // --- rendering -----------------------------------------------------------------

  function render() {
    if (!state.mounted || !state.els) return;
    renderState();
    renderTree();
    renderClosingSoon();
    renderMetaLines();
  }

  function renderState() {
    const box = state.els.treeState;
    if (!box) return;
    let kind = "";
    let msg = "";
    if (state.phase === "no-project") {
      kind = "info";
      msg = "Select a project to view its live comms tree.";
    } else if (state.phase === "loading" && !state.payload) {
      kind = "info";
      msg = "Loading comms tree…";
    } else if (state.phase === "error") {
      kind = "error";
      msg = state.error || "Could not load the comms tree.";
      if (state.payload) msg += " Showing the last good data.";
    }
    if (!msg) {
      setHidden(box, true);
      clearEl(box);
      return;
    }
    setHidden(box, false);
    box.setAttribute("data-comms-state", kind);
    clearEl(box);
    box.appendChild(span(null, msg));
    if (kind === "error") {
      const retry = document.createElement("button");
      retry.type = "button";
      retry.className = "btn-ghost comms-retry-btn";
      retry.textContent = "Retry";
      retry.addEventListener("click", function () { requestFetch(true); });
      box.appendChild(retry);
    }
  }

  function treeHasFocus() {
    try {
      const a = document.activeElement;
      return Boolean(a && state.els.treeBody && state.els.treeBody.contains(a));
    } catch (_) {
      return false;
    }
  }

  function focusedNodeId() {
    try {
      const a = document.activeElement;
      if (!a || typeof a.closest !== "function") return "";
      const li = a.closest("[data-comms-node]");
      return li ? String(li.getAttribute("data-comms-node") || "") : "";
    } catch (_) {
      return "";
    }
  }

  function renderTree() {
    const body = state.els.treeBody;
    if (!body) return;
    const hadFocus = treeHasFocus();
    const restoreFocusId = hadFocus ? focusedNodeId() : "";
    clearEl(body);
    state.model = null;

    if (!state.payload || state.phase === "no-project") {
      setHidden(body, true);
      renderSummary(null);
      return;
    }
    setHidden(body, false);

    const model = buildTreeModel(state.payload);
    state.model = model;
    if (!model.roots.length) {
      body.appendChild(span("comms-empty", "No agent sessions in this project yet. Spawn one and it appears here."));
      renderSummary(model);
      return;
    }

    const tree = document.createElement("ul");
    tree.className = "comms-tree";
    tree.setAttribute("role", "tree");
    tree.setAttribute("aria-label", "Live agent comms tree");
    model.roots.forEach(function (rootNode) {
      tree.appendChild(buildNodeLi(rootNode, model));
    });
    body.appendChild(tree);

    updateRovingTabindex();
    if (hadFocus) {
      const targetId = restoreFocusId || state.focusId;
      const restored = targetId ? focusNodeId(targetId) : false;
      if (!restored) {
        const items = visibleItems();
        if (items.length) {
          try { items[0].focus(); } catch (_) { /* not essential */ }
        }
      }
    }
    renderSummary(model);
  }

  function buildNodeLi(node, model) {
    const li = document.createElement("li");
    const collapsed = Boolean(state.collapsed[node.id]);
    li.className = "comms-node" + (collapsed ? " comms-collapsed" : "");
    li.setAttribute("role", "treeitem");
    li.setAttribute("data-comms-node", node.id);
    li.setAttribute("aria-level", String(Math.max(1, Math.min(node.depth + 1, 9))));
    li.setAttribute("tabindex", "-1");
    const hasKids = node.children.length > 0;
    if (hasKids) li.setAttribute("aria-expanded", collapsed ? "false" : "true");

    const row = div("comms-row");
    if (hasKids) {
      const twisty = document.createElement("button");
      twisty.type = "button";
      twisty.className = "comms-twisty";
      twisty.setAttribute("tabindex", "-1");
      twisty.setAttribute("aria-hidden", "true");
      twisty.textContent = collapsed ? "▸" : "▾";
      row.appendChild(twisty);
    } else {
      const spacer = document.createElement("span");
      spacer.className = "comms-twisty-spacer";
      spacer.setAttribute("aria-hidden", "true");
      row.appendChild(spacer);
    }

    row.appendChild(span("comms-tier comms-tier-" + safeClassToken(node.tier, "agent"), tierLabel(node.tier)));
    row.appendChild(span("comms-label", node.label));

    const ref = (node.ref && typeof node.ref === "object") ? node.ref : {};
    const handle = String(ref.handle || "").trim();
    if (handle) {
      row.appendChild(span("comms-handle", handle.indexOf("@") === 0 ? handle : "@" + handle));
    }
    const status = String(ref.status || "").trim();
    if (status) {
      const st = span("comms-status comms-status-" + statusTone(status), status);
      st.title = "Status: " + status;
      row.appendChild(st);
    } else {
      const stq = span("comms-status", "no status");
      stq.title = "This session reports no status.";
      row.appendChild(stq);
    }
    const model2 = String(ref.model || "").trim();
    if (model2) {
      const m = span("comms-model", model2);
      m.title = "Model: " + model2;
      row.appendChild(m);
    }
    if (node.cycle) {
      const c = span("comms-flag-chip", "cycle");
      c.title = "This session's parent link forms a cycle; it is shown here so the tree stays complete.";
      row.appendChild(c);
    }
    if (node.orphan) {
      const o = span("comms-flag-chip", "parent not in view");
      o.title = "Its parent is not part of this project's tree; shown at the top level.";
      row.appendChild(o);
    }
    li.appendChild(row);

    // Meta line: preview + edge-kind chips (edge metadata this node touches).
    const meta = div("comms-meta");
    const preview = String(ref.preview || "").trim();
    if (preview) {
      const pv = span("comms-preview", preview);
      pv.title = preview;
      meta.appendChild(pv);
    }
    const edgeRec = model.edgesByNode[node.id];
    if (edgeRec) {
      EDGE_KINDS.forEach(function (kind) {
        const rec = edgeRec.byKind[kind];
        if (!rec) return;
        const chip = span("comms-edge-chip comms-edge-" + kind + (rec.active > 0 ? " comms-edge-active" : ""));
        const dot = span("comms-edge-dot");
        dot.setAttribute("aria-hidden", "true");
        chip.appendChild(dot);
        chip.appendChild(span(null, kind + " ×" + rec.count));
        chip.title = kindTitle(kind, rec);
        chip.setAttribute("aria-label", chip.title);
        meta.appendChild(chip);
      });
    }
    if (meta.childNodes.length) li.appendChild(meta);

    if (hasKids) {
      const ul = document.createElement("ul");
      ul.className = "comms-children";
      ul.setAttribute("role", "group");
      node.children.forEach(function (kid) {
        ul.appendChild(buildNodeLi(kid, model));
      });
      li.appendChild(ul);
    }
    return li;
  }

  function kindTitle(kind, rec) {
    const parts = [kind + " edge" + (rec.count === 1 ? "" : "s")];
    if (rec.active) parts.push(rec.active + " active");
    const dirs = [];
    if (rec.inbound) dirs.push(rec.inbound + " to this agent");
    if (rec.outbound) dirs.push(rec.outbound + " from this agent");
    if (dirs.length) parts.push(dirs.join(", "));
    if (rec.latestLabel) parts.push("latest: " + rec.latestLabel);
    if (rec.latestTs) parts.push("at " + rec.latestTs);
    return parts.join(" · ");
  }

  function renderSummary(model) {
    const sum = state.els.treeSummary;
    if (!sum) return;
    if (!model || !model.stats.nodes) {
      sum.textContent = "";
      return;
    }
    sum.textContent = model.stats.nodes + " agent" + (model.stats.nodes === 1 ? "" : "s")
      + " in view · " + model.stats.edges + " comms edge" + (model.stats.edges === 1 ? "" : "s")
      + " · " + model.stats.live + " live";
  }

  function renderMetaLines() {
    const upd = state.els.treeUpdated;
    if (!upd) return;
    if (state.phase === "ready" && state.lastFetchAt) {
      upd.textContent = "Updated " + formatClockLocal(new Date(state.lastFetchAt));
    } else if (state.phase === "loading") {
      upd.textContent = "Loading…";
    } else if (state.phase === "error" && state.payload) {
      upd.textContent = "Stale — refresh failed";
    } else {
      upd.textContent = "";
    }
  }

  function renderClosingSoon() {
    const body = state.els.closingBody;
    if (!body) return;
    clearEl(body);

    if (!state.payload) {
      let msg = "Waiting for the comms tree…";
      if (state.phase === "no-project") msg = "Select a project to see closing-soon work.";
      else if (state.phase === "error") msg = state.error || "Could not load closing-soon work.";
      body.appendChild(span("comms-empty", msg));
      return;
    }

    const items = Array.isArray(state.payload.closing_soon) ? state.payload.closing_soon : [];
    if (!items.length) {
      body.appendChild(span("comms-empty", "Nothing closing soon — no active or just-closed Beads in this project."));
      return;
    }
    const now = new Date();
    items.slice(0, CLOSING_MAX).forEach(function (item) {
      if (item && typeof item === "object") body.appendChild(buildClosingItem(item, now));
    });
  }

  function buildClosingItem(item, now) {
    const wrap = div("comms-closing-item");

    const head = div("comms-closing-head");
    head.appendChild(span("comms-closing-title", featureHeadline(item)));
    const status = String(item.status || "").trim();
    if (status) {
      const chip = span("comms-status comms-status-" + statusTone(status),
        status.replace(/_/g, " "));
      chip.title = "Bead status: " + status;
      head.appendChild(chip);
    }
    if (item.recently_closed) {
      const badge = span("comms-closed-badge", "Closed recently");
      badge.title = "Closed within the last 48 hours.";
      head.appendChild(badge);
    }
    wrap.appendChild(head);

    const meta = div("comms-closing-meta");
    const owner = String(item.owner || "").trim();
    if (owner) {
      meta.appendChild(span(null, "Owner: " + owner));
    } else {
      meta.appendChild(span("comms-closing-owner-unassigned", "Unassigned"));
    }
    const project = String(item.project_name || "").trim() || String(item.project_slug || "").trim();
    if (project) meta.appendChild(span(null, "Project: " + project));
    const beadId = String(item.bead_id || "").trim();
    if (beadId) {
      const b = span("comms-closing-bead", beadId);
      b.title = "Bead id";
      meta.appendChild(b);
    }
    wrap.appendChild(meta);

    // Real child-completion progress for epics; leaves report null.
    const rawPct = item.progress_pct;
    const pct = (rawPct == null || isNaN(Number(rawPct))) ? null : Math.max(0, Math.min(100, Math.round(Number(rawPct))));
    const prog = div("comms-closing-progress");
    if (pct === null) {
      prog.appendChild(span("comms-progress-label", "Leaf work — no child progress"));
    } else {
      const track = div("comms-progress-track");
      track.setAttribute("role", "progressbar");
      track.setAttribute("aria-valuemin", "0");
      track.setAttribute("aria-valuemax", "100");
      track.setAttribute("aria-valuenow", String(pct));
      track.setAttribute("aria-label", "Child Beads closed");
      const fill = div("comms-progress-fill");
      fill.style.width = pct + "%";
      track.appendChild(fill);
      prog.appendChild(track);
      prog.appendChild(span("comms-progress-label", pct + "% of child Beads closed"));
    }
    wrap.appendChild(prog);

    const eta = formatEtaLocal(item.eta_iso, now);
    if (eta) {
      const e = div("comms-closing-eta");
      e.textContent = "Lands ~ " + eta.text + eta.rel;
      if (eta.overdue) e.setAttribute("data-eta", "overdue");
      wrap.appendChild(e);
    }
    return wrap;
  }

  // --- auto-mount ------------------------------------------------------------------

  if (isBrowser()) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () {
        try { mount(); } catch (_) { /* a broken mount never breaks the page */ }
      });
    } else {
      // The script tag sits at the end of <body>: the hook markup already exists.
      try { mount(); } catch (_) { /* a broken mount never breaks the page */ }
    }
  }

  return {
    SCHEMA_VERSION: SCHEMA_VERSION,
    REFRESH_MS: REFRESH_MS,
    EDGE_KINDS: EDGE_KINDS,
    TIER_LABELS: TIER_LABELS,
    isLiveStatus: isLiveStatus,
    statusTone: statusTone,
    tierLabel: tierLabel,
    tierRank: tierRank,
    buildTreeModel: buildTreeModel,
    parseIsoDate: parseIsoDate,
    formatEtaLocal: formatEtaLocal,
    featureHeadline: featureHeadline,
    mount: mount,
  };
});
