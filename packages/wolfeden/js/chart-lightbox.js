/* Shared expandable full-screen chart lightbox modal & Usage chart helpers (wp-e3l.14).
 *
 * Self-contained browser module with zero external dependencies, served via
 * routes_static.py at /js/chart-lightbox.js.
 *
 * Reuses WolfeDen's modal-backdrop ergonomics (matching #localFileModal /
 * #htmlReportModal): dark/light theme-safe CSS custom properties, Escape /
 * backdrop / Close button dismissal, focus restoration, collapsible
 * "How to read this chart" guide, hover + keyboard-focus tooltips, and
 * cross-view compatibility (#usageView and #performanceView for wp-e3l.10).
 *
 * Exposes ``window.WolfeDenChartLightbox``.
 */
(function (global) {
  "use strict";

  const STYLE_ID = "wdChartLightboxStyles";
  const MODAL_ID = "chartLightboxModal";

  function esc(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function finiteNum(val) {
    if (val == null || val === "" || typeof val === "boolean") return null;
    const n = Number(val);
    return Number.isFinite(n) ? n : null;
  }

  function formatLocalDateLabel(dateStr) {
    if (!dateStr) return "—";
    const s = String(dateStr).trim();
    // Parse YYYY-MM-DD as local calendar date (avoid UTC midnight day-shift)
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s);
    if (m) {
      const dt = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), 12, 0, 0);
      if (!Number.isNaN(dt.getTime())) {
        try {
          return new Intl.DateTimeFormat(undefined, {
            weekday: "short",
            month: "short",
            day: "numeric",
            year: "numeric",
          }).format(dt);
        } catch (_) {
          return s;
        }
      }
    }
    const dt = new Date(s);
    if (Number.isNaN(dt.getTime())) return s;
    try {
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        timeZoneName: "short",
      }).format(dt);
    } catch (_) {
      return dt.toLocaleString();
    }
  }

  function formatUsd(val) {
    const n = finiteNum(val);
    if (n === null) return "$0.00";
    const sign = n < 0 ? "-" : "";
    return sign + "$" + Math.abs(n).toFixed(2);
  }

  function ensureStyles() {
    if (typeof document === "undefined" || !document.head) return;
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent = [
      ".chart-expand-btn {",
      "  display: inline-flex; align-items: center; gap: 5px;",
      "  padding: 3px 8px; border-radius: 7px;",
      "  border: 1px solid var(--border); background: var(--surface);",
      "  color: var(--muted); font-family: var(--font-sans, sans-serif);",
      "  font-size: 11px; font-weight: 600; line-height: 1.2;",
      "  cursor: pointer; white-space: nowrap;",
      "  transition: background 0.14s ease, color 0.14s ease, border-color 0.14s ease;",
      "}",
      ".chart-expand-btn:hover, .chart-expand-btn:focus-visible {",
      "  color: var(--text); border-color: var(--border-strong, var(--accent));",
      "  background: color-mix(in srgb, var(--accent, #e89c52) 12%, var(--surface));",
      "  outline: none;",
      "}",
      ".chart-expand-btn:focus-visible { box-shadow: 0 0 0 2px color-mix(in srgb, var(--accent, #e89c52) 45%, transparent); }",
      ".chart-expand-glyph { font-size: 12.5px; line-height: 1; }",
      ".chart-frame-expandable { cursor: zoom-in; border-radius: 8px; transition: box-shadow 0.14s ease, border-color 0.14s ease; }",
      ".chart-frame-expandable:hover { box-shadow: 0 0 0 1px color-mix(in srgb, var(--accent, #e89c52) 45%, transparent); }",
      ".chart-frame-expandable:focus-visible { outline: 2px solid var(--accent, #e89c52); outline-offset: 2px; }",

      /* Lightbox modal shell (matches #localFileModal / #htmlReportModal) */
      ".modal-backdrop.chart-lightbox-backdrop {",
      "  z-index: 94;",
      "  background: rgba(8, 6, 5, 0.86);",
      "  padding: 18px;",
      "}",
      ".chart-lightbox-dialog {",
      "  display: flex; flex-direction: column; gap: 10px;",
      "  width: min(1320px, 94vw); height: min(88vh, 920px); max-height: 92vh;",
      "  min-width: 0; padding: 14px 16px; border-radius: 14px;",
      "  background: var(--surface); border: 1px solid var(--border-strong, var(--border));",
      "  box-shadow: 0 24px 64px rgba(0, 0, 0, 0.52); color: var(--text);",
      "  overflow: hidden;",
      "}",
      ".chart-lightbox-toolbar {",
      "  display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap;",
      "  padding-bottom: 10px; border-bottom: 1px solid var(--border);",
      "}",
      ".chart-lightbox-title-wrap { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1; }",
      ".chart-lightbox-title { margin: 0; font-size: 15.5px; font-weight: 650; color: var(--text); line-height: 1.25; }",
      ".chart-lightbox-subtitle { font-size: 12px; color: var(--muted); line-height: 1.35; }",
      ".chart-lightbox-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; flex-shrink: 0; }",
      ".chart-lightbox-meta { display: flex; flex-direction: column; gap: 7px; flex-shrink: 0; }",
      ".chart-lightbox-pills { display: flex; flex-wrap: wrap; gap: 7px; align-items: center; }",
      ".chart-lightbox-pill {",
      "  display: inline-flex; align-items: baseline; gap: 6px;",
      "  padding: 4px 10px; border-radius: 8px;",
      "  background: var(--bg); border: 1px solid var(--border);",
      "  font-size: 12px; color: var(--text);",
      "}",
      ".chart-lightbox-pill-k { color: var(--muted); }",
      ".chart-lightbox-pill-v { font-family: var(--font-mono, monospace); font-weight: 600; color: var(--text); }",
      ".chart-lightbox-legend { display: flex; flex-wrap: wrap; gap: 12px; font-size: 12px; color: var(--muted); align-items: center; }",
      ".chart-lightbox-notice {",
      "  padding: 7px 11px; border-radius: 8px; font-size: 12px; line-height: 1.4;",
      "  color: var(--text);",
      "  background: color-mix(in srgb, var(--warn) 12%, var(--bg));",
      "  border: 1px solid color-mix(in srgb, var(--warn) 42%, var(--border));",
      "}",
      ".chart-lightbox-stage {",
      "  position: relative; flex: 1 1 auto; min-height: 280px;",
      "  display: flex; align-items: center; justify-content: center;",
      "  padding: 12px 14px; border-radius: 12px;",
      "  background: var(--bg); border: 1px solid var(--border);",
      "  overflow: hidden;",
      "}",
      ".chart-lightbox-stage:focus-visible { outline: 2px solid var(--accent, #e89c52); outline-offset: 2px; }",
      ".chart-lightbox-stage svg {",
      "  width: 100%; height: 100%; max-width: 100%; max-height: 100%;",
      "  display: block; overflow: visible; user-select: none;",
      "}",
      ".chart-lightbox-stage .scaling-tooltip, .chart-lightbox-tooltip {",
      "  position: absolute; top: 12px; left: 12px; z-index: 25;",
      "  min-width: 220px; max-width: 310px; padding: 10px 12px; border-radius: 10px;",
      "  background: var(--surface); border: 1px solid var(--border-strong, var(--border));",
      "  box-shadow: 0 10px 28px rgba(0, 0, 0, 0.32);",
      "  font-size: 12px; color: var(--text); pointer-events: none;",
      "  opacity: 0; transition: opacity 0.1s ease;",
      "}",
      ".chart-lightbox-stage .scaling-tooltip.visible, .chart-lightbox-tooltip.visible { opacity: 1; }",
      ".chart-lightbox-footer {",
      "  display: flex; flex-direction: column; gap: 6px; flex-shrink: 0;",
      "  padding-top: 4px;",
      "}",
      ".chart-lightbox-foot-row {",
      "  display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap;",
      "  font-size: 11.5px; color: var(--muted);",
      "}",
      ".chart-lightbox-guide {",
      "  border: 1px solid var(--border); border-radius: 9px;",
      "  background: var(--bg); padding: 6px 11px; font-size: 12px; color: var(--text);",
      "}",
      ".chart-lightbox-guide summary {",
      "  cursor: pointer; font-weight: 600; color: var(--text); list-style: none;",
      "  display: flex; align-items: center; gap: 6px; user-select: none;",
      "}",
      ".chart-lightbox-guide summary::-webkit-details-marker { display: none; }",
      ".chart-lightbox-guide summary::before { content: '\\25B8'; font-size: 11px; color: var(--muted); transition: transform 0.14s ease; }",
      ".chart-lightbox-guide[open] summary::before { transform: rotate(90deg); }",
      ".chart-lightbox-guide-body {",
      "  margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--border);",
      "  color: var(--muted); line-height: 1.5; max-height: 145px; overflow-y: auto;",
      "}",
      ".chart-lightbox-guide-body ul { margin: 0; padding-left: 18px; display: flex; flex-direction: column; gap: 4px; }",
      ".chart-lightbox-guide-body strong { color: var(--text); }",
      ".chart-kbd-hint { font-size: 11px; color: var(--muted); font-family: var(--font-mono, monospace); }",
      ".trend-head-right { display: inline-flex; align-items: center; gap: 10px; flex-wrap: wrap; }",
      ".trend-chart-wrap { position: relative; }",
      ".trend-svg { width: 100%; height: auto; display: block; overflow: visible; user-select: none; }",
      ".trend-svg text { font-family: var(--font-mono, monospace); }",

      /* Light theme high-contrast overrides (WCAG AA >= 4.5:1) */
      ":root[data-theme='light'] .modal-backdrop.chart-lightbox-backdrop,",
      "body.theme-light .modal-backdrop.chart-lightbox-backdrop,",
      "body.light .modal-backdrop.chart-lightbox-backdrop {",
      "  background: rgba(241, 245, 249, 0.90);",
      "}",
      ":root[data-theme='light'] .chart-lightbox-dialog,",
      "body.theme-light .chart-lightbox-dialog,",
      "body.light .chart-lightbox-dialog {",
      "  background: #ffffff; border-color: rgba(15, 23, 42, 0.18);",
      "  box-shadow: 0 22px 54px rgba(15, 23, 42, 0.16); color: #0f172a;",
      "}",
      ":root[data-theme='light'] .chart-lightbox-stage,",
      "body.theme-light .chart-lightbox-stage,",
      "body.light .chart-lightbox-stage {",
      "  background: #f8fafc; border-color: rgba(15, 23, 42, 0.14);",
      "}",
      ":root[data-theme='light'] .chart-lightbox-tooltip,",
      "body.theme-light .chart-lightbox-tooltip,",
      "body.light .chart-lightbox-tooltip,",
      ":root[data-theme='light'] .chart-lightbox-stage .scaling-tooltip,",
      "body.theme-light .chart-lightbox-stage .scaling-tooltip,",
      "body.light .chart-lightbox-stage .scaling-tooltip {",
      "  background: #ffffff; border-color: rgba(15, 23, 42, 0.22);",
      "  box-shadow: 0 10px 26px rgba(15, 23, 42, 0.14); color: #0f172a;",
      "}",
      ":root[data-theme='light'] .chart-lightbox-guide,",
      "body.theme-light .chart-lightbox-guide,",
      "body.light .chart-lightbox-guide {",
      "  background: #f8fafc; border-color: rgba(15, 23, 42, 0.14);",
      "}",
      ":root[data-theme='light'] .chart-expand-btn,",
      "body.theme-light .chart-expand-btn,",
      "body.light .chart-expand-btn {",
      "  background: #f8fafc; border-color: #cbd5e1; color: #334155;",
      "}",
      ":root[data-theme='light'] .chart-expand-btn:hover,",
      "body.theme-light .chart-expand-btn:hover,",
      "body.light .chart-expand-btn:hover {",
      "  background: #eef2f6; border-color: #94a3b8; color: #0f172a;",
      "}",
      "@media (max-width: 720px) {",
      "  .modal-backdrop.chart-lightbox-backdrop { padding: 8px; }",
      "  .chart-lightbox-dialog { width: 96vw; height: 92vh; padding: 10px 12px; }",
      "}",
    ].join("\n");
    document.head.appendChild(style);
  }

  function ensureModalElement() {
    if (typeof document === "undefined" || !document.body) return null;
    let modal = document.getElementById(MODAL_ID);
    if (modal) return modal;
    modal = document.createElement("div");
    modal.id = MODAL_ID;
    modal.className = "modal-backdrop chart-lightbox-backdrop";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.setAttribute("aria-labelledby", "chartLightboxTitle");
    modal.innerHTML =
      '<div class="chart-lightbox-dialog">'
      + '<div class="chart-lightbox-toolbar">'
      + '<div class="chart-lightbox-title-wrap">'
      + '<h2 class="chart-lightbox-title" id="chartLightboxTitle">Expanded Chart</h2>'
      + '<div class="chart-lightbox-subtitle" id="chartLightboxSubtitle"></div>'
      + "</div>"
      + '<div class="chart-lightbox-actions">'
      + '<div class="chart-lightbox-controls" id="chartLightboxControls"></div>'
      + '<button class="img-lightbox-close" id="chartLightboxCloseBtn" type="button" aria-label="Close expanded chart">&times;</button>'
      + "</div>"
      + "</div>"
      + '<div class="chart-lightbox-meta" id="chartLightboxMeta">'
      + '<div class="chart-lightbox-pills" id="chartLightboxPills"></div>'
      + '<div class="chart-lightbox-legend" id="chartLightboxLegend"></div>'
      + '<div class="chart-lightbox-notice" id="chartLightboxNotice" style="display:none"></div>'
      + "</div>"
      + '<div class="chart-lightbox-stage" id="chartLightboxStage" tabindex="0" aria-label="Interactive expanded chart. Hover or use Left and Right arrow keys to inspect values.">'
      + '<div class="chart-lightbox-tooltip" id="chartLightboxTooltip" role="tooltip"></div>'
      + "</div>"
      + '<div class="chart-lightbox-footer">'
      + '<div class="chart-lightbox-foot-row">'
      + '<span id="chartLightboxFootMeta"></span>'
      + '<span class="chart-kbd-hint">Hover or &larr;/&rarr; keys to inspect &middot; Esc to close</span>'
      + "</div>"
      + '<details class="chart-lightbox-guide" id="chartLightboxGuide">'
      + "<summary>How to read this chart</summary>"
      + '<div class="chart-lightbox-guide-body" id="chartLightboxGuideBody"></div>'
      + "</details>"
      + "</div>"
      + "</div>";
    document.body.appendChild(modal);
    return modal;
  }

  const lightboxState = {
    open: false,
    activeConfig: null,
    triggerEl: null,
    returnFocusSelector: "",
    wired: false,
    cleanupStage: null,
  };

  function wireModalChrome(modal) {
    if (!modal || lightboxState.wired) return;
    lightboxState.wired = true;

    const closeBtn = modal.querySelector("#chartLightboxCloseBtn");
    if (closeBtn) {
      closeBtn.addEventListener("click", function () { close(); });
    }
    modal.addEventListener("click", function (ev) {
      if (ev.target === modal) close();
    });

    const controlsEl = modal.querySelector("#chartLightboxControls");
    if (controlsEl) {
      controlsEl.addEventListener("click", function (ev) {
        const cfg = lightboxState.activeConfig;
        if (!cfg || typeof cfg.onControlClick !== "function") return;
        const btn = ev.target && ev.target.closest ? ev.target.closest("button") : null;
        if (!btn) return;
        cfg.onControlClick(btn, rerender);
      });
    }

    if (typeof document !== "undefined") {
      document.addEventListener("keydown", function (ev) {
        if (!lightboxState.open) return;
        if (ev.key === "Escape") {
          ev.preventDefault();
          ev.stopPropagation();
          close();
        }
      }, true);
    }
  }

  function renderActiveConfig() {
    const modal = ensureModalElement();
    const cfg = lightboxState.activeConfig;
    if (!modal || !cfg) return;

    if (typeof lightboxState.cleanupStage === "function") {
      try { lightboxState.cleanupStage(); } catch (_) {}
      lightboxState.cleanupStage = null;
    }

    const resolved = typeof cfg.buildView === "function" ? cfg.buildView() : cfg;
    const titleEl = modal.querySelector("#chartLightboxTitle");
    const subEl = modal.querySelector("#chartLightboxSubtitle");
    const ctrlEl = modal.querySelector("#chartLightboxControls");
    const pillsEl = modal.querySelector("#chartLightboxPills");
    const legendEl = modal.querySelector("#chartLightboxLegend");
    const noticeEl = modal.querySelector("#chartLightboxNotice");
    const stageEl = modal.querySelector("#chartLightboxStage");
    const footEl = modal.querySelector("#chartLightboxFootMeta");
    const guideEl = modal.querySelector("#chartLightboxGuide");
    const guideBodyEl = modal.querySelector("#chartLightboxGuideBody");

    modal.setAttribute("data-chart-id", String(resolved.id || cfg.id || ""));
    if (titleEl) titleEl.textContent = String(resolved.title || "Expanded Chart");
    if (subEl) {
      const subText = String(resolved.subtitle || "");
      subEl.textContent = subText;
      subEl.style.display = subText ? "" : "none";
    }
    if (ctrlEl) {
      ctrlEl.innerHTML = String(resolved.controlsHtml || "");
      ctrlEl.style.display = resolved.controlsHtml ? "" : "none";
    }
    if (pillsEl) {
      pillsEl.innerHTML = String(resolved.pillsHtml || "");
      pillsEl.style.display = resolved.pillsHtml ? "" : "none";
    }
    if (legendEl) {
      legendEl.innerHTML = String(resolved.legendHtml || "");
      legendEl.style.display = resolved.legendHtml ? "" : "none";
    }
    if (noticeEl) {
      const note = String(resolved.noticeHtml || "");
      noticeEl.innerHTML = note;
      noticeEl.style.display = note ? "" : "none";
    }
    if (footEl) {
      footEl.innerHTML = String(resolved.footerHtml || "");
    }
    if (guideEl && guideBodyEl) {
      const guideHtml = String(resolved.guideHtml || "");
      guideBodyEl.innerHTML = guideHtml;
      guideEl.style.display = guideHtml ? "" : "none";
    }

    if (stageEl) {
      let built = null;
      if (typeof resolved.renderSvg === "function") {
        built = resolved.renderSvg({ expanded: true });
      }
      const svgMarkup = built && typeof built === "object" ? String(built.svg || "") : String(built || "");
      stageEl.innerHTML = svgMarkup + '<div class="scaling-tooltip chart-lightbox-tooltip" id="chartLightboxTooltip" role="tooltip"></div>';
      if (typeof resolved.wireInteractive === "function") {
        const cleanup = resolved.wireInteractive(stageEl, built);
        if (typeof cleanup === "function") lightboxState.cleanupStage = cleanup;
      }
    }
  }

  function open(config) {
    if (typeof document === "undefined") return false;
    if (!config || typeof config !== "object") return false;
    ensureStyles();
    const modal = ensureModalElement();
    if (!modal) return false;
    wireModalChrome(modal);

    lightboxState.triggerEl = config.triggerEl || document.activeElement || null;
    lightboxState.returnFocusSelector = String(config.returnFocusSelector || "");
    lightboxState.activeConfig = config;
    lightboxState.open = true;

    const guideEl = modal.querySelector("#chartLightboxGuide");
    if (guideEl) guideEl.open = false;

    renderActiveConfig();
    modal.classList.add("open");

    const closeBtn = modal.querySelector("#chartLightboxCloseBtn");
    if (closeBtn && typeof closeBtn.focus === "function") {
      try { closeBtn.focus(); } catch (_) {}
    }
    return true;
  }

  function rerender() {
    if (!lightboxState.open || !lightboxState.activeConfig) return;
    renderActiveConfig();
  }

  function close() {
    if (typeof document === "undefined") return false;
    const modal = document.getElementById(MODAL_ID);
    const wasOpen = lightboxState.open || Boolean(modal && modal.classList.contains("open"));
    lightboxState.open = false;
    lightboxState.activeConfig = null;
    if (typeof lightboxState.cleanupStage === "function") {
      try { lightboxState.cleanupStage(); } catch (_) {}
      lightboxState.cleanupStage = null;
    }
    if (modal) {
      modal.classList.remove("open");
      const stageEl = modal.querySelector("#chartLightboxStage");
      if (stageEl) stageEl.innerHTML = "";
    }

    let focusTarget = lightboxState.triggerEl;
    if (focusTarget && !focusTarget.isConnected && lightboxState.returnFocusSelector) {
      try {
        focusTarget = document.querySelector(lightboxState.returnFocusSelector);
      } catch (_) {
        focusTarget = null;
      }
    }
    lightboxState.triggerEl = null;
    lightboxState.returnFocusSelector = "";
    if (focusTarget && typeof focusTarget.focus === "function") {
      try { focusTarget.focus(); } catch (_) {}
    }
    return wasOpen;
  }

  function isOpen() {
    if (lightboxState.open) return true;
    if (typeof document === "undefined") return false;
    const modal = document.getElementById(MODAL_ID);
    return Boolean(modal && modal.classList.contains("open"));
  }

  function getActiveChartId() {
    if (!isOpen() || !lightboxState.activeConfig) return "";
    return String(lightboxState.activeConfig.id || "");
  }

  function isInteractiveTarget(target, rootEl) {
    let el = target;
    while (el && el !== rootEl) {
      if (el.tagName) {
        const tag = el.tagName.toUpperCase();
        if (tag === "BUTTON" || tag === "A" || tag === "INPUT" || tag === "SELECT" || tag === "SUMMARY") {
          return true;
        }
      }
      el = el.parentElement;
    }
    return false;
  }

  function bindChartTrigger(frameEl, openFn, opts) {
    if (!frameEl || typeof openFn !== "function") return;
    const options = opts || {};
    frameEl.classList.add("chart-frame-expandable");
    if (!frameEl.getAttribute("title")) {
      frameEl.setAttribute("title", options.title || "Click to expand chart");
    }
    frameEl.addEventListener("click", function (ev) {
      if (isInteractiveTarget(ev.target, frameEl)) return;
      openFn(frameEl);
    });
  }

  // -------------------------------------------------------------------------
  // Daily Overage vs. Offload Savings Trend SVG Chart (Usage view)
  // -------------------------------------------------------------------------

  function buildDailyTrendSvg(trendRows, opts) {
    const rows = Array.isArray(trendRows) ? trendRows : [];
    const options = opts || {};
    const expanded = Boolean(options.expanded);
    const overageLabel = String(options.overageTitle || "Actual Claude API Overage");

    const W = expanded ? 960 : 640;
    const H = expanded ? 390 : 184;
    const padL = expanded ? 62 : 46;
    const padR = expanded ? 26 : 16;
    const padT = expanded ? 28 : 16;
    const padB = expanded ? 48 : 30;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const tickFs = expanded ? 12.5 : 10;
    const axisFs = expanded ? 12 : 9.5;

    const parts = [];
    parts.push(
      '<svg class="trend-svg" viewBox="0 0 ' + W + " " + H + '" preserveAspectRatio="xMidYMid meet" role="img" '
      + 'aria-label="Daily Overage vs Offload Savings Trend" data-chart="daily_trend">'
    );
    parts.push(
      '<rect x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH
      + '" rx="6" fill="var(--surface)" fill-opacity="0.55" stroke="var(--border)" stroke-width="1"/>'
    );

    if (!rows.length) {
      parts.push(
        '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2).toFixed(1)
        + '" text-anchor="middle" font-size="' + (expanded ? 14 : 11.5) + '" fill="var(--muted)">No daily history in this window yet</text>'
      );
      parts.push("</svg>");
      return {
        svg: parts.join(""),
        coords: [],
        layout: { W: W, H: H, padL: padL, padR: padR, padT: padT, padB: padB, plotW: plotW, plotH: plotH },
        overageLabel: overageLabel,
      };
    }

    let maxVal = 0.5;
    for (let i = 0; i < rows.length; i++) {
      const sv = finiteNum(rows[i].saved_vs_claude_usd) || 0;
      const ov = finiteNum(rows[i].claude_api_overage_usd) || 0;
      if (sv > maxVal) maxVal = sv;
      if (ov > maxVal) maxVal = ov;
    }
    // Round up neatly
    if (maxVal <= 1) maxVal = Math.ceil(maxVal * 4) / 4;
    else if (maxVal <= 10) maxVal = Math.ceil(maxVal);
    else maxVal = Math.ceil(maxVal / 5) * 5;

    const yTicks = [0, 0.25, 0.5, 0.75, 1];
    for (let i = 0; i < yTicks.length; i++) {
      const frac = yTicks[i];
      const val = maxVal * frac;
      const y = padT + plotH - frac * plotH;
      parts.push(
        '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + y.toFixed(1)
        + '" stroke="var(--border)" stroke-dasharray="' + (frac === 0 ? "none" : "3 3") + '" stroke-opacity="0.7"/>'
      );
      parts.push(
        '<text x="' + (padL - 8) + '" y="' + (y + 4).toFixed(1)
        + '" text-anchor="end" font-size="' + tickFs + '" fill="var(--muted)">'
        + esc("$" + (val >= 10 ? val.toFixed(0) : val.toFixed(2))) + "</text>"
      );
    }

    parts.push(
      '<text x="' + padL + '" y="' + (padT - 9) + '" text-anchor="start" font-size="' + axisFs
      + '" font-weight="600" fill="var(--ok)">USD / Day (Saved vs. Overage)</text>'
    );

    const n = rows.length;
    const slotW = plotW / n;
    const barW = Math.max(4, Math.min(expanded ? 24 : 14, slotW * 0.36));
    const barGap = Math.max(2, Math.min(6, slotW * 0.08));
    const coords = [];

    for (let i = 0; i < n; i++) {
      const d = rows[i] || {};
      const cx = padL + slotW * (i + 0.5);
      const sv = Math.max(0, finiteNum(d.saved_vs_claude_usd) || 0);
      const ov = Math.max(0, finiteNum(d.claude_api_overage_usd) || 0);
      const svH = sv > 0 ? Math.max(3, (sv / maxVal) * plotH) : 0;
      const ovH = ov > 0 ? Math.max(3, (ov / maxVal) * plotH) : 0;
      const ySv = padT + plotH - svH;
      const yOv = padT + plotH - ovH;

      const xSv = ovH > 0 ? (cx - barW - barGap / 2) : (cx - barW / 2);
      if (svH > 0) {
        parts.push(
          '<rect x="' + xSv.toFixed(1) + '" y="' + ySv.toFixed(1)
          + '" width="' + barW.toFixed(1) + '" height="' + svH.toFixed(1)
          + '" rx="3" fill="var(--ok)" fill-opacity="0.88"/>'
        );
      }
      if (ovH > 0) {
        const xOv = cx + barGap / 2;
        parts.push(
          '<rect x="' + xOv.toFixed(1) + '" y="' + yOv.toFixed(1)
          + '" width="' + barW.toFixed(1) + '" height="' + ovH.toFixed(1)
          + '" rx="3" fill="var(--danger)" fill-opacity="0.9"/>'
        );
      }

      const maxLbls = expanded ? 12 : 8;
      const step = n <= maxLbls ? 1 : Math.ceil(n / maxLbls);
      const showLbl = i === 0 || i === n - 1 || i % step === 0;
      if (showLbl) {
        const rawDate = String(d.date || "");
        const shortLbl = rawDate.length >= 10 ? rawDate.slice(5) : rawDate;
        parts.push(
          '<text x="' + cx.toFixed(1) + '" y="' + (padT + plotH + (expanded ? 22 : 16))
          + '" text-anchor="middle" font-size="' + tickFs + '" fill="var(--muted)">' + esc(shortLbl) + "</text>"
        );
      }

      coords.push({
        index: i,
        x: cx,
        ySv: svH > 0 ? ySv : padT + plotH,
        yOv: ovH > 0 ? yOv : null,
        row: d,
      });
    }

    parts.push(
      '<g class="scaling-hover-layer" style="display:none">'
      + '<line class="scaling-crosshair" x1="0" y1="' + padT + '" x2="0" y2="' + (padT + plotH)
      + '" stroke="var(--text)" stroke-width="1.2" stroke-dasharray="3 3" stroke-opacity="0.55"/>'
      + '<circle class="trend-dot-sv" cx="0" cy="0" r="' + (expanded ? 5 : 4) + '" fill="var(--ok)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
      + '<circle class="trend-dot-ov" cx="0" cy="0" r="' + (expanded ? 5 : 4) + '" fill="var(--danger)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
      + "</g>"
    );
    parts.push(
      '<rect class="scaling-hit-area" x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH
      + '" fill="transparent" style="cursor:crosshair"/>'
    );
    parts.push("</svg>");

    return {
      svg: parts.join(""),
      coords: coords,
      layout: { W: W, H: H, padL: padL, padR: padR, padT: padT, padB: padB, plotW: plotW, plotH: plotH },
      overageLabel: overageLabel,
    };
  }

  function positionStageTooltip(stageEl, tooltipEl, svgX, layout) {
    if (!stageEl || !tooltipEl || !layout || !layout.W) return;
    const rect = stageEl.getBoundingClientRect();
    const svg = stageEl.querySelector("svg");
    const svgRect = svg ? svg.getBoundingClientRect() : rect;
    const offsetX = svgRect.left - rect.left;
    const px = svgRect.width > 0 ? offsetX + (svgX / layout.W) * svgRect.width : 0;
    const ttW = tooltipEl.offsetWidth || 230;
    let left = px + 14;
    if (left + ttW > rect.width - 8) {
      left = Math.max(8, px - ttW - 14);
    }
    tooltipEl.style.left = Math.round(left) + "px";
    tooltipEl.style.top = "12px";
  }

  function wireDailyTrendInteractive(stageEl, meta) {
    if (!stageEl || !meta || !meta.coords || !meta.coords.length) return function () {};
    const svg = stageEl.querySelector("svg");
    const hit = stageEl.querySelector(".scaling-hit-area");
    const layer = stageEl.querySelector(".scaling-hover-layer");
    const line = stageEl.querySelector(".scaling-crosshair");
    const dotSv = stageEl.querySelector(".trend-dot-sv");
    const dotOv = stageEl.querySelector(".trend-dot-ov");
    const tt = stageEl.querySelector(".scaling-tooltip, .chart-lightbox-tooltip");
    if (!svg || !hit || !layer || !line || !tt) return function () {};

    let activeIdx = -1;

    function showIndex(idx) {
      const clamped = Math.max(0, Math.min(meta.coords.length - 1, idx));
      activeIdx = clamped;
      const best = meta.coords[clamped];
      if (!best) return;
      layer.style.display = "";
      line.setAttribute("x1", best.x.toFixed(1));
      line.setAttribute("x2", best.x.toFixed(1));
      if (dotSv) {
        dotSv.setAttribute("cx", best.x.toFixed(1));
        dotSv.setAttribute("cy", best.ySv.toFixed(1));
        dotSv.style.display = "";
      }
      if (dotOv && best.yOv !== null) {
        dotOv.setAttribute("cx", best.x.toFixed(1));
        dotOv.setAttribute("cy", best.yOv.toFixed(1));
        dotOv.style.display = "";
      } else if (dotOv) {
        dotOv.style.display = "none";
      }

      const d = best.row || {};
      const sv = finiteNum(d.saved_vs_claude_usd) || 0;
      const ov = finiteNum(d.claude_api_overage_usd) || 0;
      const net = sv - ov;
      const events = Math.max(0, Math.round(finiteNum(d.overage_events) || 0));

      tt.innerHTML =
        '<div class="scaling-tt-head">' + esc(formatLocalDateLabel(d.date)) + "</div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Saved vs. Plan API</span><span class="scaling-tt-v" style="color:var(--ok)">' + esc(formatUsd(sv)) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">' + esc(meta.overageLabel || "Actual Overage") + '</span><span class="scaling-tt-v" style="color:' + (ov > 0 ? "var(--danger)" : "var(--text)") + '">' + esc(formatUsd(ov)) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Overage Events</span><span class="scaling-tt-v">' + esc(String(events)) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Daily Net Savings</span><span class="scaling-tt-v" style="color:' + (net >= 0 ? "var(--ok)" : "var(--danger)") + '">' + (net >= 0 ? "+" : "") + esc(formatUsd(net)) + "</span></div>";
      tt.classList.add("visible");
      positionStageTooltip(stageEl, tt, best.x, meta.layout);
    }

    function hide() {
      activeIdx = -1;
      layer.style.display = "none";
      tt.classList.remove("visible");
    }

    function onMouseMove(ev) {
      const rect = svg.getBoundingClientRect();
      if (rect.width <= 0) return;
      const svgX = ((ev.clientX - rect.left) / rect.width) * meta.layout.W;
      let bestIdx = 0;
      let bestDist = Math.abs(meta.coords[0].x - svgX);
      for (let i = 1; i < meta.coords.length; i++) {
        const dist = Math.abs(meta.coords[i].x - svgX);
        if (dist < bestDist) {
          bestDist = dist;
          bestIdx = i;
        }
      }
      showIndex(bestIdx);
    }

    function onKeyDown(ev) {
      if (ev.key === "ArrowRight") {
        ev.preventDefault();
        showIndex(activeIdx < 0 ? 0 : activeIdx + 1);
      } else if (ev.key === "ArrowLeft") {
        ev.preventDefault();
        showIndex(activeIdx < 0 ? meta.coords.length - 1 : activeIdx - 1);
      } else if (ev.key === "Home") {
        ev.preventDefault();
        showIndex(0);
      } else if (ev.key === "End") {
        ev.preventDefault();
        showIndex(meta.coords.length - 1);
      }
    }

    function onFocus() {
      if (activeIdx < 0) showIndex(meta.coords.length - 1);
    }

    hit.addEventListener("mousemove", onMouseMove);
    hit.addEventListener("mouseleave", hide);
    stageEl.addEventListener("keydown", onKeyDown);
    stageEl.addEventListener("focus", onFocus);
    stageEl.addEventListener("blur", hide);

    return function cleanup() {
      hit.removeEventListener("mousemove", onMouseMove);
      hit.removeEventListener("mouseleave", hide);
      stageEl.removeEventListener("keydown", onKeyDown);
      stageEl.removeEventListener("focus", onFocus);
      stageEl.removeEventListener("blur", hide);
    };
  }

  function openDailyTrendLightbox(trendRows, opts) {
    const rows = Array.isArray(trendRows) ? trendRows : [];
    const options = opts || {};
    const overageTitle = String(options.overageTitle || "Actual Claude API Overage");
    let totalSaved = 0;
    let totalOverage = 0;
    let totalEvents = 0;
    for (let i = 0; i < rows.length; i++) {
      totalSaved += finiteNum(rows[i].saved_vs_claude_usd) || 0;
      totalOverage += finiteNum(rows[i].claude_api_overage_usd) || 0;
      totalEvents += Math.max(0, Math.round(finiteNum(rows[i].overage_events) || 0));
    }
    const netSaved = totalSaved - totalOverage;
    const winLabel = String(options.windowLabel || (rows.length + "d"));

    return open({
      id: "daily_trend",
      triggerEl: options.triggerEl || null,
      returnFocusSelector: options.returnFocusSelector || "#dailyTrendExpandBtn",
      buildView: function () {
        return {
          id: "daily_trend",
          title: "Daily Overage vs. Offload Savings Trend (" + winLabel + ")",
          subtitle: "Daily API savings from local GPU & OpenRouter offloading compared against actual out-of-pocket overage.",
          pillsHtml:
            '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Window Saved</span><span class="chart-lightbox-pill-v" style="color:var(--ok)">' + esc(formatUsd(totalSaved)) + "</span></span>"
            + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Actual Overage</span><span class="chart-lightbox-pill-v" style="color:' + (totalOverage > 0 ? "var(--danger)" : "var(--text)") + '">' + esc(formatUsd(totalOverage)) + "</span></span>"
            + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Net Savings</span><span class="chart-lightbox-pill-v" style="color:' + (netSaved >= 0 ? "var(--ok)" : "var(--danger)") + '">' + (netSaved >= 0 ? "+" : "") + esc(formatUsd(netSaved)) + "</span></span>"
            + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Overage Events</span><span class="chart-lightbox-pill-v">' + esc(String(totalEvents)) + "</span></span>",
          legendHtml:
            '<span class="scaling-legend-item"><span class="scaling-swatch" style="background:var(--ok)"></span>Saved vs. Plan API</span>'
            + '<span class="scaling-legend-item"><span class="scaling-swatch" style="background:var(--danger)"></span>' + esc(overageTitle) + "</span>",
          footerHtml: esc(String(rows.length) + " day" + (rows.length === 1 ? "" : "s") + " in trend"),
          guideHtml:
            "<ul>"
            + "<li><strong>Green bars (Saved):</strong> Estimated cloud API spend avoided each day by offloading Pup work onto local GPUs ($0) and lower-cost OpenRouter models.</li>"
            + "<li><strong>Red bars (Actual Overage):</strong> Real out-of-pocket API overage charges logged or detected for that day. Target is <strong>$0.00</strong>.</li>"
            + "<li><strong>Daily Net Savings:</strong> Hover or press &larr;/&rarr; to inspect exact daily savings minus overage.</li>"
            + "</ul>",
          renderSvg: function (renderOpts) {
            return buildDailyTrendSvg(rows, {
              expanded: Boolean(renderOpts && renderOpts.expanded),
              overageTitle: overageTitle,
            });
          },
          wireInteractive: function (stageEl, built) {
            return wireDailyTrendInteractive(stageEl, built);
          },
        };
      },
    });
  }

  global.WolfeDenChartLightbox = {
    esc: esc,
    formatLocalDateLabel: formatLocalDateLabel,
    formatUsd: formatUsd,
    ensureStyles: ensureStyles,
    open: open,
    close: close,
    rerender: rerender,
    isOpen: isOpen,
    getActiveChartId: getActiveChartId,
    bindChartTrigger: bindChartTrigger,
    positionStageTooltip: positionStageTooltip,
    buildDailyTrendSvg: buildDailyTrendSvg,
    wireDailyTrendInteractive: wireDailyTrendInteractive,
    openDailyTrendLightbox: openDailyTrendLightbox,
  };
})(typeof window !== "undefined" ? window : globalThis);
