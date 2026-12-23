/* WolfeDen Initiative Detail & Active/Completed views (wp-06a.30)
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfeDenInitiativeDetail`` for the thin hooks in
 * packages/wolfeden/index.html (Monolith Freeze §22 — the host page carries
 * only the <link>/<script> tags plus a few delegating calls, never new inline
 * functions) and ``module.exports`` for Node.js unit tests.
 *
 * Contract (wp-06a.30):
 *   - The initiatives bar hides closed / 100%-complete initiatives by default.
 *     A one-click segmented toggle ``Active (N) | Completed (M)`` inside
 *     #beadsInitHeader swaps the pill list and the quick switcher; both lists
 *     sort by ``last_updated_at`` desc (epic stamp from wp-06a.29, fallback to
 *     the newest row timestamp) and show viewer-local timestamps via
 *     Intl.DateTimeFormat (never a hardcoded timezone).
 *   - Clicking a pill's mono ID chip — or deep-linking ``#initiative=<id>`` —
 *     opens the Initiative detail overlay (modeled on #beadShowView): mission
 *     & description, aggregate rollup metrics, clickable child Beads (they
 *     route to ``#bead=<id>``), linked PRs, plus Back / Close-Reopen /
 *     Copy ID controls. Data comes from ``GET /api/beads/<id>?view=initiative``.
 *   - Completion mirrors the bar's existing counting: an initiative is
 *     completed when every child is closed (total > 0 and closed >= total) or
 *     the epic row itself is closed.
 *   - Zero XSS: every dynamic string goes through escHtml; PR links render as
 *     <a href> only for http(s) URLs, anything else degrades to a <span>.
 *   - Dark/light parity: packages/wolfeden/css/initiative-detail.css uses
 *     theme tokens only.
 *
 * The module auto-boots when loaded in a browser (the script tag precedes the
 * inline app script; #beadsInitHeader already exists in the DOM at that
 * point). init(opts) accepts {doc, win, fetchImpl, storage} so tests can inject
 * doubles; in Node (no document) booting is a safe no-op and the pure helpers
 * remain fully testable.
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenInitiativeDetail = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const VIEW_MODE_LS_KEY = "wolfeden.initiativesViewMode";
  const DEFAULT_VIEW_MODE = "active";
  const VIEW_MODES = ["active", "completed"];
  const VIEW_MODE_EVENT = "wolfeden:initiatives-view-mode-changed";
  const INITIATIVE_HASH_PREFIX = "#initiative=";
  const BEAD_HASH_PREFIX = "#bead=";
  const INITIATIVE_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
  const FETCH_TIMEOUT_MS = 15000;

  const OVERLAY_ID = "initiativeDetailView";
  const HEADER_ID = "beadsInitHeader";
  const QUICK_WRAP_ID = "beadsInitQuickWrap";
  const TOGGLE_CLASS = "beads-init-view-toggle";
  const PILL_ID_CHIP_CLASS = "beads-init-pill-id";
  const NON_INITIATIVE_FILTERS = { all: true, standalone: true };

  // ---- small helpers ------------------------------------------------------

  function escHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normalizeViewMode(raw) {
    const val = String(raw == null ? "" : raw).trim().toLowerCase();
    return val === "completed" ? "completed" : DEFAULT_VIEW_MODE;
  }

  function isValidInitiativeId(id) {
    return INITIATIVE_ID_RE.test(String(id == null ? "" : id));
  }

  function parseInitiativeHash(hashStr) {
    const h = String(hashStr == null ? "" : hashStr);
    if (h.slice(0, INITIATIVE_HASH_PREFIX.length) !== INITIATIVE_HASH_PREFIX) return "";
    const raw = h.slice(INITIATIVE_HASH_PREFIX.length);
    if (!raw) return "";
    let id = raw;
    try { id = decodeURIComponent(raw); } catch (_) { id = raw; }
    if (!isValidInitiativeId(id)) return "";
    return id;
  }

  function parseIsoMs(value) {
    if (value == null) return null;
    if (typeof value === "number") return Number.isFinite(value) ? value : null;
    const ms = Date.parse(String(value));
    return Number.isFinite(ms) ? ms : null;
  }

  function formatCount(value) {
    const n = Math.max(0, Math.floor(Number(value) || 0));
    return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  }

  function formatCycleTime(totalSeconds) {
    const s = Math.max(0, Math.floor(Number(totalSeconds) || 0));
    if (!Number.isFinite(Number(totalSeconds)) || Number(totalSeconds) <= 0) return "";
    if (s < 60) return s + "s";
    const m = Math.floor(s / 60);
    if (m < 60) return m + "m";
    const h = Math.floor(m / 60);
    if (h < 48) return h + "h " + (m % 60) + "m";
    const d = Math.floor(h / 24);
    return d + "d " + (h % 24) + "h";
  }

  function statusLabel(status) {
    const s = String(status == null ? "" : status).trim().toLowerCase();
    if (s === "in_progress") return "In Progress";
    if (s === "blocked") return "Blocked";
    if (s === "closed") return "Closed";
    if (s === "open") return "Open";
    return s ? s.charAt(0).toUpperCase() + s.slice(1) : "Open";
  }

  function isSafeHttpUrl(url) {
    return /^https?:\/\//i.test(String(url == null ? "" : url).trim());
  }

  function formatPrLabel(pr) {
    const p = pr && typeof pr === "object" ? pr : {};
    const repo = String(p.repo || "").trim();
    const number = p.pr_number == null ? "" : String(p.pr_number);
    const branch = String(p.branch || "").trim();
    if (repo && number) return repo + "#" + number;
    if (number) return "#" + number;
    if (repo) return repo;
    if (branch) return branch;
    return "";
  }

  // ---- completion / partition / sort (pure) ---------------------------------

  // Mirrors the inverse of the bar's countActiveInitiatives(): completed when
  // every child is closed, or when the epic row itself is closed and the list
  // carries no child counts.
  function isInitiativeCompleted(ep) {
    if (!ep || typeof ep !== "object") return false;
    const total = Number(ep.total || 0);
    const closed = Number(ep.closed || 0);
    if (Number.isFinite(total) && total > 0) {
      return Number.isFinite(closed) && closed >= total;
    }
    const status = String((ep.bead && ep.bead.status) || "open").toLowerCase();
    return status === "closed";
  }

  function partitionInitiatives(epics) {
    const active = [];
    const completed = [];
    const list = Array.isArray(epics) ? epics : [];
    for (const ep of list) {
      if (!ep || typeof ep !== "object") continue;
      if (isInitiativeCompleted(ep)) completed.push(ep);
      else active.push(ep);
    }
    return { active: active, completed: completed };
  }

  // Newest timestamp across the backend stamp (wp-06a.29) then the raw row
  // fields, so synthesized epics (children seen, epic row absent) still sort.
  function initiativeLastUpdatedIso(ep) {
    if (!ep || typeof ep !== "object") return null;
    const bead = ep.bead && typeof ep.bead === "object" ? ep.bead : null;
    const wolf = bead && bead.wolfeden && typeof bead.wolfeden === "object" ? bead.wolfeden : null;
    const candidates = wolf ? [wolf.last_updated_at] : [];
    if (bead) {
      candidates.push(bead.updated_at, bead.closed_at, bead.created_at);
    }
    for (const value of candidates) {
      const text = String(value == null ? "" : value).trim();
      if (text && parseIsoMs(text) !== null) return text;
    }
    return null;
  }

  function initiativeLastUpdatedMs(ep) {
    return parseIsoMs(initiativeLastUpdatedIso(ep));
  }

  // Newest first; missing timestamps sort last; equal timestamps fall back to
  // a plain id comparison so the order never depends on engine locale data.
  function sortInitiativesByLastUpdated(epics) {
    const list = (Array.isArray(epics) ? epics : []).filter(function (ep) {
      return ep && typeof ep === "object";
    });
    return list.sort(function (a, b) {
      const at = initiativeLastUpdatedMs(a);
      const bt = initiativeLastUpdatedMs(b);
      if (at === null && bt === null) return String(a.id || "") < String(b.id || "") ? -1 : (String(a.id || "") > String(b.id || "") ? 1 : 0);
      if (at === null) return 1;
      if (bt === null) return -1;
      if (bt !== at) return bt - at;
      return String(a.id || "") < String(b.id || "") ? -1 : (String(a.id || "") > String(b.id || "") ? 1 : 0);
    });
  }

  // ---- viewer-local timestamps (pure) ---------------------------------------

  function formatLastUpdatedLocal(iso, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const ms = parseIsoMs(iso);
    if (ms === null) return "";
    try {
      const parts = { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" };
      if (o.timeZone) parts.timeZone = String(o.timeZone);
      if (o.style !== "short") {
        parts.year = "numeric";
        if (o.withZoneName !== false) parts.timeZoneName = "short";
      }
      const formatter = new Intl.DateTimeFormat(o.locale || undefined, parts);
      return formatter.format(new Date(ms));
    } catch (_) {
      // No Intl or a rejected timeZone: degrade to the raw ISO string.
      return String(iso == null ? "" : iso);
    }
  }

  // Pill label pair: compact text for the meta line + full local string (with
  // the viewer's timezone name) for the tooltip.
  function initiativeUpdatedLabel(ep, opts) {
    const iso = initiativeLastUpdatedIso(ep);
    if (!iso) return null;
    const o = opts && typeof opts === "object" ? opts : {};
    const short = formatLastUpdatedLocal(iso, { locale: o.locale, timeZone: o.timeZone, style: "short", withZoneName: false });
    const full = formatLastUpdatedLocal(iso, { locale: o.locale, timeZone: o.timeZone });
    if (!short && !full) return null;
    return { short: short, full: full || short, iso: iso };
  }

  function buildViewToggleModel(epics) {
    const parts = partitionInitiatives(epics);
    return {
      activeCount: parts.active.length,
      completedCount: parts.completed.length,
      total: parts.active.length + parts.completed.length,
      activeLabel: "Active (" + parts.active.length + ")",
      completedLabel: "Completed (" + parts.completed.length + ")",
    };
  }

  // ---- detail view model (pure) ----------------------------------------------

  function buildDetailChildModel(child, opts) {
    const c = child && typeof child === "object" ? child : {};
    const o = opts && typeof opts === "object" ? opts : {};
    const status = String(c.status || "open").toLowerCase();
    return {
      id: String(c.id || ""),
      title: String(c.title || ""),
      status: status,
      statusLabel: statusLabel(status),
      assignee: String(c.assignee || "").trim(),
      updatedLocal: formatLastUpdatedLocal(c.updated_at || c.closed_at, o),
      closeReason: String(c.close_reason || "").trim(),
      pr: c.pr && typeof c.pr === "object" ? formatPrLabel(c.pr) : "",
      prUrl: c.pr && typeof c.pr === "object" && isSafeHttpUrl(c.pr.url) ? String(c.pr.url) : "",
      attachmentCount: c.attachment_count == null ? null : Number(c.attachment_count),
    };
  }

  function buildDetailViewModel(rollup, opts) {
    const r = rollup && typeof rollup === "object" ? rollup : {};
    const o = opts && typeof opts === "object" ? opts : {};
    const progress = r.progress && typeof r.progress === "object" ? r.progress : {};
    const metrics = r.metrics && typeof r.metrics === "object" ? r.metrics : {};
    const status = String(r.status || "open").toLowerCase();
    const total = Math.max(0, Math.floor(Number(progress.total) || 0));
    const closed = Math.max(0, Math.floor(Number(progress.closed) || 0));
    let pct = Number(progress.pct);
    if (!Number.isFinite(pct)) pct = total > 0 ? Math.round((100 * closed) / total) : 0;
    pct = Math.max(0, Math.min(100, Math.round(pct)));
    const tokens = Math.max(0, Math.floor(Number(metrics.total_tokens) || 0));
    const cost = Number.isFinite(Number(metrics.total_cost_usd)) ? Math.max(0, Number(metrics.total_cost_usd)) : 0;
    const cycle = formatCycleTime(metrics.cycle_time_s);
    const childrenRaw = Array.isArray(r.children) ? r.children : [];
    const children = childrenRaw.map(function (child) { return buildDetailChildModel(child, o); });
    const linkedPrsRaw = Array.isArray(metrics.linked_prs) ? metrics.linked_prs : [];
    const linkedPrs = linkedPrsRaw.map(function (pr) {
      const pill = pr && typeof pr === "object" ? pr : {};
      const label = formatPrLabel(pill);
      const url = isSafeHttpUrl(pill.url) ? String(pill.url) : "";
      return {
        label: label || (url ? String(pill.branch || pill.repo || url) : ""),
        url: url,
        branch: String(pill.branch || "").trim(),
        ciStatus: String(pill.ci_status || "").trim(),
      };
    }).filter(function (item) { return item.label || item.url; });
    const attachmentCount = metrics.attachment_count == null ? null : Math.max(0, Math.floor(Number(metrics.attachment_count) || 0));
    const agents = Array.isArray(metrics.participating_agents)
      ? metrics.participating_agents.map(function (a) { return String(a || "").trim(); }).filter(Boolean)
      : [];
    const packs = Array.isArray(metrics.packs)
      ? metrics.packs.map(function (p) { return String(p || "").trim(); }).filter(Boolean)
      : [];
    const closedAt = String(r.closed_at || "").trim();
    return {
      id: String(r.epic_id || ""),
      title: String(r.title || ""),
      displayTitle: String(r.display_title || r.title || ""),
      description: String(r.description || ""),
      status: status,
      statusLabel: statusLabel(status),
      isClosed: status === "closed",
      labels: Array.isArray(r.labels) ? r.labels.map(function (l) { return String(l || "").trim(); }).filter(Boolean) : [],
      priority: r.priority == null ? null : r.priority,
      progress: {
        total: total,
        closed: closed,
        inProgress: Math.max(0, Math.floor(Number(progress.in_progress) || 0)),
        blocked: Math.max(0, Math.floor(Number(progress.blocked) || 0)),
        open: Math.max(0, Math.floor(Number(progress.open) || 0)),
        pct: pct,
      },
      metrics: {
        pupRuns: Math.max(0, Math.floor(Number(metrics.pup_runs) || 0)),
        totalTokens: tokens,
        totalTokensLabel: formatCount(tokens),
        totalCostUsd: cost,
        costLabel: "$" + cost.toFixed(4),
        localZeroCostRuns: Math.max(0, Math.floor(Number(metrics.local_zero_cost_runs) || 0)),
        cycleTimeLabel: cycle,
        attachmentCount: attachmentCount,
        agents: agents,
        packs: packs,
      },
      createdLocal: formatLastUpdatedLocal(r.created_at, o),
      closedLocal: closedAt ? formatLastUpdatedLocal(closedAt, o) : "",
      lastUpdatedLocal: formatLastUpdatedLocal(r.last_updated_at, o),
      lastUpdatedFull: formatLastUpdatedLocal(r.last_updated_at, o),
      children: children,
      linkedPrs: linkedPrs,
      closeLabel: status === "closed" ? "Reopen" : "Close",
    };
  }

  // The Close/Reopen control targets the epic row itself: closed epics reopen
  // via PATCH status=open (same call the Bead Show page makes), everything
  // else closes via POST /close. Null when the ids needed are unknown.
  function closeReopenAction(rollup, projectId) {
    const r = rollup && typeof rollup === "object" ? rollup : {};
    const id = String(r.epic_id || "").trim();
    const pid = String(projectId == null ? "" : projectId).trim();
    if (!id || !pid) return null;
    const status = String(r.status || "").toLowerCase();
    if (status === "closed") {
      return {
        method: "PATCH",
        path: "/api/beads/" + encodeURIComponent(id),
        body: { project_id: pid, status: "open" },
        label: "Reopen",
      };
    }
    return {
      method: "POST",
      path: "/api/beads/" + encodeURIComponent(id) + "/close",
      body: { project_id: pid },
      label: "Close",
    };
  }

  // ---- module state ----------------------------------------------------------

  let cfg = null;              // {doc, win, fetchImpl, storage}
  let booted = false;
  let viewMode = DEFAULT_VIEW_MODE;
  let overlayRefs = null;      // {root, crumb, chip, actBtn, errEl, bodyEl, titleEl}
  let openId = "";
  let openProjectId = "";
  let openLoading = false;
  let openError = "";
  let lastFocusEl = null;
  let loadSeq = 0;
  let toggleRefs = null;       // {root, activeBtn, completedBtn, activeCount, completedCount}
  const modelCache = { value: null };

  function resolveStorage(explicit) {
    if (explicit && typeof explicit.getItem === "function" && typeof explicit.setItem === "function") {
      return explicit;
    }
    try {
      if (typeof localStorage !== "undefined" && localStorage) return localStorage;
    } catch (_) { /* storage denied (private mode / iframe) */ }
    return null;
  }

  function readViewModeOverride(storage) {
    try {
      const store = resolveStorage(storage);
      const raw = store ? store.getItem(VIEW_MODE_LS_KEY) : null;
      if (raw === null || raw === undefined) return null;
      const val = String(raw).trim().toLowerCase();
      return VIEW_MODES.indexOf(val) !== -1 ? val : null;
    } catch (_) {
      return null;
    }
  }

  function writeViewModeOverride(mode, storage) {
    try {
      const store = resolveStorage(storage);
      if (!store) return false;
      store.setItem(VIEW_MODE_LS_KEY, normalizeViewMode(mode));
      return true;
    } catch (_) {
      return false;
    }
  }

  function getViewMode() {
    return viewMode;
  }

  function setViewMode(mode) {
    const next = normalizeViewMode(mode);
    if (next === viewMode) return viewMode;
    viewMode = next;
    writeViewModeOverride(viewMode, cfg ? cfg.storage : null);
    const doc = cfg && cfg.doc ? cfg.doc : null;
    const win = cfg && cfg.win ? cfg.win : (typeof root !== "undefined" ? root : null);
    // Dispatch on document with bubbles:true so document-level host listeners
    // (the bar re-render) and window listeners both fire. An event dispatched
    // on window alone never reaches document listeners.
    const target = doc && typeof doc.dispatchEvent === "function" ? doc : win;
    const Ctor = win && typeof win.CustomEvent === "function"
      ? win.CustomEvent
      : (doc && typeof doc.CustomEvent === "function" ? doc.CustomEvent : null);
    if (target && typeof target.dispatchEvent === "function" && Ctor) {
      try {
        target.dispatchEvent(new Ctor(VIEW_MODE_EVENT, { detail: { mode: viewMode }, bubbles: true }));
      } catch (_) { /* older browsers: the next render still picks up the mode */ }
    }
    return viewMode;
  }

  function isOpen() {
    return openId !== "";
  }

  // The host page exposes the selected project id ("" in All-Projects mode) so
  // the rollup fetch and Close/Reopen calls scope to the right repo; without
  // the hook the server falls back to its default project resolution.
  function currentProjectId() {
    const win = cfg && cfg.win ? cfg.win : (typeof root !== "undefined" ? root : null);
    try {
      if (win && typeof win._wolfedenBeadsProjectId === "function") {
        const pid = String(win._wolfedenBeadsProjectId() || "").trim();
        if (pid) return pid;
      }
    } catch (_) { /* host hook missing or threw */ }
    return String(openProjectId || "").trim();
  }

  function getState() {
    return {
      viewMode: viewMode,
      openId: openId,
      projectId: openProjectId,
      loading: openLoading,
      error: openError,
    };
  }

  // ---- segmented toggle (DOM) -------------------------------------------------

  function ensureToggle(header) {
    if (toggleRefs && toggleRefs.root && toggleRefs.root.isConnected !== false) {
      if (toggleRefs.root.parentNode !== header) {
        try { header.insertBefore(toggleRefs.root, header.querySelector("#" + QUICK_WRAP_ID)); } catch (_) { header.appendChild(toggleRefs.root); }
      }
      return toggleRefs;
    }
    const doc = cfg && cfg.doc ? cfg.doc : null;
    if (!doc || typeof doc.createElement !== "function") return null;
    const wrap = doc.createElement("div");
    wrap.className = TOGGLE_CLASS;
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-label", "Initiative list: active or completed");
    const mkBtn = function (mode, label) {
      const btn = doc.createElement("button");
      btn.type = "button";
      btn.className = "beads-init-toggle-btn";
      btn.setAttribute("data-view-mode", mode);
      btn.setAttribute("aria-pressed", "false");
      btn.title = mode === "active"
        ? "Show active initiatives (closed or 100%-complete ones stay hidden)"
        : "Show completed initiatives (closed or 100%-complete)";
      const text = doc.createElement("span");
      text.className = "beads-init-toggle-label";
      text.textContent = label;
      const count = doc.createElement("span");
      count.className = "beads-init-toggle-count";
      // Leading space: the button reads "Active (2)", matching the toggle model.
      count.textContent = " (0)";
      btn.appendChild(text);
      btn.appendChild(count);
      btn.addEventListener("click", function () {
        const next = normalizeViewMode(btn.getAttribute("data-view-mode"));
        if (next === viewMode) return;
        setViewMode(next);
      });
      wrap.appendChild(btn);
      return { btn: btn, count: count };
    };
    const active = mkBtn("active", "Active");
    const completed = mkBtn("completed", "Completed");
    toggleRefs = {
      root: wrap,
      activeBtn: active.btn,
      completedBtn: completed.btn,
      activeCount: active.count,
      completedCount: completed.count,
    };
    const quickWrap = typeof header.querySelector === "function" ? header.querySelector("#" + QUICK_WRAP_ID) : null;
    if (quickWrap && typeof header.insertBefore === "function") {
      header.insertBefore(wrap, quickWrap);
    } else if (typeof header.appendChild === "function") {
      header.appendChild(wrap);
    }
    return toggleRefs;
  }

  // Called by the host renderInitiativeBar() on every pass: injects (once) and
  // refreshes the segmented toggle counts + pressed states.
  function syncViewToggle(epics, modeArg) {
    const doc = cfg && cfg.doc ? cfg.doc : null;
    if (!doc || typeof doc.getElementById !== "function") return false;
    const header = doc.getElementById(HEADER_ID);
    if (!header) return false;
    const refs = ensureToggle(header);
    if (!refs) return false;
    const model = buildViewToggleModel(epics);
    const mode = modeArg === undefined || modeArg === null ? viewMode : normalizeViewMode(modeArg);
    refs.activeCount.textContent = " (" + model.activeCount + ")";
    refs.completedCount.textContent = " (" + model.completedCount + ")";
    refs.activeBtn.setAttribute("aria-pressed", mode === "active" ? "true" : "false");
    refs.completedBtn.setAttribute("aria-pressed", mode === "completed" ? "true" : "false");
    refs.activeBtn.classList.toggle("is-active", mode === "active");
    refs.completedBtn.classList.toggle("is-active", mode === "completed");
    return true;
  }

  // ---- detail overlay (DOM) ----------------------------------------------------

  function ensureOverlay() {
    const doc = cfg && cfg.doc ? cfg.doc : null;
    if (!doc || typeof doc.createElement !== "function") return null;
    if (overlayRefs && overlayRefs.root && overlayRefs.root.parentNode) return overlayRefs;
    const section = doc.createElement("section");
    section.id = OVERLAY_ID;
    section.className = "initiative-detail-view";
    section.setAttribute("role", "dialog");
    section.setAttribute("aria-modal", "true");
    section.setAttribute("aria-label", "Initiative detail");
    section.hidden = true;

    const backdrop = doc.createElement("div");
    backdrop.className = "initiative-detail-backdrop";
    backdrop.addEventListener("click", function () { closeInitiative({ fromBackdrop: true }); });

    const shell = doc.createElement("div");
    shell.className = "initiative-detail-shell";

    const topbar = doc.createElement("div");
    topbar.className = "initiative-detail-topbar";
    const backBtn = doc.createElement("button");
    backBtn.type = "button";
    backBtn.className = "initiative-detail-back-btn";
    backBtn.setAttribute("data-act", "back");
    backBtn.title = "Back to the initiatives bar";
    backBtn.textContent = "← Initiatives";
    const crumb = doc.createElement("span");
    crumb.className = "initiative-detail-crumb";
    const actions = doc.createElement("span");
    actions.className = "initiative-detail-topbar-actions";
    const chip = doc.createElement("button");
    chip.type = "button";
    chip.className = "initiative-detail-id-chip";
    chip.setAttribute("data-act", "copy-id");
    chip.title = "Copy the full initiative ID";
    const actBtn = doc.createElement("button");
    actBtn.type = "button";
    actBtn.className = "initiative-detail-action-btn";
    actBtn.setAttribute("data-act", "close-reopen");
    actBtn.title = "Close or reopen this initiative";
    actions.appendChild(chip);
    actions.appendChild(actBtn);
    topbar.appendChild(backBtn);
    topbar.appendChild(crumb);
    topbar.appendChild(actions);

    const errEl = doc.createElement("div");
    errEl.className = "initiative-detail-error";
    errEl.setAttribute("role", "status");
    errEl.hidden = true;

    const bodyEl = doc.createElement("div");
    bodyEl.className = "initiative-detail-body";

    shell.appendChild(topbar);
    shell.appendChild(errEl);
    shell.appendChild(bodyEl);
    section.appendChild(backdrop);
    section.appendChild(shell);

    topbar.addEventListener("click", function (ev) {
      const target = ev && ev.target && typeof ev.target.closest === "function"
        ? ev.target.closest("[data-act]") : null;
      if (!target) return;
      const act = String(target.getAttribute("data-act") || "");
      if (act === "back") { closeInitiative({}); return; }
      if (act === "copy-id") { copyOpenId(target); return; }
      if (act === "close-reopen") { runCloseReopen(target); return; }
    });
    bodyEl.addEventListener("click", function (ev) {
      const target = ev && ev.target && typeof ev.target.closest === "function"
        ? ev.target.closest("[data-act], [data-initiative-child]") : null;
      if (!target) return;
      const act = String(target.getAttribute("data-act") || "");
      if (act === "retry") { openInitiative(openId, { fromRetry: true }); return; }
      const childId = String(target.getAttribute("data-initiative-child") || "");
      if (childId && isValidInitiativeId(childId)) {
        const win = cfg && cfg.win ? cfg.win : (typeof root !== "undefined" ? root : null);
        if (win && win.location) {
          try { win.location.hash = BEAD_HASH_PREFIX + encodeURIComponent(childId); } catch (_) { /* navigation unavailable */ }
        }
      }
    });

    (doc.body || doc.documentElement).appendChild(section);
    overlayRefs = { root: section, crumb: crumb, chip: chip, actBtn: actBtn, errEl: errEl, bodyEl: bodyEl };
    return overlayRefs;
  }

  function showOverlayVisible(visible) {
    const refs = overlayRefs;
    if (!refs || !refs.root) return;
    refs.root.hidden = !visible;
    if (refs.root.classList) refs.root.classList.toggle("open", Boolean(visible));
  }

  function currentHash() {
    const win = cfg && cfg.win ? cfg.win : (typeof root !== "undefined" ? root : null);
    try {
      return win && win.location ? String(win.location.hash || "") : "";
    } catch (_) {
      return "";
    }
  }

  function clearInitiativeHash() {
    const win = cfg && cfg.win ? cfg.win : (typeof root !== "undefined" ? root : null);
    if (!win || !win.location || !win.history) return;
    try {
      win.history.replaceState(null, "", win.location.pathname + win.location.search);
    } catch (_) {
      try { win.location.hash = ""; } catch (_2) { /* leave the hash as-is */ }
    }
  }

  function setHashInitiative(id) {
    const win = cfg && cfg.win ? cfg.win : (typeof root !== "undefined" ? root : null);
    if (!win || !win.location) return;
    const want = INITIATIVE_HASH_PREFIX + encodeURIComponent(id);
    try { if (String(win.location.hash || "") !== want) win.location.hash = want; } catch (_) { /* navigation unavailable */ }
  }

  function copyOpenId(btn) {
    const id = openId;
    if (!id) return;
    const win = cfg && cfg.win ? cfg.win : (typeof root !== "undefined" ? root : null);
    const done = function (ok) {
      if (!btn) return;
      if (ok && btn.classList) btn.classList.add("copied");
      const orig = btn.getAttribute("data-label") || btn.textContent;
      if (ok) btn.textContent = "Copied";
      setTimeout(function () {
        try {
          if (btn.textContent === "Copied") btn.textContent = orig;
          if (btn.classList) btn.classList.remove("copied");
        } catch (_) { /* element gone */ }
      }, 1200);
    };
    let ok = false;
    try {
      const clip = win && win.navigator ? win.navigator.clipboard : null;
      if (clip && clip.writeText) {
        ok = true; // resolved asynchronously below; feedback shows optimistically
      }
    } catch (_) { ok = false; }
    if (ok) {
      try {
        win.navigator.clipboard.writeText(id).then(function () { done(true); }, function () { done(fallbackCopy(id)); });
      } catch (_) { done(fallbackCopy(id)); }
    } else {
      done(fallbackCopy(id));
    }
  }

  function fallbackCopy(text) {
    const doc = cfg && cfg.doc ? cfg.doc : (typeof document !== "undefined" ? document : null);
    if (!doc || typeof doc.createElement !== "function") return false;
    try {
      const ta = doc.createElement("textarea");
      ta.value = String(text == null ? "" : text);
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      (doc.body || doc.documentElement).appendChild(ta);
      ta.select();
      const ok = doc.execCommand ? doc.execCommand("copy") : false;
      doc.body.removeChild(ta);
      return Boolean(ok);
    } catch (_) {
      return false;
    }
  }

  function fetchJson(url) {
    const win = cfg && cfg.win ? cfg.win : (typeof root !== "undefined" ? root : null);
    const fetchImpl = (cfg && cfg.fetchImpl) || (win && typeof win.fetch === "function" ? win.fetch : null)
      || (typeof fetch === "function" ? fetch : null);
    if (!fetchImpl) {
      return Promise.resolve({ ok: false, status: 0, error: "fetch unavailable", data: null });
    }
    let controller = null;
    let timer = null;
    try {
      if (typeof AbortController === "function") {
        controller = new AbortController();
        timer = setTimeout(function () { try { controller.abort(); } catch (_) { /* already fired */ } }, FETCH_TIMEOUT_MS);
      }
    } catch (_) { controller = null; }
    const opts = { cache: "no-store" };
    if (controller) opts.signal = controller.signal;
    return Promise.resolve()
      .then(function () { return fetchImpl.call(win, url, opts); })
      .then(function (res) {
        if (timer) clearTimeout(timer);
        return res.json().catch(function () { return null; }).then(function (data) {
          return { ok: Boolean(res && res.ok), status: res ? res.status : 0, data: data, error: null };
        });
      })
      .catch(function (err) {
        if (timer) clearTimeout(timer);
        const msg = String((err && err.message) || err || "network error");
        return { ok: false, status: 0, data: null, error: msg };
      });
  }

  function renderOverlayError(message) {
    const refs = overlayRefs;
    const d = doc();
    if (!refs || !d) return;
    refs.errEl.hidden = false;
    refs.errEl.textContent = "";
    refs.errEl.appendChild(d.createTextNode(String(message || "Could not load this initiative.")));
    const retry = d.createElement("button");
    retry.type = "button";
    retry.className = "initiative-detail-action-btn";
    retry.setAttribute("data-act", "retry");
    retry.textContent = "Retry";
    refs.errEl.appendChild(retry);
    refs.bodyEl.innerHTML = "";
  }

  function doc() { return cfg && cfg.doc ? cfg.doc : (typeof document !== "undefined" ? document : null); }

  function renderOverlayContent(model) {
    const refs = overlayRefs;
    const d = doc();
    if (!refs || !d) return;
    refs.errEl.hidden = true;
    refs.errEl.textContent = "";
    const pct = model.progress.pct;
    const tiles = [
      { label: "Child beads", value: model.progress.closed + "/" + model.progress.total },
      { label: "In progress", value: String(model.progress.inProgress) },
      { label: "Blocked", value: String(model.progress.blocked) },
      { label: "Pup runs", value: String(model.metrics.pupRuns) },
      { label: "Tokens", value: model.metrics.totalTokensLabel },
      { label: "Cost", value: model.metrics.costLabel },
      { label: "Local $0 runs", value: String(model.metrics.localZeroCostRuns) },
    ];
    if (model.metrics.cycleTimeLabel) tiles.push({ label: "Cycle time", value: model.metrics.cycleTimeLabel });
    if (model.metrics.attachmentCount != null) tiles.push({ label: "Attachments", value: String(model.metrics.attachmentCount) });
    let html = "";
    html += '<div class="initiative-detail-mission">';
    html += '<h2 class="initiative-detail-title" id="initiativeDetailTitle">' + escHtml(model.displayTitle || model.id) + "</h2>";
    html += '<div class="initiative-detail-chips">';
    html += '<span class="initiative-detail-status-chip is-' + escHtml(model.status) + '">' + escHtml(model.statusLabel) + "</span>";
    html += '<span class="initiative-detail-chip">' + escHtml(model.progress.closed + "/" + model.progress.total + " children · " + pct + "%") + "</span>";
    if (model.lastUpdatedFull) {
      html += '<span class="initiative-detail-chip">Updated ' + escHtml(model.lastUpdatedFull) + "</span>";
    }
    if (model.metrics.packs.length) {
      html += '<span class="initiative-detail-chip">' + escHtml(model.metrics.packs.join(", ")) + "</span>";
    }
    html += "</div>";
    if (model.description) {
      html += '<p class="initiative-detail-desc">' + escHtml(model.description) + "</p>";
    }
    html += "</div>";
    html += '<div class="initiative-detail-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + pct + '" aria-label="' + escHtml(pct + "% of child beads closed") + '"><span class="initiative-detail-progress-fill" style="width:' + pct + '%"></span></div>';
    html += '<div class="initiative-detail-metrics">';
    for (const tile of tiles) {
      html += '<div class="initiative-detail-tile"><span class="initiative-detail-tile-label">' + escHtml(tile.label) + '</span><span class="initiative-detail-tile-value">' + escHtml(tile.value) + "</span></div>";
    }
    html += "</div>";
    if (model.metrics.agents.length) {
      html += '<div class="initiative-detail-section"><h3 class="initiative-detail-section-head">Participating agents</h3><div class="initiative-detail-agents">';
      for (const agent of model.metrics.agents) {
        html += '<span class="initiative-detail-agent">' + escHtml(agent) + "</span>";
      }
      html += "</div></div>";
    }
    html += '<div class="initiative-detail-section"><h3 class="initiative-detail-section-head">Child beads (' + escHtml(String(model.children.length)) + ")</h3>";
    if (!model.children.length) {
      html += '<p class="initiative-detail-empty">No child beads yet.</p>';
    } else {
      html += '<div class="initiative-detail-children">';
      for (const child of model.children) {
        let meta = "";
        if (child.assignee) meta += escHtml(child.assignee);
        if (child.updatedLocal) meta += (meta ? " · " : "") + escHtml(child.updatedLocal);
        if (child.pr) meta += (meta ? " · " : "") + escHtml(child.pr);
        if (child.attachmentCount) meta += (meta ? " · " : "") + escHtml(child.attachmentCount + " attachments");
        html += '<button type="button" class="initiative-detail-child" data-initiative-child="' + escHtml(child.id) + '" title="Open bead ' + escHtml(child.id) + '">';
        html += '<span class="initiative-detail-child-status is-' + escHtml(child.status) + '">' + escHtml(child.statusLabel) + "</span>";
        html += '<span class="initiative-detail-child-title">' + escHtml(child.title || child.id) + "</span>";
        html += '<span class="initiative-detail-child-id">' + escHtml(child.id) + "</span>";
        if (meta) html += '<span class="initiative-detail-child-meta">' + meta + "</span>";
        html += "</button>";
      }
      html += "</div>";
    }
    html += "</div>";
    if (model.linkedPrs.length) {
      html += '<div class="initiative-detail-section"><h3 class="initiative-detail-section-head">Linked PRs</h3><div class="initiative-detail-prs">';
      for (const pr of model.linkedPrs) {
        let ci = pr.ciStatus ? '<span class="initiative-detail-pr-ci">' + escHtml(pr.ciStatus) + "</span>" : "";
        if (pr.url) {
          html += '<a class="initiative-detail-pr" href="' + escHtml(pr.url) + '" target="_blank" rel="noopener noreferrer">' + escHtml(pr.label) + ci + "</a>";
        } else {
          html += '<span class="initiative-detail-pr">' + escHtml(pr.label) + ci + "</span>";
        }
      }
      html += "</div></div>";
    }
    refs.bodyEl.innerHTML = html;
    const titleEl = refs.bodyEl.querySelector ? refs.bodyEl.querySelector("#initiativeDetailTitle") : null;
    if (titleEl && typeof refs.root.setAttribute === "function") {
      refs.root.setAttribute("aria-labelledby", titleEl.id);
    }
  }

  function renderOverlay() {
    const refs = overlayRefs;
    if (!refs) return;
    if (openError) {
      renderOverlayError(openError);
      return;
    }
    if (openLoading) {
      refs.errEl.hidden = true;
      refs.bodyEl.innerHTML = '<div class="initiative-detail-loading" role="status">Loading initiative…</div>';
      return;
    }
    if (!modelCache.value) {
      refs.bodyEl.innerHTML = "";
      return;
    }
    renderOverlayContent(modelCache.value);
  }

  function syncTopbar(model) {
    const refs = overlayRefs;
    if (!refs) return;
    refs.crumb.textContent = "Initiatives / " + String((model && (model.displayTitle || model.title)) || openId || "");
    const chipLabel = openId.length > 14 ? openId.slice(0, 14) + "…" : openId;
    refs.chip.textContent = chipLabel;
    refs.chip.setAttribute("data-label", chipLabel);
    refs.chip.title = "Copy full ID: " + openId;
    if (model) {
      refs.actBtn.textContent = model.closeLabel;
      refs.actBtn.classList.toggle("danger", model.closeLabel === "Close");
      refs.actBtn.disabled = false;
      refs.actBtn.hidden = false;
    } else {
      refs.actBtn.textContent = "Close";
      refs.actBtn.hidden = true;
    }
  }

  function openInitiative(id, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const iid = String(id == null ? "" : id).trim();
    if (!isValidInitiativeId(iid)) return Promise.resolve(false);
    const refs = ensureOverlay();
    if (!refs) return Promise.resolve(false);
    if (openId !== iid) {
      lastFocusEl = cfg && cfg.doc && cfg.doc.activeElement ? cfg.doc.activeElement : null;
    }
    openId = iid;
    openError = "";
    openLoading = true;
    modelCache.value = null;
    showOverlayVisible(true);
    if (!options.skipHash) setHashInitiative(iid);
    syncTopbar(null);
    renderOverlay();
    try {
      if (typeof refs.root.querySelector === "function") {
        const back = refs.root.querySelector('[data-act="back"]');
        if (back && typeof back.focus === "function") back.focus({ preventScroll: true });
      }
    } catch (_) { /* focus unavailable */ }
    const mySeq = ++loadSeq;
    const pid = currentProjectId();
    const url = "/api/beads/" + encodeURIComponent(iid) + "?view=initiative"
      + (pid ? "&project_id=" + encodeURIComponent(pid) : "");
    return fetchJson(url).then(function (res) {
      if (mySeq !== loadSeq || openId !== iid) return true;
      const data = res && res.data ? res.data : null;
      const rollup = data && data.initiative && typeof data.initiative === "object" ? data.initiative : null;
      if (!rollup) {
        openLoading = false;
        openError = res && res.error
          ? String(res.error)
          : (res && res.status === 404 ? "Initiative not found." : "Could not load this initiative" + (res && res.status ? " (HTTP " + res.status + ")" : "") + ".");
        renderOverlay();
        return false;
      }
      openProjectId = String((data && data.project_id) || openProjectId || "");
      openLoading = false;
      openError = "";
      modelCache.value = buildDetailViewModel(rollup, { timeZone: options.timeZone, locale: options.locale });
      syncTopbar(modelCache.value);
      renderOverlay();
      return true;
    });
  }

  function closeInitiative(opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    loadSeq += 1; // invalidate any in-flight load
    const wasOpen = openId !== "";
    openId = "";
    openProjectId = "";
    openLoading = false;
    openError = "";
    modelCache.value = null;
    showOverlayVisible(false);
    if (wasOpen && !options.skipHash) {
      const h = currentHash();
      if (h.indexOf(INITIATIVE_HASH_PREFIX) === 0) clearInitiativeHash();
    }
    if (wasOpen && lastFocusEl && typeof lastFocusEl.focus === "function") {
      try { lastFocusEl.focus({ preventScroll: true }); } catch (_) { /* element gone */ }
    }
    lastFocusEl = null;
    return wasOpen;
  }

  function runCloseReopen(btn) {
    const model = modelCache.value;
    if (!model || !model.id) return;
    const action = closeReopenAction({ epic_id: model.id, status: model.status }, currentProjectId());
    if (!action) {
      openError = "Cannot close or reopen: no project resolved for this initiative.";
      renderOverlay();
      return;
    }
    if (btn) btn.disabled = true;
    const win = cfg && cfg.win ? cfg.win : (typeof root !== "undefined" ? root : null);
    const fetchImpl = (cfg && cfg.fetchImpl) || (win && typeof win.fetch === "function" ? win.fetch : null)
      || (typeof fetch === "function" ? fetch : null);
    if (!fetchImpl) {
      if (btn) btn.disabled = false;
      openError = "fetch unavailable";
      renderOverlay();
      return;
    }
    Promise.resolve()
      .then(function () {
        return fetchImpl.call(win, action.path, {
          method: action.method,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(action.body),
        });
      })
      .then(function (res) {
        return res.json().catch(function () { return null; }).then(function (data) {
          return { ok: Boolean(res && res.ok), status: res ? res.status : 0, data: data };
        });
      })
      .then(function (res) {
        if (btn) btn.disabled = false;
        if (!res.ok || (res.data && res.data.ok === false)) {
          openError = String((res.data && (res.data.error || res.data.message)) || ("HTTP " + res.status));
          renderOverlay();
          return;
        }
        // The board refreshes from the host when it exposes the hook.
        try {
          if (win && typeof win._fetchBeadsList === "function") win._fetchBeadsList();
        } catch (_) { /* host hook missing */ }
        openInitiative(model.id, { skipHash: true });
      })
      .catch(function (err) {
        if (btn) btn.disabled = false;
        openError = String((err && err.message) || err || "network error");
        renderOverlay();
      });
  }

  // ---- hash / click / keyboard wiring ------------------------------------------

  function syncFromHash() {
    const id = parseInitiativeHash(currentHash());
    if (id) {
      // openInitiative() may already be loading this id (it sets the hash
      // itself), so only react to hashes that point at a different id.
      if (id !== openId) openInitiative(id, { skipHash: true });
      return;
    }
    if (isOpen()) closeInitiative({ skipHash: true });
  }

  function onDocClickCapture(ev) {
    const target = ev && ev.target;
    if (!target || typeof target.closest !== "function") return;
    const chip = target.closest("." + PILL_ID_CHIP_CLASS);
    if (!chip) return;
    const pill = typeof chip.closest === "function" ? chip.closest("[data-epic-filter]") : null;
    if (!pill) return;
    const fid = String(pill.getAttribute("data-epic-filter") || "");
    if (!fid || NON_INITIATIVE_FILTERS[fid.toLowerCase()]) return;
    if (!isValidInitiativeId(fid)) return;
    if (typeof ev.preventDefault === "function") ev.preventDefault();
    if (typeof ev.stopPropagation === "function") ev.stopPropagation();
    openInitiative(fid);
  }

  function onDocKeydown(ev) {
    if (!isOpen()) return;
    const key = String((ev && ev.key) || "");
    if (key !== "Escape" && key !== "Esc") return;
    const tag = ev && ev.target && ev.target.tagName ? String(ev.target.tagName).toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    closeInitiative({});
  }

  function init(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    cfg = {
      doc: o.doc || (typeof document !== "undefined" ? document : null),
      win: o.win || (typeof root !== "undefined" ? root : null),
      fetchImpl: o.fetchImpl || null,
      storage: o.storage || null,
    };
    if (booted) return getState();
    booted = true;
    viewMode = readViewModeOverride(cfg.storage) || DEFAULT_VIEW_MODE;
    const d = cfg.doc;
    const win = cfg.win;
    if (d && typeof d.addEventListener === "function") {
      d.addEventListener("click", onDocClickCapture, true);
      d.addEventListener("keydown", onDocKeydown, true);
    }
    if (win && typeof win.addEventListener === "function") {
      win.addEventListener("hashchange", function () { syncFromHash(); });
    }
    syncFromHash();
    return getState();
  }

  // Auto-boot in a real browser (the host page loads this module with plain
  // <script src>; no inline wiring is allowed under the Monolith Freeze).
  if (typeof root !== "undefined" && root && typeof root.document !== "undefined" && root.document
      && typeof root.addEventListener === "function") {
    try { init(); } catch (_) { /* never break page load */ }
  }

  return {
    VIEW_MODE_LS_KEY: VIEW_MODE_LS_KEY,
    DEFAULT_VIEW_MODE: DEFAULT_VIEW_MODE,
    VIEW_MODES: VIEW_MODES,
    VIEW_MODE_EVENT: VIEW_MODE_EVENT,
    INITIATIVE_HASH_PREFIX: INITIATIVE_HASH_PREFIX,
    BEAD_HASH_PREFIX: BEAD_HASH_PREFIX,
    OVERLAY_ID: OVERLAY_ID,
    HEADER_ID: HEADER_ID,
    TOGGLE_CLASS: TOGGLE_CLASS,
    escHtml: escHtml,
    normalizeViewMode: normalizeViewMode,
    readViewModeOverride: readViewModeOverride,
    writeViewModeOverride: writeViewModeOverride,
    isValidInitiativeId: isValidInitiativeId,
    parseInitiativeHash: parseInitiativeHash,
    isInitiativeCompleted: isInitiativeCompleted,
    partitionInitiatives: partitionInitiatives,
    initiativeLastUpdatedIso: initiativeLastUpdatedIso,
    initiativeLastUpdatedMs: initiativeLastUpdatedMs,
    sortInitiativesByLastUpdated: sortInitiativesByLastUpdated,
    formatLastUpdatedLocal: formatLastUpdatedLocal,
    initiativeUpdatedLabel: initiativeUpdatedLabel,
    buildViewToggleModel: buildViewToggleModel,
    formatCount: formatCount,
    formatCycleTime: formatCycleTime,
    formatPrLabel: formatPrLabel,
    isSafeHttpUrl: isSafeHttpUrl,
    statusLabel: statusLabel,
    buildDetailChildModel: buildDetailChildModel,
    buildDetailViewModel: buildDetailViewModel,
    closeReopenAction: closeReopenAction,
    getViewMode: getViewMode,
    setViewMode: setViewMode,
    init: init,
    syncViewToggle: syncViewToggle,
    openInitiative: openInitiative,
    closeInitiative: closeInitiative,
    isOpen: isOpen,
    getState: getState,
  };
});