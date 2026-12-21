/* Fleet Scaling & KV Thrash Telemetry interactive SVG line charts (wp-dcu.2, wp-e3l.14).
 *
 * Self-contained browser module with zero external dependencies, served via
 * routes_static.py at /js/scaling-charts.js.
 *
 * Exposes ``window.WolfeDenScalingCharts`` for Usage & Performance view
 * integration (#usageView and #performanceView for wp-e3l.10), expandable
 * chart lightbox integration (via ``window.WolfeDenChartLightbox``), and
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
      ".scaling-unavail-banner { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 6px 10px; border-radius: 8px; font-size: 11.5px; line-height: 1.35; color: var(--text); background: color-mix(in srgb, var(--warn) 10%, var(--surface)); border: 1px solid color-mix(in srgb, var(--warn) 36%, var(--border)); }",
      ".scaling-unavail-tag { font-family: var(--font-mono, monospace); font-size: 10.5px; padding: 1px 6px; border-radius: 999px; background: color-mix(in srgb, var(--warn) 16%, transparent); color: var(--warn); font-weight: 600; }",
      ".scaling-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }",
      "@media (max-width: 1080px) { .scaling-grid { grid-template-columns: 1fr; } }",
      ".scaling-panel { display: flex; flex-direction: column; gap: 8px; padding: 12px 14px; border-radius: 12px; background: var(--bg); border: 1px solid var(--border); min-width: 0; }",
      ".scaling-panel-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; flex-wrap: wrap; }",
      ".scaling-panel-actions { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }",
      ".scaling-panel-title { font-size: 13px; font-weight: 600; color: var(--text); }",
      ".scaling-panel-sub { font-size: 11.5px; color: var(--muted); }",
      ".scaling-axis-toggle { display: inline-flex; align-items: center; gap: 2px; padding: 2px; border-radius: 8px; background: var(--surface); border: 1px solid var(--border); }",
      ".scaling-axis-btn { border: 1px solid transparent; background: transparent; color: var(--muted); border-radius: 6px; padding: 3px 9px; font-size: 11px; font-weight: 600; cursor: pointer; white-space: nowrap; transition: background 0.14s, color 0.14s, border-color 0.14s; }",
      ".scaling-axis-btn:hover { color: var(--text); }",
      ".scaling-axis-btn.active { background: color-mix(in srgb, var(--accent) 18%, transparent); border-color: color-mix(in srgb, var(--accent) 50%, transparent); color: var(--text); }",
      ".scaling-legend { display: flex; flex-wrap: wrap; gap: 10px; font-size: 11px; color: var(--muted); align-items: center; }",
      ".scaling-legend-item { display: inline-flex; align-items: center; gap: 5px; }",
      ".scaling-legend-item.is-unavailable { opacity: 0.72; }",
      ".scaling-legend-unavail { font-family: var(--font-mono, monospace); font-size: 10px; color: var(--warn); }",
      ".scaling-swatch { width: 12px; height: 3px; border-radius: 2px; display: inline-block; }",
      ".scaling-swatch.dashed { background: transparent !important; border-top: 2px dashed currentColor; height: 0; }",
      ".scaling-swatch.dotted { background: transparent !important; border-top: 2px dotted currentColor; height: 0; }",
      ".scaling-swatch.spike { width: 7px; height: 7px; border-radius: 50%; }",
      ".scaling-svg-stage { position: relative; width: 100%; overflow: visible; }",
      ".scaling-svg { width: 100%; height: auto; display: block; overflow: visible; user-select: none; }",
      ".scaling-svg text { font-family: var(--font-mono, monospace); }",
      ".scaling-tooltip { position: absolute; top: 8px; left: 8px; z-index: 20; min-width: 195px; max-width: 280px; padding: 8px 10px; border-radius: 9px; background: var(--surface); border: 1px solid var(--border-strong, var(--border)); box-shadow: 0 8px 24px rgba(0, 0, 0, 0.28); font-size: 11.5px; color: var(--text); pointer-events: none; opacity: 0; transition: opacity 0.1s ease; }",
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

  function summarizeTimelineSeries(timeline) {
    const rows = Array.isArray(timeline) ? timeline : [];
    let kvCount = 0;
    let tokCount = 0;
    let maxTok = 60;
    let maxAgents = 4;
    for (let i = 0; i < rows.length; i++) {
      const r = rows[i] || {};
      const kvVal = finiteNum(r.kv_hit_rate_pct);
      if (kvVal !== null) kvCount += 1;
      const tVal = finiteNum(r.decode_tok_s);
      if (tVal !== null) {
        tokCount += 1;
        if (tVal > maxTok) maxTok = tVal;
      }
      const aBasalt = finiteNum(r.active_basalt_agents) || 0;
      const aCloud = finiteNum(r.active_cloud_helium_agents) || 0;
      const aMax = Math.max(aBasalt, aCloud);
      if (aMax > maxAgents) maxAgents = aMax;
    }
    maxTok = Math.ceil(maxTok / 10) * 10;
    maxAgents = Math.max(4, Math.ceil(maxAgents));

    const kvAvailable = kvCount > 0;
    const tokAvailable = tokCount > 0;
    let unavailableText = "";
    if (rows.length > 0 && !kvAvailable && !tokAvailable) {
      unavailableText = "KV Hit % & Decode tok/s unavailable (—) in this window — displaying active agent counts on the 0–" + maxAgents + " agent scale.";
    } else if (rows.length > 0 && !kvAvailable) {
      unavailableText = "KV Hit % unavailable (—) in this window — showing Decode tok/s & active agent counts (0–" + maxAgents + " scale).";
    } else if (rows.length > 0 && !tokAvailable) {
      unavailableText = "Decode tok/s unavailable (—) in this window — showing KV Hit % & active agent counts (0–" + maxAgents + " scale).";
    }

    return {
      totalPoints: rows.length,
      kvCount: kvCount,
      tokCount: tokCount,
      kvAvailable: kvAvailable,
      tokAvailable: tokAvailable,
      maxTok: maxTok,
      maxAgents: maxAgents,
      unavailableText: unavailableText,
    };
  }

  // -------------------------------------------------------------------------
  // Chart 1 — KV Thrash & Throughput Timeline SVG
  // -------------------------------------------------------------------------

  function buildTimelineSvg(timeline, opts) {
    const rows = Array.isArray(timeline) ? timeline : [];
    const options = opts || {};
    const expanded = Boolean(options.expanded);
    const series = summarizeTimelineSeries(rows);
    const maxTok = series.maxTok;
    const maxAgents = series.maxAgents;

    const W = expanded ? 960 : 640;
    const H = expanded ? 400 : 248;
    const padL = expanded ? 58 : 44;
    const padR = expanded ? 62 : 46;
    const padT = expanded ? 32 : 20;
    const padB = expanded ? 46 : 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const tickFs = expanded ? 12.5 : 10;
    const axisFs = expanded ? 12 : 9.5;
    const xTickFs = expanded ? 12 : 9.5;
    const agentTickFs = expanded ? 12 : 9;

    const parts = [];
    parts.push(
      '<svg class="scaling-svg" viewBox="0 0 ' + W + " " + H + '" preserveAspectRatio="xMidYMid meet" role="img" '
      + 'aria-label="KV Thrash and Throughput Timeline" data-chart="timeline"'
      + (expanded ? ' data-expanded="true"' : "") + ">"
    );

    // Subtle plot background
    parts.push(
      '<rect x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH
      + '" rx="6" fill="var(--surface)" fill-opacity="0.55" stroke="var(--border)" stroke-width="1"/>'
    );

    // Horizontal gridlines (0, 25, 50, 75, 100 % on left axis)
    const pctTicks = [0, 25, 50, 75, 100];
    for (let i = 0; i < pctTicks.length; i++) {
      const pct = pctTicks[i];
      const y = padT + plotH - (pct / 100) * plotH;
      parts.push(
        '<line x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + y.toFixed(1)
        + '" stroke="var(--border)" stroke-dasharray="' + (pct === 0 ? "none" : "3 3") + '" stroke-opacity="0.7"/>'
      );
      parts.push(
        '<text x="' + (padL - 8) + '" y="' + (y + (expanded ? 4.5 : 3.5)).toFixed(1)
        + '" text-anchor="end" font-size="' + tickFs + '" fill="' + (series.kvAvailable || !rows.length ? "var(--muted)" : "var(--dim, var(--muted))") + '">'
        + pct + "%</text>"
      );
      const tokTick = Math.round((pct / 100) * maxTok);
      parts.push(
        '<text x="' + (padL + plotW + 8) + '" y="' + (y + (expanded ? 4.5 : 3.5)).toFixed(1)
        + '" text-anchor="start" font-size="' + tickFs + '" fill="' + (series.tokAvailable || !rows.length ? "var(--muted)" : "var(--dim, var(--muted))") + '">'
        + tokTick + "</text>"
      );
    }

    // Explicit agent-count scale ticks along right-inner plot margin (0, mid, maxAgents)
    const agentTicks = [0, Math.round(maxAgents / 2), maxAgents];
    for (let i = 0; i < agentTicks.length; i++) {
      const aVal = agentTicks[i];
      if (i === 1 && (aVal === 0 || aVal === maxAgents)) continue;
      const ay = padT + plotH - (aVal / maxAgents) * plotH;
      const ly = i === 0 ? (ay - 5) : (i === agentTicks.length - 1 ? (ay + (expanded ? 14 : 11)) : (ay + 4));
      parts.push(
        '<text class="scaling-agent-scale-tick" x="' + (padL + plotW - 6) + '" y="' + ly.toFixed(1)
        + '" text-anchor="end" font-size="' + agentTickFs + '" fill="var(--qwen, #b494ef)" fill-opacity="0.92">'
        + aVal + "a</text>"
      );
    }

    // Axis corner units + explicit agent-count scale label
    const kvCorner = (!rows.length || series.kvAvailable) ? "KV Hit %" : "KV Hit % (—)";
    const tokCorner = (!rows.length || series.tokAvailable) ? "tok/s" : "tok/s (—)";
    const cornerY = expanded ? 20 : 12;
    parts.push(
      '<text x="' + padL + '" y="' + cornerY + '" text-anchor="start" font-size="' + axisFs
      + '" font-weight="600" fill="' + ((!rows.length || series.kvAvailable) ? "var(--ok)" : "var(--muted)") + '">' + esc(kvCorner) + "</text>"
    );
    parts.push(
      '<text class="scaling-agent-scale-label" x="' + (padL + plotW / 2).toFixed(1) + '" y="' + cornerY
      + '" text-anchor="middle" font-size="' + axisFs + '" font-weight="600" fill="var(--qwen, #b494ef)">'
      + "Agents scale: 0–" + maxAgents + "</text>"
    );
    parts.push(
      '<text x="' + (padL + plotW) + '" y="' + cornerY + '" text-anchor="end" font-size="' + axisFs
      + '" font-weight="600" fill="' + ((!rows.length || series.tokAvailable) ? "var(--accent)" : "var(--muted)") + '">' + esc(tokCorner) + "</text>"
    );

    if (!rows.length) {
      parts.push(
        '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2 - 6).toFixed(1)
        + '" text-anchor="middle" font-size="' + (expanded ? 15 : 12) + '" fill="var(--muted)">No telemetry samples in this window yet</text>'
      );
      parts.push(
        '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2 + 16).toFixed(1)
        + '" text-anchor="middle" font-size="' + (expanded ? 12.5 : 10.5) + '" fill="var(--muted)">Samples record automatically as WolfeDen polls Basalt &amp; active agents.</text>'
      );
      parts.push("</svg>");
      return {
        svg: parts.join(""),
        coords: [],
        series: series,
        layout: { W: W, H: H, padL: padL, padR: padR, padT: padT, padB: padB, plotW: plotW, plotH: plotH },
      };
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
      const spikeW = expanded ? 4 : 3;
      if (ev > 0) {
        const barH = Math.max(12, (ev / maxSpike) * (plotH * 0.42));
        const yTop = padT + plotH - barH;
        parts.push(
          '<line x1="' + (x - 2.5).toFixed(1) + '" y1="' + (padT + plotH).toFixed(1)
          + '" x2="' + (x - 2.5).toFixed(1) + '" y2="' + yTop.toFixed(1)
          + '" stroke="var(--danger)" stroke-width="' + spikeW + '" stroke-linecap="round" stroke-opacity="0.85"/>'
        );
        parts.push(
          '<circle cx="' + (x - 2.5).toFixed(1) + '" cy="' + yTop.toFixed(1)
          + '" r="' + (expanded ? 4 : 3.2) + '" fill="var(--danger)"/>'
        );
      }
      if (off > 0) {
        const barH = Math.max(12, (off / maxSpike) * (plotH * 0.36));
        const yTop = padT + plotH - barH;
        parts.push(
          '<line x1="' + (x + 2.5).toFixed(1) + '" y1="' + (padT + plotH).toFixed(1)
          + '" x2="' + (x + 2.5).toFixed(1) + '" y2="' + yTop.toFixed(1)
          + '" stroke="var(--warn)" stroke-width="' + spikeW + '" stroke-linecap="round" stroke-opacity="0.85"/>'
        );
        parts.push(
          '<circle cx="' + (x + 2.5).toFixed(1) + '" cy="' + yTop.toFixed(1)
          + '" r="' + (expanded ? 3.8 : 3) + '" fill="var(--warn)"/>'
        );
      }
    }

    // Active agent lines (background layer)
    const cloudD = buildPolylinePath(cloudPts);
    if (cloudD) {
      parts.push(
        '<path d="' + cloudD + '" fill="none" stroke="var(--deepseek, #64bdd6)" stroke-width="' + (expanded ? 2.2 : 1.6) + '" stroke-dasharray="2 3" stroke-opacity="0.88"/>'
      );
    }
    const basaltD = buildPolylinePath(basaltPts);
    if (basaltD) {
      parts.push(
        '<path d="' + basaltD + '" fill="none" stroke="var(--qwen, #b494ef)" stroke-width="' + (expanded ? 2.4 : 1.8) + '" stroke-dasharray="5 3" stroke-opacity="0.92"/>'
      );
    }

    // Primary series: KV Hit % and Decode tok/s
    const tokD = buildPolylinePath(tokPts);
    if (tokD) {
      parts.push(
        '<path d="' + tokD + '" fill="none" stroke="var(--accent)" stroke-width="' + (expanded ? 2.8 : 2.1) + '" stroke-linejoin="round" stroke-linecap="round"/>'
      );
    }
    const kvD = buildPolylinePath(kvPts);
    if (kvD) {
      parts.push(
        '<path d="' + kvD + '" fill="none" stroke="var(--ok)" stroke-width="' + (expanded ? 3.0 : 2.3) + '" stroke-linejoin="round" stroke-linecap="round"/>'
      );
    }

    // Point markers when sparse (<= 14 samples or expanded <= 24)
    if (n <= (expanded ? 24 : 14)) {
      const rKv = expanded ? 4.2 : 3;
      const rTok = expanded ? 3.8 : 2.8;
      for (let i = 0; i < coords.length; i++) {
        const c = coords[i];
        if (c.yKv !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yKv.toFixed(1) + '" r="' + rKv + '" fill="var(--ok)"/>');
        }
        if (c.yTok !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yTok.toFixed(1) + '" r="' + rTok + '" fill="var(--accent)"/>');
        }
        if (c.yBasalt !== null && c.yKv === null && c.yTok === null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yBasalt.toFixed(1) + '" r="' + rKv + '" fill="var(--qwen, #b494ef)"/>');
        }
      }
    }

    // Inline subtle watermark inside plot when both KV Hit % and Decode tok/s are unavailable
    if (!series.kvAvailable && !series.tokAvailable) {
      parts.push(
        '<text class="scaling-svg-unavail-note" x="' + (padL + 10) + '" y="' + (padT + (expanded ? 22 : 16))
        + '" text-anchor="start" font-size="' + (expanded ? 12 : 9.5) + '" fill="var(--warn)">'
        + "KV Hit % &amp; tok/s unavailable (—) · plotting agent counts (0–" + maxAgents + ")</text>"
      );
    }

    // X-axis local-timezone ticks
    let tickIndices;
    if (n === 1) tickIndices = [0];
    else if (n === 2) tickIndices = [0, 1];
    else if (expanded && n >= 5) {
      tickIndices = [0, Math.floor((n - 1) * 0.25), Math.floor((n - 1) * 0.5), Math.floor((n - 1) * 0.75), n - 1];
    } else {
      tickIndices = [0, Math.floor((n - 1) / 2), n - 1];
    }
    const seenTick = {};
    for (let i = 0; i < tickIndices.length; i++) {
      const idx = tickIndices[i];
      if (seenTick[idx]) continue;
      seenTick[idx] = true;
      const lbl = formatLocalAxisTick(rows[idx].ts, options.window || "7d");
      const anchor = i === 0 && n > 1 ? "start" : (i === tickIndices.length - 1 && n > 1 ? "end" : "middle");
      parts.push(
        '<text x="' + xAt(idx).toFixed(1) + '" y="' + (H - (expanded ? 14 : 10))
        + '" text-anchor="' + anchor + '" font-size="' + xTickFs + '" fill="var(--muted)">' + esc(lbl) + "</text>"
      );
    }

    // Interactive hover crosshair & highlight ring layer
    parts.push(
      '<g class="scaling-hover-layer" style="display:none">'
      + '<line class="scaling-crosshair" x1="0" y1="' + padT + '" x2="0" y2="' + (padT + plotH)
      + '" stroke="var(--text)" stroke-width="1.2" stroke-dasharray="3 3" stroke-opacity="0.55"/>'
      + '<circle class="scaling-dot-kv" cx="0" cy="0" r="' + (expanded ? 5.5 : 4.5) + '" fill="var(--ok)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
      + '<circle class="scaling-dot-tok" cx="0" cy="0" r="' + (expanded ? 5.2 : 4.2) + '" fill="var(--accent)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
      + '<circle class="scaling-dot-basalt" cx="0" cy="0" r="' + (expanded ? 4.8 : 3.8) + '" fill="var(--qwen, #b494ef)" stroke="var(--bg)" stroke-width="1.5" style="display:none"/>'
      + "</g>"
    );

    // Transparent hover capture rect
    parts.push(
      '<rect class="scaling-hit-area" x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH
      + '" fill="transparent" style="cursor:' + (expanded ? "crosshair" : "zoom-in") + '"/>'
    );

    parts.push("</svg>");
    return {
      svg: parts.join(""),
      coords: coords,
      series: series,
      layout: { W: W, H: H, padL: padL, padR: padR, padT: padT, padB: padB, plotW: plotW, plotH: plotH },
    };
  }

  // -------------------------------------------------------------------------
  // Chart 2 — Failure & Completion Curve vs Concurrency SVG
  // -------------------------------------------------------------------------

  function buildConcurrencySvg(bucketsData, mode, opts) {
    const axisMode = mode === "total_fleet" ? "total_fleet" : "basalt_slots";
    const options = opts || {};
    const expanded = Boolean(options.expanded);
    const data = bucketsData && typeof bucketsData === "object" ? bucketsData : {};
    const buckets = Array.isArray(data[axisMode]) ? data[axisMode] : [];
    const ceilings = data.ceilings && typeof data.ceilings === "object" ? data.ceilings : {};
    const ceilingInfo = ceilings[axisMode] || null;
    const knees = data.knees && typeof data.knees === "object" ? data.knees : {};
    const kneeInfo = knees[axisMode] || null;
    const redlinePct = finiteNum(data.failure_redline_pct) !== null ? Number(data.failure_redline_pct) : 25;

    const W = expanded ? 960 : 640;
    const H = expanded ? 400 : 248;
    const padL = expanded ? 58 : 44;
    const padR = expanded ? 28 : 20;
    const padT = expanded ? 36 : 26;
    const padB = expanded ? 54 : 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const tickFs = expanded ? 12.5 : 10;
    const bucketFs = expanded ? 12.5 : 10;
    const countFs = expanded ? 12 : 8.5;
    const annFs = expanded ? 12 : 9.5;

    const parts = [];
    parts.push(
      '<svg class="scaling-svg" viewBox="0 0 ' + W + " " + H + '" preserveAspectRatio="xMidYMid meet" role="img" '
      + 'aria-label="Failure and Completion Curve vs Concurrency" data-chart="concurrency" data-axis="' + esc(axisMode) + '"'
      + (expanded ? ' data-expanded="true"' : "") + ">"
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
        '<text x="' + (padL - 8) + '" y="' + (y + (expanded ? 4.5 : 3.5)).toFixed(1)
        + '" text-anchor="end" font-size="' + tickFs + '" fill="var(--muted)">' + pct + "%</text>"
      );
    }

    // Horizontal 25% failure redline reference
    const yRed = padT + plotH - (redlinePct / 100) * plotH;
    parts.push(
      '<line x1="' + padL + '" y1="' + yRed.toFixed(1) + '" x2="' + (padL + plotW) + '" y2="' + yRed.toFixed(1)
      + '" stroke="var(--danger)" stroke-width="' + (expanded ? 1.5 : 1.2) + '" stroke-dasharray="6 4" stroke-opacity="0.7"/>'
    );
    parts.push(
      '<text x="' + (padL + plotW - 6) + '" y="' + (yRed - 5).toFixed(1)
      + '" text-anchor="end" font-size="' + (expanded ? 12 : 9) + '" fill="var(--danger)" fill-opacity="0.95">redline ' + redlinePct + "%</text>"
    );

    const n = buckets.length;
    const xAt = function (idx) {
      if (n <= 1) return padL + plotW / 2;
      const inset = expanded ? 40 : 22;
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
          + '" stroke="var(--warn)" stroke-width="' + (expanded ? 1.8 : 1.4) + '" stroke-dasharray="4 3" stroke-opacity="0.85"/>'
        );
        const anchor = cx > padL + plotW * 0.72 ? "end" : (cx < padL + plotW * 0.28 ? "start" : "middle");
        parts.push(
          '<text x="' + cx.toFixed(1) + '" y="' + (padT - (expanded ? 10 : 8))
          + '" text-anchor="' + anchor + '" font-size="' + annFs + '" font-weight="600" fill="var(--warn)">'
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
        '<text x="' + x.toFixed(1) + '" y="' + (padT + plotH + (expanded ? 20 : 14))
        + '" text-anchor="middle" font-size="' + bucketFs + '" fill="' + (hasRuns ? "var(--text)" : "var(--muted)") + '">'
        + esc(b.label) + "</text>"
      );
      parts.push(
        '<text x="' + x.toFixed(1) + '" y="' + (padT + plotH + (expanded ? 38 : 26))
        + '" text-anchor="middle" font-size="' + countFs + '" fill="var(--muted)">n=' + esc(b.runs || 0) + "</text>"
      );
    }

    if (!anyPopulated) {
      parts.push(
        '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2 - 6).toFixed(1)
        + '" text-anchor="middle" font-size="' + (expanded ? 15 : 12) + '" fill="var(--muted)">No historical runs in this window yet</text>'
      );
      parts.push(
        '<text x="' + (padL + plotW / 2).toFixed(1) + '" y="' + (padT + plotH / 2 + 16).toFixed(1)
        + '" text-anchor="middle" font-size="' + (expanded ? 12.5 : 10.5) + '" fill="var(--muted)">Run meta.json concurrency curves populate automatically as Pups complete.</text>'
      );
    } else {
      const hmtD = buildPolylinePath(hmtPts);
      if (hmtD) {
        parts.push('<path d="' + hmtD + '" fill="none" stroke="var(--qwen, #b494ef)" stroke-width="' + (expanded ? 2.3 : 1.8) + '" stroke-dasharray="2 3"/>');
      }
      const blkD = buildPolylinePath(blkPts);
      if (blkD) {
        parts.push('<path d="' + blkD + '" fill="none" stroke="var(--warn)" stroke-width="' + (expanded ? 2.4 : 1.9) + '" stroke-dasharray="5 3"/>');
      }
      const failD = buildPolylinePath(failPts);
      if (failD) {
        parts.push('<path d="' + failD + '" fill="none" stroke="var(--danger)" stroke-width="' + (expanded ? 3.0 : 2.3) + '" stroke-linejoin="round" stroke-linecap="round"/>');
      }
      const doneD = buildPolylinePath(donePts);
      if (doneD) {
        parts.push('<path d="' + doneD + '" fill="none" stroke="var(--ok)" stroke-width="' + (expanded ? 3.1 : 2.4) + '" stroke-linejoin="round" stroke-linecap="round"/>');
      }

      // Data points + knee annotation highlight
      for (let i = 0; i < coords.length; i++) {
        const c = coords[i];
        if (c.yDone !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yDone.toFixed(1) + '" r="' + (expanded ? 4.8 : 3.4) + '" fill="var(--ok)" stroke="var(--bg)" stroke-width="1.4"/>');
        }
        if (c.yFail !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yFail.toFixed(1) + '" r="' + (expanded ? 4.8 : 3.4) + '" fill="var(--danger)" stroke="var(--bg)" stroke-width="1.4"/>');
        }
        if (c.yBlocked !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yBlocked.toFixed(1) + '" r="' + (expanded ? 4.0 : 2.8) + '" fill="var(--warn)"/>');
        }
        if (c.yHmt !== null) {
          parts.push('<circle cx="' + c.x.toFixed(1) + '" cy="' + c.yHmt.toFixed(1) + '" r="' + (expanded ? 4.0 : 2.8) + '" fill="var(--qwen, #b494ef)"/>');
        }

        if (kneeInfo && c.bucket.label === kneeInfo.bucket_label && c.yFail !== null) {
          const ky = c.yFail;
          parts.push(
            '<circle cx="' + c.x.toFixed(1) + '" cy="' + ky.toFixed(1)
            + '" r="' + (expanded ? 10 : 7.5) + '" fill="none" stroke="var(--danger)" stroke-width="2.2" stroke-dasharray="3 2"/>'
          );
          const lblY = ky > padT + 30 ? (ky - (expanded ? 16 : 13)) : (ky + (expanded ? 24 : 20));
          const anchor = c.x > padL + plotW * 0.72 ? "end" : "middle";
          parts.push(
            '<text x="' + c.x.toFixed(1) + '" y="' + lblY.toFixed(1)
            + '" text-anchor="' + anchor + '" font-size="' + annFs + '" font-weight="700" fill="var(--danger)">KNEE @ ' + esc(c.bucket.label) + "</text>"
          );
        }
      }
    }

    // Interactive hover crosshair & highlight ring layer
    parts.push(
      '<g class="scaling-hover-layer" style="display:none">'
      + '<line class="scaling-crosshair" x1="0" y1="' + padT + '" x2="0" y2="' + (padT + plotH)
      + '" stroke="var(--text)" stroke-width="1.2" stroke-dasharray="3 3" stroke-opacity="0.55"/>'
      + '<circle class="scaling-dot-done" cx="0" cy="0" r="' + (expanded ? 6.2 : 5) + '" fill="var(--ok)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
      + '<circle class="scaling-dot-fail" cx="0" cy="0" r="' + (expanded ? 6.2 : 5) + '" fill="var(--danger)" stroke="var(--bg)" stroke-width="1.8" style="display:none"/>'
      + "</g>"
    );

    parts.push(
      '<rect class="scaling-hit-area" x="' + padL + '" y="' + padT + '" width="' + plotW + '" height="' + plotH
      + '" fill="transparent" style="cursor:' + (expanded ? "crosshair" : "zoom-in") + '"/>'
    );

    parts.push("</svg>");
    return {
      svg: parts.join(""),
      coords: coords,
      layout: { W: W, H: H, padL: padL, padR: padR, padT: padT, padB: padB, plotW: plotW, plotH: plotH },
    };
  }

  // -------------------------------------------------------------------------
  // "How to read this chart" guide content + legend/pill builders
  // -------------------------------------------------------------------------

  function getTimelineGuideHtml(series) {
    const s = series || {};
    const maxAgents = s.maxAgents || 4;
    return "<ul>"
      + "<li><strong>KV Hit % (green, left axis 0–100%):</strong> Percentage of prompt tokens served from Basalt's hot KV cache. Sustained drops below ~75% while agents rise signal KV thrash.</li>"
      + "<li><strong>Decode tok/s (amber, right axis):</strong> Local GPU decode speed. Sudden dips during high concurrency confirm memory-bandwidth saturation.</li>"
      + "<li><strong>Active Agents (dashed purple = Basalt, dotted cyan = Cloud/Helium, 0–" + esc(String(maxAgents)) + " scale):</strong> Concurrent agent load plotted on the explicit <code>0–" + esc(String(maxAgents)) + "a</code> scale so you can correlate load with cache health.</li>"
      + "<li><strong>Evictions &Delta; (red spikes) &amp; CPU Offload &Delta; (amber spikes):</strong> Per-interval cache eviction or host-RAM offload bursts anchored along the baseline.</li>"
      + "<li><strong>Unavailable (—) metrics:</strong> When Basalt is offline or idle without decode requests, KV Hit % and/or tok/s show <code>—</code> while active agent counts stay visible.</li>"
      + "</ul>";
  }

  function getConcurrencyGuideHtml(axisMode) {
    const isFleet = axisMode === "total_fleet";
    const ceilingNote = isFleet
      ? "<strong>10-agent cap</strong> marks the workstation-wide concurrency ceiling across local + cloud agents."
      : "<strong>2B/2R Basalt ceiling (4 slots)</strong> marks the safe RTX 5090 local concurrency cap (2 Builders + 2 Reviewers) before KV thrash spikes.";
    return "<ul>"
      + "<li><strong>Buckets &amp; sample size (n=...):</strong> Each X-axis bucket groups completed runs by peak overlapping concurrency (switch between <strong>Basalt Slots</strong> and <strong>Total Fleet Agents</strong> live).</li>"
      + "<li><strong>Done % (green) vs. Failed + Stopped % (red):</strong> Healthy concurrency keeps Done % high and Failed + Stopped % well below the dashed <strong>25% redline</strong>.</li>"
      + "<li><strong>Blocked % (amber dashed) &amp; Hit-Max-Turns % (purple dotted):</strong> Early warning signals of contention, stalled tools, or slow turns before outright failures occur.</li>"
      + "<li><strong>Policy ceiling &amp; KNEE marker:</strong> " + ceilingNote + " A <strong>KNEE @ ...</strong> ring highlights the first bucket crossing the degradation threshold.</li>"
      + "</ul>";
  }

  function buildTimelineLegendHtml(series) {
    const s = series || {};
    const hasPts = (s.totalPoints || 0) > 0;
    const kvOff = hasPts && !s.kvAvailable;
    const tokOff = hasPts && !s.tokAvailable;
    const maxA = s.maxAgents || 4;
    return '<span class="scaling-legend-item' + (kvOff ? " is-unavailable" : "") + '"'
      + (kvOff ? ' title="No live KV Hit % samples recorded in this window"' : "") + '>'
      + '<span class="scaling-swatch" style="background:var(--ok)"></span>KV Hit %'
      + (kvOff ? ' <span class="scaling-legend-unavail">(— unavailable)</span>' : "") + "</span>"
      + '<span class="scaling-legend-item' + (tokOff ? " is-unavailable" : "") + '"'
      + (tokOff ? ' title="No live Decode tok/s samples recorded in this window"' : "") + '>'
      + '<span class="scaling-swatch" style="background:var(--accent)"></span>Decode tok/s'
      + (tokOff ? ' <span class="scaling-legend-unavail">(— unavailable)</span>' : "") + "</span>"
      + '<span class="scaling-legend-item"><span class="scaling-swatch dashed" style="color:var(--qwen, #b494ef)"></span>Basalt agents (0–' + esc(String(maxA)) + ")</span>"
      + '<span class="scaling-legend-item"><span class="scaling-swatch dotted" style="color:var(--deepseek, #64bdd6)"></span>Cloud/Helium (0–' + esc(String(maxA)) + ")</span>"
      + '<span class="scaling-legend-item"><span class="scaling-swatch spike" style="background:var(--danger)"></span>Evictions Δ</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch spike" style="background:var(--warn)"></span>CPU Offload Δ</span>';
  }

  function buildConcurrencyLegendHtml() {
    return '<span class="scaling-legend-item"><span class="scaling-swatch" style="background:var(--ok)"></span>Done %</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch" style="background:var(--danger)"></span>Failed + Stopped %</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch dashed" style="color:var(--warn)"></span>Blocked %</span>'
      + '<span class="scaling-legend-item"><span class="scaling-swatch dotted" style="color:var(--qwen, #b494ef)"></span>Hit-Max-Turns %</span>';
  }

  function buildAxisToggleHtml(mode) {
    return '<div class="scaling-axis-toggle" role="group" aria-label="Concurrency axis mode">'
      + '<button type="button" class="scaling-axis-btn' + (mode === "basalt_slots" ? " active" : "") + '" data-scaling-axis="basalt_slots" aria-pressed="' + (mode === "basalt_slots" ? "true" : "false") + '">Basalt Slots</button>'
      + '<button type="button" class="scaling-axis-btn' + (mode === "total_fleet" ? " active" : "") + '" data-scaling-axis="total_fleet" aria-pressed="' + (mode === "total_fleet" ? "true" : "false") + '">Total Fleet Agents</button>'
      + "</div>";
  }

  // -------------------------------------------------------------------------
  // Card rendering + interactive hover/focus tooltip bindings
  // -------------------------------------------------------------------------

  const controllerState = {
    container: null,
    containers: [],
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
    if (global.WolfeDenChartLightbox && typeof global.WolfeDenChartLightbox.positionStageTooltip === "function") {
      global.WolfeDenChartLightbox.positionStageTooltip(stageEl, tooltipEl, svgX, layout);
      return;
    }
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
    if (!stageEl || !meta || !meta.coords || !meta.coords.length) return function () {};
    const svg = stageEl.querySelector ? stageEl.querySelector("svg") : null;
    const hit = stageEl.querySelector ? stageEl.querySelector(".scaling-hit-area") : null;
    const layer = stageEl.querySelector ? stageEl.querySelector(".scaling-hover-layer") : null;
    const line = stageEl.querySelector ? stageEl.querySelector(".scaling-crosshair") : null;
    const dotKv = stageEl.querySelector ? stageEl.querySelector(".scaling-dot-kv") : null;
    const dotTok = stageEl.querySelector ? stageEl.querySelector(".scaling-dot-tok") : null;
    const dotBas = stageEl.querySelector ? stageEl.querySelector(".scaling-dot-basalt") : null;
    const tt = stageEl.querySelector ? stageEl.querySelector(".scaling-tooltip, .chart-lightbox-tooltip") : null;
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
        const d = Math.abs(meta.coords[i].x - svgX);
        if (d < bestDist) {
          bestDist = d;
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
    if (stageEl.addEventListener) {
      stageEl.addEventListener("keydown", onKeyDown);
      stageEl.addEventListener("focus", onFocus);
      stageEl.addEventListener("blur", hide);
    }

    return function cleanup() {
      hit.removeEventListener("mousemove", onMouseMove);
      hit.removeEventListener("mouseleave", hide);
      if (stageEl.removeEventListener) {
        stageEl.removeEventListener("keydown", onKeyDown);
        stageEl.removeEventListener("focus", onFocus);
        stageEl.removeEventListener("blur", hide);
      }
    };
  }

  function wireConcurrencyHover(stageEl, meta, axisMode) {
    if (!stageEl || !meta || !meta.coords || !meta.coords.length) return function () {};
    const svg = stageEl.querySelector ? stageEl.querySelector("svg") : null;
    const hit = stageEl.querySelector ? stageEl.querySelector(".scaling-hit-area") : null;
    const layer = stageEl.querySelector ? stageEl.querySelector(".scaling-hover-layer") : null;
    const line = stageEl.querySelector ? stageEl.querySelector(".scaling-crosshair") : null;
    const dotDone = stageEl.querySelector ? stageEl.querySelector(".scaling-dot-done") : null;
    const dotFail = stageEl.querySelector ? stageEl.querySelector(".scaling-dot-fail") : null;
    const tt = stageEl.querySelector ? stageEl.querySelector(".scaling-tooltip, .chart-lightbox-tooltip") : null;
    if (!svg || !hit || !layer || !line || !tt) return function () {};

    const unitLabel = axisMode === "total_fleet" ? "Total Fleet Agents" : "Basalt Slots";
    let activeIdx = -1;

    function showIndex(idx) {
      const clamped = Math.max(0, Math.min(meta.coords.length - 1, idx));
      activeIdx = clamped;
      const best = meta.coords[clamped];
      if (!best) return;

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
        '<div class="scaling-tt-head">' + esc(unitLabel) + ": " + esc(b.label || "—") + " · n=" + esc(String(runs)) + " run" + (runs === 1 ? "" : "s") + "</div>"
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
        const d = Math.abs(meta.coords[i].x - svgX);
        if (d < bestDist) {
          bestDist = d;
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
      if (activeIdx < 0) showIndex(0);
    }

    hit.addEventListener("mousemove", onMouseMove);
    hit.addEventListener("mouseleave", hide);
    if (stageEl.addEventListener) {
      stageEl.addEventListener("keydown", onKeyDown);
      stageEl.addEventListener("focus", onFocus);
      stageEl.addEventListener("blur", hide);
    }

    return function cleanup() {
      hit.removeEventListener("mousemove", onMouseMove);
      hit.removeEventListener("mouseleave", hide);
      if (stageEl.removeEventListener) {
        stageEl.removeEventListener("keydown", onKeyDown);
        stageEl.removeEventListener("focus", onFocus);
        stageEl.removeEventListener("blur", hide);
      }
    };
  }

  function openChartLightbox(chartKind, opts) {
    const lb = global.WolfeDenChartLightbox;
    if (!lb || typeof lb.open !== "function" || !controllerState.data) return false;
    const options = opts || {};
    const kind = chartKind === "concurrency" ? "concurrency" : "timeline";
    const hostId = options.hostContainer && options.hostContainer.id ? ("#" + options.hostContainer.id + " ") : "";
    const focusSel = hostId + '[data-chart-expand="' + kind + '"]';

    if (kind === "timeline") {
      return lb.open({
        id: "scaling_timeline",
        triggerEl: options.triggerEl || null,
        returnFocusSelector: focusSel,
        buildView: function () {
          const data = controllerState.data || {};
          const win = String(data.window || controllerState.windowName || "7d");
          const online = Boolean(data.basalt_online);
          const latest = data.latest && typeof data.latest === "object" ? data.latest : {};
          const timeline = Array.isArray(data.timeline) ? data.timeline : [];
          const series = summarizeTimelineSeries(timeline);

          const vramText = finiteNum(latest.vram_used_mib) !== null
            ? (fmtNum(latest.vram_used_mib / 1024, 1, "G") + (finiteNum(latest.vram_total_mib) !== null ? " / " + fmtNum(latest.vram_total_mib / 1024, 0, "G") : ""))
            : "—";
          const ramText = finiteNum(latest.ram_used_gib) !== null
            ? (fmtNum(latest.ram_used_gib, 1, "G") + (finiteNum(latest.ram_total_gib) !== null ? " / " + fmtNum(latest.ram_total_gib, 0, "G") : ""))
            : "—";
          const agentsText = String(latest.active_basalt_agents || 0) + " Basalt · " + String(latest.active_cloud_helium_agents || 0) + " Cloud";

          const pillsHtml =
            '<span class="scaling-status-pill ' + (online ? "online" : "offline") + '"><span class="scaling-status-dot"></span>' + (online ? "Basalt Live" : "Basalt Offline") + "</span>"
            + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">KV Hit</span><span class="chart-lightbox-pill-v" style="color:var(--ok)">' + esc(fmtNum(latest.kv_hit_rate_pct, 1, "%")) + "</span></span>"
            + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Decode</span><span class="chart-lightbox-pill-v" style="color:var(--accent)">' + esc(fmtNum(latest.decode_tok_s, 1, " tok/s")) + "</span></span>"
            + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">VRAM</span><span class="chart-lightbox-pill-v">' + esc(vramText) + "</span></span>"
            + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">RAM</span><span class="chart-lightbox-pill-v">' + esc(ramText) + "</span></span>"
            + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Active</span><span class="chart-lightbox-pill-v">' + esc(agentsText) + "</span></span>";

          const footSamples = (data.timeline_downsampled && Number(data.timeline_total) > timeline.length)
            ? (esc(String(timeline.length)) + " pts from " + esc(String(data.timeline_total)) + " samples (cap " + esc(String(data.ring_buffer_max || 2000)) + ")")
            : (esc(String(timeline.length)) + " sample" + (timeline.length === 1 ? "" : "s") + " in ring buffer (cap " + esc(String(data.ring_buffer_max || 2000)) + ")");

          return {
            id: "scaling_timeline",
            title: "KV Thrash & Throughput Timeline (" + win + ")",
            subtitle: "Live KV-cache hit %, decode tok/s, eviction/offload spikes & active agent load (0–" + series.maxAgents + " agent scale).",
            pillsHtml: pillsHtml,
            legendHtml: buildTimelineLegendHtml(series),
            noticeHtml: series.unavailableText ? esc(series.unavailableText) : "",
            footerHtml: footSamples + " &middot; Updated: " + esc(formatLocalTimestamp(data.generated_at)),
            guideHtml: getTimelineGuideHtml(series),
            renderSvg: function () {
              return buildTimelineSvg(timeline, { window: win, expanded: true });
            },
            wireInteractive: function (stageEl, built) {
              return wireTimelineHover(stageEl, built);
            },
          };
        },
      });
    }

    return lb.open({
      id: "scaling_concurrency",
      triggerEl: options.triggerEl || null,
      returnFocusSelector: focusSel,
      buildView: function () {
        const data = controllerState.data || {};
        const win = String(data.window || controllerState.windowName || "7d");
        const mode = controllerState.axisMode === "total_fleet" ? "total_fleet" : "basalt_slots";
        const buckets = data.concurrency_buckets && typeof data.concurrency_buckets === "object"
          ? data.concurrency_buckets
          : {};
        const knees = buckets.knees && typeof buckets.knees === "object" ? buckets.knees : {};
        const activeKnee = knees[mode] || null;
        const analyzedRuns = mode === "total_fleet"
          ? (buckets.total_runs_analyzed || 0) + " total runs (" + win + ")"
          : (buckets.basalt_runs_analyzed || 0) + " Basalt runs (" + win + ")";
        const redlinePct = finiteNum(buckets.failure_redline_pct) !== null ? Number(buckets.failure_redline_pct) : 25;

        const pillsHtml =
          '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Axis</span><span class="chart-lightbox-pill-v">' + esc(mode === "total_fleet" ? "Total Fleet Agents" : "Basalt Slots") + "</span></span>"
          + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Analyzed</span><span class="chart-lightbox-pill-v">' + esc(analyzedRuns) + "</span></span>"
          + '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Failure Redline</span><span class="chart-lightbox-pill-v" style="color:var(--danger)">' + esc(redlinePct + "%") + "</span></span>"
          + (activeKnee
            ? '<span class="scaling-knee-pill">' + esc(activeKnee.reason || ("Knee @ " + activeKnee.bucket_label)) + "</span>"
            : '<span class="chart-lightbox-pill"><span class="chart-lightbox-pill-k">Knee</span><span class="chart-lightbox-pill-v" style="color:var(--ok)">None crossed</span></span>');

        return {
          id: "scaling_concurrency",
          title: "Failure & Completion Curve vs Concurrency (" + win + ")",
          subtitle: "Peak overlapping runs bucketed from fast meta.json intervals — toggle between Basalt Slots and Total Fleet Agents.",
          controlsHtml: buildAxisToggleHtml(mode),
          pillsHtml: pillsHtml,
          legendHtml: buildConcurrencyLegendHtml(),
          footerHtml: esc(analyzedRuns) + " &middot; Updated: " + esc(formatLocalTimestamp(data.generated_at)),
          guideHtml: getConcurrencyGuideHtml(mode),
          renderSvg: function () {
            return buildConcurrencySvg(buckets, mode, { expanded: true });
          },
          wireInteractive: function (stageEl, built) {
            return wireConcurrencyHover(stageEl, built, mode);
          },
        };
      },
      onControlClick: function (btn, rerender) {
        const axisAttr = btn.getAttribute("data-scaling-axis");
        if (!axisAttr) return;
        const nextMode = axisAttr === "total_fleet" ? "total_fleet" : "basalt_slots";
        if (nextMode !== controllerState.axisMode) {
          controllerState.axisMode = nextMode;
          mountAllContainers({ skipLightboxSync: true });
          rerender();
        }
      },
    });
  }

  function renderCardHtml(payload, axisMode, opts) {
    const data = payload && typeof payload === "object" ? payload : {};
    const options = opts || {};
    const isPrimary = options.isPrimary !== false;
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
    const tlSeries = tlBuilt.series || summarizeTimelineSeries(timeline);

    const vramText = finiteNum(latest.vram_used_mib) !== null
      ? (fmtNum(latest.vram_used_mib / 1024, 1, "G") + (finiteNum(latest.vram_total_mib) !== null ? " / " + fmtNum(latest.vram_total_mib / 1024, 0, "G") : ""))
      : "—";
    const ramText = finiteNum(latest.ram_used_gib) !== null
      ? (fmtNum(latest.ram_used_gib, 1, "G") + (finiteNum(latest.ram_total_gib) !== null ? " / " + fmtNum(latest.ram_total_gib, 0, "G") : ""))
      : "—";
    const agentsText = String(latest.active_basalt_agents || 0) + " Basalt · " + String(latest.active_cloud_helium_agents || 0) + " Cloud";

    const offlineBanner = online ? "" : (
      '<div class="scaling-offline-banner"' + (isPrimary ? ' id="scalingOfflineBanner"' : "") + ">"
      + '<span><strong>Basalt offline (degraded mode):</strong> local GPU telemetry at <code>'
      + esc(data.basalt_url || "http://127.0.0.1:8085")
      + "</code> is currently unreachable. Historical samples &amp; run-concurrency curves remain active.</span>"
      + '<span style="font-size:11px;color:var(--muted)">Non-blocking · &le;1.5s probe</span>'
      + "</div>"
    );

    const unavailBanner = tlSeries.unavailableText
      ? '<div class="scaling-unavail-banner" data-scaling-unavailable="true">'
        + '<span class="scaling-unavail-tag">— unavailable</span>'
        + "<span>" + esc(tlSeries.unavailableText) + "</span>"
        + "</div>"
      : "";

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
      + '<span class="scaling-status-pill ' + (online ? "online" : "offline") + '"' + (isPrimary ? ' id="scalingBasaltStatusPill"' : "") + ">"
      + '<span class="scaling-status-dot"></span>' + (online ? "Basalt Live" : "Basalt Offline")
      + "</span>"
      + "</div>"
      + '<div class="scaling-sub">Live local Basalt KV-cache hit rate, eviction/CPU-offload spikes &amp; historical run-completion curves vs concurrency (' + esc(win) + " window).</div>"
      + "</div>"
      + '<div class="scaling-head-actions">'
      + '<button class="btn-ghost" type="button"' + (isPrimary ? ' id="scalingRefreshBtn"' : "") + ' data-scaling-refresh="1" style="font-size:11.5px;padding:4px 10px">Refresh Telemetry</button>'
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
      + '<div class="scaling-panel" data-scaling-panel="timeline">'
      + '<div class="scaling-panel-head">'
      + '<div><div class="scaling-panel-title">KV Thrash &amp; Throughput Timeline</div>'
      + '<div class="scaling-panel-sub">KV hit %, decode tok/s, eviction/offload spikes &amp; active agent load</div></div>'
      + '<div class="scaling-panel-actions">'
      + '<button type="button" class="chart-expand-btn" data-chart-expand="timeline" aria-label="Expand KV Thrash and Throughput Timeline" title="Expand chart (⤢)"><span class="chart-expand-glyph" aria-hidden="true">&#10530;</span><span>Expand</span></button>'
      + "</div>"
      + "</div>"
      + unavailBanner
      + '<div class="scaling-legend">' + buildTimelineLegendHtml(tlSeries) + "</div>"
      + '<div class="scaling-svg-stage"' + (isPrimary ? ' id="scalingChartTimeline"' : "") + ' data-scaling-chart="timeline" tabindex="0" aria-label="KV Thrash and Throughput Timeline chart. Click to expand or use arrow keys to inspect.">'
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
      + '<div class="scaling-panel" data-scaling-panel="concurrency">'
      + '<div class="scaling-panel-head">'
      + '<div><div class="scaling-panel-title">Failure &amp; Completion Curve vs Concurrency</div>'
      + '<div class="scaling-panel-sub">Peak overlapping runs from fast meta.json intervals</div></div>'
      + '<div class="scaling-panel-actions">'
      + buildAxisToggleHtml(mode)
      + '<button type="button" class="chart-expand-btn" data-chart-expand="concurrency" aria-label="Expand Failure and Completion Curve vs Concurrency" title="Expand chart (⤢)"><span class="chart-expand-glyph" aria-hidden="true">&#10530;</span><span>Expand</span></button>'
      + "</div>"
      + "</div>"
      + '<div class="scaling-legend">' + buildConcurrencyLegendHtml() + "</div>"
      + '<div class="scaling-svg-stage"' + (isPrimary ? ' id="scalingChartConcurrency"' : "") + ' data-scaling-chart="concurrency" tabindex="0" aria-label="Failure and Completion Curve vs Concurrency chart. Click to expand or use arrow keys to inspect.">'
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

  function discoverContainers() {
    const found = [];
    function pushUnique(el) {
      if (!el) return;
      if (found.indexOf(el) < 0) found.push(el);
    }
    if (controllerState.container) pushUnique(controllerState.container);
    for (let i = 0; i < controllerState.containers.length; i++) {
      const c = controllerState.containers[i];
      if (c && (c.isConnected !== false)) pushUnique(c);
    }
    if (typeof document !== "undefined") {
      if (typeof document.getElementById === "function") {
        pushUnique(document.getElementById("usageScalingCard"));
        pushUnique(document.getElementById("performanceScalingCard"));
      }
      if (typeof document.querySelectorAll === "function") {
        const hosts = document.querySelectorAll("[data-scaling-charts-host]");
        for (let i = 0; i < hosts.length; i++) pushUnique(hosts[i]);
      }
    }
    return found;
  }

  function mountContainer(container, isPrimary) {
    if (!container) return;
    ensureStyles();
    if (global.WolfeDenChartLightbox && typeof global.WolfeDenChartLightbox.ensureStyles === "function") {
      global.WolfeDenChartLightbox.ensureStyles();
    }

    if (!controllerState.data) {
      container.innerHTML =
        '<div class="scaling-head"><div class="scaling-head-main">'
        + '<span class="scaling-title">Fleet Scaling &amp; KV Thrash Telemetry</span>'
        + '<span class="scaling-sub">Loading Basalt KV telemetry &amp; concurrency correlation curves&hellip;</span>'
        + "</div></div>";
      return;
    }

    const rendered = renderCardHtml(controllerState.data, controllerState.axisMode, { isPrimary: isPrimary });
    if (isPrimary) {
      controllerState.timelineMeta = rendered.timelineMeta;
      controllerState.concurrencyMeta = rendered.concurrencyMeta;
    }
    container.innerHTML = rendered.html;

    if (typeof container.querySelector !== "function") return;

    const tlStage = container.querySelector('[data-scaling-chart="timeline"]') || container.querySelector("#scalingChartTimeline");
    const ccStage = container.querySelector('[data-scaling-chart="concurrency"]') || container.querySelector("#scalingChartConcurrency");
    wireTimelineHover(tlStage, rendered.timelineMeta);
    wireConcurrencyHover(ccStage, rendered.concurrencyMeta, controllerState.axisMode);

    const lb = global.WolfeDenChartLightbox;
    if (lb && typeof lb.bindChartTrigger === "function") {
      if (tlStage) {
        lb.bindChartTrigger(tlStage, function (el) {
          openChartLightbox("timeline", { triggerEl: el, hostContainer: container });
        }, { title: "Click to expand KV Thrash & Throughput Timeline" });
      }
      if (ccStage) {
        lb.bindChartTrigger(ccStage, function (el) {
          openChartLightbox("concurrency", { triggerEl: el, hostContainer: container });
        }, { title: "Click to expand Failure & Completion Curve vs Concurrency" });
      }
    }

    if (typeof container.querySelectorAll === "function") {
      container.querySelectorAll("[data-chart-expand]").forEach(function (btn) {
        btn.addEventListener("click", function (ev) {
          if (ev && ev.stopPropagation) ev.stopPropagation();
          const kind = btn.getAttribute("data-chart-expand") === "concurrency" ? "concurrency" : "timeline";
          openChartLightbox(kind, { triggerEl: btn, hostContainer: container });
        });
      });

      container.querySelectorAll("[data-scaling-axis]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          const nextMode = btn.getAttribute("data-scaling-axis") === "total_fleet" ? "total_fleet" : "basalt_slots";
          if (nextMode !== controllerState.axisMode) {
            controllerState.axisMode = nextMode;
            mountAllContainers();
          }
        });
      });
    }

    const refreshBtn = container.querySelector("[data-scaling-refresh]") || container.querySelector("#scalingRefreshBtn");
    if (refreshBtn && refreshBtn.addEventListener) {
      refreshBtn.addEventListener("click", function () {
        refresh(controllerState.windowName, { force: true });
      });
    }
  }

  function mountAllContainers(opts) {
    const containers = discoverContainers();
    if (!containers.length) return;
    controllerState.container = containers[0];
    for (let i = 0; i < containers.length; i++) {
      mountContainer(containers[i], i === 0);
    }
    if (!(opts && opts.skipLightboxSync)) {
      const lb = global.WolfeDenChartLightbox;
      if (lb && typeof lb.isOpen === "function" && lb.isOpen()) {
        const activeId = typeof lb.getActiveChartId === "function" ? lb.getActiveChartId() : "";
        if (activeId === "scaling_timeline" || activeId === "scaling_concurrency") {
          lb.rerender();
        }
      }
    }
  }

  function mountTo(containerEl) {
    if (!containerEl) return;
    if (controllerState.containers.indexOf(containerEl) < 0) {
      controllerState.containers.push(containerEl);
    }
    const isPrimary = !controllerState.container || controllerState.container === containerEl;
    if (isPrimary) controllerState.container = containerEl;
    mountContainer(containerEl, isPrimary);
  }

  async function refresh(windowName, opts) {
    const reqWin = String(windowName || controllerState.windowName || "7d");
    const force = Boolean(opts && opts.force);
    controllerState.windowName = reqWin;
    if (opts && opts.container) {
      if (controllerState.containers.indexOf(opts.container) < 0) {
        controllerState.containers.push(opts.container);
      }
      if (!controllerState.container) controllerState.container = opts.container;
    }

    const containers = discoverContainers();
    if (!containers.length) return;
    controllerState.container = containers[0];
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
        mountAllContainers();
      }
    }
  }

  function setAxisMode(mode) {
    controllerState.axisMode = mode === "total_fleet" ? "total_fleet" : "basalt_slots";
    mountAllContainers();
  }

  function init(containerEl) {
    if (containerEl) {
      controllerState.container = containerEl;
      if (controllerState.containers.indexOf(containerEl) < 0) {
        controllerState.containers.push(containerEl);
      }
    }
    ensureStyles();
    mountAllContainers();
    return global.WolfeDenScalingCharts;
  }

  global.WolfeDenScalingCharts = {
    esc: esc,
    formatLocalTimestamp: formatLocalTimestamp,
    formatLocalAxisTick: formatLocalAxisTick,
    summarizeTimelineSeries: summarizeTimelineSeries,
    buildTimelineSvg: buildTimelineSvg,
    buildConcurrencySvg: buildConcurrencySvg,
    getTimelineGuideHtml: getTimelineGuideHtml,
    getConcurrencyGuideHtml: getConcurrencyGuideHtml,
    renderCardHtml: renderCardHtml,
    openChartLightbox: openChartLightbox,
    mountTo: mountTo,
    refresh: refresh,
    setAxisMode: setAxisMode,
    init: init,
  };
})(typeof window !== "undefined" ? window : globalThis);
