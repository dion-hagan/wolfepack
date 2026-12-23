/* Zero-Drop Health KPI Pills & Drop Recovery Audit Drawer (wp-ynv.3)
 *
 * Syncs #cockpitZeroDropPill and #tasksZeroDropPill from /api/cockpit/health
 * and /api/task-recovery/status, and drives #taskRecoveryDrawer (KPI summary,
 * per-shift attribution, recent drops, single-flight Dry-Run / Live scans, and
 * watchdog config updates via PATCH /api/task-recovery/config).
 *
 * wp-06a.18: per-row Dismiss / Resolve buttons and the Bulk Dismiss #den
 * action call the wp-4y0.25 closure endpoints (POST
 * /api/task-recovery/drops/<id>/dismiss|resolve and /drops/bulk-dismiss), and
 * the KPI pill/tooltip surfaces the split project_open_drops vs
 * den_pending_cards counts.
 *
 * Zero external dependencies. Timestamps render strictly in browser-local TZ
 * via Intl.DateTimeFormat(..., { timeZoneName: "short" }).
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeTaskRecoveryUI = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const STATUS_ENDPOINT = "/api/task-recovery/status";
  const SCAN_ENDPOINT = "/api/task-recovery/scan";
  const CONFIG_ENDPOINT = "/api/task-recovery/config";
  // wp-4y0.25 manual closure endpoints (per-row + bulk), wired by wp-06a.18.
  const DROPS_BASE = "/api/task-recovery/drops";
  const BULK_DEN_ENDPOINT = DROPS_BASE + "/bulk-dismiss";
  // Mirrors task_recovery.DEN_PROJECT_IDS: #den rows carry no real project.
  const DEN_PROJECT_IDS = ["", "den"];
  // Statuses that may still be closed manually; terminal rows get no buttons.
  const ACTIONABLE_DROP_STATUSES = ["open", "recovering"];
  const DROP_ACTION_REASON = {
    dismiss: "Dismissed from the Drop Recovery Audit drawer",
    resolve: "Resolved from the Drop Recovery Audit drawer",
  };
  const DEN_BULK_REASON = "Bulk-dismissed open #den drops from the Drop Recovery Audit drawer";

  const SEV_OK = "ok";
  const SEV_WARN = "warn";
  const SEV_DANGER = "danger";
  const SEV_UNKNOWN = "unknown";

  const INTERVAL_OPTIONS = [5, 15, 30, 60];

  const CAUSE_LABELS = {
    bridge_unfiled: "Bridge Unfiled",
    shift_rotation: "Shift Rotation",
    unclicked_decision_card: "Unclicked Decision Card",
    unbeaded_commitment: "Unbeaded Commitment",
  };

  function escHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toNum(val, fallback) {
    if (typeof val === "number" && Number.isFinite(val)) return val;
    if (typeof val === "string" && val.trim() !== "") {
      const parsed = Number(val);
      if (Number.isFinite(parsed)) return parsed;
    }
    return fallback;
  }

  function toCount(val, fallback) {
    return Math.max(0, Math.round(toNum(val, fallback)));
  }

  // wp-06a.18: optional count — null when the payload predates the split KPI
  // keys, so the pill can tell "unknown" apart from a real 0.
  function optCount(val) {
    if (val === undefined || val === null || val === "") return null;
    return toCount(val, 0);
  }

  function fmtNum(val) {
    const n = toNum(val, 0);
    return String(Math.round(n * 10) / 10);
  }

  function formatTimestamp(raw) {
    if (raw == null || raw === "") return "";
    const dt = new Date(raw);
    if (Number.isNaN(dt.getTime())) return String(raw);
    try {
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
        timeZoneName: "short",
      }).format(dt);
    } catch (_) {
      return dt.toLocaleString();
    }
  }

  function formatCauseLabel(raw) {
    const key = String(raw || "unknown").trim().toLowerCase();
    if (CAUSE_LABELS[key]) return CAUSE_LABELS[key];
    return key
      .replace(/[_-]+/g, " ")
      .replace(/\b[a-z]/g, function (c) { return c.toUpperCase(); });
  }

  // Idempotent KPI normalizer: accepts /api/cockpit/health task_recovery block,
  // full /api/task-recovery/status payload, OR an already-normalized KPI object.
  function normalizeKpis(src) {
    const s = (src && typeof src === "object") ? src : {};
    const sum = (s.summary && typeof s.summary === "object") ? s.summary : {};
    const cfg = (s.config && typeof s.config === "object") ? s.config : {};
    const pick = function (snake, camel) {
      if (s[snake] !== undefined && s[snake] !== null) return s[snake];
      if (camel && s[camel] !== undefined && s[camel] !== null) return s[camel];
      if (sum[snake] !== undefined && sum[snake] !== null) return sum[snake];
      return undefined;
    };
    let enabledRaw;
    if (s.enabled !== undefined) enabledRaw = s.enabled;
    else if (cfg.enabled !== undefined) enabledRaw = cfg.enabled;

    let intervalRaw;
    if (cfg.interval_minutes !== undefined) intervalRaw = cfg.interval_minutes;
    else intervalRaw = pick("interval_minutes", "intervalMinutes");

    let autoFileRaw;
    if (cfg.auto_file_beads !== undefined) autoFileRaw = cfg.auto_file_beads;
    else autoFileRaw = pick("auto_file_beads", "autoFileBeads");

    let resurfaceRaw;
    if (cfg.resurface_cards !== undefined) resurfaceRaw = cfg.resurface_cards;
    else resurfaceRaw = pick("resurface_cards", "resurfaceCards");

    let dryRunRaw;
    if (cfg.dry_run_default !== undefined) dryRunRaw = cfg.dry_run_default;
    else dryRunRaw = pick("dry_run_default", "dryRunDefault");

    const lastScan = pick("last_scan_at", "lastScanAt");

    return {
      dropped24h: toCount(pick("dropped_24h", "dropped24h"), 0),
      droppedTotal: toCount(pick("dropped_total", "droppedTotal"), 0),
      recoveredTotal: toCount(pick("recovered_total", "recoveredTotal"), 0),
      recoveredAuto: toCount(pick("recovered_auto", "recoveredAuto"), 0),
      recovering: toCount(pick("recovering_count", "recovering"), 0),
      unrecovered: toCount(pick("unrecovered", "unrecovered"), 0),
      atRisk: toCount(pick("active_at_risk_count", "atRisk"), 0),
      orphaned: toCount(pick("orphaned_cards_count", "orphaned"), 0),
      // wp-4y0.25 KPI separation (wp-06a.18): real project drops vs #den queue.
      projectOpenDrops: optCount(pick("project_open_drops_count", "projectOpenDrops")),
      denPendingCards: optCount(pick("den_pending_cards_count", "denPendingCards")),
      meanRecoveryMin: toNum(pick("mean_recovery_min", "meanRecoveryMin"), 0),
      rate: toNum(pick("recovery_rate_pct", "rate"), 100),
      streak: toNum(pick("zero_drop_streak_hours", "streak"), 0),
      enabled: enabledRaw === undefined ? true : Boolean(enabledRaw),
      lastScanAt: typeof lastScan === "string" ? lastScan : "",
      intervalMinutes: toNum(intervalRaw, 15),
      autoFileBeads: autoFileRaw === undefined ? true : Boolean(autoFileRaw),
      resurfaceCards: resurfaceRaw === undefined ? true : Boolean(resurfaceRaw),
      dryRunDefault: dryRunRaw === undefined ? false : Boolean(dryRunRaw),
    };
  }

  function computeSeverity(k) {
    const kk = normalizeKpis(k);
    if (kk.atRisk > 0 || kk.unrecovered > 0 || kk.rate < 80) return SEV_DANGER;
    if (kk.dropped24h > 0 || kk.enabled === false || kk.rate < 100) return SEV_WARN;
    return SEV_OK;
  }

  function computeHasAlert(k) {
    const kk = normalizeKpis(k);
    return kk.dropped24h > 0 || kk.atRisk > 0 || kk.unrecovered > 0;
  }

  function buildTasksMetricsText(k) {
    const kk = normalizeKpis(k);
    let text = kk.dropped24h + " drops/24h · " + fmtNum(kk.rate) + "% rec · "
      + fmtNum(kk.streak) + "h streak · " + kk.atRisk + " at risk";
    // wp-06a.18: the Tasks metrics line always spells out both queues when the
    // payload carries the split counts (0 confirms the queue is clean).
    if (kk.projectOpenDrops !== null || kk.denPendingCards !== null) {
      text += " · " + (kk.projectOpenDrops === null ? 0 : kk.projectOpenDrops) + " proj open"
        + " · " + (kk.denPendingCards === null ? 0 : kk.denPendingCards) + " #den cards";
    }
    return text;
  }

  // wp-06a.18: compact "N proj open · M #den" segment for the cockpit pill.
  function buildOpenSplitSegment(kk) {
    const proj = kk.projectOpenDrops === null ? 0 : kk.projectOpenDrops;
    const den = kk.denPendingCards === null ? 0 : kk.denPendingCards;
    if (kk.projectOpenDrops === null && kk.denPendingCards === null) return "";
    if (!proj && !den) return "";
    return proj + " proj open · " + den + " #den";
  }

  function buildCockpitPillText(k) {
    const kk = normalizeKpis(k);
    if (kk.dropped24h === 0 && kk.atRisk === 0 && kk.unrecovered === 0 && kk.rate >= 100) {
      return "Zero-Drop: 0/24h · 100%";
    }
    let text = "Zero-Drop: " + kk.dropped24h + "/24h · " + fmtNum(kk.rate) + "% · " + kk.atRisk + " risk";
    const split = buildOpenSplitSegment(kk);
    if (split) text += " · " + split;
    return text;
  }

  function buildPillTooltip(k) {
    const kk = normalizeKpis(k);
    const lines = [
      "Zero-Drop Health (Task Recovery Watchdog)",
      "Dropped (24h): " + kk.dropped24h,
      "Recovery rate: " + fmtNum(kk.rate) + "%",
      "Zero-drop streak: " + fmtNum(kk.streak) + "h",
      "At risk now: " + kk.atRisk + (kk.unrecovered !== kk.atRisk ? " (" + kk.unrecovered + " unrecovered)" : ""),
    ];
    // wp-06a.18: explicit, accessible labels for the two separated queues.
    if (kk.projectOpenDrops !== null) lines.push("Project open drops: " + kk.projectOpenDrops);
    if (kk.denPendingCards !== null) lines.push("#den pending cards: " + kk.denPendingCards);
    lines.push("Watchdog: " + (kk.enabled ? "enabled" : "disabled"));
    if (kk.lastScanAt) {
      const stamp = formatTimestamp(kk.lastScanAt);
      if (stamp) lines.push("Last scan: " + stamp);
    }
    lines.push("Click to open the Drop Recovery Audit drawer.");
    return lines.join("\n");
  }

  function normalizeDropRow(row) {
    const r = (row && typeof row === "object") ? row : {};
    // Mirrors task_recovery._row_is_den: #den rows carry no real project id.
    const projectId = String(r.project_id || "").trim();
    return {
      id: String(r.id || r.drop_id || ""),
      cause: String(r.drop_cause || r.cause || "unknown"),
      summary: String(r.summary || r.title || "(untitled)"),
      status: String(r.status || "open").trim().toLowerCase() || "open",
      beadId: String(r.recovered_bead_id || r.bead_id || ""),
      projectSlug: String(r.project_slug || r.project_id || ""),
      isDen: DEN_PROJECT_IDS.indexOf(projectId) !== -1,
      shift: (r.source_shift === undefined || r.source_shift === null || r.source_shift === "")
        ? "" : String(r.source_shift),
      recoveryMode: String(r.recovery_mode || ""),
      originAt: typeof r.origin_at === "string" ? r.origin_at : "",
      detectedAt: typeof r.detected_at === "string" ? r.detected_at : "",
      recoveredAt: typeof r.recovered_at === "string" ? r.recovered_at : "",
    };
  }

  function normalizeShiftBuckets(list) {
    const src = Array.isArray(list) ? list : [];
    const out = [];
    for (const item of src) {
      const b = (item && typeof item === "object") ? item : {};
      const threadIds = Array.isArray(b.thread_ids) ? b.thread_ids.map(String) : [];
      out.push({
        shift: (b.shift === undefined || b.shift === null || b.shift === "") ? null : toCount(b.shift, 0),
        dropped: toCount(b.dropped, 0),
        recovered: toCount(b.recovered, 0),
        autoRecovered: toCount(b.auto_recovered, 0),
        unrecovered: toCount(b.unrecovered, 0),
        threadIds: threadIds,
        threadCount: threadIds.length || toCount(b.thread_count, 0),
      });
    }
    return out;
  }

  function buildScanDigest(res) {
    const r = (res && typeof res === "object") ? res : {};
    if (typeof r.summary_text === "string" && r.summary_text.trim()) return r.summary_text.trim();
    const counts = (r.counts && typeof r.counts === "object") ? r.counts : {};
    const countOf = function (key) {
      if (Array.isArray(r[key])) return r[key].length;
      return toCount(counts[key], 0);
    };
    const newly = countOf("newly_detected");
    const reconciled = countOf("reconciled");
    const autoFiled = countOf("auto_filed");
    const resurfaced = countOf("resurfaced_cards");
    const tokens = toCount(r.llm_tokens_used, 0);
    const head = r.dry_run ? "Dry-run scan" : "Live scan";
    const body = r.clean
      ? "clean — nothing to recover"
      : newly + " new · " + reconciled + " reconciled · " + autoFiled + " auto-filed · "
        + resurfaced + " cards resurfaced";
    return head + " · " + body + " · " + tokens + " LLM tokens";
  }

  // --------------------------------------------------------------------------
  // Browser controller
  // --------------------------------------------------------------------------

  const ctl = {
    ready: false,
    initDone: false,
    elsCached: false,
    els: {},
    opener: null,
    statusData: null,
    statusSeq: 0,
    projectId: "",
    projectSlug: "",
    scanInFlight: false,
    configInFlight: false,
    actionInFlight: false,
    escapeHandler: null,
  };

  const EL_IDS = [
    "cockpitZeroDropPill", "tasksZeroDropPill", "tasksZeroDropMetrics",
    "taskRecoveryDrawer", "trDrawerCloseBtn", "trDrawerHealthBadge", "trDrawerError",
    "trKpiGrid", "trDrawerMetaLine",
    "trDryRunScanBtn", "trLiveScanBtn", "trRefreshBtn", "trScanResultBanner",
    "trConfigForm", "trCfgEnabled", "trCfgInterval", "trCfgAutoFile", "trCfgResurface",
    "trSaveConfigBtn", "trConfigStatus",
    "trShiftAttribution", "trRecentDropsList",
    // wp-06a.18: drop closure controls (per-row actions + bulk #den dismiss).
    "trActionStatus", "trBulkDenDismissBtn",
  ];

  function byId(id) {
    return (typeof document !== "undefined" && document.getElementById)
      ? document.getElementById(id) : null;
  }

  function cacheEls() {
    const out = {};
    for (const id of EL_IDS) out[id] = byId(id);
    ctl.els = out;
    ctl.elsCached = true;
    return out;
  }

  function els() {
    return ctl.elsCached ? ctl.els : cacheEls();
  }

  function domReady() {
    return typeof document !== "undefined";
  }

  function applyPillState(pill, severity, hasAlert) {
    if (!pill || !pill.classList) return;
    pill.classList.remove("state-ok", "state-warn", "state-danger", "state-unknown");
    pill.classList.add("state-" + severity);
    if (pill.id === "cockpitZeroDropPill") {
      if (hasAlert) pill.classList.add("has-alert");
      else pill.classList.remove("has-alert");
    }
  }

  function renderPillsUnknown(reason) {
    const e = els();
    const detail = reason ? " (" + String(reason) + ")" : "";
    const tip = "Zero-Drop Health: status unavailable" + detail + " — click to retry.";
    if (e.cockpitZeroDropPill) {
      e.cockpitZeroDropPill.textContent = "Zero-Drop: \u2014";
      applyPillState(e.cockpitZeroDropPill, SEV_UNKNOWN, false);
      e.cockpitZeroDropPill.title = tip;
      e.cockpitZeroDropPill.setAttribute("aria-label", tip);
    }
    if (e.tasksZeroDropMetrics) {
      e.tasksZeroDropMetrics.textContent = "Status unavailable";
    }
    if (e.tasksZeroDropPill) {
      applyPillState(e.tasksZeroDropPill, SEV_UNKNOWN, false);
      e.tasksZeroDropPill.title = tip;
      e.tasksZeroDropPill.setAttribute("aria-label", tip);
    }
    if (e.trDrawerHealthBadge) {
      e.trDrawerHealthBadge.className = "tr-health-badge state-unknown";
      e.trDrawerHealthBadge.textContent = "Status Unavailable";
    }
  }

  function renderPills(k) {
    const e = els();
    const kpis = normalizeKpis(k);
    const sev = computeSeverity(kpis);
    const alert = computeHasAlert(kpis);
    const tip = buildPillTooltip(kpis);
    const cockpitPill = e.cockpitZeroDropPill;
    if (cockpitPill) {
      cockpitPill.textContent = buildCockpitPillText(kpis);
      applyPillState(cockpitPill, sev, alert);
      cockpitPill.title = tip;
      cockpitPill.setAttribute("aria-label", tip);
    }
    const tasksPill = e.tasksZeroDropPill;
    if (e.tasksZeroDropMetrics) {
      e.tasksZeroDropMetrics.textContent = buildTasksMetricsText(kpis);
    }
    if (tasksPill) {
      applyPillState(tasksPill, sev, alert);
      tasksPill.title = tip;
      tasksPill.setAttribute("aria-label", tip);
    }
  }

  function updateFromCockpit(snap) {
    try {
      if (!snap || typeof snap !== "object") return;
      const block = (snap.task_recovery && typeof snap.task_recovery === "object")
        ? snap.task_recovery
        : ((snap.task_drops && typeof snap.task_drops === "object") ? snap.task_drops : null);
      const projObj = (snap.project && typeof snap.project === "object") ? snap.project : null;
      const nextPid = (projObj && projObj.id) ? String(projObj.id).trim() : "";
      const nextSlug = ((projObj && projObj.slug) ? String(projObj.slug).trim() : "")
        || ((block && typeof block.project_slug === "string") ? block.project_slug.trim() : "");
      const scopeChanged = (nextPid !== ctl.projectId) || (nextSlug !== ctl.projectSlug);
      ctl.projectId = nextPid;
      ctl.projectSlug = nextSlug;
      if (!block) return;
      // Bump statusSeq so any earlier in-flight status fetch for a different scope
      // cannot overwrite the freshly scoped cockpit pills.
      ctl.statusSeq += 1;
      renderPills(block);
      const drawer = els().taskRecoveryDrawer || byId("taskRecoveryDrawer");
      if (scopeChanged && drawer && drawer.classList && drawer.classList.contains("open")) {
        loadStatus(50);
      }
    } catch (_) { /* best-effort hook */ }
  }

  function showErrorState(msg) {
    const errEl = els().trDrawerError;
    if (!errEl) return;
    if (!msg) {
      errEl.hidden = true;
      errEl.innerHTML = "";
      return;
    }
    errEl.hidden = false;
    errEl.innerHTML = '<span>' + escHtml(msg) + '</span>'
      + '<button class="btn-ghost" type="button" data-tr-retry="1">Retry</button>';
    const retryBtn = errEl.querySelector('[data-tr-retry="1"]');
    if (retryBtn) retryBtn.addEventListener("click", function () { loadStatus(50); });
  }

  function setScanBanner(kind, text) {
    const banner = els().trScanResultBanner;
    if (!banner) return;
    if (!text) {
      banner.hidden = true;
      banner.textContent = "";
      banner.className = "tr-scan-banner";
      return;
    }
    banner.hidden = false;
    banner.className = "tr-scan-banner" + (kind ? " is-" + kind : "");
    banner.textContent = String(text);
  }

  function setConfigStatus(kind, text) {
    const host = els().trConfigStatus;
    if (!host) return;
    host.className = "tr-config-status" + (kind ? " is-" + kind : "");
    host.textContent = String(text || "");
  }

  function setScanButtonsBusy(busy, activeDryRun) {
    const e = els();
    const btns = [
      { el: e.trDryRunScanBtn, idle: "Dry-Run Scan", busyText: "Scanning\u2026", isActive: activeDryRun === true },
      { el: e.trLiveScanBtn, idle: "Live Scan Now", busyText: "Scanning\u2026", isActive: activeDryRun === false },
    ];
    for (const item of btns) {
      if (!item.el) continue;
      item.el.disabled = Boolean(busy);
      if (busy) {
        item.el.setAttribute("aria-busy", "true");
        if (item.isActive) item.el.textContent = item.busyText;
      } else {
        item.el.removeAttribute("aria-busy");
        item.el.textContent = item.idle;
      }
    }
  }

  function syncConfigForm(k) {
    const e = els();
    if (e.trCfgEnabled) e.trCfgEnabled.checked = k.enabled !== false;
    if (e.trCfgAutoFile) e.trCfgAutoFile.checked = k.autoFileBeads !== false;
    if (e.trCfgResurface) e.trCfgResurface.checked = k.resurfaceCards !== false;
    const sel = e.trCfgInterval;
    if (sel && domReady()) {
      const want = String(Math.round(toNum(k.intervalMinutes, 15)) || 15);
      let has = false;
      for (const opt of sel.options) {
        if (opt.value === want) { has = true; break; }
      }
      if (!has && document.createElement) {
        const opt = document.createElement("option");
        opt.value = want;
        opt.textContent = "Every " + want + " min (custom)";
        sel.appendChild(opt);
      }
      sel.value = want;
    }
  }

  function renderKpiCards(k) {
    const e = els();
    const sev = computeSeverity(k);
    if (e.trDrawerHealthBadge) {
      e.trDrawerHealthBadge.className = "tr-health-badge state-" + sev;
      e.trDrawerHealthBadge.textContent = sev === SEV_DANGER
        ? "At-Risk Drops Open"
        : (sev === SEV_WARN ? "Watchdog Attention" : "Zero-Drop Healthy");
    }
    if (e.trKpiGrid) {
      const cards = [
        { label: "Drops (24h)", val: String(k.dropped24h), tone: k.dropped24h > 0 ? "is-warn" : "is-ok" },
        { label: "Recovery Rate", val: fmtNum(k.rate) + "%", tone: k.rate < 80 ? "is-danger" : (k.rate < 100 ? "is-warn" : "is-ok") },
        { label: "Zero-Drop Streak", val: fmtNum(k.streak) + "h", tone: "" },
        { label: "Active At-Risk", val: String(k.atRisk), tone: k.atRisk > 0 ? "is-danger" : "is-ok" },
      ];
      e.trKpiGrid.innerHTML = cards.map(function (c) {
        return '<div class="tr-kpi-card' + (c.tone ? " " + c.tone : "") + '">'
          + '<div class="tr-kpi-card-label">' + escHtml(c.label) + '</div>'
          + '<div class="tr-kpi-card-val">' + escHtml(c.val) + '</div>'
          + '</div>';
      }).join("");
    }
    if (e.trDrawerMetaLine) {
      const stamp = formatTimestamp(k.lastScanAt);
      const parts = [
        "Auto-recovered: " + k.recoveredAuto,
        "Orphaned cards: " + k.orphaned,
      ];
      // wp-06a.18: name both separated queues in the drawer meta line too.
      if (k.projectOpenDrops !== null || k.denPendingCards !== null) {
        parts.push("Open drops: " + (k.projectOpenDrops === null ? 0 : k.projectOpenDrops)
          + " proj \u00b7 " + (k.denPendingCards === null ? 0 : k.denPendingCards) + " #den");
      }
      parts.push(
        k.enabled ? "Watchdog: every " + fmtNum(k.intervalMinutes) + "m" : "Watchdog: paused",
        "Last scan: " + (stamp || "\u2014"),
      );
      e.trDrawerMetaLine.textContent = parts.join(" \u00b7 ");
    }
  }

  function renderShiftAttribution(data) {
    const host = els().trShiftAttribution;
    if (!host) return;
    const buckets = normalizeShiftBuckets(
      data && data.summary && Array.isArray(data.summary.shift_attribution)
        ? data.summary.shift_attribution : null
    );
    let total = 0;
    for (const b of buckets) total += b.dropped;
    if (!buckets.length || !total) {
      host.innerHTML = '<div class="tr-empty">Clean &mdash; no dropped tasks attributed to any shift.</div>';
      return;
    }
    const rowsHtml = buckets.map(function (b) {
      const label = b.shift === null ? "Unassigned" : "Shift #" + b.shift;
      const unrecClass = b.unrecovered > 0 ? ' class="tr-cell-danger"' : "";
      const threadsLabel = b.threadCount > 0 ? String(b.threadCount) : "\u2014";
      return '<tr>'
        + '<td>' + escHtml(label) + '</td>'
        + '<td class="tr-mono">' + b.dropped + '</td>'
        + '<td class="tr-mono">' + b.recovered + '</td>'
        + '<td class="tr-mono">' + b.autoRecovered + '</td>'
        + '<td class="tr-mono"' + unrecClass + '>' + b.unrecovered + '</td>'
        + '<td class="tr-threads-cell tr-mono">' + escHtml(threadsLabel) + '</td>'
        + '</tr>';
    }).join("");
    host.innerHTML = '<table class="tr-shift-table">'
      + '<thead><tr><th>Shift</th><th>Dropped</th><th>Recovered</th><th>Auto</th><th>Open</th><th>Threads</th></tr></thead>'
      + '<tbody>' + rowsHtml + '</tbody></table>';
  }

  function renderRecentDrops(data) {
    const host = els().trRecentDropsList;
    if (!host) return;
    const rows = (data && Array.isArray(data.recent_drops)) ? data.recent_drops : [];
    if (!rows.length) {
      host.innerHTML = '<div class="tr-empty">Zero dropped tasks recorded &mdash; all shifts clean.</div>';
      return;
    }
    host.innerHTML = rows.map(function (raw) {
      const d = normalizeDropRow(raw);
      const statusCls = d.status === "recovered" ? "status-recovered"
        : (d.status === "recovering" ? "status-recovering"
          : (d.status === "dismissed" || d.status === "resolved") ? "status-closed"
            : "status-open");
      const detected = formatTimestamp(d.detectedAt || d.originAt);
      const recovered = formatTimestamp(d.recoveredAt);
      const chips = [];
      if (d.isDen) chips.push('<span class="tr-chip tr-chip-den">#den</span>');
      else if (d.projectSlug) chips.push('<span class="tr-chip">' + escHtml(d.projectSlug) + '</span>');
      if (d.shift) chips.push('<span class="tr-chip">Shift #' + escHtml(d.shift) + '</span>');
      if (d.beadId) chips.push('<span class="tr-chip tr-chip-bead tr-mono">' + escHtml(d.beadId) + '</span>');
      if (d.recoveryMode) chips.push('<span class="tr-chip">' + escHtml(d.recoveryMode) + '</span>');
      if (recovered) chips.push('<span class="tr-drop-rec-time">recovered ' + escHtml(recovered) + '</span>');
      // wp-06a.18: per-row Dismiss / Resolve for actionable rows only; terminal
      // rows (dismissed / resolved / recovered) keep a read-only audit record.
      let actionsHtml = "";
      if (d.id && ACTIONABLE_DROP_STATUSES.indexOf(d.status) !== -1) {
        const safeId = escHtml(d.id);
        actionsHtml = '<div class="tr-drop-actions">'
          + '<button class="btn-ghost tr-drop-action-btn is-dismiss" type="button"'
          + ' data-tr-action="dismiss" data-drop-id="' + safeId + '"'
          + ' aria-label="Dismiss drop ' + safeId + '"'
          + ' title="Dismiss this drop — deliberately closes it, the ledger row stays for audit">Dismiss</button>'
          + '<button class="btn-ghost tr-drop-action-btn is-resolve" type="button"'
          + ' data-tr-action="resolve" data-drop-id="' + safeId + '"'
          + ' aria-label="Resolve drop ' + safeId + '"'
          + ' title="Resolve this drop — closes it as handled">Resolve</button>'
          + '</div>';
      }
      return '<div class="tr-drop-row"' + (d.id ? ' data-drop-id="' + escHtml(d.id) + '"' : '') + '>'
        + '<div class="tr-drop-row-top">'
        + '<span class="tr-status-badge ' + statusCls + '">' + escHtml(d.status) + '</span>'
        + '<span class="tr-cause-badge">' + escHtml(formatCauseLabel(d.cause)) + '</span>'
        + (detected ? '<span class="tr-drop-time">' + escHtml(detected) + '</span>' : '')
        + '</div>'
        + '<div class="tr-drop-summary">' + escHtml(d.summary) + '</div>'
        + (chips.length ? '<div class="tr-drop-meta">' + chips.join("") + '</div>' : '')
        + actionsHtml
        + '</div>';
    }).join("");
  }

  function renderDrawer(k, data) {
    renderKpiCards(k);
    syncConfigForm(k);
    renderShiftAttribution(data);
    renderRecentDrops(data);
    showErrorState(null);
  }

  async function loadStatus(limit, opts) {
    if (!domReady() || typeof fetch !== "function") return;
    const want = Math.max(1, Math.min(500, Math.round(toNum(limit, 50))));
    const o = (opts && typeof opts === "object") ? opts : {};
    const projId = (o.projectId !== undefined) ? String(o.projectId || "").trim() : ctl.projectId;
    const projSlug = (o.projectSlug !== undefined) ? String(o.projectSlug || "").trim() : ctl.projectSlug;
    let url = STATUS_ENDPOINT + "?limit=" + want;
    if (projId) url += "&project_id=" + encodeURIComponent(projId);
    if (projSlug) url += "&project_slug=" + encodeURIComponent(projSlug);
    const seq = ++ctl.statusSeq;
    try {
      const res = await fetch(url, {
        cache: "no-store",
        headers: { "Accept": "application/json" },
      });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (seq !== ctl.statusSeq) return;
      if (!res.ok || !data || data.ok !== true) {
        throw new Error("status HTTP " + res.status);
      }
      ctl.statusData = data;
      const k = normalizeKpis(data);
      renderPills(k);
      renderDrawer(k, data);
    } catch (err) {
      if (seq !== ctl.statusSeq) return;
      const reason = (err && err.message) || "network error";
      renderPillsUnknown(reason);
      showErrorState("Could not load recovery status — " + reason);
    }
  }

  async function runScan(dryRun) {
    if (!domReady() || ctl.scanInFlight) return;
    ctl.scanInFlight = true;
    setScanButtonsBusy(true, Boolean(dryRun));
    setScanBanner("", "Scanning\u2026");
    try {
      const res = await fetch(SCAN_ENDPOINT, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: JSON.stringify({ dry_run: Boolean(dryRun), trigger: "manual_ui" }),
      });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (!res.ok || !data || data.ok !== true) {
        const errCode = (data && typeof data.error === "string" && data.error) ? data.error : ("HTTP " + res.status);
        const msg = errCode === "demo_mode" ? "Scans are disabled in Demo Mode." : errCode;
        throw new Error(msg);
      }
      await loadStatus(50);
      if (!dryRun && typeof root._refreshCockpitHealth === "function") {
        try { root._refreshCockpitHealth(); } catch (_) { /* best-effort */ }
      }
      ctl.scanInFlight = false;
      setScanButtonsBusy(false, null);
      setScanBanner(data.clean ? "ok" : "warn", buildScanDigest(data));
    } catch (err) {
      setScanBanner("danger", "Scan failed — " + ((err && err.message) || "unknown error"));
    } finally {
      ctl.scanInFlight = false;
      setScanButtonsBusy(false, null);
    }
  }

  async function saveConfig() {
    if (!domReady() || ctl.configInFlight) return;
    const e = els();
    if (!e.trCfgEnabled || !e.trCfgInterval) return;
    ctl.configInFlight = true;
    if (e.trSaveConfigBtn) {
      e.trSaveConfigBtn.disabled = true;
      e.trSaveConfigBtn.setAttribute("aria-busy", "true");
    }
    setConfigStatus("", "Saving\u2026");
    try {
      const interval = Math.round(toNum(e.trCfgInterval.value, 15));
      const body = {
        enabled: Boolean(e.trCfgEnabled.checked),
        interval_minutes: interval,
      };
      if (e.trCfgAutoFile) body.auto_file_beads = Boolean(e.trCfgAutoFile.checked);
      if (e.trCfgResurface) body.resurface_cards = Boolean(e.trCfgResurface.checked);
      const res = await fetch(CONFIG_ENDPOINT, {
        method: "PATCH",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: JSON.stringify(body),
      });
      let data = null;
      try { data = await res.json(); } catch (_) { data = null; }
      if (!res.ok || !data || data.ok !== true) {
        const errCode = (data && typeof data.error === "string" && data.error) ? data.error : ("HTTP " + res.status);
        const msg = errCode === "demo_mode" ? "Config edits are disabled in Demo Mode." : errCode;
        throw new Error(msg);
      }
      const saved = (data.config && typeof data.config === "object") ? data.config : body;
      setConfigStatus("ok", "Settings saved (" + (saved.enabled === false
        ? "watchdog paused"
        : "every " + fmtNum(toNum(saved.interval_minutes, interval)) + " min") + ")");
      await loadStatus(50);
      if (typeof root._refreshCockpitHealth === "function") {
        try { root._refreshCockpitHealth(); } catch (_) { /* best-effort */ }
      }
    } catch (err) {
      setConfigStatus("danger", "Save failed — " + ((err && err.message) || "unknown error"));
    } finally {
      ctl.configInFlight = false;
      if (e.trSaveConfigBtn) {
        e.trSaveConfigBtn.disabled = false;
        e.trSaveConfigBtn.removeAttribute("aria-busy");
      }
    }
  }

  // --------------------------------------------------------------------------
  // wp-06a.18: manual drop closure (wp-4y0.25 endpoints) from the drawer
  // --------------------------------------------------------------------------

  function setActionStatus(kind, text) {
    const host = els().trActionStatus;
    if (!host) return;
    host.className = "tr-action-status" + (kind ? " is-" + kind : "");
    host.textContent = String(text || "");
  }

  function collectActionButtons() {
    const out = [];
    const bulk = els().trBulkDenDismissBtn;
    if (bulk) out.push(bulk);
    const list = els().trRecentDropsList;
    if (list && typeof list.querySelectorAll === "function") {
      const found = list.querySelectorAll("[data-tr-action]");
      for (let i = 0; i < found.length; i += 1) out.push(found[i]);
    }
    return out;
  }

  // Disabled-while-pending: one in-flight closure locks every action button so
  // double clicks can never race the ledger.
  function setActionButtonsBusy(busy) {
    for (const btn of collectActionButtons()) {
      btn.disabled = Boolean(busy);
      if (busy) btn.setAttribute("aria-busy", "true");
      else btn.removeAttribute("aria-busy");
    }
  }

  function dropActionErrorMessage(res, data) {
    const errCode = (data && typeof data.error === "string" && data.error)
      ? data.error : ("HTTP " + (res ? res.status : 0));
    if (errCode === "demo_mode") return "Drop actions are disabled in Demo Mode.";
    if (errCode === "human_auth_required") return "Sign in as the owner to dismiss or resolve drops.";
    if (errCode === "pup_forbidden") return "Pups may not dismiss or resolve drops.";
    if (errCode === "not_found") return "that drop no longer exists — refresh to reload the list.";
    return errCode;
  }

  function refreshCockpitHealth() {
    if (typeof root._refreshCockpitHealth === "function") {
      try { root._refreshCockpitHealth(); } catch (_) { /* best-effort */ }
    }
  }

  async function postDropAction(url, body) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!res.ok || !data || data.ok !== true) {
      throw new Error(dropActionErrorMessage(res, data));
    }
    return data;
  }

  async function performDropAction(action, dropId) {
    if (!domReady() || ctl.actionInFlight) return;
    const act = String(action || "").trim().toLowerCase();
    const id = String(dropId || "").trim();
    if (act !== "dismiss" && act !== "resolve") return;
    if (!id) return;
    ctl.actionInFlight = true;
    setActionButtonsBusy(true);
    setActionStatus("", (act === "resolve" ? "Resolving" : "Dismissing") + " drop " + id + "…");
    try {
      const data = await postDropAction(
        DROPS_BASE + "/" + encodeURIComponent(id) + "/" + act,
        { reason: DROP_ACTION_REASON[act] },
      );
      setActionStatus("ok", (act === "resolve" ? "Resolved" : "Dismissed") + " drop " + id
        + (data.already_closed ? " (it was already closed)" : "") + ".");
      await loadStatus(50);
      refreshCockpitHealth();
    } catch (err) {
      setActionStatus("danger", "Could not " + act + " drop " + id
        + " — " + ((err && err.message) || "unknown error"));
    } finally {
      ctl.actionInFlight = false;
      setActionButtonsBusy(false);
    }
  }

  // Bulk closes every OPEN #den-scope drop server-side (project_id "den" maps
  // to task_recovery.DEN_PROJECT_IDS), so rows outside the 50-row window are
  // covered too. Project work is never in scope.
  async function bulkDismissDen() {
    if (!domReady() || ctl.actionInFlight) return;
    ctl.actionInFlight = true;
    setActionButtonsBusy(true);
    setActionStatus("", "Bulk-dismissing open #den drops…");
    try {
      const data = await postDropAction(BULK_DEN_ENDPOINT, {
        project_id: "den",
        only_open: true,
        reason: DEN_BULK_REASON,
      });
      const count = toCount(data.count, 0);
      const skipped = Array.isArray(data.skipped) ? data.skipped.length : 0;
      setActionStatus("ok", "Bulk-dismissed " + count + " open #den drop" + (count === 1 ? "" : "s")
        + (skipped ? " (" + skipped + " skipped)" : "") + ".");
      await loadStatus(50);
      refreshCockpitHealth();
    } catch (err) {
      setActionStatus("danger", "Bulk #den dismiss failed — "
        + ((err && err.message) || "unknown error"));
    } finally {
      ctl.actionInFlight = false;
      setActionButtonsBusy(false);
    }
  }

  function openDrawer() {
    if (!domReady()) return;
    const e = els();
    const drawer = e.taskRecoveryDrawer || byId("taskRecoveryDrawer");
    if (!drawer || !drawer.classList || drawer.classList.contains("open")) return;
    const active = document.activeElement;
    ctl.opener = (active && active !== document.body && typeof active.focus === "function") ? active : null;
    drawer.classList.add("open");
    drawer.setAttribute("aria-hidden", "false");
    if (e.trDrawerCloseBtn) {
      try { e.trDrawerCloseBtn.focus(); } catch (_) { /* best-effort */ }
    }
    if (!ctl.escapeHandler) {
      ctl.escapeHandler = function (ev) {
        if (ev && (ev.key === "Escape" || ev.key === "Esc")) {
          closeDrawer();
        }
      };
      document.addEventListener("keydown", ctl.escapeHandler);
    }
    loadStatus(50);
  }

  function closeDrawer() {
    if (!domReady()) return;
    const drawer = els().taskRecoveryDrawer || byId("taskRecoveryDrawer");
    if (!drawer || !drawer.classList || !drawer.classList.contains("open")) return;
    drawer.classList.remove("open");
    drawer.setAttribute("aria-hidden", "true");
    if (ctl.escapeHandler) {
      document.removeEventListener("keydown", ctl.escapeHandler);
      ctl.escapeHandler = null;
    }
    const opener = ctl.opener;
    ctl.opener = null;
    if (opener && typeof document.contains === "function" && document.contains(opener)) {
      try { opener.focus(); } catch (_) { /* best-effort */ }
    }
  }

  function init() {
    if (!domReady() || ctl.initDone) return;
    ctl.initDone = true;
    const e = cacheEls();
    if (e.cockpitZeroDropPill) e.cockpitZeroDropPill.addEventListener("click", openDrawer);
    if (e.tasksZeroDropPill) e.tasksZeroDropPill.addEventListener("click", openDrawer);
    const drawer = e.taskRecoveryDrawer;
    if (drawer) {
      drawer.addEventListener("click", function (ev) {
        if (ev && ev.target === drawer) closeDrawer();
      });
    }
    if (e.trDrawerCloseBtn) e.trDrawerCloseBtn.addEventListener("click", closeDrawer);
    if (e.trRefreshBtn) e.trRefreshBtn.addEventListener("click", function () { loadStatus(50); });
    // wp-06a.18: delegated per-row Dismiss/Resolve — survives list re-renders.
    if (e.trRecentDropsList) {
      e.trRecentDropsList.addEventListener("click", function (ev) {
        const target = ev && ev.target;
        if (!target || typeof target.closest !== "function") return;
        const btn = target.closest("[data-tr-action]");
        if (!btn || btn.disabled) return;
        const action = btn.getAttribute("data-tr-action");
        const rowEl = btn.closest("[data-drop-id]");
        const dropId = (rowEl && rowEl.getAttribute("data-drop-id"))
          || btn.getAttribute("data-drop-id") || "";
        performDropAction(action, dropId);
      });
    }
    if (e.trBulkDenDismissBtn) {
      e.trBulkDenDismissBtn.addEventListener("click", function () { bulkDismissDen(); });
    }
    if (e.trDryRunScanBtn) e.trDryRunScanBtn.addEventListener("click", function () { runScan(true); });
    if (e.trLiveScanBtn) e.trLiveScanBtn.addEventListener("click", function () { runScan(false); });
    if (e.trConfigForm) {
      e.trConfigForm.addEventListener("submit", function (ev) {
        if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
        saveConfig();
      });
    } else if (e.trSaveConfigBtn) {
      e.trSaveConfigBtn.addEventListener("click", function () { saveConfig(); });
    }
    ctl.ready = true;
    loadStatus(20);
  }

  if (domReady()) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }

  return {
    escHtml: escHtml,
    formatTimestamp: formatTimestamp,
    formatCauseLabel: formatCauseLabel,
    toNum: toNum,
    fmtNum: fmtNum,
    normalizeKpis: normalizeKpis,
    computeSeverity: computeSeverity,
    computeHasAlert: computeHasAlert,
    buildTasksMetricsText: buildTasksMetricsText,
    buildCockpitPillText: buildCockpitPillText,
    buildPillTooltip: buildPillTooltip,
    normalizeDropRow: normalizeDropRow,
    normalizeShiftBuckets: normalizeShiftBuckets,
    buildScanDigest: buildScanDigest,
    buildOpenSplitSegment: buildOpenSplitSegment,
    INTERVAL_OPTIONS: INTERVAL_OPTIONS,
    ACTIONABLE_DROP_STATUSES: ACTIONABLE_DROP_STATUSES.slice(),
    DEN_PROJECT_IDS: DEN_PROJECT_IDS.slice(),
    init: init,
    updateFromCockpit: updateFromCockpit,
    openDrawer: openDrawer,
    closeDrawer: closeDrawer,
    loadStatus: loadStatus,
    runScan: runScan,
    saveConfig: saveConfig,
    performDropAction: performDropAction,
    bulkDismissDen: bulkDismissDen,
    refresh: function () { return loadStatus(50); },
  };
});
