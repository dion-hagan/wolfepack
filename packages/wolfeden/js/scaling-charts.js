/* Fleet Scaling & KV Thrash Telemetry interactive SVG line charts (wp-dcu.2).
 *
 * Self-contained browser module with zero external dependencies, served via
 * routes_static.py at /js/scaling-charts.js.
 *
 * Exposes ``window.WolfeDenScalingCharts`` for Usage view integration and
 * Node.js pure-helper verification.
 *
 * Styling uses WolfeDen CSS custom properties exclusively so both dark and
 * light themes render crisply without external chart libraries. All displayed
 * timestamps format in the user's browser local timezone via
 * ``Intl.DateTimeFormat(..., { timeZoneName: "short" })``.
 */
(function (global) {
  "use strict";

  const STYLE_ID = "wdScalingChartsStyles";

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

  function fmtNum(val, digits, suffix) {
    const n = finiteNum(val);
    if (n === null) return "—";
    const d = typeof digits === "number" ? digits : 1;
    const s = d === 0 ? String(Math.round(n)) : n.toFixed(d);
    return suffix ? s + suffix : s;
  }

  function formatLocalTimestamp(isoStr) {
    if (!isoStr) return "—";
    const dt = new Date(isoStr);
    if (Number.isNaN(dt.getTime())) return String(isoStr);
    try {
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        timeZoneName: "short",
      }).format(dt);
    } catch (_) {
      return dt.toLocaleString();
    }
  }

  function formatLocalAxisTick(isoStr, windowName) {
    if (!isoStr) return "";
    const dt = new Date(isoStr);
    if (Number.isNaN(dt.getTime())) return "";
    try {
      if (windowName === "24h") {
        return new Intl.DateTimeFormat(undefined, {
          hour: "2-digit",
          minute: "2-digit",
          timeZoneName: "short",
        }).format(dt);
      }
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      }).format(dt);
    } catch (_) {
      return dt.toLocaleTimeString();
    }
  }

  function ensureStyles() {
    if (typeof document === "undefined" || !document.head) return;
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent = [
      ".scaling-charts-card { display: flex; flex-direction: column; gap: 14px; --accent: var(--claude, #e89c52); }",
      ".scaling-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }",
      ".scaling-head-main { display: flex; flex-direction: column; gap: 3px; min-width: 0; }",
      ".scaling-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }",
      ".scaling-title { font-size: 14.5px; font-weight: 650; color: var(--text); }",
      ".scaling-sub { font-size: 12px; color: var(--muted); }",
      ".scaling-status-pill { display: inline-flex; align-items: center; gap: 5px; padding: 2px 9px; border-radius: 999px; font-size: 11px; font-weight: 600; border: 1px solid var(--border); background: var(--bg); color: var(--muted); }",
      ".scaling-status-pill.online { color: var(--ok); border-color: color-mix(in srgb, var(--ok) 42%, transparent); background: color-mix(in srgb, var(--ok) 12%, transparent); }",
      ".scaling-status-pill.offline { color: var(--warn); border-color: color-mix(in srgb, var(--warn) 44%, transparent); background: color-mix(in srgb, var(--warn) 12%, transparent); }",
      ".scaling-status-dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }",
      ".scaling-head-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }",
      ".scaling-kpi-strip { display: flex; flex-wrap: wrap; gap: 8px; }",
      ".scaling-kpi-chip { display: inline-flex; align-items: baseline; gap: 6px; padding: 5px 10px; border-radius: 8px; background: var(--bg); border: 1px solid var(--border); font-size: 11.5px; }",
      ".scaling-kpi-k { color: var(--muted); }",
      ".scaling-kpi-v { font-family: var(--font-mono, monospace); font-weight: 600; color: var(--text); }",
      ".scaling-offline-banner { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; padding: 8px 12px; border-radius: 9px; border: 1px solid color-mix(in srgb, var(--warn) 42%, var(--border)); background: color-mix(in srgb, var(--warn) 10%, var(--bg)); font-size: 12px; color: var(--text); }",
      ".scaling-offline-banner code { font-family: var(--font-mono, monospace); font-size: 11px; color: var(--warn); }",
      ".scaling-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }",
      "@media (max-width: 1080px) { .scaling-grid { grid-template-columns: 1fr; } }",
      ".scaling-panel { display: flex; flex-direction: column; gap: 8px; padding: 12px 14px; border-radius: 12px; background: var(--bg); border: 1px solid var(--border); min-width: 0; }",
      ".scaling-panel-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; flex-wrap: wrap; }",
      ".scaling-panel-title { font-size: 13px; font-weight: 600; color: var(--text); }",
      ".scaling-panel-sub { font-size: 11.5px; color: var(--muted); }",
      ".scaling-axis-toggle { display: inline-flex; align-items: center; gap: 2px; padding: 2px; border-radius: 8px; background: var(--surface); border: 1px solid var(--border); }",
      ".scaling-axis-btn { border: 1px solid transparent; background: transparent; color: var(--muted); border-radius: 6px; padding: 3px 9px; font-size: 11px; font-weight: 600; cursor: pointer; white-space: nowrap; transition: background 0.14s, color 0.14s, border-color 0.14s; }",
      ".scaling-axis-btn:hover { color: var(--text); }",
      ".scaling-axis-btn.active { background: color-mix(in srgb, var(--accent) 18%, transparent); border-color: color-mix(in srgb, var(--accent) 50%, transparent); color: var(--text); }",
      ".scaling-legend { display: flex; flex-wrap: wrap; gap: 10px; font-size: 11px; color: var(--muted); align-items: center; }",
      ".scaling-legend-item { display: inline-flex; align-items: center; gap: 5px; }",
      ".scaling-swatch { width: 12px; height: 3px; border-radius: 2px; display: inline-block; }",
      ".scaling-swatch.dashed { background: transparent !important; border-top: 2px dashed currentColor; height: 0; }",
      ".scaling-swatch.dotted { background: transparent !important; border-top: 2px dotted currentColor; height: 0; }",
      ".scaling-swatch.spike { width: 7px; height: 7px; border-radius: 50%; }",
      ".scaling-svg-stage { position: relative; width: 100%; overflow: visible; }",
      ".scaling-svg { width: 100%; height: auto; display: block; overflow: visible; user-select: none; }",
      ".scaling-svg text { font-family: var(--font-mono, monospace); }",
      ".scaling-tooltip { position: absolute; top: 8px; left: 8px; z-index: 20; min-width: 195px; max-width: 270px; padding: 8px 10px; border-radius: 9px; background: var(--surface); border: 1px solid var(--border-strong, var(--border)); box-shadow: 0 8px 24px rgba(0, 0, 0, 0.28); font-size: 11.5px; color: var(--text); pointer-events: none; opacity: 0; transition: opacity 0.1s ease; }",
      ".scaling-tooltip.visible { opacity: 1; }",
      ".scaling-tt-head { font-family: var(--font-mono, monospace); font-size: 11px; font-weight: 600; color: var(--text); margin-bottom: 5px; padding-bottom: 4px; border-bottom: 1px solid var(--border); }",
      ".scaling-tt-row { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; line-height: 1.45; }",
      ".scaling-tt-k { color: var(--muted); }",
      ".scaling-tt-v { font-family: var(--font-mono, monospace); font-weight: 600; color: var(--text); }",
      ".scaling-tt-note { margin-top: 5px; padding-top: 4px; border-top: 1px solid var(--border); color: var(--danger); font-size: 11px; font-weight: 600; line-height: 1.35; }",
      ".scaling-panel-foot { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 11px; color: var(--muted); }",
      ".scaling-knee-pill { display: inline-flex; align-items: center; gap: 5px; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; color: var(--danger); background: color-mix(in srgb, var(--danger) 12%, transparent); border: 1px solid color-mix(in srgb, var(--danger) 40%, transparent); }",
      ":root[data-theme='light'] .scaling-charts-card, body.theme-light .scaling-charts-card, body.light .scaling-charts-card { background: var(--surface, #fffdfa); }",
      ":root[data-theme='light'] .scaling-tooltip, body.theme-light .scaling-tooltip, body.light .scaling-tooltip { box-shadow: 0 8px 22px rgba(32, 24, 16, 0.14); }",
    ].join("\n");
    document.head.appendChild(style);
  }

  function buildPolylinePath(pts) {
    let d = "";
    let penDown = false;
    for (let i = 0; i < pts.length; i++) {
      const p = pts[i];
      if (!p || p.y == null || !Number.isFinite(p.x) || !Number.isFinite(p.y)) {
        penDown = false;
        continue;
      }
      d += (penDown ? " L " : "M ") + p.x.toFixed(1) + " " + p.y.toFixed(1);
      penDown = true;
    }
    return d;
  }

  // -------------------------------------------------------------------------
  // Chart 1 — KV Thrash & Throughput Timeline SVG
  // -------------------------------------------------------------------------

  function buildTimelineSvg(timeline, opts) {
    const rows = Array.isArray(timeline) ? timeline : [];
    const options = opts || {};
    const W = 640;
    const H = 248;
    const padL = 44;
    const padR = 46;
    const padT = 18;
    const padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const parts = [];
    parts.push(
      '<svg class="scaling-svg" viewBox="0 0 ' + W + " " + H + '" role="img" '
      + 'aria-label="KV Thrash and Throughput Timeline" data-chart="timeline">'
    );

    // Subtle plot background
    parts.push(
      '<rect x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH
      + '" rx="6" fill="var(--surface)" fill-opacity="0.55" stroke="var(--border)" stroke-width="1"/>'
    );

    // Horizontal gridlines (0, 25, 50, 75, 100 % on left axis)
    const pctTicks = [0, 25, 50, 75, 100];
    let maxTok = 60;
    let maxAgents = 4;
    for (let i = 0; i < rows.length; i++) {
      const tVal = finiteNum(rows[i].decode_tok_s);
      if (tVal !== null && tVal > maxTok) maxTok = tVal;
      const aBasalt = finiteNum(rows[i].active_basalt_agents) || 0;
      const aCloud = finiteNum(rows[i].active_cloud_helium_agents) || 0;
      const aMax = Math.max(aBasalt, aCloud);
      if (aMax > maxAgents) maxAgents = aMax;
    }
    maxTok = Math.ceil(maxTok / 10) * 10;
    maxAgents = Math.max(4, Math.ceil(maxAgents));

    for (let i = 0; i < pctTicks.length; i++) {
      const pct = pctTicks[i];
      const y = padT + plotH - (pct / 100) * plotH;
      parts.push(
        '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + y.toFixed(1)
        + '" stroke="var(--border)" stroke-dasharray="' + (pct === 0 ? "none" : "3 3") + '" stroke-opacity="0.7"/>'
      );
      parts.push(
        '<text x="' + (padL - 7) + '" y="' + (y + 3.5).toFixed(1)
        + '" text-anchor="end" font-size="10" fill="var(--muted)">' + pct + "%</text>"
      );
      const tokTick = Math.round((pct / 100) * maxTok);
      parts.push(
        '<text x="' + (padL + plotW + 7) + '" y="' + (y + 3.5).toFixed(1)
        + '" text-anchor="start" font-size="10" fill="var(--muted)">' + tokTick + "</text>"
      );
    }

    // Axis corner units
    parts.push(
      '<text x="' + padL + '" y="11" text-anchor="start" font-size="9.5" fill="var(--ok)">KV Hit %</text>'
    );
    parts.push(
      '<text x="' + (padL + plotW) + '" y="11" text-anchor="end" font-size="9.5" fill="var(--accent)">tok/s</text>'
    );

    if (!rows.length) {
      parts.push(
        '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2 - 4).toFixed(1)
        + '" text-anchor="middle" font-size="12" fill="var(--muted)">No telemetry samples in this window yet</text>'
      );
      parts.push(
        '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2 + 14).toFixed(1)
        + '" text-anchor="middle" font-size="10.5" fill="var(--muted)">Samples record automatically as WolfeDen polls Basalt &amp; active agents.</text>'
      );
      parts.push("</svg>");
      return { svg: parts.join(""), coords: [], layout: { W: W, H: H, padL: padL, padR: padR, padT: padT, padB: padB, plotW: plotW, plotH: plotH } };
    }

    const n = rows.length;
    const xAt = function (idx) {
      if (n === 1) return padL + plotW / 2;
      return padL + (idx / (n - 1)) * plotW;
    };
    const yPct = function (pct) {
      const v = finiteNum(pct);
      if (v === null) return null;
      return padT + plotH - (Math.max(0, Math.min(100, v)) / 100) * plotH;
    };
    const yTok = function (tok) {
      const v = finiteNum(tok);
      if (v === null) return null;
      return padT + plotH - (Math.max(0, Math.min(maxTok, v)) / maxTok) * plotH;
    };
    const yAgent = function (cnt) {
      const v = finiteNum(cnt);
      if (v === null) return null;
      return padT + plotH - (Math.max(0, Math.min(maxAgents, v)) / maxAgents) * plotH;
    };

    const kvPts = [];
    const tokPts = [];
    const basaltPts = [];
    const cloudPts = [];
    const coords = [];

    // Spike bars for evictions & CPU offloads (anchored at bottom of plot)
    let maxSpike = 1;
    for (let i = 0; i < n; i++) {
      const ev = finiteNum(rows[i].evictions_delta) || 0;
      const off = finiteNum(rows[i].cpu_offload_delta) || 0;
      if (ev > maxSpike) maxSpike = ev;
      if (off > maxSpike) maxSpike = off;
    }

    for (let i = 0; i < n; i++) {
      const r = rows[i];
      const x = xAt(i);
      const yKv = yPct(r.kv_hit_rate_pct);
      const yT = yTok(r.decode_tok_s);
      const yB = yAgent(r.active_basalt_agents);
      const yC = yAgent(r.active_cloud_helium_agents);
      kvPts.push({ x: x, y: yKv });
      tokPts.push({ x: x, y: yT });
      basaltPts.push({ x: x, y: yB });
      cloudPts.push({ x: x, y: yC });
      coords.push({ index: i, x: x, yKv: yKv, yTok: yT, yBasalt: yB, yCloud: yC, row: r });

      const ev = finiteNum(r.evictions_delta) || 0;
      const off = finiteNum(r.cpu_offload_delta) || 0;
      if (ev > 0) {
        const barH = Math.max(10, (ev / maxSpike) * (plotH * 0.42));
        const yTop = padT + plotH - barH;
        parts.push(
          '<line x1="' + (x - 2).toFixed(1) + '" y1="' + (padT + plotH).toFixed(1)
          + '" x2="' + (x - 2).toFixed(1) + '" y2="' + yTop.toFixed(1)
          + '" stroke="var(--danger)" stroke-width="3" stroke-linecap="round" stroke-opacity="0.85"/>'
        );
        parts.push(
          '<circle cx="' + (x - 2).toFixed(1) + '" cy="' + yTop.toFixed(1)
          + '" r="3.2" fill="var(--danger)"/>'
        );
      }
      if (off > 0) {
        const barH = Math.max(10, (off / maxSpike) * (plotH * 0.36));
        const yTop = padT + plotH - barH;
        parts.push(
          '<line x1="' + (x + 2).toFixed(1) + '" y1="' + (padT + plotH).toFixed(1)
          + '" x2="' + (x + 2).toFixed(1) + '" y2="' + yTop.toFixed(1)
          + '" stroke="var(--warn)" stroke-width="3" stroke-linecap="round" stroke-opacity="0.85"/>'
        );
        parts.push(
          '<circle cx="' + (x + 2).toFixed(1) + '" cy="' + yTop.toFixed(1)
          + '" r="3" fill="var(--warn)"/>'
        );
      }
    }

    // Active agent lines (background layer)
    const cloudD = buildPolylinePath(cloudPts);
    if (cloudD) {
      parts.push(
        '<path d="' + cloudD + '" fill="none" stroke="var(--deepseek, #64bdd6)" stroke-width="1.6" stroke-dasharray="2 3" stroke-opacity="0.85"/>'
      );
    }
    const basaltD = buildPolylinePath(basaltPts);
    if (basaltD) {
      parts.push(
        '<path d="' + basaltD + '" fill="none" stroke="var(--qwen, #b494ef)" stroke-width="1.8" stroke-dasharray="5 3" stroke-opacity="0.9"/>'
      );
    }

    // Primary series: KV Hit % and Decode tok/s
    const tokD = buildPolylinePath(tokPts);
    if (tokD) {
      parts.push(
        '<path d="' + tokD + '" fill="none" stroke="var(--accent)" stroke-width="2.1" stroke-linejoin="round" stroke-linecap="round"/>'
      );
    }
    const kvD = buildPolylinePath(kvPts);
    if (kvD) {
      parts.push(
        '<path d="' + kvD + '" fill="none" stroke="var(--ok)" stroke-width="2.3" stroke-linejoin="round" stroke-linecap="round"/>'
      );
    }

    // Point markers when sparse (<= 14 samples) so single-sample & short timelines pop
    if (n <= 14) {
      for (let i = 0; i < coords.length; i++) {
        const c = coords[i];
        if (c.yKv !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yKv.toFixed(1) + '" r="3" fill="var(--ok)"/>');
        }
        if (c.yTok !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yTok.toFixed(1) + '" r="2.8" fill="var(--accent)"/>');
        }
        if (c.yBasalt !== null && c.yKv === null && c.yTok === null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yBasalt.toFixed(1) + '" r="3" fill="var(--qwen, #b494ef)"/>');
        }
      }
    }

    // X-axis local-timezone ticks (start, mid, end)
    const tickIndices = n === 1 ? [0] : (n === 2 ? [0, 1] : [0, Math.floor((n - 1) / 2), n - 1]);
    for (let i = 0; i < tickIndices.length; i++) {
      const idx = tickIndices[i];
      const lbl = formatLocalAxisTick(rows[idx].ts, options.window || "7d");
      const anchor = i === 0 && n > 1 ? "start" : (i === tickIndices.length - 1 && n > 1 ? "end" : "middle");
      parts.push(
        '<text x="' + xAt(idx).toFixed(1) + '" y="' + (H - 10)
        + '" text-anchor="' + anchor + '" font-size="9.5" fill="var(--muted)">' + esc(lbl) + "</text>"
      );
    }

    // Interactive hover crosshair & highlight ring layer
    parts.push(
      '<g class="scaling-hover-layer" style="display:none">'
      + '<line class="scaling-crosshair" x1="0" y1="' + padT + '" x2="0" y2="' + (padT + plotH)
      + '" stroke="var(--text)" stroke-width="1" stroke-dasharray="3 3" stroke-opacity="0.55"/>'
      + '<circle class="scaling-dot-kv" cx="0" cy="0" r="4.5" fill="var(--ok)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
      + '<circle class="scaling-dot-tok" cx="0" cy="0" r="4.2" fill="var(--accent)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
      + '<circle class="scaling-dot-basalt" cx="0" cy="0" r="3.8" fill="var(--qwen, #b494ef)" stroke="var(--bg)" stroke-width="1.5" style="display:none"/>'
      + "</g>"
    );

    // Transparent hover capture rect
    parts.push(
      '<rect class="scaling-hit-area" x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH
      + '" fill="transparent" style="cursor:crosshair"/>'
    );

    parts.push("</svg>");
    return {
      svg: parts.join(""),
      coords: coords,
      layout: { W: W, H: H, padL: padL, padR: padR, padT: padT, padB: padB, plotW: plotW, plotH: plotH },
    };
  }

  // -------------------------------------------------------------------------
  // Chart 2 — Failure & Completion Curve vs Concurrency SVG
  // -------------------------------------------------------------------------

  function buildConcurrencySvg(bucketsData, mode) {
    const axisMode = mode === "total_fleet" ? "total_fleet" : "basalt_slots";
    const data = bucketsData && typeof bucketsData === "object" ? bucketsData : {};
    const buckets = Array.isArray(data[axisMode]) ? data[axisMode] : [];
    const ceilings = data.ceilings && typeof data.ceilings === "object" ? data.ceilings : {};
    const ceilingInfo = ceilings[axisMode] || null;
    const knees = data.knees && typeof data.knees === "object" ? data.knees : {};
    const kneeInfo = knees[axisMode] || null;
    const redlinePct = finiteNum(data.failure_redline_pct) !== null ? Number(data.failure_redline_pct) : 25;

    const W = 640;
    const H = 248;
    const padL = 44;
    const padR = 20;
    const padT = 26;
    const padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const parts = [];
    parts.push(
      '<svg class="scaling-svg" viewBox="0 0 ' + W + " " + H + '" role="img" '
      + 'aria-label="Failure and Completion Curve vs Concurrency" data-chart="concurrency" data-axis="' + esc(axisMode) + '">'
    );

    parts.push(
      '<rect x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH
      + '" rx="6" fill="var(--surface)" fill-opacity="0.55" stroke="var(--border)" stroke-width="1"/>'
    );

    const pctTicks = [0, 25, 50, 75, 100];
    for (let i = 0; i < pctTicks.length; i++) {
      const pct = pctTicks[i];
      const y = padT + plotH - (pct / 100) * plotH;
      parts.push(
        '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + y.toFixed(1)
        + '" stroke="var(--border)" stroke-dasharray="' + (pct === 0 ? "none" : "3 3") + '" stroke-opacity="0.7"/>'
      );
      parts.push(
        '<text x="' + (padL - 7) + '" y="' + (y + 3.5).toFixed(1)
        + '" text-anchor="end" font-size="10" fill="var(--muted)">' + pct + "%</text>"
      );
    }

    // Horizontal 25% failure redline reference
    const yRed = padT + plotH - (redlinePct / 100) * plotH;
    parts.push(
      '<line x1="' + padL + '" y1="' + yRed.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + yRed.toFixed(1)
      + '" stroke="var(--danger)" stroke-width="1.2" stroke-dasharray="6 4" stroke-opacity="0.65"/>'
    );
    parts.push(
      '<text x="' + (padL + plotW - 4) + '" y="' + (yRed - 4).toFixed(1)
      + '" text-anchor="end" font-size="9" fill="var(--danger)" fill-opacity="0.9">redline ' + redlinePct + "%</text>"
    );

    const n = buckets.length;
    const xAt = function (idx) {
      if (n <= 1) return padL + plotW / 2;
      const inset = 22;
      return padL + inset + (idx / (n - 1)) * (plotW - inset * 2);
    };
    const yPct = function (val) {
      const v = finiteNum(val);
      if (v === null) return null;
      return padT + plotH - (Math.max(0, Math.min(100, v)) / 100) * plotH;
    };

    // Vertical policy ceiling marker (e.g. "4" for 2B/2R Basalt ceiling, "9..10" for 10-agent cap)
    if (ceilingInfo && ceilingInfo.bucket_label && n > 0) {
      const cIdx = buckets.findIndex(function (b) { return b.label === ceilingInfo.bucket_label; });
      if (cIdx >= 0) {
        const cx = xAt(cIdx);
        parts.push(
          '<line x1="' + cx.toFixed(1) + '" y1="' + padT + '" x2="' + cx.toFixed(1) + '" y2="' + (padT + plotH)
          + '" stroke="var(--warn)" stroke-width="1.4" stroke-dasharray="4 3" stroke-opacity="0.85"/>'
        );
        const anchor = cx > padL + plotW * 0.72 ? "end" : (cx < padL + plotW * 0.28 ? "start" : "middle");
        parts.push(
          '<text x="' + cx.toFixed(1) + '" y="' + (padT - 8)
          + '" text-anchor="' + anchor + '" font-size="9.5" font-weight="600" fill="var(--warn)">'
          + esc(ceilingInfo.label || "Safe ceiling") + "</text>"
        );
      }
    }

    const donePts = [];
    const failPts = [];
    const blkPts = [];
    const hmtPts = [];
    const coords = [];
    let anyPopulated = false;

    for (let i = 0; i < n; i++) {
      const b = buckets[i];
      const x = xAt(i);
      const hasRuns = (finiteNum(b.runs) || 0) > 0;
      if (hasRuns) anyPopulated = true;
      const yD = hasRuns ? yPct(b.done_pct) : null;
      const yF = hasRuns ? yPct(b.failed_stopped_pct) : null;
      const yB = hasRuns ? yPct(b.blocked_pct) : null;
      const yH = hasRuns ? yPct(b.hit_max_turns_pct) : null;

      donePts.push({ x: x, y: yD });
      failPts.push({ x: x, y: yF });
      blkPts.push({ x: x, y: yB });
      hmtPts.push({ x: x, y: yH });
      coords.push({ index: i, x: x, yDone: yD, yFail: yF, yBlocked: yB, yHmt: yH, bucket: b });

      // X-axis bucket label + run count sub-label
      parts.push(
        '<text x="' + x.toFixed(1) + '" y="' + (padT + plotH + 14)
        + '" text-anchor="middle" font-size="10" fill="' + (hasRuns ? "var(--text)" : "var(--muted)") + '">'
        + esc(b.label) + "</text>"
      );
      parts.push(
        '<text x="' + x.toFixed(1) + '" y="' + (padT + plotH + 26)
        + '" text-anchor="middle" font-size="8.5" fill="var(--muted)">n=' + esc(b.runs || 0) + "</text>"
      );
    }

    if (!anyPopulated) {
      parts.push(
        '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2 - 4).toFixed(1)
        + '" text-anchor="middle" font-size="12" fill="var(--muted)">No historical runs in this window yet</text>'
      );
      parts.push(
        '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2 + 14).toFixed(1)
        + '" text-anchor="middle" font-size="10.5" fill="var(--muted)">Run meta.json concurrency curves populate automatically as Pups complete.</text>'
      );
    } else {
      const hmtD = buildPolylinePath(hmtPts);
      if (hmtD) {
        parts.push('<path d="' + hmtD + '" fill="none" stroke="var(--qwen, #b494ef)" stroke-width="1.8" stroke-dasharray="2 3"/>');
      }
      const blkD = buildPolylinePath(blkPts);
      if (blkD) {
        parts.push('<path d="' + blkD + '" fill="none" stroke="var(--warn)" stroke-width="1.9" stroke-dasharray="5 3"/>');
      }
      const failD = buildPolylinePath(failPts);
      if (failD) {
        parts.push('<path d="' + failD + '" fill="none" stroke="var(--danger)" stroke-width="2.3" stroke-linejoin="round" stroke-linecap="round"/>');
      }
      const doneD = buildPolylinePath(donePts);
      if (doneD) {
        parts.push('<path d="' + doneD + '" fill="none" stroke="var(--ok)" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>');
      }

      // Data points + knee annotation highlight
      for (let i = 0; i < coords.length; i++) {
        const c = coords[i];
        if (c.yDone !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yDone.toFixed(1) + '" r="3.4" fill="var(--ok)" stroke="var(--bg)" stroke-width="1.2"/>');
        }
        if (c.yFail !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yFail.toFixed(1) + '" r="3.4" fill="var(--danger)" stroke="var(--bg)" stroke-width="1.2"/>');
        }
        if (c.yBlocked !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yBlocked.toFixed(1) + '" r="2.8" fill="var(--warn)"/>');
        }
        if (c.yHmt !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yHmt.toFixed(1) + '" r="2.8" fill="var(--qwen, #b494ef)"/>');
        }

        if (kneeInfo && c.bucket.label === kneeInfo.bucket_label && c.yFail !== null) {
          const ky = c.yFail;
          parts.push(
            '<circle cx="' + c.x.toFixed(1) + '" cy="' + ky.toFixed(1)
            + '" r="7.5" fill="none" stroke="var(--danger)" stroke-width="2" stroke-dasharray="3 2"/>'
          );
          const lblY = ky > padT + 26 ? (ky - 13) : (ky + 20);
          const anchor = c.x > padL + plotW * 0.72 ? "end" : "middle";
          parts.push(
            '<text x="' + c.x.toFixed(1) + '" y="' + lblY.toFixed(1)
            + '" text-anchor="' + anchor + '" font-size="9.5" font-weight="700" fill="var(--danger)">KNEE @ ' + esc(c.bucket.label) + "</text>"
          );
        }
      }
    }

    // Interactive hover crosshair & highlight ring layer
    parts.push(
      '<g class="scaling-hover-layer" style="display:none">'
      + '<line class="scaling-crosshair" x1="0" y1="' + padT + '" x2="0" y2="' + (padT + plotH)
      + '" stroke="var(--text)" stroke-width="1" stroke-dasharray="3 3" stroke-opacity="0.55"/>'
      + '<circle class="scaling-dot-done" cx="0" cy="0" r="5" fill="var(--ok)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
      + '<circle class="scaling-dot-fail" cx="0" cy="0" r="5" fill="var(--danger)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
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
    };
  }

  // -------------------------------------------------------------------------
  // Card rendering + interactive tooltip bindings
  // -------------------------------------------------------------------------

  const controllerState = {
    container: null,
    windowName: "7d",
    axisMode: "basalt_slots",
    data: null,
    inFlight: false,
    reqSeq: 0,
    abortController: null,
    timelineMeta: null,
    concurrencyMeta: null,
  };

  function positionTooltip(stageEl, tooltipEl, svgX, layout) {
    if (!stageEl || !tooltipEl) return;
    const rect = stageEl.getBoundingClientRect();
    const px = rect.width > 0 ? (svgX / layout.W) * rect.width : 0;
    const ttW = tooltipEl.offsetWidth || 220;
    let left = px + 12;
    if (left + ttW > rect.width - 6) {
      left = Math.max(6, px - ttW - 12);
    }
    tooltipEl.style.left = Math.round(left) + "px";
    tooltipEl.style.top = "10px";
  }

  function wireTimelineHover(stageEl, meta) {
    if (!stageEl || !meta || !meta.coords.length) return;
    const svg = stageEl.querySelector("svg");
    const hit = stageEl.querySelector(".scaling-hit-area");
    const layer = stageEl.querySelector(".scaling-hover-layer");
    const line = stageEl.querySelector(".scaling-crosshair");
    const dotKv = stageEl.querySelector(".scaling-dot-kv");
    const dotTok = stageEl.querySelector(".scaling-dot-tok");
    const dotBas = stageEl.querySelector(".scaling-dot-basalt");
    const tt = stageEl.querySelector(".scaling-tooltip");
    if (!svg || !hit || !layer || !line || !tt) return;

    function showAt(clientX) {
      const rect = svg.getBoundingClientRect();
      if (rect.width <= 0) return;
      const svgX = ((clientX - rect.left) / rect.width) * meta.layout.W;
      let best = meta.coords[0];
      let bestDist = Math.abs(best.x - svgX);
      for (let i = 1; i < meta.coords.length; i++) {
        const d = Math.abs(meta.coords[i].x - svgX);
        if (d < bestDist) {
          bestDist = d;
          best = meta.coords[i];
        }
      }
      layer.style.display = "";
      line.setAttribute("x1", best.x.toFixed(1));
      line.setAttribute("x2", best.x.toFixed(1));

      if (dotKv && best.yKv !== null) {
        dotKv.setAttribute("cx", best.x.toFixed(1));
        dotKv.setAttribute("cy", best.yKv.toFixed(1));
        dotKv.style.display = "";
      } else if (dotKv) {
        dotKv.style.display = "none";
      }
      if (dotTok && best.yTok !== null) {
        dotTok.setAttribute("cx", best.x.toFixed(1));
        dotTok.setAttribute("cy", best.yTok.toFixed(1));
        dotTok.style.display = "";
      } else if (dotTok) {
        dotTok.style.display = "none";
      }
      if (dotBas && best.yBasalt !== null) {
        dotBas.setAttribute("cx", best.x.toFixed(1));
        dotBas.setAttribute("cy", best.yBasalt.toFixed(1));
        dotBas.style.display = "";
      } else if (dotBas) {
        dotBas.style.display = "none";
      }

      const r = best.row || {};
      const vramStr = finiteNum(r.vram_used_mib) !== null
        ? (fmtNum(r.vram_used_mib / 1024, 1, " GiB") + (finiteNum(r.vram_total_mib) !== null ? " / " + fmtNum(r.vram_total_mib / 1024, 0, " GiB") : ""))
        : "—";
      const ramStr = finiteNum(r.ram_used_gib) !== null
        ? (fmtNum(r.ram_used_gib, 1, " GiB") + (finiteNum(r.ram_total_gib) !== null ? " / " + fmtNum(r.ram_total_gib, 0, " GiB") : ""))
        : "—";

      tt.innerHTML =
        '<div class="scaling-tt-head">' + esc(formatLocalTimestamp(r.ts)) + "</div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">KV Hit Rate</span><span class="scaling-tt-v" style="color:var(--ok)">' + esc(fmtNum(r.kv_hit_rate_pct, 1, "%")) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Decode Speed</span><span class="scaling-tt-v" style="color:var(--accent)">' + esc(fmtNum(r.decode_tok_s, 1, " tok/s")) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Evictions / Offload Δ</span><span class="scaling-tt-v">' + esc(String(r.evictions_delta || 0)) + " / " + esc(String(r.cpu_offload_delta || 0)) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Queued / Preempted</span><span class="scaling-tt-v">' + esc(String(r.queued_or_preempted || 0)) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Active Basalt / Cloud</span><span class="scaling-tt-v">' + esc(String(r.active_basalt_agents || 0)) + " / " + esc(String(r.active_cloud_helium_agents || 0)) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">VRAM / RAM</span><span class="scaling-tt-v">' + esc(vramStr) + " · " + esc(ramStr) + "</span></div>";
      tt.classList.add("visible");
      positionTooltip(stageEl, tt, best.x, meta.layout);
    }

    hit.addEventListener("mousemove", function (ev) { showAt(ev.clientX); });
    hit.addEventListener("mouseleave", function () {
      layer.style.display = "none";
      tt.classList.remove("visible");
    });
  }

  function wireConcurrencyHover(stageEl, meta, axisMode) {
    if (!stageEl || !meta || !meta.coords.length) return;
    const svg = stageEl.querySelector("svg");
    const hit = stageEl.querySelector(".scaling-hit-area");
    const layer = stageEl.querySelector(".scaling-hover-layer");
    const line = stageEl.querySelector(".scaling-crosshair");
    const dotDone = stageEl.querySelector(".scaling-dot-done");
    const dotFail = stageEl.querySelector(".scaling-dot-fail");
    const tt = stageEl.querySelector(".scaling-tooltip");
    if (!svg || !hit || !layer || !line || !tt) return;

    const unitLabel = axisMode === "total_fleet" ? "Total Fleet Agents" : "Basalt Slots";

    function showAt(clientX) {
      const rect = svg.getBoundingClientRect();
      if (rect.width <= 0) return;
      const svgX = ((clientX - rect.left) / rect.width) * meta.layout.W;
      let best = meta.coords[0];
      let bestDist = Math.abs(best.x - svgX);
      for (let i = 1; i < meta.coords.length; i++) {
        const d = Math.abs(meta.coords[i].x - svgX);
        if (d < bestDist) {
          bestDist = d;
          best = meta.coords[i];
        }
      }
      layer.style.display = "";
      line.setAttribute("x1", best.x.toFixed(1));
      line.setAttribute("x2", best.x.toFixed(1));
      if (dotDone && best.yDone !== null) {
        dotDone.setAttribute("cx", best.x.toFixed(1));
        dotDone.setAttribute("cy", best.yDone.toFixed(1));
        dotDone.style.display = "";
      } else if (dotDone) {
        dotDone.style.display = "none";
      }
      if (dotFail && best.yFail !== null) {
        dotFail.setAttribute("cx", best.x.toFixed(1));
        dotFail.setAttribute("cy", best.yFail.toFixed(1));
        dotFail.style.display = "";
      } else if (dotFail) {
        dotFail.style.display = "none";
      }

      const b = best.bucket || {};
      const runs = finiteNum(b.runs) || 0;
      const failBreak = " (" + (b.failed_count || 0) + "F / " + (b.stopped_count || 0) + "S)";
      const partialRow = (b.partial_pct != null)
        ? '<div class="scaling-tt-row"><span class="scaling-tt-k">Partial %</span><span class="scaling-tt-v">' + esc(fmtNum(b.partial_pct, 1, "%")) + (runs ? " (" + esc(String(b.partial_count || 0)) + ")" : "") + "</span></div>"
        : "";
      tt.innerHTML =
        '<div class="scaling-tt-head">' + esc(unitLabel) + ": " + esc(b.label || "—") + " · " + esc(String(runs)) + " run" + (runs === 1 ? "" : "s") + "</div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Done %</span><span class="scaling-tt-v" style="color:var(--ok)">' + esc(fmtNum(b.done_pct, 1, "%")) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Failed + Stopped %</span><span class="scaling-tt-v" style="color:var(--danger)">' + esc(fmtNum(b.failed_stopped_pct, 1, "%")) + esc(runs ? failBreak : "") + "</span></div>"
        + partialRow
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Blocked %</span><span class="scaling-tt-v" style="color:var(--warn)">' + esc(fmtNum(b.blocked_pct, 1, "%")) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Hit-Max-Turns %</span><span class="scaling-tt-v" style="color:var(--qwen, #b494ef)">' + esc(fmtNum(b.hit_max_turns_pct, 1, "%")) + "</span></div>"
        + '<div class="scaling-tt-row"><span class="scaling-tt-k">Median Decode</span><span class="scaling-tt-v">' + esc(fmtNum(b.median_tok_s, 1, " tok/s")) + "</span></div>"
        + (b.knee_annotation ? '<div class="scaling-tt-note">' + esc(b.knee_annotation) + "</div>" : "");
      tt.classList.add("visible");
      positionTooltip(stageEl, tt, best.x, meta.layout);
    }

    hit.addEventListener("mousemove", function (ev) { showAt(ev.clientX); });
    hit.addEventListener("mouseleave", function () {
      layer.style.display = "none";
      tt.classList.remove("visible");
    });
  }

  function renderCardHtml(payload, axisMode) {
    const data = payload && typeof payload === "object" ? payload : {};
    const mode = axisMode === "total_fleet" ? "total_fleet" : "basalt_slots";
    const win = String(data.window || controllerState.windowName || "7d");
    const online = Boolean(data.basalt_online);
    const latest = data.latest && typeof data.latest === "object" ? data.latest : {};
    const timeline = Array.isArray(data.timeline) ? data.timeline : [];
    const buckets = data.concurrency_buckets && typeof data.concurrency_buckets === "object"
      ? data.concurrency_buckets
      : {};
    const knees = buckets.knees && typeof buckets.knees === "object" ? buckets.knees : {};
    const activeKnee = knees[mode] || null;

    const tlBuilt = buildTimelineSvg(timeline, { window: win });
    const ccBuilt = buildConcurrencySvg(buckets, mode);

    const vramText = finiteNum(latest.vram_used_mib) !== null
      ? (fmtNum(latest.vram_used_mib / 1024, 1, "G") + (finiteNum(latest.vram_total_mib) !== null ? " / " + fmtNum(latest.vram_total_mib / 1024, 0, "G") : ""))
      : "—";
    const ramText = finiteNum(latest.ram_used_gib) !== null
      ? (fmtNum(latest.ram_used_gib, 1, "G") + (finiteNum(latest.ram_total_gib) !== null ? " / " + fmtNum(latest.ram_total_gib, 0, "G") : ""))
      : "—";
    const agentsText = String(latest.active_basalt_agents || 0) + " Basalt · " + String(latest.active_cloud_helium_agents || 0) + " Cloud";

    const offlineBanner = online ? "" : (
      '<div class="scaling-offline-banner" id="scalingOfflineBanner">'
      + '<span><strong>Basalt offline (degraded mode):</strong> local GPU telemetry at <code>'
      + esc(data.basalt_url || "http://127.0.0.1:8085")
      + "</code> is currently unreachable. Historical samples &amp; run-concurrency curves remain active.</span>"
      + '<span style="font-size:11px;color:var(--muted)">Non-blocking · &le;1.5s probe</span>'
      + "</div>"
    );

    const analyzedRuns = mode === "total_fleet"
      ? (buckets.total_runs_analyzed || 0) + " total runs analyzed (" + win + ")"
      : (buckets.basalt_runs_analyzed || 0) + " Basalt runs analyzed (" + win + ")";

    const kneeFoot = activeKnee
      ? '<span class="scaling-knee-pill">' + esc(activeKnee.reason || ("Knee @ " + activeKnee.bucket_label)) + "</span>"
      : '<span>No degradation knee crossed in ' + esc(win) + " window</span>";

    const html =
      '<div class="scaling-head">'
      + '<div class="scaling-head-main">'
      + '<div class="scaling-title-row">'
      + '<span class="scaling-title">Fleet Scaling &amp; KV Thrash Telemetry</span>'
      + '<span class="scaling-status-pill ' + (online ? "online" : "offline") + '" id="scalingBasaltStatusPill">'
      + '<span class="scaling-status-dot"></span>' + (online ? "Basalt Live" : "Basalt Offline")
      + "</span>"
      + "</div>"
      + '<div class="scaling-sub">Live local Basalt KV-cache hit rate, eviction/CPU-offload spikes &amp; historical run-completion curves vs concurrency (' + esc(win) + " window).</div>"
      + "</div>"
      + '<div class="scaling-head-actions">'
      + '<button class="btn-ghost" type="button" id="scalingRefreshBtn" style="font-size:11.5px;padding:4px 10px">Refresh Telemetry</button>'
      + "</div>"
      + "</div>"
      + offlineBanner
      + '<div class="scaling-kpi-strip">'
      + '<div class="scaling-kpi-chip"><span class="scaling-kpi-k">KV Hit</span><span class="scaling-kpi-v" style="color:var(--ok)">' + esc(fmtNum(latest.kv_hit_rate_pct, 1, "%")) + "</span></div>"
      + '<div class="scaling-kpi-chip"><span class="scaling-kpi-k">Decode</span><span class="scaling-kpi-v" style="color:var(--accent)">' + esc(fmtNum(latest.decode_tok_s, 1, " tok/s")) + "</span></div>"
      + '<div class="scaling-kpi-chip"><span class="scaling-kpi-k">VRAM</span><span class="scaling-kpi-v">' + esc(vramText) + "</span></div>"
      + '<div class="scaling-kpi-chip"><span class="scaling-kpi-k">RAM</span><span class="scaling-kpi-v">' + esc(ramText) + "</span></div>"
      + '<div class="scaling-kpi-chip"><span class="scaling-kpi-k">Active</span><span class="scaling-kpi-v">' + esc(agentsText) + "</span></div>"
      + "</div>"
      + '<div class="scaling-grid">'
      // Panel 1: KV Thrash & Throughput Timeline
      + '<div class="scaling-panel">'
      + '<div class="scaling-panel-head">'
      + '<div><div class="scaling-panel-title">KV Thrash &amp; Throughput Timeline</div>'
      + '<div class="scaling-panel-sub">KV hit %, decode tok/s, eviction/offload spikes &amp; active agent load</div></div>'
      + "</div>"
      + '<div class="scaling-legend">'
      + '<span class="scaling-legend-item"><span class="scaling-swatch" style="background:var(--ok)"></span>KV Hit %</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch" style="background:var(--accent)"></span>Decode tok/s</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch dashed" style="color:var(--qwen, #b494ef)"></span>Basalt agents</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch dotted" style="color:var(--deepseek, #64bdd6)"></span>Cloud/Helium</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch spike" style="background:var(--danger)"></span>Evictions Δ</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch spike" style="background:var(--warn)"></span>CPU Offload Δ</span>'
      + "</div>"
      + '<div class="scaling-svg-stage" id="scalingChartTimeline">'
      + tlBuilt.svg
      + '<div class="scaling-tooltip" role="tooltip"></div>'
      + "</div>"
      + '<div class="scaling-panel-foot">'
      + "<span>"
      + (data.timeline_downsampled && Number(data.timeline_total) > timeline.length
        ? (esc(String(timeline.length)) + " pts from " + esc(String(data.timeline_total)) + " samples (cap " + esc(String(data.ring_buffer_max || 2000)) + ")")
        : (esc(String(timeline.length)) + " sample" + (timeline.length === 1 ? "" : "s") + " in ring buffer (cap " + esc(String(data.ring_buffer_max || 2000)) + ")"))
      + "</span>"
      + "<span>Updated: " + esc(formatLocalTimestamp(data.generated_at)) + "</span>"
      + "</div>"
      + "</div>"
      // Panel 2: Failure & Completion Curve vs Concurrency
      + '<div class="scaling-panel">'
      + '<div class="scaling-panel-head">'
      + '<div><div class="scaling-panel-title">Failure &amp; Completion Curve vs Concurrency</div>'
      + '<div class="scaling-panel-sub">Peak overlapping runs from fast meta.json intervals</div></div>'
      + '<div class="scaling-axis-toggle" role="group" aria-label="Concurrency axis mode">'
      + '<button type="button" class="scaling-axis-btn' + (mode === "basalt_slots" ? " active" : "") + '" data-scaling-axis="basalt_slots" aria-pressed="' + (mode === "basalt_slots" ? "true" : "false") + '">Basalt Slots</button>'
      + '<button type="button" class="scaling-axis-btn' + (mode === "total_fleet" ? " active" : "") + '" data-scaling-axis="total_fleet" aria-pressed="' + (mode === "total_fleet" ? "true" : "false") + '">Total Fleet Agents</button>'
      + "</div>"
      + "</div>"
      + '<div class="scaling-legend">'
      + '<span class="scaling-legend-item"><span class="scaling-swatch" style="background:var(--ok)"></span>Done %</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch" style="background:var(--danger)"></span>Failed + Stopped %</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch dashed" style="color:var(--warn)"></span>Blocked %</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch dotted" style="color:var(--qwen, #b494ef)"></span>Hit-Max-Turns %</span>'
      + "</div>"
      + '<div class="scaling-svg-stage" id="scalingChartConcurrency">'
      + ccBuilt.svg
      + '<div class="scaling-tooltip" role="tooltip"></div>'
      + "</div>"
      + '<div class="scaling-panel-foot">'
      + "<span>" + esc(analyzedRuns) + "</span>"
      + kneeFoot
      + "</div>"
      + "</div>"
      + "</div>";

    return { html: html, timelineMeta: tlBuilt, concurrencyMeta: ccBuilt };
  }

  function mountCurrent() {
    const container = controllerState.container
      || (typeof document !== "undefined" ? document.getElementById("usageScalingCard") : null);
    if (!container) return;
    controllerState.container = container;
    ensureStyles();

    if (!controllerState.data) {
      container.innerHTML =
        '<div class="scaling-head"><div class="scaling-head-main">'
        + '<span class="scaling-title">Fleet Scaling &amp; KV Thrash Telemetry</span>'
        + '<span class="scaling-sub">Loading Basalt KV telemetry &amp; concurrency correlation curves&hellip;</span>'
        + "</div></div>";
      return;
    }

    const rendered = renderCardHtml(controllerState.data, controllerState.axisMode);
    controllerState.timelineMeta = rendered.timelineMeta;
    controllerState.concurrencyMeta = rendered.concurrencyMeta;
    container.innerHTML = rendered.html;

    const tlStage = container.querySelector("#scalingChartTimeline");
    const ccStage = container.querySelector("#scalingChartConcurrency");
    wireTimelineHover(tlStage, rendered.timelineMeta);
    wireConcurrencyHover(ccStage, rendered.concurrencyMeta, controllerState.axisMode);

    container.querySelectorAll("[data-scaling-axis]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const nextMode = btn.getAttribute("data-scaling-axis") === "total_fleet" ? "total_fleet" : "basalt_slots";
        if (nextMode !== controllerState.axisMode) {
          controllerState.axisMode = nextMode;
          mountCurrent();
        }
      });
    });

    const refreshBtn = container.querySelector("#scalingRefreshBtn");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", function () {
        refresh(controllerState.windowName, { force: true });
      });
    }
  }

  async function refresh(windowName, opts) {
    const reqWin = String(windowName || controllerState.windowName || "7d");
    const force = Boolean(opts && opts.force);
    controllerState.windowName = reqWin;

    const container = controllerState.container
      || (typeof document !== "undefined" ? document.getElementById("usageScalingCard") : null);
    if (!container) return;
    controllerState.container = container;
    ensureStyles();

    // Monotonic sequence + AbortController guard (wp-fat.6): rapid 24h/7d/30d
    // switches abort superseded fetches and never overwrite with stale responses.
    const seq = ++controllerState.reqSeq;
    if (controllerState.abortController) {
      try { controllerState.abortController.abort(); } catch (_) {}
      controllerState.abortController = null;
    }
    const ac = (typeof AbortController === "function") ? new AbortController() : null;
    controllerState.abortController = ac;
    controllerState.inFlight = true;

    try {
      let url = "/api/usage/scaling?window=" + encodeURIComponent(reqWin);
      if (force) url += "&force=1";
      const fetchInit = ac ? { cache: "no-store", signal: ac.signal } : { cache: "no-store" };
      const res = await fetch(url, fetchInit);
      if (seq !== controllerState.reqSeq) return;
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      if (seq !== controllerState.reqSeq) return;
      controllerState.data = data;
    } catch (err) {
      if (seq !== controllerState.reqSeq) return;
      if (err && err.name === "AbortError") return;
      if (!controllerState.data) {
        controllerState.data = {
          ok: false,
          window: reqWin,
          generated_at: new Date().toISOString(),
          basalt_online: false,
          basalt_url: "http://127.0.0.1:8085",
          basalt_error: String(err || "fetch failed"),
          latest: {},
          timeline: [],
          ring_buffer_max: 2000,
          concurrency_buckets: { basalt_slots: [], total_fleet: [], ceilings: {}, knees: {} },
        };
      }
    } finally {
      if (seq === controllerState.reqSeq) {
        controllerState.inFlight = false;
        if (controllerState.abortController === ac) {
          controllerState.abortController = null;
        }
        mountCurrent();
      }
    }
  }

  function setAxisMode(mode) {
    controllerState.axisMode = mode === "total_fleet" ? "total_fleet" : "basalt_slots";
    mountCurrent();
  }

  function init(containerEl) {
    if (containerEl) controllerState.container = containerEl;
    ensureStyles();
    mountCurrent();
    return global.WolfeDenScalingCharts;
  }

  global.WolfeDenScalingCharts = {
    esc: esc,
    formatLocalTimestamp: formatLocalTimestamp,
    formatLocalAxisTick: formatLocalAxisTick,
    buildTimelineSvg: buildTimelineSvg,
    buildConcurrencySvg: buildConcurrencySvg,
    renderCardHtml: renderCardHtml,
    refresh: refresh,
    setAxisMode: setAxisMode,
    init: init,
  };
})(typeof window !== "undefined" ? window : globalThis);
