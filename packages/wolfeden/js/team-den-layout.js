/* WolfeDen Team Den Layout Mode Phase 1 module (wp-06a.14)
 * Opt-in, persisted layout mode ("classic" default vs "team-den") with
 * Cozy/Compact density toggle, consecutive-message grouping, and casual
 * cross-chat origin pills.
 *
 * Dual-runtime UMD:
 *   - Browser: window.WolfeDenTeamDenLayout
 *   - Node.js: module.exports
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenTeamDenLayout = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const LAYOUT_LS_KEY = "wolfeden_layout_mode";
  const DENSITY_LS_KEY = "wolfeden_layout_density";
  const MODES = Object.freeze({
    CLASSIC: "classic",
    TEAM_DEN: "team-den",
  });
  const DENSITIES = Object.freeze({
    COZY: "cozy",
    COMPACT: "compact",
  });
  const GROUP_WINDOW_MS = 7 * 60 * 1000;

  const TEAM_DEN_ALIASES = Object.freeze([
    "team-den",
    "teamden",
    "team",
    "slack",
    "discord",
  ]);

  const KIND_META_TOKENS = Object.freeze([
    "bridge",
    "bridge reply",
    "callback",
    "mention",
    "agent",
  ]);

  const STATUS_META_TOKENS = Object.freeze([
    "done",
    "ok",
    "failed",
    "error",
    "running",
    "queued",
    "pending",
    "sent",
    "timeout",
    "urgent",
    "high",
    "low",
    "normal",
    "critical",
    "p0",
    "p1",
    "p2",
    "p3",
  ]);

  const DURATION_RE = /^\d+(?:\.\d+)?\s*(?:ms|s|m|h|d)(?:\s+\d+(?:\.\d+)?\s*(?:ms|s|m|h))?$/i;

  let _enhancing = false;
  let _observer = null;
  let _observerTarget = null;
  let _enhanceTimer = null;

  function normalizeLayoutMode(raw) {
    const val = String(raw === null || raw === undefined ? "" : raw).trim().toLowerCase();
    return TEAM_DEN_ALIASES.indexOf(val) !== -1 ? MODES.TEAM_DEN : MODES.CLASSIC;
  }

  function normalizeDensity(raw) {
    const val = String(raw === null || raw === undefined ? "" : raw).trim().toLowerCase();
    return val === DENSITIES.COMPACT ? DENSITIES.COMPACT : DENSITIES.COZY;
  }

  function resolveStorage(explicit) {
    if (explicit && typeof explicit.getItem === "function" && typeof explicit.setItem === "function") {
      return explicit;
    }
    try {
      if (typeof localStorage !== "undefined" && localStorage) return localStorage;
    } catch (_) {}
    return null;
  }

  function readLayoutMode(storage) {
    const store = resolveStorage(storage);
    if (!store) return MODES.CLASSIC;
    try {
      return normalizeLayoutMode(store.getItem(LAYOUT_LS_KEY));
    } catch (_) {
      return MODES.CLASSIC;
    }
  }

  function writeLayoutMode(mode, storage) {
    const normalized = normalizeLayoutMode(mode);
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      store.setItem(LAYOUT_LS_KEY, normalized);
      return true;
    } catch (_) {
      return false;
    }
  }

  function readDensity(storage) {
    const store = resolveStorage(storage);
    if (!store) return DENSITIES.COZY;
    try {
      return normalizeDensity(store.getItem(DENSITY_LS_KEY));
    } catch (_) {
      return DENSITIES.COZY;
    }
  }

  function writeDensity(density, storage) {
    const normalized = normalizeDensity(density);
    const store = resolveStorage(storage);
    if (!store) return false;
    try {
      store.setItem(DENSITY_LS_KEY, normalized);
      return true;
    } catch (_) {
      return false;
    }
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

  function getAttr(node, name) {
    if (!node || typeof node.getAttribute !== "function") return "";
    const val = node.getAttribute(name);
    return val === null || val === undefined ? "" : String(val);
  }

  function queryOne(node, selector) {
    if (!node || typeof node.querySelector !== "function") return null;
    try {
      return node.querySelector(selector);
    } catch (_) {
      return null;
    }
  }

  function getTextContent(node) {
    if (!node) return "";
    const raw = node.textContent;
    return raw === null || raw === undefined ? "" : String(raw).trim();
  }

  function extractProjectFromMeta(metaText) {
    const raw = String(metaText === null || metaText === undefined ? "" : metaText).trim();
    if (!raw) return "";
    const parts = raw.split(/\u00b7|\|/).map(function (p) { return p.trim(); }).filter(Boolean);
    for (let i = 0; i < parts.length; i += 1) {
      const part = parts[i];
      const lower = part.toLowerCase();
      if (lower.indexOf("origin:") === 0) {
        const originVal = part.slice(7).trim().replace(/^#+/, "");
        if (originVal) return originVal;
      }
    }
    for (let j = 0; j < parts.length; j += 1) {
      const p = parts[j];
      const pl = p.toLowerCase();
      if (!p || p.charAt(0) === "@") continue;
      if (KIND_META_TOKENS.indexOf(pl) !== -1) continue;
      if (STATUS_META_TOKENS.indexOf(pl) !== -1) continue;
      if (DURATION_RE.test(p)) continue;
      if (/^[a-z0-9][a-z0-9._/-]*$/i.test(p) && /[a-z]/i.test(p)) {
        return p.replace(/^#+/, "");
      }
    }
    return "";
  }

  function formatCasualOriginLabel(metaText, senderKind) {
    const rawMeta = String(metaText === null || metaText === undefined ? "" : metaText).trim();
    const kind = String(senderKind === null || senderKind === undefined ? "" : senderKind).trim().toLowerCase();
    const project = extractProjectFromMeta(rawMeta);
    if (project) {
      return "from #" + project;
    }
    const lowerMeta = rawMeta.toLowerCase();
    if (kind === "bridge_dispatch" || kind === "bridge_reply" || lowerMeta.indexOf("bridge") !== -1) {
      return "from Bridge";
    }
    if (kind === "beta_callback" || lowerMeta.indexOf("callback") !== -1) {
      return "Pup update";
    }
    if (kind === "mention_consult" || lowerMeta.indexOf("mention") !== -1) {
      return "Mention";
    }
    return "Agent";
  }

  function classifyMessageNode(node) {
    if (!node || typeof node !== "object") {
      return { groupable: false, senderKey: "", kind: "other", isDecision: false, isOptimistic: false };
    }
    if (typeof node.nodeType === "number" && node.nodeType !== 1) {
      return { groupable: false, senderKey: "", kind: "other", isDecision: false, isOptimistic: false };
    }

    const isUser = hasClass(node, "msg-user");
    const isDecision = isUser && hasClass(node, "msg-decision");
    const isOptimistic = hasClass(node, "msg-optimistic");

    if (isDecision) {
      return {
        groupable: false,
        senderKey: "decision",
        kind: "decision",
        isDecision: true,
        isOptimistic: isOptimistic,
      };
    }

    if (isUser) {
      return {
        groupable: true,
        senderKey: "user:you",
        kind: "user",
        isDecision: false,
        isOptimistic: isOptimistic,
      };
    }

    if (hasClass(node, "msg-assistant")) {
      const nameEl = queryOne(node, ".msg-sender-name");
      const senderNameLower = getTextContent(nameEl).toLowerCase() || "assistant";
      return {
        groupable: true,
        senderKey: "assistant:" + senderNameLower,
        kind: "assistant",
        isDecision: false,
        isOptimistic: false,
      };
    }

    if (hasClass(node, "msg-agent")) {
      const senderKind = (getAttr(node, "data-sender-kind").trim().toLowerCase() || "agent");
      const nameEl = queryOne(node, ".msg-sender-name");
      const senderNameLower = getTextContent(nameEl).toLowerCase() || "agent";
      const metaEl = queryOne(node, ".msg-agent-meta");
      const project = getAttr(node, "data-sender-project").trim().toLowerCase() ||
        extractProjectFromMeta(getTextContent(metaEl)).toLowerCase();
      const result = {
        groupable: true,
        senderKey: "agent:" + senderKind + ":" + senderNameLower,
        kind: "agent",
        senderKind: senderKind,
        isDecision: false,
        isOptimistic: false,
      };
      if (project) result.project = project;
      return result;
    }

    return {
      groupable: false,
      senderKey: "",
      kind: "other",
      isDecision: false,
      isOptimistic: false,
    };
  }

  function parseTimestampMs(rawText) {
    const raw = String(rawText === null || rawText === undefined ? "" : rawText).trim();
    if (!raw) return NaN;
    if (/^-?\d+(?:\.\d+)?$/.test(raw)) {
      const num = Number(raw);
      return Number.isFinite(num) ? num : NaN;
    }
    const clockMatch = raw.match(/^(?:today\s+)?(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(am|pm)?$/i);
    if (clockMatch) {
      let hours = parseInt(clockMatch[1], 10);
      const mins = parseInt(clockMatch[2], 10);
      const secs = clockMatch[3] ? parseInt(clockMatch[3], 10) : 0;
      const meridiem = clockMatch[4] ? clockMatch[4].toLowerCase() : "";
      if (meridiem === "pm" && hours < 12) hours += 12;
      if (meridiem === "am" && hours === 12) hours = 0;
      if (hours >= 0 && hours <= 23 && mins >= 0 && mins <= 59 && secs >= 0 && secs <= 59) {
        return (((hours * 60) + mins) * 60 + secs) * 1000;
      }
      return NaN;
    }
    const parsed = Date.parse(raw);
    return Number.isFinite(parsed) ? parsed : NaN;
  }

  function extractNodeTimestampMs(node) {
    const attrTs = getAttr(node, "data-ts-ms") || getAttr(node, "data-timestamp");
    if (attrTs) {
      const parsedAttr = parseTimestampMs(attrTs);
      if (Number.isFinite(parsedAttr)) return parsedAttr;
    }
    const tsEl = queryOne(node, ".ts");
    if (tsEl) {
      return parseTimestampMs(getTextContent(tsEl));
    }
    return NaN;
  }

  function computeGroupingIndices(entries) {
    if (!Array.isArray(entries)) return [];
    const grouped = new Array(entries.length);
    for (let i = 0; i < entries.length; i += 1) {
      if (i === 0) {
        grouped[i] = false;
        continue;
      }
      const curr = entries[i];
      const prev = entries[i - 1];
      if (!curr || !prev || !curr.groupable || !prev.groupable) {
        grouped[i] = false;
        continue;
      }
      if (!curr.senderKey || curr.senderKey !== prev.senderKey) {
        grouped[i] = false;
        continue;
      }
      if ((curr.project || prev.project) && String(curr.project || "") !== String(prev.project || "")) {
        grouped[i] = false;
        continue;
      }
      const currTs = curr.tsMs;
      const prevTs = prev.tsMs;
      if (Number.isFinite(currTs) && Number.isFinite(prevTs)) {
        grouped[i] = Math.abs(currTs - prevTs) <= GROUP_WINDOW_MS;
      } else {
        grouped[i] = true;
      }
    }
    return grouped;
  }

  function resolveDoc(doc) {
    if (doc) return doc;
    if (typeof document !== "undefined" && document) return document;
    return null;
  }

  function syncModeButton(doc, mode) {
    const btn = doc && typeof doc.getElementById === "function"
      ? doc.getElementById("layoutModeToggleBtn")
      : null;
    if (!btn) return;
    const isTeamDen = mode === MODES.TEAM_DEN;
    if (typeof btn.setAttribute === "function") {
      btn.setAttribute("aria-pressed", isTeamDen ? "true" : "false");
      btn.setAttribute(
        "title",
        isTeamDen
          ? "Switch to Classic 1:1 bubble layout"
          : "Switch to Team Den collaborative layout"
      );
      btn.setAttribute(
        "aria-label",
        isTeamDen ? "Switch to Classic layout" : "Switch to Team Den layout"
      );
    }
    const labelEl = queryOne(btn, ".layout-mode-label");
    if (labelEl) {
      labelEl.textContent = isTeamDen ? "Classic" : "Team Den";
    }
  }

  function syncDensityButton(doc, density) {
    const btn = doc && typeof doc.getElementById === "function"
      ? doc.getElementById("hdrLayoutDensityBtn")
      : null;
    if (!btn) return;
    const isCompact = density === DENSITIES.COMPACT;
    if (typeof btn.setAttribute === "function") {
      btn.setAttribute("aria-pressed", isCompact ? "true" : "false");
      btn.setAttribute(
        "title",
        isCompact
          ? "Density: Compact — click to switch to Cozy"
          : "Density: Cozy — click to switch to Compact"
      );
      btn.setAttribute(
        "aria-label",
        isCompact
          ? "Message density Compact, switch to Cozy"
          : "Message density Cozy, switch to Compact"
      );
    }
    const labelEl = queryOne(btn, ".td-density-label");
    if (labelEl) {
      labelEl.textContent = isCompact ? "Compact" : "Cozy";
    } else if (typeof btn.textContent !== "undefined") {
      btn.textContent = isCompact ? "Compact" : "Cozy";
    }
  }

  function setClassToggle(el, className, force) {
    if (!el || !el.classList || typeof el.classList.toggle !== "function") return;
    el.classList.toggle(className, Boolean(force));
  }

  function enhanceThreadTimeline(doc) {
    const d = resolveDoc(doc);
    if (!d || _enhancing) return { active: false, enhanced: 0, grouped: 0 };
    const threadInner = typeof d.getElementById === "function"
      ? d.getElementById("threadInner")
      : null;
    if (!threadInner) return { active: false, enhanced: 0, grouped: 0 };

    const html = d.documentElement || null;
    const isTeamDen = html
      ? getAttr(html, "data-layout") === MODES.TEAM_DEN || hasClass(html, "layout-team-den")
      : false;

    const children = threadInner.children ? Array.prototype.slice.call(threadInner.children) : [];
    let enhancedCount = 0;
    let groupedCount = 0;

    _enhancing = true;
    try {
      if (!isTeamDen) {
        for (let c = 0; c < children.length; c += 1) {
          const child = children[c];
          if (child && typeof child.removeAttribute === "function") {
            if (getAttr(child, "data-team-grouped")) child.removeAttribute("data-team-grouped");
            if (getAttr(child, "data-gutter-ts")) child.removeAttribute("data-gutter-ts");
          }
        }
        return { active: false, enhanced: 0, grouped: 0 };
      }

      const entries = children.map(function (child) {
        const info = classifyMessageNode(child);
        info.tsMs = info.groupable ? extractNodeTimestampMs(child) : NaN;
        return info;
      });
      const groupedFlags = computeGroupingIndices(entries);

      for (let i = 0; i < children.length; i += 1) {
        const child = children[i];
        const info = entries[i];
        if (!child) continue;

        if (groupedFlags[i]) {
          if (typeof child.setAttribute === "function" && getAttr(child, "data-team-grouped") !== "1") {
            child.setAttribute("data-team-grouped", "1");
          }
          groupedCount += 1;
        } else if (typeof child.removeAttribute === "function" && getAttr(child, "data-team-grouped")) {
          child.removeAttribute("data-team-grouped");
        }

        if (!info.groupable) continue;
        enhancedCount += 1;

        const tsEl = queryOne(child, ".ts");
        const tsText = getTextContent(tsEl);
        if (tsText && typeof child.setAttribute === "function" && getAttr(child, "data-gutter-ts") !== tsText) {
          child.setAttribute("data-gutter-ts", tsText);
        }

        const roleLeft = queryOne(child, ".msg-role-left");
        if (!roleLeft) continue;

        if (info.kind === "user" && !info.isDecision) {
          if (!queryOne(roleLeft, ".td-user-avatar") && typeof d.createElement === "function") {
            const avatar = d.createElement("span");
            avatar.className = "msg-avatar td-user-avatar";
            if (typeof avatar.setAttribute === "function") {
              avatar.setAttribute("aria-hidden", "true");
            }
            avatar.textContent = "Y";
            const senderName = queryOne(roleLeft, ".msg-sender-name");
            if (senderName && typeof roleLeft.insertBefore === "function") {
              roleLeft.insertBefore(avatar, senderName);
            } else if (typeof roleLeft.appendChild === "function") {
              roleLeft.appendChild(avatar);
            }
          }
        }

        if (info.kind === "agent") {
          const metaEl = queryOne(roleLeft, ".msg-agent-meta");
          const originText = formatCasualOriginLabel(getTextContent(metaEl), info.senderKind);
          const pillKind = info.senderKind || "agent";
          let pill = queryOne(roleLeft, ".td-origin-pill");
          if (!pill && typeof d.createElement === "function") {
            pill = d.createElement("span");
            pill.className = "td-origin-pill kind-" + pillKind;
            if (typeof pill.setAttribute === "function") {
              pill.setAttribute("data-origin-kind", pillKind);
            }
            pill.textContent = originText;
            if (typeof roleLeft.appendChild === "function") {
              roleLeft.appendChild(pill);
            }
          } else if (pill) {
            if (pill.textContent !== originText) pill.textContent = originText;
            if (typeof pill.setAttribute === "function" && getAttr(pill, "data-origin-kind") !== pillKind) {
              pill.setAttribute("data-origin-kind", pillKind);
            }
            const wantClass = "td-origin-pill kind-" + pillKind;
            if (pill.className !== wantClass) pill.className = wantClass;
          }
        }
      }
    } finally {
      _enhancing = false;
    }

    return { active: true, enhanced: enhancedCount, grouped: groupedCount };
  }

  function applyLayoutMode(mode, doc, storage) {
    const nextMode = normalizeLayoutMode(mode);
    const isTeamDen = nextMode === MODES.TEAM_DEN;
    writeLayoutMode(nextMode, storage);

    const d = resolveDoc(doc);
    if (d) {
      const html = d.documentElement || null;
      if (html) {
        if (typeof html.setAttribute === "function") {
          html.setAttribute("data-layout", nextMode);
        }
        setClassToggle(html, "layout-team-den", isTeamDen);
      }
      if (d.body) {
        setClassToggle(d.body, "layout-team-den", isTeamDen);
      }
      syncModeButton(d, nextMode);
      enhanceThreadTimeline(d);
    }
    return nextMode;
  }

  function applyDensity(density, doc, storage) {
    const nextDensity = normalizeDensity(density);
    const isCompact = nextDensity === DENSITIES.COMPACT;
    writeDensity(nextDensity, storage);

    const d = resolveDoc(doc);
    if (d) {
      const html = d.documentElement || null;
      if (html) {
        if (typeof html.setAttribute === "function") {
          html.setAttribute("data-density", nextDensity);
        }
        setClassToggle(html, "layout-density-compact", isCompact);
      }
      if (d.body) {
        setClassToggle(d.body, "layout-density-compact", isCompact);
      }
      syncDensityButton(d, nextDensity);
    }
    return nextDensity;
  }

  function scheduleEnhance(doc, win) {
    if (_enhancing || _enhanceTimer !== null) return;
    const raf = (win && typeof win.requestAnimationFrame === "function")
      ? win.requestAnimationFrame.bind(win)
      : (typeof requestAnimationFrame === "function" ? requestAnimationFrame : null);
    if (raf) {
      _enhanceTimer = raf(function () {
        _enhanceTimer = null;
        enhanceThreadTimeline(doc);
      });
      return;
    }
    const setT = (win && typeof win.setTimeout === "function")
      ? win.setTimeout.bind(win)
      : setTimeout;
    _enhanceTimer = setT(function () {
      _enhanceTimer = null;
      enhanceThreadTimeline(doc);
    }, 0);
  }

  function initTeamDenLayout(doc, win) {
    const d = resolveDoc(doc);
    const w = win || (typeof window !== "undefined" ? window : null);
    if (!d) return null;

    const storage = resolveStorage(w && w.localStorage ? w.localStorage : null);
    const savedMode = readLayoutMode(storage);
    const savedDensity = readDensity(storage);

    applyDensity(savedDensity, d, storage);
    applyLayoutMode(savedMode, d, storage);

    const modeBtn = typeof d.getElementById === "function"
      ? d.getElementById("layoutModeToggleBtn")
      : null;
    if (modeBtn && typeof modeBtn.addEventListener === "function" && getAttr(modeBtn, "data-td-bound") !== "1") {
      if (typeof modeBtn.setAttribute === "function") modeBtn.setAttribute("data-td-bound", "1");
      modeBtn.addEventListener("click", function () {
        const html = d.documentElement || null;
        const curr = html ? normalizeLayoutMode(getAttr(html, "data-layout")) : readLayoutMode(storage);
        const next = curr === MODES.TEAM_DEN ? MODES.CLASSIC : MODES.TEAM_DEN;
        applyLayoutMode(next, d, storage);
      });
    }

    const densityBtn = typeof d.getElementById === "function"
      ? d.getElementById("hdrLayoutDensityBtn")
      : null;
    if (densityBtn && typeof densityBtn.addEventListener === "function" && getAttr(densityBtn, "data-td-bound") !== "1") {
      if (typeof densityBtn.setAttribute === "function") densityBtn.setAttribute("data-td-bound", "1");
      densityBtn.addEventListener("click", function () {
        const html = d.documentElement || null;
        const curr = html ? normalizeDensity(getAttr(html, "data-density")) : readDensity(storage);
        const next = curr === DENSITIES.COMPACT ? DENSITIES.COZY : DENSITIES.COMPACT;
        applyDensity(next, d, storage);
      });
    }

    const threadInner = typeof d.getElementById === "function"
      ? d.getElementById("threadInner")
      : null;
    const MO = (w && typeof w.MutationObserver === "function")
      ? w.MutationObserver
      : (typeof MutationObserver === "function" ? MutationObserver : null);

    if (threadInner && MO && _observerTarget !== threadInner) {
      if (_observer && typeof _observer.disconnect === "function") {
        _observer.disconnect();
      }
      _observer = new MO(function (records) {
        if (_enhancing) return;
        if (Array.isArray(records) && records.length > 0) {
          let relevant = false;
          for (let r = 0; r < records.length; r += 1) {
            const rec = records[r];
            if (!rec) continue;
            if (rec.target === threadInner || (rec.target && rec.target.parentNode === threadInner)) {
              relevant = true;
              break;
            }
            if (rec.type === "attributes" && rec.attributeName === "data-optimistic-status") {
              relevant = true;
              break;
            }
          }
          if (!relevant) return;
        }
        scheduleEnhance(d, w);
      });
      _observer.observe(threadInner, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["data-optimistic-status"],
      });
      _observerTarget = threadInner;
    }

    return {
      mode: savedMode,
      density: savedDensity,
    };
  }

  // Auto-initialize in browser environments only (never during Node require()).
  if (typeof document !== "undefined" && typeof window !== "undefined") {
    if (document.readyState === "loading" && typeof document.addEventListener === "function") {
      document.addEventListener("DOMContentLoaded", function () {
        initTeamDenLayout(document, window);
      });
    } else {
      initTeamDenLayout(document, window);
    }
  }

  return {
    LAYOUT_LS_KEY: LAYOUT_LS_KEY,
    DENSITY_LS_KEY: DENSITY_LS_KEY,
    MODES: MODES,
    DENSITIES: DENSITIES,
    GROUP_WINDOW_MS: GROUP_WINDOW_MS,
    normalizeLayoutMode: normalizeLayoutMode,
    normalizeDensity: normalizeDensity,
    readLayoutMode: readLayoutMode,
    writeLayoutMode: writeLayoutMode,
    readDensity: readDensity,
    writeDensity: writeDensity,
    classifyMessageNode: classifyMessageNode,
    computeGroupingIndices: computeGroupingIndices,
    formatCasualOriginLabel: formatCasualOriginLabel,
    parseTimestampMs: parseTimestampMs,
    applyLayoutMode: applyLayoutMode,
    applyDensity: applyDensity,
    enhanceThreadTimeline: enhanceThreadTimeline,
    initTeamDenLayout: initTeamDenLayout,
  };
});
