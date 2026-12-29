/* WolfeDen Team Den Layout Mode Phase 2 module (wp-06a.15)
 * Strictly scoped to data-layout="team-den" (Classic layout remains untouched):
 *   1. Hub shortcuts (Inbox, Tasks, Fleet) + Channels (#) & Team · Direct sidebar
 *      grouping with live online/working/blocked/idle presence rings and nested Pup rows
 *   2. Compact Discord-style Hearth footer sync
 *   3. Unified 48px channel header Health + Pulse pill & anchored Cockpit popover
 *   4. Live Pack Roster tab in #sideDrawer (Basalt 2B/2R mini-meter, Online Alphas,
 *      Working Betas & Pups, Resting count)
 *
 * Dual-runtime UMD:
 *   - Browser: window.WolfeDenTeamDenPhase2
 *   - Node.js: module.exports
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenTeamDenPhase2 = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const SECTION_COLLAPSE_LS_KEY = "wolfeden_td_sidebar_sections";
  const FILTERS_OPEN_LS_KEY = "wolfeden_td_filters_open";
  const ONLINE_RECENCY_MS = 30 * 60 * 1000;
  const FLEET_REFRESH_TTL_MS = 10 * 1000;

  const WORKING_STATES = Object.freeze([
    "running",
    "working",
    "streaming",
    "in_progress",
    "queued",
    "active",
  ]);
  const BLOCKED_STATES = Object.freeze([
    "blocked",
    "error",
    "failed",
    "needs_input",
    "partial",
  ]);
  const DONE_STATES = Object.freeze([
    "done",
    "completed",
    "idle",
    "ready",
  ]);

  let _syncing = false;
  let _layoutObserver = null;
  let _cockpitObserver = null;
  let _sidebarTimer = null;
  let _fleetFetchInFlight = false;
  let _lastFleetFetchMs = 0;
  let _cachedFleetSnap = null;
  let _rosterActive = false;
  let _globalListenersBound = false;

  function resolveDoc(doc) {
    if (doc) return doc;
    if (typeof document !== "undefined" && document) return document;
    return null;
  }

  function resolveWin(win) {
    if (win) return win;
    if (typeof window !== "undefined" && window) return window;
    return null;
  }

  function resolveBridge(bridge, win) {
    if (bridge && typeof bridge === "object") return bridge;
    const w = resolveWin(win);
    if (w && w._wolfedenTeamDenBridge && typeof w._wolfedenTeamDenBridge === "object") {
      return w._wolfedenTeamDenBridge;
    }
    return null;
  }

  function resolveStorage(explicit, win) {
    if (explicit && typeof explicit.getItem === "function" && typeof explicit.setItem === "function") {
      return explicit;
    }
    const w = resolveWin(win);
    try {
      if (w && w.localStorage) return w.localStorage;
    } catch (_) {}
    try {
      if (typeof localStorage !== "undefined" && localStorage) return localStorage;
    } catch (_) {}
    return null;
  }

  function escHtml(raw) {
    return String(raw === null || raw === undefined ? "" : raw)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function getAttr(node, name) {
    if (!node || typeof node.getAttribute !== "function") return "";
    const val = node.getAttribute(name);
    return val === null || val === undefined ? "" : String(val);
  }

  function hasClass(node, cls) {
    if (!node || !cls) return false;
    if (node.classList && typeof node.classList.contains === "function") {
      return Boolean(node.classList.contains(cls));
    }
    if (typeof node.className === "string") {
      return node.className.split(/\s+/).indexOf(cls) !== -1;
    }
    return false;
  }

  function queryOne(node, selector) {
    if (!node || typeof node.querySelector !== "function") return null;
    try {
      return node.querySelector(selector);
    } catch (_) {
      return null;
    }
  }

  function queryAll(node, selector) {
    if (!node || typeof node.querySelectorAll !== "function") return [];
    try {
      return Array.prototype.slice.call(node.querySelectorAll(selector));
    } catch (_) {
      return [];
    }
  }

  function getText(node) {
    if (!node) return "";
    const raw = node.textContent;
    return raw === null || raw === undefined ? "" : String(raw).trim();
  }

  function isTeamDenActive(doc) {
    const d = resolveDoc(doc);
    if (!d) return false;
    const html = d.documentElement || null;
    if (!html) return false;
    return getAttr(html, "data-layout") === "team-den" || hasClass(html, "layout-team-den");
  }

  function parseTimestampMs(raw) {
    if (typeof raw === "number" && Number.isFinite(raw)) {
      return raw > 1e12 ? raw : raw * 1000;
    }
    const text = String(raw === null || raw === undefined ? "" : raw).trim();
    if (!text) return NaN;
    if (/^\d+(?:\.\d+)?$/.test(text)) {
      const n = Number(text);
      return Number.isFinite(n) ? (n > 1e12 ? n : n * 1000) : NaN;
    }
    const parsed = Date.parse(text);
    return Number.isFinite(parsed) ? parsed : NaN;
  }

  function normalizeRole(raw) {
    const r = String(raw === null || raw === undefined ? "" : raw).trim().toLowerCase();
    if (r === "den_lead" || r === "den-lead" || r === "meta_alpha") return "den_lead";
    if (r === "alpha" || r === "lead") return "alpha";
    if (r === "beta") return "beta";
    if (r === "reviewer" || r === "review") return "reviewer";
    if (r === "pup" || r === "worker") return "pup";
    return r || "pup";
  }

  function classifyPresenceState(session, nowMs) {
    if (!session || typeof session !== "object") return "idle";
    if (session.archived) return "idle";
    const rawStatus = String(session.status || session.state || "").trim().toLowerCase();
    if (WORKING_STATES.indexOf(rawStatus) !== -1) return "working";
    if (BLOCKED_STATES.indexOf(rawStatus) !== -1) return "blocked";
    if (rawStatus === "stopped" || rawStatus === "cancelled" || rawStatus === "canceled") return "idle";

    const role = normalizeRole(session.role || session.tier);
    const refNow = Number.isFinite(nowMs) ? nowMs : Date.now();
    const updatedMs = parseTimestampMs(session.updated_at || session.last_activity_at || session.created_at);

    if (DONE_STATES.indexOf(rawStatus) !== -1 || !rawStatus) {
      if (role === "alpha" || role === "den_lead") return "online";
      if (Number.isFinite(updatedMs) && (refNow - updatedMs) <= ONLINE_RECENCY_MS) {
        return "online";
      }
    }
    return "idle";
  }

  function classifyPresenceFromRow(rowEl) {
    if (!rowEl) return "idle";
    const dot = queryOne(rowEl, ".status-dot");
    if (dot) {
      if (hasClass(dot, "running") || hasClass(dot, "working") || hasClass(dot, "queued")) return "working";
      if (hasClass(dot, "blocked") || hasClass(dot, "error") || hasClass(dot, "failed") || hasClass(dot, "partial")) return "blocked";
      if (hasClass(dot, "done") || hasClass(dot, "completed")) {
        const tier = getAttr(rowEl, "data-tier") || getAttr(queryOne(rowEl, ".session-item"), "data-tier");
        if (tier === "alpha" || tier === "den_lead") return "online";
        return "online";
      }
    }
    const tier = getAttr(rowEl, "data-tier");
    if (tier === "alpha") return "online";
    return "idle";
  }

  function computeMonogram(label) {
    const raw = String(label === null || label === undefined ? "" : label).trim();
    if (!raw) return "?";
    // Strip leading emojis / punctuation / decorative prefixes and keep letters/digits.
    const cleaned = raw
      .replace(/^[^\p{L}\p{N}@#]+/u, "")
      .replace(/^[@#]+/, "")
      .split(/\u00b7|\||—|--|:/)[0]
      .trim();
    const words = cleaned.split(/\s+/).filter(function (w) {
      return /[A-Za-z0-9]/.test(w);
    });
    if (words.length >= 2) {
      const a = words[0].replace(/[^A-Za-z0-9]/g, "");
      const b = words[1].replace(/[^A-Za-z0-9]/g, "");
      if (a && b) return (a.charAt(0) + b.charAt(0)).toUpperCase();
    }
    if (words.length === 1) {
      const token = words[0].replace(/[^A-Za-z0-9]/g, "");
      if (token.length >= 2) {
        // Prefer camelCase initials if present (e.g. WolfeDen -> WD), else first 2 chars.
        const upperMatches = token.match(/[A-Z]/g);
        if (upperMatches && upperMatches.length >= 2) {
          return (upperMatches[0] + upperMatches[1]).toUpperCase();
        }
        return token.slice(0, 2).toUpperCase();
      }
      if (token.length === 1) return token.toUpperCase();
    }
    return "?";
  }

  function presenceSortRank(presence) {
    if (presence === "working") return 0;
    if (presence === "blocked") return 1;
    if (presence === "online") return 2;
    return 3;
  }

  function groupSidebarItems(sessions, councils, opts) {
    const options = opts || {};
    const nowMs = Number.isFinite(options.nowMs) ? options.nowMs : Date.now();
    const activeProjectId = options.activeProjectId ? String(options.activeProjectId) : "";

    const rawCouncils = Array.isArray(councils) ? councils : [];
    const channels = rawCouncils
      .filter(function (c) {
        if (!c || c.archived) return false;
        if (activeProjectId && String(c.project_id || "") !== activeProjectId) return false;
        return true;
      })
      .map(function (c) {
        const presence = classifyPresenceState(c, nowMs);
        return {
          id: String(c.id || ""),
          title: String(c.topic || c.title || "Council").trim(),
          projectId: String(c.project_id || ""),
          presence: presence,
          updatedMs: parseTimestampMs(c.updated_at || c.created_at) || 0,
        };
      })
      .sort(function (a, b) {
        const pr = presenceSortRank(a.presence) - presenceSortRank(b.presence);
        if (pr !== 0) return pr;
        return b.updatedMs - a.updatedMs;
      });

    const rawSessions = Array.isArray(sessions) ? sessions : [];
    const visible = rawSessions.filter(function (s) {
      if (!s || !s.id || s.archived) return false;
      if (activeProjectId && String(s.project_id || "") !== activeProjectId) return false;
      return true;
    });

    const byId = Object.create(null);
    for (let i = 0; i < visible.length; i += 1) {
      byId[String(visible[i].id)] = visible[i];
    }

    const nestedByParent = Object.create(null);
    const direct = [];

    for (let j = 0; j < visible.length; j += 1) {
      const s = visible[j];
      const pid = s.parent_id ? String(s.parent_id) : "";
      const role = normalizeRole(s.role || s.tier);
      const presence = classifyPresenceState(s, nowMs);
      const title = String(s.display_title || s.title || s.label || s.id).trim();
      const entry = {
        id: String(s.id),
        title: title,
        monogram: computeMonogram(title),
        role: role,
        presence: presence,
        model: String(s.resolved_model || s.model || "").trim(),
        updatedMs: parseTimestampMs(s.updated_at || s.created_at) || 0,
      };
      if (pid && byId[pid]) {
        if (!nestedByParent[pid]) nestedByParent[pid] = [];
        nestedByParent[pid].push(entry);
      } else {
        direct.push(entry);
      }
    }

    direct.sort(function (a, b) {
      const aAlpha = (a.role === "alpha" || a.role === "den_lead") ? 0 : 1;
      const bAlpha = (b.role === "alpha" || b.role === "den_lead") ? 0 : 1;
      if (aAlpha !== bAlpha) return aAlpha - bAlpha;
      const pr = presenceSortRank(a.presence) - presenceSortRank(b.presence);
      if (pr !== 0) return pr;
      return b.updatedMs - a.updatedMs;
    });

    Object.keys(nestedByParent).forEach(function (k) {
      nestedByParent[k].sort(function (a, b) {
        const pr = presenceSortRank(a.presence) - presenceSortRank(b.presence);
        if (pr !== 0) return pr;
        return b.updatedMs - a.updatedMs;
      });
    });

    return {
      channels: channels,
      direct: direct,
      nestedByParent: nestedByParent,
    };
  }

  function computeHeaderHealthSummary(cockpitInfo, pulseInfo) {
    const c = cockpitInfo || {};
    const p = pulseInfo || {};

    const badgeText = String(c.badgeText || "Healthy").trim() || "Healthy";
    const badgeClass = String(c.badgeClass || "").toLowerCase();
    const blockedCount = Number(c.blockedCount) || 0;
    const approvalsCount = Number(c.approvalsCount) || 0;
    const runningCount = Number(c.runningCount) || 0;

    const pulseLabel = String(p.label || "Pulse").trim() || "Pulse";
    const pulseDrift = String(p.driftText || "clean").trim() || "clean";
    const pulsePhaseClass = String(p.phaseClass || "").toLowerCase();

    let tone = "healthy";
    let isAlert = false;
    if (blockedCount > 0 || badgeClass.indexOf("critical") !== -1 || badgeClass.indexOf("error") !== -1 || badgeClass.indexOf("unhealthy") !== -1) {
      tone = "danger";
      isAlert = true;
    } else if (
      approvalsCount > 0 ||
      badgeClass.indexOf("warn") !== -1 ||
      badgeClass.indexOf("degraded") !== -1 ||
      pulsePhaseClass.indexOf("wind") !== -1 ||
      pulsePhaseClass.indexOf("lock") !== -1 ||
      pulsePhaseClass.indexOf("drain") !== -1
    ) {
      tone = "warn";
      isAlert = true;
    }

    const parts = [];
    if (blockedCount > 0) {
      parts.push(blockedCount + " Blocked");
    } else if (approvalsCount > 0) {
      parts.push(approvalsCount + (approvalsCount === 1 ? " Approval" : " Approvals"));
    } else {
      parts.push(badgeText);
    }

    if (runningCount > 0) {
      parts.push(runningCount + " active");
    }

    const pulseSummary = pulseLabel === "Pulse"
      ? ("Pulse " + pulseDrift)
      : (pulseLabel + (pulseDrift && pulseDrift !== "clean" ? " · " + pulseDrift : ""));
    parts.push(pulseSummary);

    const text = parts.join(" · ");
    return {
      text: text,
      tone: tone,
      isAlert: isAlert,
      ariaLabel: "Pack health and Pulse status: " + text,
    };
  }

  function isLocalBasaltModel(modelRaw) {
    const m = String(modelRaw || "").trim().toLowerCase();
    return m.indexOf("basalt") !== -1 || m.indexOf("local-basalt") !== -1 || m.indexOf("local_basalt") !== -1;
  }

  function shortModelBadge(modelRaw) {
    const m = String(modelRaw || "").trim();
    if (!m) return "";
    const lower = m.toLowerCase();
    if (lower.indexOf("local-basalt") !== -1 || lower.indexOf("basalt") !== -1) return "$0 Basalt";
    if (lower.indexOf("local-vllm") !== -1 || lower.indexOf("vllm") !== -1) return "$0 vLLM";
    if (lower.indexOf("helium") !== -1) return "Helium";
    if (lower.indexOf("antigravity-pro") !== -1 || lower.indexOf("neon") !== -1) return "Neon";
    if (lower.indexOf("opus") !== -1) return "Opus";
    if (lower.indexOf("sonnet") !== -1) return "Sonnet";
    if (lower.indexOf("glm-pro") !== -1 || lower.indexOf("glm-5.4") !== -1) return "GLM-Pro";
    if (lower.indexOf("qwen4") !== -1) return "Qwen4";
    return m.length > 16 ? m.slice(0, 15) + "\u2026" : m;
  }

  function buildPackRosterData(sessions, fleetSnapshot, opts) {
    const options = opts || {};
    const nowMs = Number.isFinite(options.nowMs) ? options.nowMs : Date.now();
    const activeId = options.activeId ? String(options.activeId) : "";
    const activeProjectId = options.activeProjectId ? String(options.activeProjectId) : "";
    const list = Array.isArray(sessions) ? sessions : [];

    const alphas = [];
    const workers = [];
    let restingCount = 0;
    let derivedBasaltBuilders = 0;
    let derivedBasaltReviewers = 0;
    let derivedActiveTotal = 0;

    for (let i = 0; i < list.length; i += 1) {
      const s = list[i];
      if (!s || !s.id || s.archived) continue;
      if (activeProjectId && String(s.project_id || "") !== activeProjectId) continue;

      const role = normalizeRole(s.role || s.tier);
      const presence = classifyPresenceState(s, nowMs);
      const title = String(s.display_title || s.title || s.label || s.id).trim();
      const modelRaw = String(s.resolved_model || s.model || "").trim();
      const preview = String(s.status_preview || s.preview || s.blocker_summary || "").trim();

      if (presence === "working") {
        derivedActiveTotal += 1;
        if (isLocalBasaltModel(modelRaw)) {
          if (role === "reviewer") derivedBasaltReviewers += 1;
          else if (role === "pup" || role === "beta") derivedBasaltBuilders += 1;
        }
      }

      const item = {
        id: String(s.id),
        title: title,
        monogram: computeMonogram(title),
        role: role,
        presence: presence,
        model: shortModelBadge(modelRaw),
        preview: preview.length > 72 ? preview.slice(0, 71) + "\u2026" : preview,
        isActive: activeId === String(s.id),
        updatedMs: parseTimestampMs(s.updated_at || s.created_at) || 0,
      };

      if (role === "alpha" || role === "den_lead") {
        alphas.push(item);
      } else if (presence === "working" || presence === "blocked") {
        workers.push(item);
      } else {
        restingCount += 1;
      }
    }

    alphas.sort(function (a, b) {
      const pr = presenceSortRank(a.presence) - presenceSortRank(b.presence);
      if (pr !== 0) return pr;
      return b.updatedMs - a.updatedMs;
    });
    workers.sort(function (a, b) {
      const pr = presenceSortRank(a.presence) - presenceSortRank(b.presence);
      if (pr !== 0) return pr;
      return b.updatedMs - a.updatedMs;
    });

    const snap = fleetSnapshot && typeof fleetSnapshot === "object" ? fleetSnapshot : null;
    const policy = (snap && snap.policy && typeof snap.policy === "object") ? snap.policy : {};
    const seats = (snap && snap.seats && typeof snap.seats === "object") ? snap.seats : {};
    const workersSnap = (snap && snap.workers && typeof snap.workers === "object") ? snap.workers : {};
    const localEngine = (snap && snap.local_engine && typeof snap.local_engine === "object") ? snap.local_engine : {};

    const buildersMax = Math.max(1, Number(policy.max_basalt_builders) || 2);
    const reviewersMax = Math.max(1, Number(policy.max_basalt_reviewers) || 2);
    const totalCap = Math.max(1, Number(policy.max_total_active_agents || seats.max_total_active_agents) || 10);

    const buildersUsed = Number.isFinite(Number(workersSnap.basalt_builders_active))
      ? Number(workersSnap.basalt_builders_active)
      : (Number.isFinite(Number(localEngine.builders_active))
        ? Number(localEngine.builders_active)
        : derivedBasaltBuilders);

    const reviewersUsed = Number.isFinite(Number(workersSnap.basalt_reviewers_active))
      ? Number(workersSnap.basalt_reviewers_active)
      : (Number.isFinite(Number(localEngine.reviewers_active))
        ? Number(localEngine.reviewers_active)
        : (Number.isFinite(Number(seats.active_reviewers)) ? Number(seats.active_reviewers) : derivedBasaltReviewers));

    const totalActive = Number.isFinite(Number(seats.active_total))
      ? Number(seats.active_total)
      : derivedActiveTotal;

    const engineName = String(localEngine.active_engine || localEngine.engine || localEngine.mode || "basalt").trim().toLowerCase();
    const engineLabel = engineName.indexOf("vllm") !== -1 ? "vLLM · $0 local" : "Basalt · $0 local";

    let onlineCount = workers.length;
    for (let a = 0; a < alphas.length; a += 1) {
      if (alphas[a].presence !== "idle") onlineCount += 1;
    }

    return {
      alphas: alphas,
      workers: workers,
      restingCount: restingCount,
      onlineCount: onlineCount,
      basalt: {
        buildersUsed: Math.max(0, buildersUsed),
        buildersMax: buildersMax,
        reviewersUsed: Math.max(0, reviewersUsed),
        reviewersMax: reviewersMax,
        totalActive: Math.max(0, totalActive),
        totalCap: totalCap,
        engineLabel: engineLabel,
      },
    };
  }

  function clampPct(used, cap) {
    if (!cap || cap <= 0) return 0;
    return Math.max(0, Math.min(100, Math.round((used / cap) * 100)));
  }

  function renderRosterMemberRowHtml(item, showRolePill) {
    const roleLabel = item.role === "den_lead"
      ? "Den Lead"
      : (item.role.charAt(0).toUpperCase() + item.role.slice(1));
    const presenceLabel = item.presence === "working"
      ? "Working"
      : (item.presence === "blocked" ? "Blocked" : (item.presence === "online" ? "Online" : "Idle"));

    return (
      '<button type="button" class="td-roster-row' + (item.isActive ? ' is-current' : '') + '" data-roster-session="' + escHtml(item.id) + '">' +
        '<span class="td-avatar-wrap td-roster-avatar" aria-hidden="true">' +
          '<span class="td-avatar-monogram">' + escHtml(item.monogram) + '</span>' +
          '<span class="td-presence-ring state-' + escHtml(item.presence) + '" title="' + escHtml(presenceLabel) + '"></span>' +
        '</span>' +
        '<span class="td-roster-copy">' +
          '<span class="td-roster-head">' +
            '<span class="td-roster-name">' + escHtml(item.title) + '</span>' +
            (showRolePill ? '<span class="td-roster-role-pill role-' + escHtml(item.role) + '">' + escHtml(roleLabel) + '</span>' : '') +
            (item.model ? '<span class="td-roster-model-pill">' + escHtml(item.model) + '</span>' : '') +
          '</span>' +
          (item.preview
            ? '<span class="td-roster-preview">' + escHtml(item.preview) + '</span>'
            : '<span class="td-roster-preview is-muted">' + escHtml(presenceLabel) + '</span>') +
        '</span>' +
      '</button>'
    );
  }

  function renderPackRosterHtml(rosterData) {
    const data = rosterData || buildPackRosterData([], null);
    const b = data.basalt || {
      buildersUsed: 0,
      buildersMax: 2,
      reviewersUsed: 0,
      reviewersMax: 2,
      totalActive: 0,
      totalCap: 10,
      engineLabel: "Basalt · $0 local",
    };

    const builderPct = clampPct(b.buildersUsed, b.buildersMax);
    const reviewerPct = clampPct(b.reviewersUsed, b.reviewersMax);
    const ceilingWarn = b.totalActive >= b.totalCap;

    const alphasHtml = data.alphas && data.alphas.length
      ? data.alphas.map(function (a) { return renderRosterMemberRowHtml(a, false); }).join("")
      : '<div class="td-roster-empty">No Alphas active in this view.</div>';

    const workersHtml = data.workers && data.workers.length
      ? data.workers.map(function (w) { return renderRosterMemberRowHtml(w, true); }).join("")
      : '<div class="td-roster-empty">No Betas or Pups running right now.</div>';

    return (
      '<div class="td-roster-panel">' +
        '<section class="td-roster-basalt-card" aria-label="Basalt GPU 2B/2R Capacity">' +
          '<div class="td-roster-basalt-head">' +
            '<span class="td-roster-basalt-title">Basalt 2B / 2R GPU</span>' +
            '<span class="td-roster-engine-pill">' + escHtml(b.engineLabel) + '</span>' +
          '</div>' +
          '<div class="td-roster-meter-grid">' +
            '<div class="td-roster-meter">' +
              '<div class="td-roster-meter-meta"><span>Builders</span><span class="mono">' + escHtml(b.buildersUsed + " / " + b.buildersMax) + '</span></div>' +
              '<div class="td-roster-meter-track"><span class="td-roster-meter-fill is-builder" style="width:' + builderPct + '%"></span></div>' +
            '</div>' +
            '<div class="td-roster-meter">' +
              '<div class="td-roster-meter-meta"><span>Reviewers</span><span class="mono">' + escHtml(b.reviewersUsed + " / " + b.reviewersMax) + '</span></div>' +
              '<div class="td-roster-meter-track"><span class="td-roster-meter-fill is-reviewer" style="width:' + reviewerPct + '%"></span></div>' +
            '</div>' +
          '</div>' +
          '<div class="td-roster-ceiling-row">' +
            '<span>Workstation active</span>' +
            '<span class="td-roster-ceiling-pill' + (ceilingWarn ? ' is-full' : '') + '">' + escHtml(b.totalActive + " / " + b.totalCap) + '</span>' +
          '</div>' +
        '</section>' +
        '<section class="td-roster-section" data-roster-group="alphas">' +
          '<div class="td-roster-section-hdr"><span>Online Alphas</span><span class="td-roster-count">' + escHtml(data.alphas ? data.alphas.length : 0) + '</span></div>' +
          '<div class="td-roster-list">' + alphasHtml + '</div>' +
        '</section>' +
        '<section class="td-roster-section" data-roster-group="workers">' +
          '<div class="td-roster-section-hdr"><span>Working Betas &amp; Pups</span><span class="td-roster-count">' + escHtml(data.workers ? data.workers.length : 0) + '</span></div>' +
          '<div class="td-roster-list">' + workersHtml + '</div>' +
        '</section>' +
        '<div class="td-roster-footer" data-roster-group="resting">' +
          '<span>Resting pack</span>' +
          '<span class="mono">' + escHtml(data.restingCount || 0) + ' idle</span>' +
        '</div>' +
      '</div>'
    );
  }

  function readCollapsedSections(storage) {
    const store = resolveStorage(storage);
    if (!store) return {};
    try {
      const raw = store.getItem(SECTION_COLLAPSE_LS_KEY);
      if (!raw) return {};
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (_) {
      return {};
    }
  }

  function writeCollapsedSections(map, storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      store.setItem(SECTION_COLLAPSE_LS_KEY, JSON.stringify(map || {}));
      return true;
    } catch (_) {
      return false;
    }
  }

  function readFilterValue(node) {
    if (!node) return "";
    const raw = typeof node.value === "string" ? node.value : getText(node);
    return String(raw === null || raw === undefined ? "" : raw).trim();
  }

  function fireEl(node, type) {
    if (!node) return;
    if (typeof node.dispatchEvent === "function" && typeof Event === "function") {
      try {
        node.dispatchEvent(new Event(type, { bubbles: true }));
        return;
      } catch (_) {}
    }
    if (typeof node.dispatch === "function") node.dispatch(type, { target: node });
  }

  function clickEl(node) {
    if (!node) return;
    if (typeof node.click === "function") {
      node.click();
      return;
    }
    fireEl(node, "click");
  }

  function readFiltersOpen(storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      const raw = store.getItem(FILTERS_OPEN_LS_KEY);
      return raw === "true" || raw === "1" || raw === true;
    } catch (_) {
      return false;
    }
  }

  function writeFiltersOpen(open, storage) {
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      store.setItem(FILTERS_OPEN_LS_KEY, open ? "true" : "false");
      return true;
    } catch (_) {
      return false;
    }
  }

  // Count the filters that are actually narrowing the thread list right now.
  function countActiveFilters(doc) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return 0;
    let count = 0;

    const search = d.getElementById("searchInput");
    if (search && readFilterValue(search)) count += 1;

    const role = d.getElementById("roleFilter");
    const roleVal = readFilterValue(role);
    if (role && roleVal && roleVal !== "all") count += 1;

    const source = d.getElementById("sourceFilter");
    const sourceVal = readFilterValue(source);
    if (source && sourceVal && sourceVal !== "all") count += 1;

    const fav = d.getElementById("favFilterBtn");
    if (fav && (hasClass(fav, "active") || getAttr(fav, "aria-pressed") === "true")) count += 1;

    const archived = d.getElementById("archiveFilterBtn");
    if (archived && (hasClass(archived, "active") || getAttr(archived, "aria-pressed") === "true")) count += 1;

    return count;
  }

  // Reflect the collapsed/expanded state plus the live active-filter badge.
  function syncFiltersUI(doc, storage) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return { open: false, activeCount: 0 };

    const store = resolveStorage(storage, resolveWin(null));
    const open = readFiltersOpen(store);
    const openStr = open ? "true" : "false";

    const collapsible = d.getElementById("tdFiltersCollapsible");
    if (collapsible && typeof collapsible.setAttribute === "function") {
      collapsible.setAttribute("data-td-filters-open", openStr);
    }
    const pane = d.getElementById("threadsSidebarPane");
    if (pane && typeof pane.setAttribute === "function") {
      pane.setAttribute("data-td-filters-open", openStr);
    }
    const toggle = d.getElementById("tdFiltersToggleBtn");
    if (toggle && typeof toggle.setAttribute === "function") {
      toggle.setAttribute("aria-expanded", openStr);
    }

    const count = countActiveFilters(d);
    const badge = d.getElementById("tdFiltersActiveBadge");
    if (badge) {
      badge.textContent = String(count);
      if (badge.style) badge.style.display = count > 0 ? "inline-flex" : "none";
    }
    const resetBtn = d.getElementById("tdFiltersResetBtn");
    if (resetBtn && resetBtn.style) {
      resetBtn.style.display = count > 0 ? "inline-flex" : "none";
    }

    return { open: open, activeCount: count };
  }

  function setFiltersOpen(open, doc, storage) {
    const d = resolveDoc(doc);
    const store = resolveStorage(storage, resolveWin(null));
    writeFiltersOpen(Boolean(open), store);
    return syncFiltersUI(d, store);
  }

  // Clear every active filter back to its neutral value, then resync the badge.
  function resetFilters(doc, storage) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return syncFiltersUI(doc, storage);

    const search = d.getElementById("searchInput");
    if (search) {
      search.value = "";
      fireEl(search, "input");
    }
    const role = d.getElementById("roleFilter");
    if (role) {
      role.value = "all";
      fireEl(role, "change");
    }
    const source = d.getElementById("sourceFilter");
    if (source) {
      source.value = "all";
      fireEl(source, "change");
    }
    const fav = d.getElementById("favFilterBtn");
    if (fav && (hasClass(fav, "active") || getAttr(fav, "aria-pressed") === "true")) clickEl(fav);
    const archived = d.getElementById("archiveFilterBtn");
    if (archived && (hasClass(archived, "active") || getAttr(archived, "aria-pressed") === "true")) clickEl(archived);

    return syncFiltersUI(d, resolveStorage(storage, resolveWin(null)));
  }

  function scheduleFiltersSync(doc, win, storage) {
    const w = resolveWin(win);
    const setT = (w && typeof w.setTimeout === "function") ? w.setTimeout.bind(w) : null;
    if (!setT) {
      syncFiltersUI(doc, storage);
      return;
    }
    setT(function () {
      syncFiltersUI(doc, storage);
    }, 0);
  }

  function syncHubShortcutBadges(doc) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return;
    const pairs = [
      ["inboxUnreadPill", "tdHubInboxBadge"],
      ["tasksCountPill", "tdHubTasksBadge"],
      ["perfActiveCountPill", "tdHubFleetBadge"],
    ];
    for (let i = 0; i < pairs.length; i += 1) {
      let src = d.getElementById(pairs[i][0]);
      if (pairs[i][0] === "tasksCountPill" && (!src || (src.style && src.style.display === "none"))) {
        const fallback = d.getElementById("cockpitReadyCountPill");
        if (fallback && (!fallback.style || fallback.style.display !== "none")) {
          src = fallback;
        }
      }
      const dst = d.getElementById(pairs[i][1]);
      if (!dst) continue;
      const txt = src ? getText(src) : "";
      const visible = Boolean(src && (!src.style || src.style.display !== "none") && txt && txt !== "0");
      if (dst.style) dst.style.display = visible ? "inline-flex" : "none";
      if (visible) dst.textContent = txt;
    }
  }

  function decorateRowPresence(doc, rowEl, sessionMap) {
    if (!doc || !rowEl) return;
    const itemBtn = queryOne(rowEl, ".session-item");
    if (!itemBtn) return;
    const sid = getAttr(itemBtn, "data-id");
    const sess = sid && sessionMap ? sessionMap[sid] : null;
    const presence = sess ? classifyPresenceState(sess) : classifyPresenceFromRow(rowEl);
    const titleEl = queryOne(itemBtn, ".session-title");
    const titleText = sess
      ? String(sess.display_title || sess.title || sess.label || getText(titleEl))
      : getText(titleEl);
    const monogram = computeMonogram(titleText);

    if (typeof rowEl.setAttribute === "function") {
      rowEl.setAttribute("data-td-presence", presence);
    }

    let avatarWrap = queryOne(itemBtn, ".td-avatar-wrap");
    if (!avatarWrap && typeof doc.createElement === "function") {
      avatarWrap = doc.createElement("span");
      avatarWrap.className = "td-avatar-wrap";
      if (typeof avatarWrap.setAttribute === "function") {
        avatarWrap.setAttribute("aria-hidden", "true");
      }
      const monoEl = doc.createElement("span");
      monoEl.className = "td-avatar-monogram";
      monoEl.textContent = monogram;
      const ringEl = doc.createElement("span");
      ringEl.className = "td-presence-ring state-" + presence;
      avatarWrap.appendChild(monoEl);
      avatarWrap.appendChild(ringEl);
      const titleRow = queryOne(itemBtn, ".session-title-row");
      if (titleRow && typeof titleRow.insertBefore === "function") {
        titleRow.insertBefore(avatarWrap, titleRow.firstChild || null);
      } else if (typeof itemBtn.insertBefore === "function") {
        itemBtn.insertBefore(avatarWrap, itemBtn.firstChild || null);
      }
    } else if (avatarWrap) {
      const monoEl = queryOne(avatarWrap, ".td-avatar-monogram");
      if (monoEl && monoEl.textContent !== monogram) monoEl.textContent = monogram;
      const ringEl = queryOne(avatarWrap, ".td-presence-ring");
      const wantCls = "td-presence-ring state-" + presence;
      if (ringEl && ringEl.className !== wantCls) ringEl.className = wantCls;
    }

    // wp-l4a.13 (Bridge brg_bc03dad65b): the injected wrap is the card's
    // canonical PFP — alpha-self-pfp.js stamps the generated portrait and the
    // data-aspfp-handle hover hook onto its monogram. Mark the row so
    // sidebar-impeccable-polish.css can hide the duplicate .epfp-sidebar-avatar
    // rendered by buildSessionButton and lay the wrap out inline (Den Lead
    // card geometry) instead of stacking it above .session-row-1.
    if (avatarWrap && itemBtn.classList && typeof itemBtn.classList.add === "function") {
      itemBtn.classList.add("td-has-canonical-avatar");
    }
  }

  function createCollapsibleSection(doc, key, title, count, collapsedMap, storage, extraBtn) {
    const section = doc.createElement("div");
    section.className = "td-sidebar-section" + (collapsedMap[key] ? " is-collapsed" : "");
    section.setAttribute("data-td-section", key);

    const hdr = doc.createElement("div");
    hdr.className = "td-sidebar-section-hdr";

    const toggleBtn = doc.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = "td-sidebar-section-toggle";
    toggleBtn.setAttribute("aria-expanded", collapsedMap[key] ? "false" : "true");

    const chevron = doc.createElement("span");
    chevron.className = "td-section-chevron";
    chevron.setAttribute("aria-hidden", "true");
    chevron.textContent = collapsedMap[key] ? "\u25b8" : "\u25be";

    const labelEl = doc.createElement("span");
    labelEl.className = "td-section-label";
    labelEl.textContent = title;

    const countEl = doc.createElement("span");
    countEl.className = "td-section-count";
    countEl.textContent = String(count);

    toggleBtn.appendChild(chevron);
    toggleBtn.appendChild(labelEl);
    toggleBtn.appendChild(countEl);
    hdr.appendChild(toggleBtn);
    if (extraBtn) hdr.appendChild(extraBtn);

    const body = doc.createElement("div");
    body.className = "td-sidebar-section-body";
    if (collapsedMap[key] && body.style) body.style.display = "none";

    if (typeof toggleBtn.addEventListener === "function") {
      toggleBtn.addEventListener("click", function () {
        const nextCollapsed = !hasClass(section, "is-collapsed");
        if (section.classList && typeof section.classList.toggle === "function") {
          section.classList.toggle("is-collapsed", nextCollapsed);
        }
        toggleBtn.setAttribute("aria-expanded", nextCollapsed ? "false" : "true");
        chevron.textContent = nextCollapsed ? "\u25b8" : "\u25be";
        if (body.style) body.style.display = nextCollapsed ? "none" : "";
        const map = readCollapsedSections(storage);
        map[key] = nextCollapsed;
        writeCollapsedSections(map, storage);
      });
    }

    section.appendChild(hdr);
    section.appendChild(body);
    return { section: section, body: body };
  }

  function enhanceSidebar(doc, bridge, storage) {
    const d = resolveDoc(doc);
    if (!d || _syncing) return { active: false, channels: 0, direct: 0 };
    syncHubShortcutBadges(d);
    if (!isTeamDenActive(d)) return { active: false, channels: 0, direct: 0 };

    const sessionList = typeof d.getElementById === "function" ? d.getElementById("sessionList") : null;
    if (!sessionList) return { active: false, channels: 0, direct: 0 };

    // Skip empty/loading states or already-enhanced Team Den containers.
    if (queryOne(sessionList, ".sidebar-empty-state") || queryOne(sessionList, ".sidebar-loading-state")) {
      return { active: true, channels: 0, direct: 0 };
    }
    if (getAttr(sessionList, "data-td-enhanced") === "1") {
      // Refresh presence rings in place without rebuilding DOM.
      const br0 = resolveBridge(bridge);
      const sessMap0 = Object.create(null);
      const list0 = br0 && typeof br0.getSessions === "function" ? br0.getSessions() : [];
      for (let m = 0; m < list0.length; m += 1) {
        if (list0[m] && list0[m].id) sessMap0[String(list0[m].id)] = list0[m];
      }
      const rows0 = queryAll(sessionList, ".session-row-wrap");
      for (let r = 0; r < rows0.length; r += 1) {
        decorateRowPresence(d, rows0[r], sessMap0);
      }
      return {
        active: true,
        channels: queryAll(sessionList, ".council-row-wrap").length,
        direct: rows0.length,
      };
    }

    const br = resolveBridge(bridge);
    const sessMap = Object.create(null);
    const sessions = br && typeof br.getSessions === "function" ? br.getSessions() : [];
    for (let s = 0; s < sessions.length; s += 1) {
      if (sessions[s] && sessions[s].id) sessMap[String(sessions[s].id)] = sessions[s];
    }

    const topChildren = sessionList.children ? Array.prototype.slice.call(sessionList.children) : [];
    if (!topChildren.length) return { active: true, channels: 0, direct: 0 };

    // Keep archived view untouched if header explicitly says Archived.
    const firstDivider = queryOne(sessionList, ".section-divider");
    if (firstDivider && /archived/i.test(getText(firstDivider))) {
      return { active: true, channels: 0, direct: 0 };
    }

    _syncing = true;
    try {
      const pinnedNodes = [];
      const channelNodes = [];
      const directNodes = [];
      let newCouncilBtn = null;
      let inPinnedBlock = false;

      for (let i = 0; i < topChildren.length; i += 1) {
        const child = topChildren[i];
        if (!child) continue;
        if (hasClass(child, "section-divider")) {
          const txt = getText(child).toLowerCase();
          inPinnedBlock = txt === "pinned";
          continue;
        }
        if (hasClass(child, "council-list-hdr")) {
          inPinnedBlock = false;
          const btn = queryOne(child, "[data-new-council]");
          if (btn) newCouncilBtn = btn;
          continue;
        }
        if (hasClass(child, "council-row-wrap")) {
          inPinnedBlock = false;
          channelNodes.push(child);
          continue;
        }
        if (hasClass(child, "project-folder-head")) {
          inPinnedBlock = false;
          directNodes.push(child);
          continue;
        }
        if (inPinnedBlock) {
          pinnedNodes.push(child);
        } else {
          directNodes.push(child);
        }
      }

      // Decorate all session rows (root + nested Pups) with avatar + live presence ring.
      const allRows = queryAll(sessionList, ".session-row-wrap");
      for (let k = 0; k < allRows.length; k += 1) {
        decorateRowPresence(d, allRows[k], sessMap);
      }

      const collapsedMap = readCollapsedSections(storage);
      const frag = typeof d.createDocumentFragment === "function" ? d.createDocumentFragment() : d.createElement("div");

      if (pinnedNodes.length) {
        const pinnedSec = createCollapsibleSection(d, "pinned", "Pinned", pinnedNodes.length, collapsedMap, storage, null);
        for (let p = 0; p < pinnedNodes.length; p += 1) {
          pinnedSec.body.appendChild(pinnedNodes[p]);
        }
        frag.appendChild(pinnedSec.section);
      }

      const channelsMounted = Boolean(typeof d.getElementById === "function" && d.getElementById("tdChannelsSection"));

      if (!channelsMounted && (channelNodes.length || newCouncilBtn)) {
        const chanSec = createCollapsibleSection(d, "channels", "# Channels", channelNodes.length, collapsedMap, storage, newCouncilBtn);
        for (let c = 0; c < channelNodes.length; c += 1) {
          chanSec.body.appendChild(channelNodes[c]);
        }
        frag.appendChild(chanSec.section);
      }

      const directRowCount = directNodes.filter(function (n) { return !hasClass(n, "project-folder-head"); }).length;
      if (directNodes.length) {
        const directSec = createCollapsibleSection(d, "direct", "Direct Messages", directRowCount, collapsedMap, storage, null);
        for (let t = 0; t < directNodes.length; t += 1) {
          directSec.body.appendChild(directNodes[t]);
        }
        frag.appendChild(directSec.section);
      }

      if (typeof sessionList.replaceChildren === "function") {
        sessionList.replaceChildren(frag);
      } else {
        while (sessionList.firstChild) sessionList.removeChild(sessionList.firstChild);
        sessionList.appendChild(frag);
      }
      if (typeof sessionList.setAttribute === "function") {
        sessionList.setAttribute("data-td-enhanced", "1");
      }

      return {
        active: true,
        channels: channelNodes.length,
        direct: directRowCount,
      };
    } finally {
      _syncing = false;
    }
  }

  function readCockpitAndPulseFromDom(doc) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return { cockpit: {}, pulse: {} };
    const badge = d.getElementById("cockpitHealthBadge");
    const counters = d.getElementById("cockpitPackCounters");
    const blockedPill = d.getElementById("cockpitBlockedPill");
    const approvalsPill = d.getElementById("cockpitApprovalsPill");
    const pulseBtn = d.getElementById("pulsePillBtn");
    const pulseLabel = d.getElementById("pulsePillLabel");
    const pulseDrift = d.getElementById("pulsePillDrift");

    const blockedVisible = Boolean(blockedPill && (!blockedPill.style || blockedPill.style.display !== "none"));
    const approvalsVisible = Boolean(approvalsPill && (!approvalsPill.style || approvalsPill.style.display !== "none"));

    const blockedMatch = blockedVisible ? getText(blockedPill).match(/\d+/) : null;
    const approvalsMatch = approvalsVisible ? getText(approvalsPill).match(/\d+/) : null;
    const countersTxt = getText(counters);
    let runningCount = 0;
    const numMatches = countersTxt.match(/\d+/g);
    if (numMatches) {
      for (let i = 0; i < numMatches.length; i += 1) {
        runningCount += parseInt(numMatches[i], 10) || 0;
      }
    }

    return {
      cockpit: {
        badgeText: getText(badge) || "Healthy",
        badgeClass: badge ? String(badge.className || "") : "",
        countersText: countersTxt,
        blockedCount: blockedMatch ? parseInt(blockedMatch[0], 10) : 0,
        approvalsCount: approvalsMatch ? parseInt(approvalsMatch[0], 10) : 0,
        runningCount: runningCount,
      },
      pulse: {
        label: getText(pulseLabel) || "Pulse",
        driftText: getText(pulseDrift) || "clean",
        phaseClass: pulseBtn ? String(pulseBtn.className || "") : "",
      },
    };
  }

  function syncHeaderHealthPill(doc) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return null;
    const pill = d.getElementById("tdHeaderHealthPill");
    const labelEl = d.getElementById("tdHeaderHealthLabel");
    if (!pill) return null;

    const snap = readCockpitAndPulseFromDom(d);
    const summary = computeHeaderHealthSummary(snap.cockpit, snap.pulse);
    if (labelEl) {
      if (labelEl.textContent !== summary.text) labelEl.textContent = summary.text;
    } else if (pill.textContent !== summary.text) {
      pill.textContent = summary.text;
    }
    if (typeof pill.setAttribute === "function") {
      if (getAttr(pill, "data-tone") !== summary.tone) pill.setAttribute("data-tone", summary.tone);
      pill.setAttribute("aria-label", summary.ariaLabel);
    }
    return summary;
  }

  function toggleCockpitPopover(doc, forceOpen) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return false;
    const strip = d.getElementById("cockpitHealthStrip");
    const pill = d.getElementById("tdHeaderHealthPill");
    if (!strip || !pill) return false;

    const currentlyOpen = hasClass(strip, "td-cockpit-popover-open");
    const nextOpen = typeof forceOpen === "boolean" ? forceOpen : !currentlyOpen;
    if (!isTeamDenActive(d) && nextOpen) return false;

    if (strip.classList && typeof strip.classList.toggle === "function") {
      strip.classList.toggle("td-cockpit-popover-open", nextOpen);
    }
    if (typeof pill.setAttribute === "function") {
      pill.setAttribute("aria-expanded", nextOpen ? "true" : "false");
    }
    if (pill.classList && typeof pill.classList.toggle === "function") {
      pill.classList.toggle("active", nextOpen);
    }
    return nextOpen;
  }

  function ensurePackRosterTab(doc, bridge, win) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return null;
    const drawer = d.getElementById("sideDrawer");
    if (!drawer) return null;
    const tabsBar = queryOne(drawer, ".drawer-tabs");
    if (!tabsBar) return null;

    let tabBtn = d.getElementById("drawerTabRoster");
    if (!tabBtn && typeof d.createElement === "function") {
      tabBtn = d.createElement("button");
      tabBtn.id = "drawerTabRoster";
      tabBtn.type = "button";
      tabBtn.className = "drawer-tab td-drawer-roster-tab";
      // Intentionally uses data-td-dtab (NOT data-dtab) to preserve Classic drawer invariants.
      if (typeof tabBtn.setAttribute === "function") {
        tabBtn.setAttribute("data-td-dtab", "roster");
        tabBtn.setAttribute("role", "tab");
        tabBtn.setAttribute("aria-selected", "false");
        tabBtn.setAttribute("aria-controls", "drawerRosterBody");
      }
      tabBtn.innerHTML = 'Roster <span class="count-pill" id="drawerRosterBadge" style="display:none;margin-left:2px">0</span>';
      tabsBar.appendChild(tabBtn);
    }

    let bodyEl = d.getElementById("drawerRosterBody");
    if (!bodyEl && typeof d.createElement === "function") {
      bodyEl = d.createElement("div");
      bodyEl.id = "drawerRosterBody";
      bodyEl.className = "drawer-body td-drawer-roster-body";
      if (typeof bodyEl.setAttribute === "function") {
        bodyEl.setAttribute("data-td-dbody", "roster");
        bodyEl.setAttribute("role", "tabpanel");
      }
      if (bodyEl.style) bodyEl.style.display = "none";
      drawer.appendChild(bodyEl);
    }

    if (tabBtn && typeof tabBtn.addEventListener === "function" && getAttr(tabBtn, "data-td-bound") !== "1") {
      tabBtn.setAttribute("data-td-bound", "1");
      tabBtn.addEventListener("click", function () {
        openPackRosterTab(d, bridge, win);
      });
    }

    // Clicking any of the 5 Classic drawer tabs deactivates the Team Den Roster tab.
    const classicTabs = queryAll(tabsBar, ".drawer-tab[data-dtab]");
    for (let i = 0; i < classicTabs.length; i += 1) {
      const cTab = classicTabs[i];
      if (cTab && typeof cTab.addEventListener === "function" && getAttr(cTab, "data-td-roster-deact") !== "1") {
        cTab.setAttribute("data-td-roster-deact", "1");
        cTab.addEventListener("click", function () {
          deactivatePackRosterTab(d);
        });
      }
    }

    if (bodyEl && typeof bodyEl.addEventListener === "function" && getAttr(bodyEl, "data-td-bound") !== "1") {
      bodyEl.setAttribute("data-td-bound", "1");
      bodyEl.addEventListener("click", function (ev) {
        const target = ev && ev.target ? ev.target : null;
        const row = target && typeof target.closest === "function" ? target.closest("[data-roster-session]") : null;
        if (!row) return;
        const sid = getAttr(row, "data-roster-session");
        const br = resolveBridge(bridge, win);
        if (sid && br && typeof br.selectSession === "function") {
          br.selectSession(sid);
        }
      });
    }

    return { tabBtn: tabBtn, bodyEl: bodyEl };
  }

  function deactivatePackRosterTab(doc) {
    const d = resolveDoc(doc);
    _rosterActive = false;
    if (!d || typeof d.getElementById !== "function") return;
    const tabBtn = d.getElementById("drawerTabRoster");
    const bodyEl = d.getElementById("drawerRosterBody");
    const hdrBtn = d.getElementById("tdHdrRosterBtn");
    if (tabBtn) {
      if (tabBtn.classList && typeof tabBtn.classList.remove === "function") tabBtn.classList.remove("active");
      if (typeof tabBtn.setAttribute === "function") tabBtn.setAttribute("aria-selected", "false");
    }
    if (bodyEl && bodyEl.style) bodyEl.style.display = "none";
    if (hdrBtn) {
      if (hdrBtn.classList && typeof hdrBtn.classList.remove === "function") hdrBtn.classList.remove("active");
      if (typeof hdrBtn.setAttribute === "function") hdrBtn.setAttribute("aria-pressed", "false");
    }
  }

  function renderPackRoster(doc, bridge, win, fleetOverride) {
    const d = resolveDoc(doc);
    if (!d) return null;
    const parts = ensurePackRosterTab(d, bridge, win);
    if (!parts || !parts.bodyEl) return null;

    const br = resolveBridge(bridge, win);
    const sessions = br && typeof br.getSessions === "function" ? br.getSessions() : [];
    const activeId = br && typeof br.getActiveId === "function" ? br.getActiveId() : "";
    const activeProjectId = br && typeof br.getActiveProjectId === "function" ? br.getActiveProjectId() : "";
    const snap = fleetOverride || _cachedFleetSnap || (br && typeof br.getFleetSnapshot === "function" ? br.getFleetSnapshot() : null);

    const data = buildPackRosterData(sessions, snap, {
      activeId: activeId,
      activeProjectId: activeProjectId,
    });

    parts.bodyEl.innerHTML = renderPackRosterHtml(data);

    const drawerBadge = typeof d.getElementById === "function" ? d.getElementById("drawerRosterBadge") : null;
    if (drawerBadge) {
      drawerBadge.textContent = String(data.onlineCount);
      if (drawerBadge.style) drawerBadge.style.display = data.onlineCount > 0 ? "" : "none";
    }
    const hdrBadge = typeof d.getElementById === "function" ? d.getElementById("tdHdrRosterBadge") : null;
    if (hdrBadge) {
      hdrBadge.textContent = String(data.onlineCount);
      if (hdrBadge.style) hdrBadge.style.display = data.onlineCount > 0 ? "" : "none";
    }

    return data;
  }

  function maybeRefreshFleetSnapshot(doc, bridge, win) {
    const w = resolveWin(win);
    const fetchFn = (w && typeof w.fetch === "function") ? w.fetch.bind(w) : (typeof fetch === "function" ? fetch : null);
    if (!fetchFn || _fleetFetchInFlight) return;
    if ((Date.now() - _lastFleetFetchMs) < FLEET_REFRESH_TTL_MS) return;

    _fleetFetchInFlight = true;
    _lastFleetFetchMs = Date.now();
    try {
      fetchFn("/api/fleet/snapshot", { cache: "no-store" })
        .then(function (res) { return res && res.ok ? res.json() : null; })
        .then(function (json) {
          if (json && typeof json === "object") {
            _cachedFleetSnap = json;
            if (_rosterActive) renderPackRoster(doc, bridge, win, json);
          }
        })
        .catch(function () {})
        .finally(function () { _fleetFetchInFlight = false; });
    } catch (_) {
      _fleetFetchInFlight = false;
    }
  }

  function openPackRosterTab(doc, bridge, win) {
    const d = resolveDoc(doc);
    if (!d || !isTeamDenActive(d)) return false;
    const parts = ensurePackRosterTab(d, bridge, win);
    if (!parts || !parts.tabBtn || !parts.bodyEl) return false;

    const br = resolveBridge(bridge, win);
    const drawer = typeof d.getElementById === "function" ? d.getElementById("sideDrawer") : null;
    if (br && typeof br.setDrawerOpen === "function") {
      br.setDrawerOpen(true);
    } else if (drawer && drawer.classList && typeof drawer.classList.add === "function") {
      drawer.classList.add("open");
    }

    if (drawer) {
      const classicTabs = queryAll(drawer, ".drawer-tab[data-dtab]");
      for (let i = 0; i < classicTabs.length; i += 1) {
        const t = classicTabs[i];
        if (t.classList && typeof t.classList.remove === "function") t.classList.remove("active");
        if (typeof t.setAttribute === "function") t.setAttribute("aria-selected", "false");
      }
      const classicBodies = queryAll(drawer, ".drawer-body[data-dbody]");
      for (let j = 0; j < classicBodies.length; j += 1) {
        if (classicBodies[j].style) classicBodies[j].style.display = "none";
      }
      if (drawer.classList && typeof drawer.classList.remove === "function") {
        drawer.classList.remove("is-side-tab");
      }
    }

    const refreshBtn = typeof d.getElementById === "function" ? d.getElementById("refreshDiffBtn") : null;
    if (refreshBtn && refreshBtn.style) refreshBtn.style.display = "none";

    if (parts.tabBtn.classList && typeof parts.tabBtn.classList.add === "function") {
      parts.tabBtn.classList.add("active");
    }
    if (typeof parts.tabBtn.setAttribute === "function") {
      parts.tabBtn.setAttribute("aria-selected", "true");
    }
    if (parts.bodyEl.style) parts.bodyEl.style.display = "flex";

    const hdrBtn = typeof d.getElementById === "function" ? d.getElementById("tdHdrRosterBtn") : null;
    if (hdrBtn) {
      if (hdrBtn.classList && typeof hdrBtn.classList.add === "function") hdrBtn.classList.add("active");
      if (typeof hdrBtn.setAttribute === "function") hdrBtn.setAttribute("aria-pressed", "true");
    }

    _rosterActive = true;
    renderPackRoster(d, bridge, win);
    maybeRefreshFleetSnapshot(d, bridge, win);
    return true;
  }

  // --- Team Den Channels mount sync (wp-m2a.3 Phase 2) ------------------------
  //
  // The channels module (team-den-channels.js) loads before this file in
  // index.html and never self-initializes. The layout lifecycle owns its
  // mount: Team Den activation mounts it, Classic unmounts it. Every call is
  // defensive — a missing or failing channels module must never break the
  // Phase 2 lifecycle.

  function channelsMountKey(win) {
    const api = win && win.WolfeDenTeamDenChannels;
    if (api && typeof api.MOUNT_KEY === "string" && api.MOUNT_KEY) return api.MOUNT_KEY;
    return "_wolfedenTeamDenChannelsMount";
  }

  function syncChannelsMount(doc, bridge, win, active) {
    const w = resolveWin(win);
    const d = resolveDoc(doc);
    if (!w || !d) return false;
    const api = w.WolfeDenTeamDenChannels;
    if (!api || typeof api !== "object") return false;
    try {
      if (active) {
        if (typeof api.mountTeamDenChannels !== "function") return false;
        return Boolean(api.mountTeamDenChannels(d, w, { bridge: resolveBridge(bridge, w) }));
      }
      if (typeof api.unmountTeamDenChannels === "function") {
        return Boolean(api.unmountTeamDenChannels(w));
      }
    } catch (_) {
      return false;
    }
    return false;
  }

  function syncChannelsSidebar(doc, bridge, win) {
    const w = resolveWin(win);
    if (!w) return false;
    const handle = w[channelsMountKey(w)];
    if (!handle || typeof handle.refreshSidebar !== "function") return false;
    try {
      handle.refreshSidebar();
      return true;
    } catch (_) {
      return false;
    }
  }

  function handleLayoutModeChanged(doc, bridge, win) {
    const d = resolveDoc(doc);
    if (!d) return;
    const teamDen = isTeamDenActive(d);
    const br = resolveBridge(bridge, win);

    if (!teamDen) {
      toggleCockpitPopover(d, false);
      const wasRoster = _rosterActive;
      deactivatePackRosterTab(d);
      if (wasRoster && typeof d.getElementById === "function") {
        const fallbackTab = d.getElementById("drawerTabArtifacts");
        if (fallbackTab && typeof fallbackTab.click === "function") fallbackTab.click();
      }
      const sessionList = typeof d.getElementById === "function" ? d.getElementById("sessionList") : null;
      if (sessionList && typeof sessionList.removeAttribute === "function") {
        sessionList.removeAttribute("data-td-enhanced");
      }
      syncChannelsMount(d, bridge, win, false);
      if (br && typeof br.forceSidebarRerender === "function") {
        br.forceSidebarRerender();
      }
      return;
    }

    ensurePackRosterTab(d, br, win);
    syncHeaderHealthPill(d);
    syncChannelsMount(d, br, win, true);
    enhanceSidebar(d, br, resolveStorage(null, win));
    renderPackRoster(d, br, win);
    syncChannelsSidebar(d, br, win);
  }

  function scheduleSidebarSync(doc, bridge, win) {
    if (_syncing || _sidebarTimer !== null) return;
    const w = resolveWin(win);
    const setT = (w && typeof w.setTimeout === "function") ? w.setTimeout.bind(w) : setTimeout;
    _sidebarTimer = setT(function () {
      _sidebarTimer = null;
      if (isTeamDenActive(doc)) {
        enhanceSidebar(doc, bridge, resolveStorage(null, w));
        renderPackRoster(doc, bridge, win);
        syncChannelsSidebar(doc, bridge, w);
      }
    }, 0);
  }

  function wireControls(doc, bridge, win) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return;

    // 1. Hub shortcuts (Inbox, Tasks, Command, Settings)
    const hubNav = d.getElementById("tdHubShortcuts");
    if (hubNav && typeof hubNav.addEventListener === "function" && getAttr(hubNav, "data-td-bound") !== "1") {
      hubNav.setAttribute("data-td-bound", "1");
      hubNav.addEventListener("click", function (ev) {
        const target = ev && ev.target ? ev.target : null;
        const btn = target && typeof target.closest === "function" ? target.closest("[data-td-hub]") : null;
        if (!btn) return;
        const dest = getAttr(btn, "data-td-hub");
        const br = resolveBridge(bridge, win);
        const viewMap = { inbox: "inbox", tasks: "tasks", fleet: "command", command: "command", settings: "settings" };
        const viewName = viewMap[dest];
        if (!viewName) return;
        if (br && typeof br.switchView === "function") {
          br.switchView(viewName);
        } else {
          const fallbackBtn = queryOne(d, '[data-view="' + viewName + '"]');
          if (fallbackBtn && typeof fallbackBtn.click === "function") fallbackBtn.click();
        }
      });
    }

    // 2. Slim pane back-bars (Team Den only) so no page is a dead-end now
    //    that #navTabs is hidden. Delegated on #appSidebar.
    const sidebarRoot = d.getElementById("appSidebar");
    if (sidebarRoot && typeof sidebarRoot.addEventListener === "function" && getAttr(sidebarRoot, "data-td-quick-back-bound") !== "1") {
      sidebarRoot.setAttribute("data-td-quick-back-bound", "1");
      sidebarRoot.addEventListener("click", function (ev) {
        const target = ev && ev.target ? ev.target : null;
        const btn = target && typeof target.closest === "function" ? target.closest(".td-pane-back-bar [data-quick-view]") : null;
        if (!btn) return;
        const dest = getAttr(btn, "data-quick-view") || "threads";
        const br = resolveBridge(bridge, win);
        if (br && typeof br.switchView === "function") {
          br.switchView(dest);
        } else {
          const fallbackBtn = queryOne(d, '[data-view="' + dest + '"]');
          if (fallbackBtn && typeof fallbackBtn.click === "function") fallbackBtn.click();
        }
      });
    }

    // 3. Filters > collapsible (Team Den only; hidden in Classic via CSS)
    const store = resolveStorage(null, win);
    const filtersToggle = d.getElementById("tdFiltersToggleBtn");
    if (filtersToggle && typeof filtersToggle.addEventListener === "function" && getAttr(filtersToggle, "data-td-bound") !== "1") {
      filtersToggle.setAttribute("data-td-bound", "1");
      filtersToggle.addEventListener("click", function () {
        const next = !readFiltersOpen(store);
        setFiltersOpen(next, d, store);
        if (next) {
          const search = d.getElementById("searchInput");
          if (search && typeof search.focus === "function") {
            try { search.focus(); } catch (_) {}
          }
        }
      });
    }

    const filtersReset = d.getElementById("tdFiltersResetBtn");
    if (filtersReset && typeof filtersReset.addEventListener === "function" && getAttr(filtersReset, "data-td-bound") !== "1") {
      filtersReset.setAttribute("data-td-bound", "1");
      filtersReset.addEventListener("click", function () {
        resetFilters(d, store);
      });
    }

    // Keep the active-filter badge live as the user edits search/selects/toggles.
    const filterSources = ["searchInput", "roleFilter", "sourceFilter", "favFilterBtn", "archiveFilterBtn"];
    for (let fi = 0; fi < filterSources.length; fi += 1) {
      const node = d.getElementById(filterSources[fi]);
      if (!node || typeof node.addEventListener !== "function" || getAttr(node, "data-td-filter-bound") === "1") continue;
      node.setAttribute("data-td-filter-bound", "1");
      ["input", "change", "click"].forEach(function (type) {
        node.addEventListener(type, function () {
          scheduleFiltersSync(d, win, store);
        });
      });
    }
    syncFiltersUI(d, store);

    // 4. Unified header Health + Pulse pill
    const healthPill = d.getElementById("tdHeaderHealthPill");
    if (healthPill && typeof healthPill.addEventListener === "function" && getAttr(healthPill, "data-td-bound") !== "1") {
      healthPill.setAttribute("data-td-bound", "1");
      healthPill.addEventListener("click", function (ev) {
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        toggleCockpitPopover(d);
      });
    }

    // 5. Header Pack Roster button
    const rosterBtn = d.getElementById("tdHdrRosterBtn");
    if (rosterBtn && typeof rosterBtn.addEventListener === "function" && getAttr(rosterBtn, "data-td-bound") !== "1") {
      rosterBtn.setAttribute("data-td-bound", "1");
      rosterBtn.addEventListener("click", function () {
        const drawer = d.getElementById("sideDrawer");
        const drawerOpen = Boolean(drawer && hasClass(drawer, "open"));
        if (drawerOpen && _rosterActive) {
          const br = resolveBridge(bridge, win);
          if (br && typeof br.setDrawerOpen === "function") br.setDrawerOpen(false);
          else if (drawer && drawer.classList) drawer.classList.remove("open");
          deactivatePackRosterTab(d);
        } else {
          openPackRosterTab(d, bridge, win);
        }
      });
    }

    // 6. Global Escape & outside-click dismissal for Cockpit popover
    if (!_globalListenersBound && typeof d.addEventListener === "function") {
      _globalListenersBound = true;
      d.addEventListener("keydown", function (ev) {
        if (ev && ev.key === "Escape") {
          const strip = d.getElementById("cockpitHealthStrip");
          if (strip && hasClass(strip, "td-cockpit-popover-open")) {
            toggleCockpitPopover(d, false);
          }
        }
      });
      d.addEventListener("click", function (ev) {
        const strip = d.getElementById("cockpitHealthStrip");
        if (!strip || !hasClass(strip, "td-cockpit-popover-open")) return;
        const target = ev && ev.target ? ev.target : null;
        if (!target) return;
        const pill = d.getElementById("tdHeaderHealthPill");
        if (typeof strip.contains === "function" && strip.contains(target)) return;
        if (pill && typeof pill.contains === "function" && pill.contains(target)) return;
        toggleCockpitPopover(d, false);
      });
    }
  }

  function initTeamDenPhase2(doc, win, bridge) {
    const d = resolveDoc(doc);
    const w = resolveWin(win);
    if (!d) return null;

    wireControls(d, bridge, w);
    ensurePackRosterTab(d, bridge, w);
    syncHeaderHealthPill(d);

    if (isTeamDenActive(d)) {
      syncChannelsMount(d, bridge, w, true);
      enhanceSidebar(d, bridge, resolveStorage(null, w));
      renderPackRoster(d, bridge, w);
      syncChannelsSidebar(d, bridge, w);
    }

    const MO = (w && typeof w.MutationObserver === "function")
      ? w.MutationObserver
      : (typeof MutationObserver === "function" ? MutationObserver : null);

    if (MO && d.documentElement) {
      if (_layoutObserver && typeof _layoutObserver.disconnect === "function") {
        _layoutObserver.disconnect();
      }
      _layoutObserver = new MO(function (records) {
        // data-layout switches remount the whole Team Den shell; data-ui-mode
        // (Standard <-> Power) only re-renders the channels sidebar (quiet-fold
        // + labels) live, without unmounting/remounting (wp-m2a.3 review fix).
        let layoutChanged = false;
        let uiModeChanged = false;
        for (let i = 0; i < (records || []).length; i += 1) {
          const name = records[i] ? records[i].attributeName : "";
          if (name === "data-layout") layoutChanged = true;
          else if (name === "data-ui-mode") uiModeChanged = true;
        }
        if (layoutChanged) {
          handleLayoutModeChanged(d, bridge, w);
        } else if (uiModeChanged) {
          syncChannelsSidebar(d, bridge, w);
        }
      });
      _layoutObserver.observe(d.documentElement, {
        attributes: true,
        attributeFilter: ["data-layout", "data-ui-mode"],
      });
    }

    const strip = typeof d.getElementById === "function" ? d.getElementById("cockpitHealthStrip") : null;
    if (MO && strip) {
      if (_cockpitObserver && typeof _cockpitObserver.disconnect === "function") {
        _cockpitObserver.disconnect();
      }
      _cockpitObserver = new MO(function () {
        syncHeaderHealthPill(d);
        syncHubShortcutBadges(d);
      });
      _cockpitObserver.observe(strip, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
        attributeFilter: ["class", "style"],
      });
    }

    return {
      active: isTeamDenActive(d),
    };
  }

  function onSidebarRendered(doc, bridge, win) {
    const d = resolveDoc(doc);
    if (!d) return;
    syncHubShortcutBadges(d);
    if (!isTeamDenActive(d)) return;
    const sessionList = typeof d.getElementById === "function" ? d.getElementById("sessionList") : null;
    if (sessionList && typeof sessionList.removeAttribute === "function") {
      sessionList.removeAttribute("data-td-enhanced");
    }
    scheduleSidebarSync(d, bridge, win);
  }

  // Auto-initialize in browser environments only (never during Node require()).
  if (typeof document !== "undefined" && typeof window !== "undefined") {
    if (document.readyState === "loading" && typeof document.addEventListener === "function") {
      document.addEventListener("DOMContentLoaded", function () {
        initTeamDenPhase2(document, window);
      });
    } else {
      initTeamDenPhase2(document, window);
    }
  }

  return {
    SECTION_COLLAPSE_LS_KEY: SECTION_COLLAPSE_LS_KEY,
    FILTERS_OPEN_LS_KEY: FILTERS_OPEN_LS_KEY,
    ONLINE_RECENCY_MS: ONLINE_RECENCY_MS,
    escHtml: escHtml,
    classifyPresenceState: classifyPresenceState,
    classifyPresenceFromRow: classifyPresenceFromRow,
    computeMonogram: computeMonogram,
    groupSidebarItems: groupSidebarItems,
    computeHeaderHealthSummary: computeHeaderHealthSummary,
    buildPackRosterData: buildPackRosterData,
    renderPackRosterHtml: renderPackRosterHtml,
    enhanceSidebar: enhanceSidebar,
    syncHubShortcutBadges: syncHubShortcutBadges,
    syncHeaderHealthPill: syncHeaderHealthPill,
    readFiltersOpen: readFiltersOpen,
    writeFiltersOpen: writeFiltersOpen,
    countActiveFilters: countActiveFilters,
    syncFiltersUI: syncFiltersUI,
    setFiltersOpen: setFiltersOpen,
    resetFilters: resetFilters,
    toggleCockpitPopover: toggleCockpitPopover,
    ensurePackRosterTab: ensurePackRosterTab,
    openPackRosterTab: openPackRosterTab,
    deactivatePackRosterTab: deactivatePackRosterTab,
    renderPackRoster: renderPackRoster,
    handleLayoutModeChanged: handleLayoutModeChanged,
    onSidebarRendered: onSidebarRendered,
    initTeamDenPhase2: initTeamDenPhase2,
  };
});
