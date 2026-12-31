/* WolfeDen UI/UX Polish Sprint — Wave 2 Controller (wp-06a.79)
 *
 * UMD module exporting pure helpers for Node/pytest tests (module.exports)
 * and registering idempotent, guarded DOM enhancements in the browser
 * (window.WolfeDenWave2).
 *
 * Stability contract:
 * - Zero DOM deletion: redundant chrome is hidden via `.wp-w2-collapsed`.
 * - Every MutationObserver uses explicit `attributeFilter` (never bare
 *   `attributes: true`), coalesces via requestAnimationFrame, uses a
 *   re-entrancy guard (`_syncing`), and checks current DOM state before
 *   mutating any class, attribute, or text node.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenWave2 = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const ALL_PROJECTS_SENTINEL = "__all__";
  const COLLAPSE_CLS = "wp-w2-collapsed";
  const VIEW_SECTION_IDS = Object.freeze([
    { view: "inbox", id: "inboxView" },
    { view: "tasks", id: "tasksView" },
    { view: "bead-show", id: "beadShowView" },
    { view: "performance", id: "performanceView" },
    { view: "projects", id: "projectsView" },
    { view: "usage", id: "usageView" },
    { view: "schedules", id: "schedulesView" },
    { view: "memory", id: "memoryView" },
    { view: "settings", id: "settingsView" },
  ]);
  const COMMAND_ROUTE_MAP = Object.freeze({
    tasks: "#command/tasks",
    projects: "#command/projects",
    usage: "#command/usage",
    performance: "#command/performance",
    schedules: "#command/schedule",
    schedule: "#command/schedule",
    cron: "#command/schedule",
    memory: "#command/memory",
  });
  const PROJECT_BAR_HIDDEN_VIEWS = Object.freeze([
    "tasks", "bead-show", "usage", "schedules", "schedule",
    "cron", "memory", "performance", "projects", "inbox", "settings",
  ]);
  const LIGHTS_HASH_RE = /^#?command\/(?:cron|schedules?)\/lights(?:\/.*)?$/i;
  const GPU_SHORTHAND_RE = /(\d+k\s*ctx)\s*[·•]\s*(\d+)B\+(\d+)R(?:\s*\(safe\s*[≤<=]+\s*(\d+)\))?/i;
  const IF_ON_FLAG_RE = /--if-on\s+default\s+lock/i;
  const OVER_PCT_RE = /^(\d+(?:\.\d+)?)%$/;

  /* --- 1. Pure helpers (DOM-free, unit-tested in Node) --------------------- */

  function normalizeViewId(view) {
    const raw = String(view == null ? "" : view).trim().toLowerCase();
    if (!raw || raw === "thread" || raw === "threads") return "threads";
    if (raw === "beads" || raw === "task") return "tasks";
    if (raw === "perf") return "performance";
    if (raw === "schedule" || raw === "cron") return "schedules";
    if (raw === "project") return "projects";
    return raw;
  }

  function computeChromeVisibility(view, opts) {
    const v = normalizeViewId(view);
    const o = opts && typeof opts === "object" ? opts : {};
    const hideProjBars = PROJECT_BAR_HIDDEN_VIEWS.indexOf(v) !== -1;
    const isTasks = v === "tasks";
    const laneCount = Number.isFinite(Number(o.laneCount)) ? Number(o.laneCount) : 0;
    const uiMode = String(o.uiMode || "standard").toLowerCase();
    return {
      view: v,
      showProjectContextBar: !hideProjBars,
      showProjectPackBar: !hideProjBars,
      showTasksGpuPreset: !isTasks,
      showTasksLanesBar: isTasks ? laneCount > 0 : false,
      showLegacyTasksSticky: false,
      showTasksZeroDropStrip: false,
      showTasksStdModeBanner: false,
      showSidebarUiModePill: uiMode === "power",
      globalStatusMaxHeightPx: 40,
    };
  }

  function buildHashRoute(view, opts) {
    const v = normalizeViewId(view);
    const o = opts && typeof opts === "object" ? opts : {};
    if (v === "threads") {
      const tid = String(o.threadId || "").trim();
      return tid ? "#threads/" + encodeURIComponent(tid) : "#threads";
    }
    if (v === "inbox") {
      const oid = String(o.outputId || "").trim();
      return oid ? "#inbox/" + encodeURIComponent(oid) : "#inbox";
    }
    if (v === "bead-show") {
      const bid = String(o.beadId || "").trim();
      return bid ? "#bead=" + encodeURIComponent(bid) : "#command/tasks";
    }
    if (v === "schedules") {
      if (String(o.subview || "").toLowerCase() === "lights") {
        return "#command/cron/lights";
      }
      return "#command/schedule";
    }
    if (v === "settings") return "#settings";
    if (Object.prototype.hasOwnProperty.call(COMMAND_ROUTE_MAP, v)) {
      return COMMAND_ROUTE_MAP[v];
    }
    return "#threads";
  }

  function parseWave2HashRoute(hashStr) {
    const raw = String(hashStr == null ? "" : hashStr).trim();
    if (!raw || raw === "#") return null;
    const stripped = raw.charAt(0) === "#" ? raw.slice(1) : raw;
    if (!stripped) return null;

    if (stripped.indexOf("bead=") === 0) {
      const beadPart = stripped.slice(5).trim();
      if (!beadPart) return null;
      let beadId = beadPart;
      try { beadId = decodeURIComponent(beadPart); } catch (_) {}
      return { view: "bead-show", page: "command", threadId: "", outputId: "", beadId: beadId, subview: "" };
    }

    const parts = stripped.split("/").filter(Boolean);
    if (!parts.length) return null;
    const head = parts[0].toLowerCase();
    const rest = parts.length > 1 ? parts.slice(1).join("/").trim() : "";

    if (head === "threads" || head === "thread") {
      let threadId = rest;
      try { threadId = rest ? decodeURIComponent(rest) : ""; } catch (_) {}
      return { view: "threads", page: "threads", threadId: threadId, outputId: "", beadId: "", subview: "" };
    }
    if (head === "inbox") {
      let outputId = rest;
      try { outputId = rest ? decodeURIComponent(rest) : ""; } catch (_) {}
      return { view: "inbox", page: "inbox", threadId: "", outputId: outputId, beadId: "", subview: "" };
    }
    if (head === "settings") {
      return { view: "settings", page: "settings", threadId: "", outputId: "", beadId: "", subview: "" };
    }
    if (head === "command") {
      const sub = rest.toLowerCase();
      if (!sub || sub === "tasks" || sub === "beads") {
        return { view: "tasks", page: "command", threadId: "", outputId: "", beadId: "", subview: "" };
      }
      if (sub === "projects" || sub === "project") {
        return { view: "projects", page: "command", threadId: "", outputId: "", beadId: "", subview: "" };
      }
      if (sub === "usage") {
        return { view: "usage", page: "command", threadId: "", outputId: "", beadId: "", subview: "" };
      }
      if (sub === "performance" || sub === "perf") {
        return { view: "performance", page: "command", threadId: "", outputId: "", beadId: "", subview: "" };
      }
      if (sub === "memory") {
        return { view: "memory", page: "command", threadId: "", outputId: "", beadId: "", subview: "" };
      }
      if (sub === "cron/lights" || sub === "schedule/lights" || sub === "schedules/lights") {
        return { view: "schedules", page: "command", threadId: "", outputId: "", beadId: "", subview: "lights" };
      }
      if (sub === "cron" || sub === "schedule" || sub === "schedules") {
        return { view: "schedules", page: "command", threadId: "", outputId: "", beadId: "", subview: "schedules" };
      }
      if (sub === "settings") {
        return { view: "settings", page: "settings", threadId: "", outputId: "", beadId: "", subview: "" };
      }
      return { view: "tasks", page: "command", threadId: "", outputId: "", beadId: "", subview: "" };
    }
    if (head === "tasks" || head === "beads" || head === "projects" || head === "usage" ||
        head === "performance" || head === "perf" || head === "memory" ||
        head === "schedule" || head === "schedules" || head === "cron") {
      return {
        view: normalizeViewId(head),
        page: "command",
        threadId: "",
        outputId: "",
        beadId: "",
        subview: "",
      };
    }
    return null;
  }

  function isLightsHash(hashStr) {
    return LIGHTS_HASH_RE.test(String(hashStr == null ? "" : hashStr).trim());
  }

  function sanitizeHashOnViewChange(currentHash, targetView, opts) {
    const v = normalizeViewId(targetView);
    const cur = String(currentHash == null ? "" : currentHash).trim();
    const o = opts && typeof opts === "object" ? opts : {};
    let resolvedOpts = o;
    if (v === "bead-show" && !(o.beadId && String(o.beadId).trim())) {
      const parsedCur = parseWave2HashRoute(cur);
      if (parsedCur && parsedCur.beadId && String(parsedCur.beadId).trim()) {
        resolvedOpts = Object.assign({}, o, { beadId: parsedCur.beadId });
      }
    }
    const target = buildHashRoute(v, resolvedOpts);
    const leakedLights = isLightsHash(cur) && v !== "schedules";
    return {
      nextHash: target,
      shouldReplace: leakedLights,
      shouldPush: !leakedLights && cur !== target,
      clearedLightsLeak: leakedLights,
    };
  }

  function computeActiveH1View(openFlags) {
    const flags = openFlags && typeof openFlags === "object" ? openFlags : {};
    for (let i = 0; i < VIEW_SECTION_IDS.length; i++) {
      const v = VIEW_SECTION_IDS[i].view;
      if (flags[v]) return v;
    }
    return "threads";
  }

  function formatRecoveryPill(rawText, kpis) {
    const k = kpis && typeof kpis === "object" ? kpis : null;
    const raw = String(rawText == null ? "" : rawText).trim();
    let atRisk = null;
    let severity = "unknown";

    if (k) {
      if (Number.isFinite(Number(k.atRisk))) atRisk = Math.max(0, Math.floor(Number(k.atRisk)));
      else if (Number.isFinite(Number(k.at_risk))) atRisk = Math.max(0, Math.floor(Number(k.at_risk)));
      if (k.severity) severity = String(k.severity).toLowerCase();
    }
    if (atRisk === null && raw) {
      const m = raw.match(/(\d+)\s*(?:at\s*)?risk/i);
      if (m) atRisk = parseInt(m[1], 10);
      else if (/healthy|0\s*\/\s*24h\s*[·•]\s*100%/i.test(raw)) atRisk = 0;
    }

    if (atRisk === null) {
      if (/unavailable|unknown|—|–|-$/i.test(raw) || !raw) {
        return { label: "Recovery · Unavailable", tone: "unknown", atRisk: null };
      }
      return { label: "Recovery · Healthy", tone: "ok", atRisk: 0 };
    }
    if (atRisk > 0) {
      const tone = (severity === "danger" || severity === "critical" || atRisk >= 3) ? "danger" : "warn";
      return { label: "Recovery · " + atRisk + " at risk", tone: tone, atRisk: atRisk };
    }
    return { label: "Recovery · Healthy", tone: "ok", atRisk: 0 };
  }

  /* wp-06a.96: the single unified header health pill. Pure — normalizes
   * pack-health, zero-drop recovery and pulse-phase inputs into the
   * { tone, label } shown by #tdHeaderHealthPill. Rules:
   *  - both sides healthy (recovery unknown/loading counts as healthy)
   *    -> "Healthy", suffixed with an active pulse phase when there is one;
   *  - exactly one side alerting -> that side's severity and label;
   *  - both alerting -> worst tone (danger > warn), concise dual label.
   * "Healthy" is never stacked with a recovery alert label. */
  function computeUnifiedHealthPill(packState, recoveryState, pulseState) {
    const pack = packState && typeof packState === "object" ? packState : {};
    const rec = recoveryState && typeof recoveryState === "object" ? recoveryState : {};
    const pulse = pulseState && typeof pulseState === "object" ? pulseState : {};
    const packRaw = String(pack.status || pack.tone || "healthy").toLowerCase();
    const packTone = packRaw === "critical" ? "danger"
      : (packRaw === "degraded" || packRaw === "attention" || packRaw === "warn") ? "warn"
      : "healthy";
    const packFallback = { critical: "Critical", degraded: "Degraded", attention: "Attention", warn: "Degraded" };
    const packLabel = String(pack.label || "").trim() || packFallback[packRaw] || "Pack health";
    const packAlert = packTone !== "healthy";

    let recTone;
    let recLabel = "";
    if (rec.tone) {
      recTone = String(rec.tone).toLowerCase();
      recLabel = String(rec.label || "").trim();
    } else {
      const parsed = formatRecoveryPill(rec.text, { severity: rec.severity });
      recTone = parsed.tone;
      recLabel = parsed.label;
    }
    const recAlert = recTone === "warn" || recTone === "danger";

    const phase = String(pulse.phase || "").toLowerCase();
    const pulseSuffix = phase === "wind_down" ? " · Pulse wind-down"
      : (phase === "lock_drain" || phase === "lock") ? " · Pulse lock"
      : "";

    let tone = "healthy";
    let label = "Healthy" + pulseSuffix;
    if (packAlert && recAlert) {
      tone = (packTone === "danger" || recTone === "danger") ? "danger" : "warn";
      label = packLabel + " · Recovery alert";
    } else if (packAlert) {
      tone = packTone;
      label = packLabel;
    } else if (recAlert) {
      tone = recTone;
      label = recLabel || "Recovery alert";
    }
    return { tone: tone, label: label };
  }

  function formatOverBudgetLabel(pctText) {
    const raw = String(pctText == null ? "" : pctText).trim();
    const m = raw.match(OVER_PCT_RE);
    if (!m) return { changed: false, label: raw, technical: "" };
    const pct = parseFloat(m[1]);
    if (!Number.isFinite(pct) || pct <= 100) {
      return { changed: false, label: raw, technical: "" };
    }
    const mult = (pct / 100).toFixed(1);
    const estSpend = (pct / 100).toFixed(2);
    return {
      changed: true,
      label: "$" + estSpend + " / $1.00 budget (" + mult + "× cap)",
      technical: raw + " of base pack cap",
    };
  }

  function translateJargon(text) {
    const raw = String(text == null ? "" : text).trim();
    if (!raw) return { translated: false, label: "", technical: "" };

    const gpuMatch = raw.match(GPU_SHORTHAND_RE);
    if (gpuMatch) {
      const active = parseInt(gpuMatch[2], 10) + parseInt(gpuMatch[3], 10);
      const cap = gpuMatch[4] ? parseInt(gpuMatch[4], 10) : null;
      const summary = cap
        ? (active + " of " + cap + " local GPU slots active")
        : (active + " local GPU slots active");
      return { translated: true, label: summary, technical: raw };
    }

    if (IF_ON_FLAG_RE.test(raw)) {
      return {
        translated: true,
        label: raw.replace(IF_ON_FLAG_RE, "Only trigger if lights are on").trim(),
        technical: raw,
      };
    }

    const over = formatOverBudgetLabel(raw);
    if (over.changed) {
      return { translated: true, label: over.label, technical: over.technical };
    }

    return { translated: false, label: raw, technical: "" };
  }

  function resolveSyncedProjectId(railProjectId, tasksSelectId) {
    const r = String(railProjectId == null ? "" : railProjectId).trim();
    const t = String(tasksSelectId == null ? "" : tasksSelectId).trim();
    if (r && r !== "all" && r !== ALL_PROJECTS_SENTINEL) {
      return r;
    }
    if (r === "all" || r === ALL_PROJECTS_SENTINEL || !r) {
      return ALL_PROJECTS_SENTINEL;
    }
    return t || ALL_PROJECTS_SENTINEL;
  }

  function formatChangesBadge(count) {
    const n = Math.floor(Number(count));
    if (!Number.isFinite(n) || n <= 0) {
      return { text: "", title: "No uncommitted changes", capped: false };
    }
    if (n > 99) {
      return { text: "99+", title: n + " changed files", capped: true };
    }
    return { text: String(n), title: n + (n === 1 ? " changed file" : " changed files"), capped: false };
  }

  function hasEmptyLanesBar(laneCount, pillTexts) {
    const count = Number.isFinite(Number(laneCount)) ? Number(laneCount) : 0;
    if (count > 0) return false;
    if (Array.isArray(pillTexts)) {
      for (let i = 0; i < pillTexts.length; i++) {
        const s = String(pillTexts[i] || "").trim();
        if (s && !/all\s*lanes/i.test(s) && !/^lanes$/i.test(s) && !/^0$/.test(s)) {
          return false;
        }
      }
    }
    return true;
  }

  function createIdempotentGuard() {
    let mutations = 0;
    let skipped = 0;
    return {
      setClassIfNeeded: function (el, cls, shouldHave) {
        if (!el || !el.classList) return false;
        const has = el.classList.contains(cls);
        if (has === Boolean(shouldHave)) {
          skipped += 1;
          return false;
        }
        el.classList.toggle(cls, Boolean(shouldHave));
        mutations += 1;
        return true;
      },
      setAttrIfNeeded: function (el, attr, value) {
        if (!el || !el.getAttribute) return false;
        const next = value === null || value === undefined ? null : String(value);
        const cur = el.getAttribute(attr);
        if (cur === next) {
          skipped += 1;
          return false;
        }
        if (next === null) el.removeAttribute(attr);
        else el.setAttribute(attr, next);
        mutations += 1;
        return true;
      },
      setTextIfNeeded: function (el, value) {
        if (!el) return false;
        const next = String(value == null ? "" : value);
        if (el.textContent === next) {
          skipped += 1;
          return false;
        }
        el.textContent = next;
        mutations += 1;
        return true;
      },
      stats: function () {
        return { mutations: mutations, skipped: skipped };
      },
      resetStats: function () {
        mutations = 0;
        skipped = 0;
      },
    };
  }

  /* --- 2. Browser runtime (guarded, idempotent, zero DOM loss) ----------- */

  let _initialized = false;
  let _syncing = false;
  let _rafPending = false;
  let _applyingHistory = false;
  let _syncingProject = false;
  let _lastKnownView = "threads";
  let _legacyDismissed = false;
  let _alertsPopoverOpen = false;
  let _guard = createIdempotentGuard();

  function safeEl(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function detectActiveView() {
    const flags = {};
    for (let i = 0; i < VIEW_SECTION_IDS.length; i++) {
      const spec = VIEW_SECTION_IDS[i];
      const sec = document.getElementById(spec.id);
      if (sec && sec.classList.contains("open")) {
        flags[spec.view] = true;
      }
    }
    return computeActiveH1View(flags);
  }

  function getActiveBeadShowId() {
    if (typeof window !== "undefined" && window.location && window.location.hash) {
      const parsed = parseWave2HashRoute(window.location.hash);
      if (parsed && parsed.beadId && String(parsed.beadId).trim()) {
        return String(parsed.beadId).trim();
      }
    }
    if (typeof document !== "undefined" && document) {
      const idChip = document.getElementById("beadShowIdChip");
      if (idChip) {
        const chipId = String(idChip.textContent || "").trim();
        if (chipId) return chipId;
      }
      const sec = document.getElementById("beadShowView");
      if (sec) {
        const dsId = String((sec.dataset && sec.dataset.beadId) || sec.getAttribute("data-bead-id") || "").trim();
        if (dsId) return dsId;
      }
    }
    return "";
  }

  function getActiveThreadId() {
    try {
      const b = window._wolfedenTeamDenBridge;
      if (b && typeof b.getActiveId === "function") {
        const id = String(b.getActiveId() || "").trim();
        if (id) return id;
      }
    } catch (_) {}
    const activeRow = document.querySelector(".session-item.active[data-id]");
    return activeRow ? String(activeRow.getAttribute("data-id") || "").trim() : "";
  }

  function getProjectsList() {
    const seen = Object.create(null);
    const out = [];
    function pushProj(id, name) {
      const pid = String(id || "").trim();
      if (!pid || pid === "all" || pid === ALL_PROJECTS_SENTINEL || seen[pid]) return;
      seen[pid] = true;
      out.push({ id: pid, name: String(name || pid) });
    }
    try {
      const b = window._wolfedenTeamDenBridge;
      if (b && typeof b.getProjects === "function") {
        const list = b.getProjects() || [];
        for (let i = 0; i < list.length; i++) {
          const p = list[i];
          if (p && p.id) pushProj(p.id, p.name || p.slug || p.id);
        }
      }
    } catch (_) {}
    if (!out.length) {
      const sel = document.getElementById("beadsProjectSelect");
      if (sel) {
        for (let i = 0; i < sel.options.length; i++) {
          const opt = sel.options[i];
          pushProj(opt.value, opt.textContent);
        }
      }
    }
    return out;
  }

  function getSessionsList() {
    try {
      const b = window._wolfedenTeamDenBridge;
      if (b && typeof b.getSessions === "function") {
        const list = b.getSessions() || [];
        if (list.length) return list;
      }
    } catch (_) {}
    const rows = document.querySelectorAll(".session-item[data-id]");
    const out = [];
    for (let i = 0; i < rows.length; i++) {
      const row = rows[i];
      const id = row.getAttribute("data-id") || "";
      if (!id) continue;
      const titleNode = row.querySelector(".session-title, .session-name");
      out.push({ id: id, title: titleNode ? titleNode.textContent.trim() : id });
    }
    return out;
  }

  function getRailActiveProjectId() {
    try {
      const b = window._wolfedenTeamDenBridge;
      if (b && typeof b.getActiveProjectId === "function") {
        return String(b.getActiveProjectId() || "").trim() || "all";
      }
    } catch (_) {}
    const activeTile = document.querySelector("#projectRail [data-rail-project].active");
    if (activeTile) return activeTile.getAttribute("data-rail-project") || "all";
    return "all";
  }

  function escAttr(val) {
    const s = String(val == null ? "" : val);
    return (typeof CSS !== "undefined" && CSS && typeof CSS.escape === "function")
      ? CSS.escape(s)
      : s.replace(/["\\]/g, "\\$&");
  }

  function activateProjectEverywhere(projectId) {
    if (_syncingProject) return;
    _syncingProject = true;
    try {
      const target = (!projectId || projectId === "all" || projectId === ALL_PROJECTS_SENTINEL)
        ? "all"
        : String(projectId);
      const railTarget = target === "all"
        ? document.getElementById("railAllProjectsBtn")
        : document.querySelector('#projectRail [data-rail-project="' + escAttr(target) + '"]');
      if (railTarget) {
        railTarget.click();
      }
      const sel = document.getElementById("beadsProjectSelect");
      if (sel) {
        const nextVal = target === "all" ? ALL_PROJECTS_SENTINEL : target;
        if (sel.value !== nextVal) {
          sel.value = nextVal;
          sel.dispatchEvent(new Event("change", { bubbles: true }));
        }
      }
    } finally {
      _syncingProject = false;
    }
  }

  /* --- 2a. Slim Status Strip + Expandable Alerts Popover ----------------- */

  function isElementVisiblyPopulated(el) {
    if (!el) return false;
    const text = (el.textContent || "").trim();
    if (!text) return false;
    if (el.id === "spendBanners") {
      return el.children.length > 0;
    }
    if (el.style && el.style.display === "none") return false;
    if (el.hidden) return false;
    return true;
  }

  function collectActiveAlertSources() {
    const sources = [];
    const specs = [
      { id: "spendBanners", kind: "Quota / Spend", severity: "critical" },
      { id: "projectFailoverBanner", kind: "Failover", severity: "critical" },
      { id: "stackProposalBanner", kind: "Model Stack", severity: "warn" },
      { id: "cockpitBdBanner", kind: "Beads CLI", severity: "warn" },
    ];
    for (let i = 0; i < specs.length; i++) {
      const sp = specs[i];
      const node = document.getElementById(sp.id);
      if (!isElementVisiblyPopulated(node)) continue;
      if (sp.id === "spendBanners") {
        const kids = node.children;
        for (let j = 0; j < kids.length; j++) {
          const kid = kids[j];
          if (!kid || !(kid.textContent || "").trim()) continue;
          if (kid.style && kid.style.display === "none") continue;
          sources.push({ el: kid, host: node, kind: sp.kind, severity: sp.severity });
        }
      } else {
        sources.push({ el: node, host: node, kind: sp.kind, severity: sp.severity });
      }
    }
    return sources;
  }

  function ensureAlertsUi() {
    const strip = document.getElementById("cockpitHealthStrip");
    if (!strip) return null;
    let pill = document.getElementById("w2AlertsPill");
    if (!pill) {
      pill = safeEl("button", "wp-w2-alerts-pill");
      pill.id = "w2AlertsPill";
      pill.type = "button";
      pill.setAttribute("aria-haspopup", "dialog");
      pill.setAttribute("aria-expanded", "false");
      pill.setAttribute("aria-controls", "w2AlertsPopover");
      pill.appendChild(safeEl("span", "wp-w2-alerts-dot"));
      const txt = safeEl("span", "wp-w2-alerts-text", "Alerts · 0");
      txt.id = "w2AlertsPillText";
      pill.appendChild(txt);
      pill.classList.add(COLLAPSE_CLS);

      const expandBtn = document.getElementById("cockpitExpandBtn");
      if (expandBtn && expandBtn.parentNode === strip) strip.insertBefore(pill, expandBtn);
      else strip.appendChild(pill);

      pill.addEventListener("click", function (ev) {
        ev.stopPropagation();
        toggleAlertsPopover(!_alertsPopoverOpen);
      });
    }

    let pop = document.getElementById("w2AlertsPopover");
    if (!pop) {
      pop = safeEl("div", "wp-w2-alerts-popover");
      pop.id = "w2AlertsPopover";
      pop.setAttribute("role", "dialog");
      pop.setAttribute("aria-label", "Active alerts");
      document.body.appendChild(pop);

      document.addEventListener("click", function (ev) {
        if (!_alertsPopoverOpen) return;
        const t = ev.target;
        if (pop.contains(t) || pill.contains(t)) return;
        toggleAlertsPopover(false);
      }, true);
      document.addEventListener("keydown", function (ev) {
        if (ev && ev.key === "Escape" && _alertsPopoverOpen) {
          toggleAlertsPopover(false);
          pill.focus();
        }
      });
    }
    return { pill: pill, pop: pop };
  }

  function positionAlertsPopover(pill, pop) {
    if (!pill || !pop) return;
    const r = pill.getBoundingClientRect();
    const vw = window.innerWidth || 1024;
    const width = Math.min(440, Math.max(260, vw - 16));
    const left = Math.max(8, Math.min(r.left, vw - width - 8));
    const top = Math.max(8, r.bottom + 6);
    pop.style.left = Math.round(left) + "px";
    pop.style.top = Math.round(top) + "px";
  }

  function toggleAlertsPopover(open) {
    const ui = ensureAlertsUi();
    if (!ui) return;
    _alertsPopoverOpen = Boolean(open);
    _guard.setClassIfNeeded(ui.pop, "is-open", _alertsPopoverOpen);
    _guard.setAttrIfNeeded(ui.pill, "aria-expanded", _alertsPopoverOpen ? "true" : "false");
    if (_alertsPopoverOpen) {
      positionAlertsPopover(ui.pill, ui.pop);
    }
  }

  function syncAlertsStrip() {
    const ui = ensureAlertsUi();
    if (!ui) return;
    const sources = collectActiveAlertSources();
    const hostIds = ["spendBanners", "projectFailoverBanner", "stackProposalBanner", "cockpitBdBanner"];
    const activeHosts = Object.create(null);
    let hasCritical = false;

    for (let i = 0; i < sources.length; i++) {
      activeHosts[sources[i].host.id] = true;
      if (sources[i].severity === "critical") hasCritical = true;
    }

    for (let i = 0; i < hostIds.length; i++) {
      const node = document.getElementById(hostIds[i]);
      if (!node) continue;
      _guard.setClassIfNeeded(node, COLLAPSE_CLS, Boolean(activeHosts[hostIds[i]]));
    }

    const txtNode = document.getElementById("w2AlertsPillText");
    if (!sources.length) {
      _guard.setClassIfNeeded(ui.pill, COLLAPSE_CLS, true);
      if (_alertsPopoverOpen) toggleAlertsPopover(false);
      return;
    }

    _guard.setClassIfNeeded(ui.pill, COLLAPSE_CLS, false);
    _guard.setClassIfNeeded(ui.pill, "is-critical", hasCritical);
    _guard.setClassIfNeeded(ui.pill, "is-warn", !hasCritical);
    _guard.setTextIfNeeded(txtNode, "Alerts · " + sources.length);

    const sig = sources.map(function (s) {
      return s.kind + ":" + (s.el.textContent || "").trim().slice(0, 80);
    }).join("||");
    if (ui.pop.getAttribute("data-w2-sig") === sig) return;
    _guard.setAttrIfNeeded(ui.pop, "data-w2-sig", sig);

    ui.pop.replaceChildren();
    const head = safeEl("div", "wp-w2-alerts-pop-head");
    head.appendChild(safeEl("span", "", "Active Alerts (" + sources.length + ")"));
    const closeBtn = safeEl("button", "wp-w2-alerts-item-btn", "Close");
    closeBtn.type = "button";
    closeBtn.addEventListener("click", function () { toggleAlertsPopover(false); });
    head.appendChild(closeBtn);
    ui.pop.appendChild(head);

    for (let i = 0; i < sources.length; i++) {
      const s = sources[i];
      const item = safeEl("div", "wp-w2-alerts-item" + (s.severity === "critical" ? " is-critical" : ""));
      const itemHead = safeEl("div", "wp-w2-alerts-item-head");
      itemHead.appendChild(safeEl("span", "wp-w2-alerts-item-kind", s.kind));
      item.appendChild(itemHead);

      const summaryText = (s.el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 260);
      item.appendChild(safeEl("div", "", summaryText));

      const origButtons = s.el.querySelectorAll("button");
      if (origButtons.length) {
        const actions = safeEl("div", "wp-w2-alerts-item-actions");
        for (let b = 0; b < origButtons.length && b < 3; b++) {
          const origBtn = origButtons[b];
          const label = (origBtn.textContent || origBtn.getAttribute("aria-label") || "Action").trim();
          const proxyBtn = safeEl("button", "wp-w2-alerts-item-btn", label);
          proxyBtn.type = "button";
          proxyBtn.addEventListener("click", function () {
            origBtn.click();
            scheduleSync();
          });
          actions.appendChild(proxyBtn);
        }
        item.appendChild(actions);
      }
      ui.pop.appendChild(item);
    }
  }

  /* --- 2b. View-scoped Chrome, Empty Lanes, Legacy Tasks Link -------------- */

  function syncChromeForView(view) {
    _guard.setAttrIfNeeded(document.documentElement, "data-w2-view", view);
    const vis = computeChromeVisibility(view, {
      laneCount: countRealLanes(),
      uiMode: document.documentElement.getAttribute("data-ui-mode") || "standard",
    });

    const ctxBar = document.getElementById("projectContextHeader");
    const packBar = document.getElementById("projectPackBar");
    if (ctxBar) _guard.setClassIfNeeded(ctxBar, COLLAPSE_CLS, !vis.showProjectContextBar);
    if (packBar) _guard.setClassIfNeeded(packBar, COLLAPSE_CLS, !vis.showProjectPackBar);

    const engBar = document.getElementById("cockpitEngineBar");
    if (engBar) _guard.setClassIfNeeded(engBar, COLLAPSE_CLS, !vis.showTasksGpuPreset);

    const zdTasks = document.getElementById("tasksZeroDropPill");
    if (zdTasks) _guard.setClassIfNeeded(zdTasks, COLLAPSE_CLS, !vis.showTasksZeroDropStrip);

    const stdBanner = document.getElementById("tasksUiModeToggle");
    if (stdBanner) _guard.setClassIfNeeded(stdBanner, COLLAPSE_CLS, !vis.showTasksStdModeBanner);

    const lanesBar = document.getElementById("beadsLanesBar");
    if (lanesBar) {
      const pills = lanesBar.querySelectorAll(".beads-lane-pill");
      const texts = [];
      for (let i = 0; i < pills.length; i++) texts.push(pills[i].textContent || "");
      const empty = hasEmptyLanesBar(countRealLanes(), texts);
      _guard.setClassIfNeeded(lanesBar, COLLAPSE_CLS, empty);
    }

    syncLegacyTasksInlineLink();
  }

  function countRealLanes() {
    const bar = document.getElementById("beadsLanesBar");
    if (!bar) return 0;
    const pills = bar.querySelectorAll(".beads-lane-pill");
    let customCount = 0;
    for (let i = 0; i < pills.length; i++) {
      const txt = (pills[i].textContent || "").trim();
      const id = (pills[i].getAttribute("data-lane-id") || "").trim();
      if (id === "__all__" || id === "all" || /^all\s*lanes/i.test(txt)) continue;
      customCount += 1;
    }
    return customCount;
  }

  function syncLegacyTasksInlineLink() {
    const banner = document.getElementById("legacyTasksBanner");
    const toolbar = document.getElementById("beadsToolbar");
    if (!banner || !toolbar) return;
    _guard.setClassIfNeeded(banner, "wp-w2-legacy-inline", true);

    const hasContent = Boolean((banner.textContent || "").trim()) && banner.style.display !== "none";
    let link = document.getElementById("w2LegacyTasksLink");
    if (!link) {
      link = safeEl("button", "wp-w2-legacy-link", "Legacy Tasks");
      link.id = "w2LegacyTasksLink";
      link.type = "button";
      link.setAttribute("aria-expanded", "false");
      link.setAttribute("aria-controls", "legacyTasksBanner");
      link.addEventListener("click", function () {
        _legacyDismissed = false;
        const willOpen = !banner.classList.contains("wp-w2-expanded");
        _guard.setClassIfNeeded(banner, "wp-w2-expanded", willOpen);
        _guard.setAttrIfNeeded(link, "aria-expanded", willOpen ? "true" : "false");
      });
      toolbar.appendChild(link);
    }

    if (!banner.querySelector(".wp-w2-legacy-dismiss") && hasContent) {
      const dismissBtn = safeEl("button", "wp-w2-legacy-dismiss", "Dismiss");
      dismissBtn.type = "button";
      dismissBtn.addEventListener("click", function () {
        _legacyDismissed = true;
        _guard.setClassIfNeeded(banner, "wp-w2-expanded", false);
        _guard.setAttrIfNeeded(link, "aria-expanded", "false");
      });
      const head = banner.querySelector(".legacy-banner-head") || banner;
      head.appendChild(dismissBtn);
    }

    const m = (banner.textContent || "").match(/legacy\s*tasks?\s*\((\d+)\)/i);
    const label = m ? ("Legacy Tasks (" + m[1] + ")") : "Legacy Tasks";
    _guard.setTextIfNeeded(link, label);
    _guard.setClassIfNeeded(link, COLLAPSE_CLS, !hasContent);
    if (!hasContent || _legacyDismissed) {
      _guard.setClassIfNeeded(banner, "wp-w2-expanded", false);
      _guard.setAttrIfNeeded(link, "aria-expanded", "false");
    }
  }

  /* --- 2c. Single Visible <h1> Per Active View ---------------------------- */

  function syncActiveH1(view) {
    const headings = document.querySelectorAll("h1");
    for (let i = 0; i < headings.length; i++) {
      const h1 = headings[i];
      const host = h1.closest("section[id]");
      const hostView = host ? viewForSectionId(host.id) : "threads";
      const isActive = hostView === view;
      _guard.setClassIfNeeded(h1, "wp-w2-inactive-h1", !isActive);
      _guard.setAttrIfNeeded(h1, "aria-hidden", isActive ? null : "true");
    }
  }

  function viewForSectionId(id) {
    for (let i = 0; i < VIEW_SECTION_IDS.length; i++) {
      if (VIEW_SECTION_IDS[i].id === id) return VIEW_SECTION_IDS[i].view;
    }
    return "threads";
  }

  /* --- 2d. Real Web-App Hash History Navigation --------------------------- */

  function pushCleanHashForView(view, opts) {
    if (_applyingHistory || typeof window === "undefined" || !window.history) return;
    const action = sanitizeHashOnViewChange(window.location.hash || "", view, opts);
    try {
      if (action.shouldReplace) {
        window.history.replaceState({ w2View: view }, "", action.nextHash);
      } else if (action.shouldPush) {
        window.history.pushState({ w2View: view }, "", action.nextHash);
      }
    } catch (_) {
      try {
        if (window.location.hash !== action.nextHash) window.location.hash = action.nextHash;
      } catch (__) {}
    }
  }

  function applyRouteFromHash() {
    const route = parseWave2HashRoute(window.location.hash || "");
    if (!route) return;
    _applyingHistory = true;
    try {
      const b = window._wolfedenTeamDenBridge;
      if (route.view === "bead-show" && route.beadId && window._openBeadShowPage) {
        const chip = typeof document !== "undefined" ? document.getElementById("beadShowIdChip") : null;
        const alreadyOpenForSame = detectActiveView() === "bead-show"
          && chip
          && String(chip.textContent || "").trim() === route.beadId;
        if (!alreadyOpenForSame) {
          window._openBeadShowPage(route.beadId, { skipHash: true });
        }
      } else if (b && typeof b.switchView === "function") {
        b.switchView(route.view, { outputId: route.outputId || "" });
        if (route.view === "threads" && route.threadId && typeof b.selectSession === "function") {
          b.selectSession(route.threadId);
        }
      }
      if (route.view === "schedules" && window.__hueLightsPanel && typeof window.__hueLightsPanel.setSubview === "function") {
        window.__hueLightsPanel.setSubview(route.subview === "lights" ? "lights" : "schedules", false);
      }
    } finally {
      _applyingHistory = false;
    }
  }

  function setupHashHistoryRouting() {
    window.addEventListener("popstate", applyRouteFromHash);
    window.addEventListener("hashchange", applyRouteFromHash);

    document.addEventListener("click", function (ev) {
      const t = ev.target;
      if (!t || !t.closest) return;
      const row = t.closest(".session-item[data-id]");
      if (row) {
        const tid = row.getAttribute("data-id") || "";
        if (tid) {
          setTimeout(function () {
            if (detectActiveView() === "threads") {
              pushCleanHashForView("threads", { threadId: tid });
            }
          }, 0);
        }
      }
    }, true);
  }

  /* --- 2e. Canonical Recovery Pill & Unified Search Scope ----------------- */

  function syncRecoveryPill() {
    const pill = document.getElementById("cockpitZeroDropPill");
    if (!pill) return;
    _guard.setClassIfNeeded(pill, "wp-w2-recovery-pill", true);
    const current = (pill.textContent || "").trim();
    // Avoid re-parsing if we already formatted to "Recovery · ..." and nothing changed.
    const rawAttr = pill.getAttribute("data-w2-raw") || current;
    const isAlreadyFormatted = /^Recovery\s*[·•]/i.test(current);
    const srcText = isAlreadyFormatted ? rawAttr : current;
    if (!isAlreadyFormatted) {
      _guard.setAttrIfNeeded(pill, "data-w2-raw", current);
    }
    const spec = formatRecoveryPill(srcText, {
      severity: pill.classList.contains("state-danger") ? "danger"
        : (pill.classList.contains("state-warn") ? "warn"
        : (pill.classList.contains("state-ok") ? "ok" : "unknown")),
    });
    _guard.setTextIfNeeded(pill, spec.label);
  }

  /* --- 2j. Unified Header Health Pill (wp-06a.96) ------------------------- */

  function readUnifiedPillInputs() {
    const badge = document.getElementById("cockpitHealthBadge");
    const zd = document.getElementById("cockpitZeroDropPill");
    const pulse = document.getElementById("pulsePillBtn");
    const badgeCls = badge ? String(badge.className || "") : "";
    const status = /critical/i.test(badgeCls) ? "critical"
      : /degraded/i.test(badgeCls) ? "degraded"
      : /attention/i.test(badgeCls) ? "attention"
      : "healthy";
    const pulseCls = pulse ? String(pulse.className || "") : "";
    const phase = /phase-wind_down/.test(pulseCls) ? "wind_down"
      : /phase-lock_drain/.test(pulseCls) ? "lock_drain"
      : "sprint";
    const zdCls = zd ? String(zd.className || "") : "";
    return {
      pack: {
        status: status,
        label: badge ? String(badge.textContent || "").trim() : "",
      },
      recovery: {
        text: zd ? String(zd.textContent || "").trim() : "",
        severity: /state-danger/.test(zdCls) ? "danger"
          : /state-warn/.test(zdCls) ? "warn"
          : /state-ok/.test(zdCls) ? "ok"
          : "unknown",
      },
      pulse: { phase: phase },
    };
  }

  function syncUnifiedHealthPill() {
    const pill = document.getElementById("tdHeaderHealthPill");
    if (!pill) return;
    const strip = document.getElementById("cockpitHealthStrip");
    const mainEl = (typeof document.querySelector === "function") ? document.querySelector("main.main") : null;
    // A chat-chrome hide collapses the expanded tray (class + aria stay in sync).
    if (strip && mainEl && mainEl.classList.contains("chat-chrome-hidden") && strip.classList.contains("is-health-expanded")) {
      strip.classList.remove("is-health-expanded");
      pill.setAttribute("aria-expanded", "false");
    }
    const inputs = readUnifiedPillInputs();
    const spec = computeUnifiedHealthPill(inputs.pack, inputs.recovery, inputs.pulse);
    _guard.setAttrIfNeeded(pill, "data-tone", spec.tone);
    _guard.setTextIfNeeded(document.getElementById("tdHeaderHealthLabel"), spec.label);
  }

  function setupUnifiedPillToggle() {
    const pill = document.getElementById("tdHeaderHealthPill");
    if (!pill || pill.getAttribute("data-w2-unified-wired") === "1") return;
    pill.setAttribute("data-w2-unified-wired", "1");
    pill.addEventListener("click", function () {
      const strip = document.getElementById("cockpitHealthStrip");
      if (!strip) return;
      const expanded = strip.classList.toggle("is-health-expanded");
      pill.setAttribute("aria-expanded", expanded ? "true" : "false");
      if (expanded) {
        const badge = document.getElementById("cockpitHealthBadge");
        if (badge && typeof badge.focus === "function") badge.focus();
      }
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") return;
      const strip = document.getElementById("cockpitHealthStrip");
      if (!strip || !strip.classList.contains("is-health-expanded")) return;
      strip.classList.remove("is-health-expanded");
      pill.setAttribute("aria-expanded", "false");
      pill.focus();
    });
  }

  function setupUnifiedSearchScope() {
    const searchInput = document.getElementById("searchInput");
    const recallBtn = document.getElementById("openRecallBtn");
    const cmdBtn = document.getElementById("openCmdPalette");
    if (!searchInput || !searchInput.parentNode) return;
    const row = searchInput.parentNode;

    if (recallBtn) _guard.setClassIfNeeded(recallBtn, COLLAPSE_CLS, true);
    if (cmdBtn) _guard.setClassIfNeeded(cmdBtn, COLLAPSE_CLS, true);

    if (document.getElementById("w2SearchScopeBar")) return;
    const stack = safeEl("div", "wp-w2-search-stack");
    const inputWrap = safeEl("div", "wp-w2-search-input-wrap");
    const kbd = safeEl("span", "wp-w2-search-kbd", "Ctrl+K");

    row.insertBefore(stack, searchInput);
    inputWrap.appendChild(searchInput);
    inputWrap.appendChild(kbd);
    stack.appendChild(inputWrap);

    const bar = safeEl("div", "wp-w2-search-scopes");
    bar.id = "w2SearchScopeBar";
    bar.setAttribute("role", "group");
    bar.setAttribute("aria-label", "Search scope");

    const scopes = [
      { id: "threads", label: "Threads" },
      { id: "recall", label: "Past Recall" },
      { id: "commands", label: "Commands" },
    ];
    for (let i = 0; i < scopes.length; i++) {
      const sc = scopes[i];
      const btn = safeEl("button", "wp-w2-scope-btn" + (sc.id === "threads" ? " is-active" : ""), sc.label);
      btn.type = "button";
      btn.setAttribute("data-w2-search-scope", sc.id);
      btn.setAttribute("aria-pressed", sc.id === "threads" ? "true" : "false");
      btn.addEventListener("click", function () {
        if (sc.id === "recall" && recallBtn) {
          recallBtn.click();
          return;
        }
        if (sc.id === "commands" && cmdBtn) {
          cmdBtn.click();
          return;
        }
        searchInput.focus();
      });
      bar.appendChild(btn);
    }
    stack.appendChild(bar);
  }

  /* --- 2f. Plain-English Progressive Disclosure --------------------------- */

  function applyJargonDisclosures() {
    const selectors = [
      "#projectPackBar .pack-budget-pct",
      "#projectPackBar span",
      "#cockpitHealthStrip .cockpit-counters",
      "#performanceView .perf-kpi-sub",
      "#tasksView .fleet-strip-metrics span",
      "#huePanelRoot .hue-policy-row span",
    ];
    const nodes = document.querySelectorAll(selectors.join(","));
    for (let i = 0; i < nodes.length; i++) {
      const el = nodes[i];
      if (!el || el.children.length > 0 || el.getAttribute("data-w2-plain") === "1") continue;
      const raw = (el.textContent || "").trim();
      if (!raw) continue;
      const res = translateJargon(raw);
      if (!res.translated) continue;
      el.setAttribute("data-w2-plain", "1");
      el.setAttribute("data-w2-technical", res.technical);
      el.textContent = res.label + " ";
      const details = safeEl("details", "wp-w2-tech-details");
      details.appendChild(safeEl("summary", "", "Technical details"));
      details.appendChild(safeEl("code", "", res.technical));
      el.appendChild(details);
    }
  }

  /* --- 2g. Project Scoping Sync & Empty-State Pickers --------------------- */

  function setupProjectScopingSync() {
    const rail = document.getElementById("projectRail");
    const sel = document.getElementById("beadsProjectSelect");
    if (rail && !rail.dataset.w2ProjectSynced) {
      rail.dataset.w2ProjectSynced = "1";
      rail.addEventListener("click", function (ev) {
        if (_syncingProject) return;
        const tile = ev.target && ev.target.closest ? ev.target.closest("[data-rail-project], #railAllProjectsBtn") : null;
        if (!tile) return;
        setTimeout(function () {
          const rid = tile.id === "railAllProjectsBtn" ? "all" : (tile.getAttribute("data-rail-project") || "all");
          const synced = resolveSyncedProjectId(rid, sel ? sel.value : ALL_PROJECTS_SENTINEL);
          if (sel && sel.value !== synced) {
            _syncingProject = true;
            try {
              sel.value = synced;
              sel.dispatchEvent(new Event("change", { bubbles: true }));
            } finally {
              _syncingProject = false;
            }
          }
          _guard.setAttrIfNeeded(document.documentElement, "data-w2-scoped-project", synced);
        }, 0);
      });
    }

    if (sel && !sel.dataset.w2ProjectSynced) {
      sel.dataset.w2ProjectSynced = "1";
      sel.addEventListener("change", function () {
        const val = sel.value || ALL_PROJECTS_SENTINEL;
        _guard.setAttrIfNeeded(document.documentElement, "data-w2-scoped-project", val);
        if (_syncingProject) return;
        const railCurrent = getRailActiveProjectId();
        const wantedRail = val === ALL_PROJECTS_SENTINEL ? "all" : val;
        if (railCurrent !== wantedRail) {
          _syncingProject = true;
          try {
            const tile = wantedRail === "all"
              ? document.getElementById("railAllProjectsBtn")
              : document.querySelector('#projectRail [data-rail-project="' + escAttr(wantedRail) + '"]');
            if (tile) tile.click();
          } finally {
            _syncingProject = false;
          }
        }
      });
    }
  }

  function populateProjectSelect(selectEl, currentVal, placeholder) {
    const projects = getProjectsList();
    const sig = placeholder + "|" + projects.map(function (p) { return p.id + ":" + p.name; }).join("|");
    if (selectEl.getAttribute("data-w2-sig") !== sig) {
      selectEl.replaceChildren();
      const first = safeEl("option", "", placeholder);
      first.value = "";
      selectEl.appendChild(first);
      for (let i = 0; i < projects.length; i++) {
        const opt = safeEl("option", "", projects[i].name);
        opt.value = projects[i].id;
        selectEl.appendChild(opt);
      }
      selectEl.setAttribute("data-w2-sig", sig);
    }
    const want = (!currentVal || currentVal === "all" || currentVal === ALL_PROJECTS_SENTINEL) ? "" : currentVal;
    if (selectEl.value !== want) selectEl.value = want;
  }

  function syncEmptyStatePickers() {
    // 1. Comms Tree empty state inline project picker
    const commsState = document.getElementById("commsTreeState");
    if (commsState) {
      const needsPicker = /select a project/i.test(commsState.textContent || "");
      let wrap = document.getElementById("w2CommsPickerWrap");
      if (needsPicker) {
        if (!wrap) {
          wrap = safeEl("div", "wp-w2-empty-picker-wrap");
          wrap.id = "w2CommsPickerWrap";
          wrap.appendChild(safeEl("label", "wp-w2-empty-picker-label", "Project:"));
          const sel = safeEl("select", "wp-w2-empty-picker");
          sel.id = "w2CommsProjectPicker";
          sel.setAttribute("aria-label", "Select project for Comms Tree");
          sel.addEventListener("change", function () {
            if (sel.value) activateProjectEverywhere(sel.value);
          });
          wrap.appendChild(sel);
          commsState.appendChild(wrap);
        }
        const sel = document.getElementById("w2CommsProjectPicker");
        if (sel) populateProjectSelect(sel, getRailActiveProjectId(), "Choose a project…");
      } else if (wrap && wrap.parentNode) {
        wrap.parentNode.removeChild(wrap);
      }
    }

    // 2. Global Alpha Bridge / Project Controls Drawer header project switcher
    const drawer = document.getElementById("projectDrawer");
    const tabs = document.getElementById("projDrawerTabs");
    if (drawer && tabs) {
      let bar = document.getElementById("w2BridgeProjectBar");
      if (!bar) {
        bar = safeEl("div", "wp-w2-drawer-proj-bar");
        bar.id = "w2BridgeProjectBar";
        bar.appendChild(safeEl("label", "wp-w2-empty-picker-label", "Project scope:"));
        const sel = safeEl("select", "wp-w2-empty-picker");
        sel.id = "w2BridgeProjectPicker";
        sel.setAttribute("aria-label", "Switch project in Bridge drawer");
        sel.addEventListener("change", function () {
          activateProjectEverywhere(sel.value || "all");
        });
        bar.appendChild(sel);
        tabs.parentNode.insertBefore(bar, tabs.nextSibling);
      }
      const sel = document.getElementById("w2BridgeProjectPicker");
      if (sel) populateProjectSelect(sel, getRailActiveProjectId(), "All Projects");
    }

    // 3. Right-hand Workspace Panel -> Side tab quick thread picker
    const sideContainer = document.getElementById("sideThreadContainer");
    if (sideContainer) {
      const text = (sideContainer.textContent || "").trim();
      const needsThread = !text || /no thread open in side view/i.test(text);
      let wrap = document.getElementById("w2SidePickerWrap");
      if (needsThread) {
        if (!wrap) {
          wrap = safeEl("div", "wp-w2-empty-picker-wrap");
          wrap.id = "w2SidePickerWrap";
          wrap.appendChild(safeEl("label", "wp-w2-empty-picker-label", "Open thread:"));
          const sel = safeEl("select", "wp-w2-empty-picker");
          sel.id = "w2SideThreadPicker";
          sel.setAttribute("aria-label", "Choose a thread to open");
          sel.addEventListener("change", function () {
            const tid = sel.value;
            if (!tid) return;
            const b = window._wolfedenTeamDenBridge;
            if (b && typeof b.selectSession === "function") {
              b.selectSession(tid);
              return;
            }
            const row = document.querySelector('.session-item[data-id="' + escAttr(tid) + '"]');
            if (row) row.click();
          });
          wrap.appendChild(sel);
          sideContainer.appendChild(wrap);
        }
        const sel = document.getElementById("w2SideThreadPicker");
        if (sel) {
          const sessions = getSessionsList();
          const sig = sessions.map(function (s) { return (s.id || "") + ":" + (s.title || s.name || ""); }).join("|");
          if (sel.getAttribute("data-w2-sig") !== sig) {
            sel.replaceChildren();
            const first = safeEl("option", "", sessions.length ? "Select a thread…" : "No threads available");
            first.value = "";
            sel.appendChild(first);
            for (let i = 0; i < sessions.length && i < 40; i++) {
              const s = sessions[i];
              if (!s || !s.id) continue;
              const opt = safeEl("option", "", String(s.title || s.name || s.id).slice(0, 60));
              opt.value = String(s.id);
              sel.appendChild(opt);
            }
            sel.setAttribute("data-w2-sig", sig);
          }
        }
      } else if (wrap && wrap.parentNode) {
        wrap.parentNode.removeChild(wrap);
      }
    }
  }

  /* --- 2h. Changes Tab Loading State & 99+ Capped Badge ------------------- */

  function syncChangesTabState() {
    const badge = document.getElementById("drawerChangesBadge");
    if (badge) {
      const curText = (badge.textContent || "").trim();
      const raw = (curText && curText !== "99+" && /^\d+$/.test(curText))
        ? curText
        : (badge.getAttribute("data-w2-raw-count") || curText).trim();
      if (/^\d+$/.test(raw)) {
        const spec = formatChangesBadge(parseInt(raw, 10));
        _guard.setAttrIfNeeded(badge, "data-w2-raw-count", raw);
        _guard.setTextIfNeeded(badge, spec.text);
        _guard.setAttrIfNeeded(badge, "title", spec.title);
      }
    }

    const body = document.getElementById("drawerChangesBody");
    if (body) {
      const hasSession = Boolean(getActiveThreadId());
      const rawTxt = (body.textContent || "").trim();
      if (hasSession && /^select a session to inspect uncommitted git changes/i.test(rawTxt)) {
        const loader = safeEl("div", "wp-w2-changes-loading");
        loader.setAttribute("role", "status");
        loader.appendChild(safeEl("span", "wp-w2-changes-spinner"));
        loader.appendChild(safeEl("span", "", "Loading uncommitted changes…"));
        body.replaceChildren(loader);
      }
    }
  }

  /* --- 2i. Coalesced, Re-entrancy-Guarded Sync Loop ----------------------- */

  function runSyncPass() {
    if (_syncing) return;
    _syncing = true;
    try {
      const activeView = detectActiveView();
      if (activeView !== _lastKnownView) {
        const prev = _lastKnownView;
        _lastKnownView = activeView;
        if (activeView === "bead-show") {
          const beadId = getActiveBeadShowId();
          if (beadId) {
            pushCleanHashForView("bead-show", { beadId: beadId });
          }
        } else if (prev === "schedules" || activeView !== "threads") {
          pushCleanHashForView(activeView, {});
        } else {
          pushCleanHashForView("threads", { threadId: getActiveThreadId() });
        }
      }
      syncChromeForView(activeView);
      syncActiveH1(activeView);
      syncAlertsStrip();
      syncRecoveryPill();
      syncUnifiedHealthPill();
      applyJargonDisclosures();
      syncEmptyStatePickers();
      syncChangesTabState();
    } finally {
      _syncing = false;
    }
  }

  function scheduleSync() {
    if (_rafPending || _syncing) return;
    _rafPending = true;
    const exec = function () {
      _rafPending = false;
      runSyncPass();
    };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(exec);
    else setTimeout(exec, 16);
  }

  function setupGuardedObservers() {
    if (typeof MutationObserver !== "function") return;
    const obs = new MutationObserver(function () {
      if (_syncing) return;
      scheduleSync();
    });

    // 1. View section open/close transitions (explicit attributeFilter)
    for (let i = 0; i < VIEW_SECTION_IDS.length; i++) {
      const sec = document.getElementById(VIEW_SECTION_IDS[i].id);
      if (sec) obs.observe(sec, { attributes: true, attributeFilter: ["class"] });
    }

    // 2. UI Mode changes on <html>
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-ui-mode"] });

    // 3. Alert banners & Recovery pill (narrow childList / attributeFilter)
    const alertIds = ["spendBanners", "projectFailoverBanner", "stackProposalBanner", "cockpitBdBanner"];
    for (let i = 0; i < alertIds.length; i++) {
      const node = document.getElementById(alertIds[i]);
      if (node) {
        obs.observe(node, {
          childList: true,
          attributes: true,
          attributeFilter: ["style", "hidden"],
        });
      }
    }

    const zdPill = document.getElementById("cockpitZeroDropPill");
    if (zdPill) {
      obs.observe(zdPill, {
        childList: true,
        characterData: true,
        attributes: true,
        attributeFilter: ["class"],
      });
    }

    // wp-06a.96: live inputs of the unified header pill, plus the chat-chrome
    // class on <main> so a chrome hide collapses the expanded health tray.
    const healthBadge = document.getElementById("cockpitHealthBadge");
    if (healthBadge) {
      obs.observe(healthBadge, { childList: true, characterData: true, attributes: true, attributeFilter: ["class"] });
    }
    const pulsePill = document.getElementById("pulsePillBtn");
    if (pulsePill) {
      obs.observe(pulsePill, { attributes: true, attributeFilter: ["class"] });
    }
    const mainPaneEl = (typeof document.querySelector === "function") ? document.querySelector("main.main") : null;
    if (mainPaneEl) {
      obs.observe(mainPaneEl, { attributes: true, attributeFilter: ["class"] });
    }

    // 4. Lanes bar, legacy tasks banner, Comms Tree state, Changes badge/body
    const lanesBar = document.getElementById("beadsLanesBar");
    if (lanesBar) obs.observe(lanesBar, { childList: true });

    const legacyBanner = document.getElementById("legacyTasksBanner");
    if (legacyBanner) {
      obs.observe(legacyBanner, { childList: true, attributes: true, attributeFilter: ["style"] });
    }

    const commsState = document.getElementById("commsTreeState");
    if (commsState) obs.observe(commsState, { childList: true, attributes: true, attributeFilter: ["hidden"] });

    const changesBadge = document.getElementById("drawerChangesBadge");
    if (changesBadge) obs.observe(changesBadge, { childList: true, characterData: true });

    const changesBody = document.getElementById("drawerChangesBody");
    if (changesBody) obs.observe(changesBody, { childList: true });

    const sideContainer = document.getElementById("sideThreadContainer");
    if (sideContainer) obs.observe(sideContainer, { childList: true });
  }

  function init() {
    if (_initialized || typeof document === "undefined" || !document) return;
    _initialized = true;
    setupUnifiedSearchScope();
    setupProjectScopingSync();
    setupHashHistoryRouting();
    setupUnifiedPillToggle();
    if (typeof window !== "undefined" && window.location && window.location.hash) {
      applyRouteFromHash();
      _lastKnownView = detectActiveView();
    }
    runSyncPass();
    setupGuardedObservers();
  }

  if (typeof document !== "undefined" && document) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }

  return {
    ALL_PROJECTS_SENTINEL: ALL_PROJECTS_SENTINEL,
    COLLAPSE_CLS: COLLAPSE_CLS,
    computeChromeVisibility: computeChromeVisibility,
    buildHashRoute: buildHashRoute,
    parseWave2HashRoute: parseWave2HashRoute,
    isLightsHash: isLightsHash,
    sanitizeHashOnViewChange: sanitizeHashOnViewChange,
    computeActiveH1View: computeActiveH1View,
    formatRecoveryPill: formatRecoveryPill,
    computeUnifiedHealthPill: computeUnifiedHealthPill,
    formatOverBudgetLabel: formatOverBudgetLabel,
    translateJargon: translateJargon,
    resolveSyncedProjectId: resolveSyncedProjectId,
    formatChangesBadge: formatChangesBadge,
    hasEmptyLanesBar: hasEmptyLanesBar,
    createIdempotentGuard: createIdempotentGuard,
    runSyncPass: runSyncPass,
    scheduleSync: scheduleSync,
    pushCleanHashForView: pushCleanHashForView,
    getGuardStats: function () { return _guard.stats(); },
    init: init,
  };
});
