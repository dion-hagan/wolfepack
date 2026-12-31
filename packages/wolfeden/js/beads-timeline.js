/* WolfeDen Beads Timeline Forecast Table UI module (wp-fqr.2)
 * UMD module exporting pure helpers for Node.js unit tests (module.exports)
 * and the browser Timeline Forecast renderer (window.WolfeDenBeadsTimeline).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenBeadsTimeline = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const BEADS_LAYOUT_LS_KEY = "wolfeden_beads_layout_v1";
  const VALID_LAYOUTS = Object.freeze(["timeline", "board", "agents", "dag"]);
  const MIN_WHAT_IF_BETAS = 1;
  const MAX_WHAT_IF_BETAS = 12;
  const MAX_CLOSED_ROWS = 25;
  const PULL_FORWARD_EPSILON_MIN = 0.05;
  const VALID_STATES = Object.freeze({
    in_flight: true,
    queued: true,
    blocked: true,
    closed: true,
  });

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normalizeLayout(raw) {
    const val = String(raw == null ? "" : raw).trim().toLowerCase();
    for (let i = 0; i < VALID_LAYOUTS.length; i += 1) {
      if (VALID_LAYOUTS[i] === val) return VALID_LAYOUTS[i];
    }
    return "timeline";
  }

  function clampWhatIfBetas(val, fallback) {
    const fbRaw = Number(fallback);
    const fb = Number.isFinite(fbRaw)
      ? Math.min(MAX_WHAT_IF_BETAS, Math.max(MIN_WHAT_IF_BETAS, Math.round(fbRaw)))
      : 3;
    if (val === null || val === undefined || val === "") return fb;
    const n = Number(val);
    if (!Number.isFinite(n)) return fb;
    return Math.min(MAX_WHAT_IF_BETAS, Math.max(MIN_WHAT_IF_BETAS, Math.round(n)));
  }

  function formatLocalFinishTime(isoUtc, opts) {
    if (isoUtc === null || isoUtc === undefined || isoUtc === "") return "\u2014";
    const d = new Date(isoUtc);
    const ms = d.getTime();
    if (!Number.isFinite(ms)) return "\u2014";
    const o = opts && typeof opts === "object" ? opts : {};
    const nowMs = o.nowMs != null && Number.isFinite(Number(o.nowMs)) ? Number(o.nowMs) : Date.now();
    const now = new Date(nowMs);
    const sameLocalDay = (
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate()
    );
    const fmtOpts = sameLocalDay
      ? { hour: "numeric", minute: "2-digit", timeZoneName: "short" }
      : { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short" };
    try {
      return new Intl.DateTimeFormat(undefined, fmtOpts).format(d);
    } catch (_) {
      try {
        return new Intl.DateTimeFormat(undefined, {
          hour: "numeric",
          minute: "2-digit",
          timeZoneName: "short",
        }).format(d);
      } catch (_err) {
        return "\u2014";
      }
    }
  }

  function formatDurationMin(minutes) {
    const m = Number(minutes);
    if (!Number.isFinite(m) || m <= 0) return "0m";
    if (m < 1) return "<1m";
    const rounded = Math.round(m);
    if (rounded < 60) return rounded + "m";
    const h = Math.floor(rounded / 60);
    const rem = rounded % 60;
    return rem > 0 ? (h + "h " + rem + "m") : (h + "h");
  }

  function formatPullForwardDelta(minutes) {
    const m = Number(minutes);
    if (!Number.isFinite(m) || m <= PULL_FORWARD_EPSILON_MIN) return "";
    return "-" + formatDurationMin(m);
  }

  function clampPct(val) {
    if (!Number.isFinite(val)) return 0;
    if (val < 0) return 0;
    if (val > 100) return 100;
    return val;
  }

  function normalizeScheduleState(rawState) {
    const key = String(rawState == null ? "" : rawState).trim().toLowerCase();
    if (VALID_STATES[key]) return key;
    return "queued";
  }

  function computeHorizonBarGeometry(eta, horizonMin) {
    const e = eta && typeof eta === "object" ? eta : {};
    const state = normalizeScheduleState(e.schedule_state);
    const dur = Number(e.duration_min);
    const safeDur = Number.isFinite(dur) && dur > 0 ? dur : 0;

    let curStart = Number(e.current_start_offset_min);
    let curEnd = Number(e.current_end_offset_min);
    if (!Number.isFinite(curStart) || curStart < 0) curStart = 0;
    if (!Number.isFinite(curEnd) || curEnd < curStart) curEnd = curStart + safeDur;

    let wiStart = Number(e.what_if_start_offset_min);
    let wiEnd = Number(e.what_if_end_offset_min);
    if (!Number.isFinite(wiStart) || wiStart < 0) wiStart = curStart;
    if (!Number.isFinite(wiEnd) || wiEnd < wiStart) wiEnd = curEnd;

    const hIn = Number(horizonMin);
    const H = Math.max(Number.isFinite(hIn) && hIn > 0 ? hIn : 0, curEnd, wiEnd, 1);

    function toBar(startMin, endMin, minWidthWhenPos) {
      const span = Math.max(0, endMin - startMin);
      let left = clampPct((startMin / H) * 100);
      let width = clampPct((span / H) * 100);
      if (span > 0 && width < minWidthWhenPos) {
        width = minWidthWhenPos;
      }
      if (left + width > 100) {
        left = Math.max(0, 100 - width);
      }
      return {
        left: Math.round(left * 100) / 100,
        width: Math.round(width * 100) / 100,
      };
    }

    const curBar = toBar(curStart, curEnd, safeDur > 0 || curEnd > curStart ? 3 : 0);
    const wiBar = toBar(wiStart, wiEnd, safeDur > 0 || wiEnd > wiStart ? 3 : 0);

    const pullForward = Number(e.pull_forward_min);
    const hasPullForward = (
      Number.isFinite(pullForward) &&
      pullForward > PULL_FORWARD_EPSILON_MIN &&
      curEnd > wiEnd
    );

    let savedLeftPct = 0;
    let savedWidthPct = 0;
    if (hasPullForward) {
      const savedBar = toBar(wiEnd, curEnd, 1.5);
      savedLeftPct = savedBar.left;
      savedWidthPct = savedBar.width;
    }

    return {
      state: state,
      curLeftPct: curBar.left,
      curWidthPct: curBar.width,
      wiLeftPct: wiBar.left,
      wiWidthPct: wiBar.width,
      savedLeftPct: savedLeftPct,
      savedWidthPct: savedWidthPct,
      hasPullForward: hasPullForward,
    };
  }

  function formatCalibrationBadge(summary) {
    const s = summary && typeof summary === "object" ? summary : {};
    const rawSamples = Number(s.calibration_samples);
    const samples = Number.isFinite(rawSamples) && rawSamples > 0 ? Math.floor(rawSamples) : 0;
    const rawRatio = s.calibration_ratio == null || s.calibration_ratio === "" ? NaN : Number(s.calibration_ratio);
    if (samples > 0 && Number.isFinite(rawRatio)) {
      const tone = (rawRatio >= 0.8 && rawRatio <= 1.2) ? "good" : "warn";
      const ratioStr = rawRatio.toFixed(2);
      return {
        text: "Est vs Actual: " + ratioStr + "\u00d7 (" + samples + " closed)",
        shortText: ratioStr + "\u00d7 (n=" + samples + ")",
        tone: tone,
        samples: samples,
        ratio: rawRatio,
      };
    }
    return {
      text: "Calibration: p35 priors (0 samples)",
      shortText: "p35 priors (n=0)",
      tone: "neutral",
      samples: 0,
      ratio: null,
    };
  }

  function getBeadEta(bead) {
    if (!bead || typeof bead !== "object") return null;
    const wf = bead.wolfeden && typeof bead.wolfeden === "object" ? bead.wolfeden : null;
    const eta = wf && wf.eta && typeof wf.eta === "object" ? wf.eta : null;
    return eta;
  }

  function isEpicBead(bead) {
    if (!bead || typeof bead !== "object") return false;
    return String(bead.issue_type || bead.type || "task").trim().toLowerCase() === "epic";
  }

  function isClosedBead(bead) {
    if (!bead || typeof bead !== "object") return false;
    const st = String(bead.status || "").trim().toLowerCase();
    if (st === "closed" || st === "done") return true;
    const eta = getBeadEta(bead);
    if (eta && String(eta.schedule_state || "").trim().toLowerCase() === "closed") return true;
    return false;
  }

  function parseIsoMs(val) {
    if (val === null || val === undefined || val === "") return NaN;
    const ms = Date.parse(String(val));
    return Number.isFinite(ms) ? ms : NaN;
  }

  function priorityRank(bead) {
    const raw = bead && bead.priority;
    if (raw === null || raw === undefined || raw === "") return 99;
    if (typeof raw === "number" && Number.isFinite(raw)) {
      return raw >= 0 && raw <= 4 ? raw : 99;
    }
    const m = String(raw).trim().match(/^(?:[pP])?([0-4])$/);
    return m ? parseInt(m[1], 10) : 99;
  }

  function inferScheduleState(bead) {
    const eta = getBeadEta(bead);
    if (eta && VALID_STATES[String(eta.schedule_state || "").trim().toLowerCase()]) {
      return String(eta.schedule_state).trim().toLowerCase();
    }
    if (isClosedBead(bead)) return "closed";
    const st = String((bead && bead.status) || "open").trim().toLowerCase();
    if (st === "in_progress" || st === "in_review") return "in_flight";
    if (st === "blocked") return "blocked";
    return "queued";
  }

  function defaultCompareActive(a, b) {
    const sa = inferScheduleState(a);
    const sb = inferScheduleState(b);
    const fa = sa === "in_flight" ? 0 : 1;
    const fb = sb === "in_flight" ? 0 : 1;
    if (fa !== fb) return fa - fb;

    const ea = getBeadEta(a);
    const eb = getBeadEta(b);
    const startA = ea && Number.isFinite(Number(ea.current_start_offset_min)) ? Number(ea.current_start_offset_min) : Infinity;
    const startB = eb && Number.isFinite(Number(eb.current_start_offset_min)) ? Number(eb.current_start_offset_min) : Infinity;
    if (startA !== startB) return startA - startB;

    const endA = ea && Number.isFinite(Number(ea.current_end_offset_min)) ? Number(ea.current_end_offset_min) : Infinity;
    const endB = eb && Number.isFinite(Number(eb.current_end_offset_min)) ? Number(eb.current_end_offset_min) : Infinity;
    if (endA !== endB) return endA - endB;

    const pa = priorityRank(a);
    const pb = priorityRank(b);
    if (pa !== pb) return pa - pb;

    return String((a && a.id) || "").localeCompare(String((b && b.id) || ""));
  }

  function partitionTimelineBeads(beads, opts) {
    const list = Array.isArray(beads) ? beads : [];
    const o = opts && typeof opts === "object" ? opts : {};
    const active = [];
    const closed = [];

    for (let i = 0; i < list.length; i += 1) {
      const b = list[i];
      if (!b || typeof b !== "object") continue;
      if (isEpicBead(b)) continue;
      if (isClosedBead(b)) {
        closed.push(b);
      } else {
        active.push(b);
      }
    }

    const sortSpec = o.sort && typeof o.sort === "object" ? o.sort : null;
    const hasCustomSort = Boolean(
      sortSpec &&
      typeof o.compareFn === "function" &&
      (String(sortSpec.key || "priority") !== "priority" || String(sortSpec.dir || "asc") !== "asc")
    );

    if (hasCustomSort) {
      active.sort(o.compareFn);
    } else {
      active.sort(defaultCompareActive);
    }

    closed.sort(function (a, b) {
      const ta = parseIsoMs(a.closed_at || a.updated_at || a.created_at || "");
      const tb = parseIsoMs(b.closed_at || b.updated_at || b.created_at || "");
      const va = Number.isFinite(ta) ? ta : 0;
      const vb = Number.isFinite(tb) ? tb : 0;
      if (vb !== va) return vb - va;
      return String(a.id || "").localeCompare(String(b.id || ""));
    });

    return { active: active, closed: closed };
  }

  function pickLatestIso(currentIso, candidateIso) {
    const candMs = parseIsoMs(candidateIso);
    if (!Number.isFinite(candMs)) return currentIso;
    const curMs = parseIsoMs(currentIso);
    if (!Number.isFinite(curMs) || candMs > curMs) return String(candidateIso);
    return currentIso;
  }

  function mergeTimelineSummaries(summaries, allBeads) {
    const rawList = Array.isArray(summaries) ? summaries : [];
    const valid = [];
    for (let i = 0; i < rawList.length; i += 1) {
      if (rawList[i] && typeof rawList[i] === "object") valid.push(rawList[i]);
    }

    if (valid.length === 1) {
      const only = valid[0];
      return Object.assign({}, only, {
        critical_path_ids: Array.isArray(only.critical_path_ids) ? only.critical_path_ids.slice() : [],
      });
    }

    if (valid.length > 1) {
      let generatedAt = null;
      let curFinish = null;
      let wiFinish = null;
      let horizonMin = 0;
      let maxReportedPull = 0;
      let currentBetas = null;
      let whatIfBetas = null;
      let calWeightSum = 0;
      let calSamplesTotal = 0;
      const cpSeen = {};
      const cpIds = [];

      for (let i = 0; i < valid.length; i += 1) {
        const s = valid[i];
        generatedAt = pickLatestIso(generatedAt, s.generated_at_utc);
        curFinish = pickLatestIso(curFinish, s.current_finish_utc);
        wiFinish = pickLatestIso(wiFinish, s.what_if_finish_utc);

        const h = Number(s.horizon_min);
        if (Number.isFinite(h) && h > horizonMin) horizonMin = h;

        const pf = Number(s.total_pull_forward_min);
        if (Number.isFinite(pf) && pf > maxReportedPull) maxReportedPull = pf;

        const cb = Number(s.current_betas);
        if (Number.isFinite(cb) && cb >= 1) {
          const clampedCb = clampWhatIfBetas(cb, 2);
          currentBetas = currentBetas == null ? clampedCb : Math.max(currentBetas, clampedCb);
        }

        const wb = Number(s.what_if_betas);
        if (Number.isFinite(wb) && wb >= 1 && whatIfBetas == null) {
          whatIfBetas = clampWhatIfBetas(wb, 3);
        }

        const samples = Number(s.calibration_samples);
        const ratio = s.calibration_ratio == null || s.calibration_ratio === "" ? NaN : Number(s.calibration_ratio);
        if (Number.isFinite(samples) && samples > 0 && Number.isFinite(ratio)) {
          const count = Math.floor(samples);
          calWeightSum += ratio * count;
          calSamplesTotal += count;
        }

        if (Array.isArray(s.critical_path_ids)) {
          for (let j = 0; j < s.critical_path_ids.length; j += 1) {
            const id = String(s.critical_path_ids[j] || "").trim();
            if (id && !cpSeen[id]) {
              cpSeen[id] = true;
              cpIds.push(id);
            }
          }
        }
      }

      const curMs = parseIsoMs(curFinish);
      const wiMs = parseIsoMs(wiFinish);
      const totalPull = (Number.isFinite(curMs) && Number.isFinite(wiMs))
        ? Math.max(0, Math.round(((curMs - wiMs) / 60000) * 10) / 10)
        : Math.max(0, Math.round(maxReportedPull * 10) / 10);

      return {
        generated_at_utc: generatedAt,
        current_betas: currentBetas != null ? currentBetas : 2,
        what_if_betas: whatIfBetas != null ? whatIfBetas : 3,
        current_finish_utc: curFinish,
        what_if_finish_utc: wiFinish,
        total_pull_forward_min: totalPull,
        horizon_min: Math.round(horizonMin * 10) / 10,
        calibration_ratio: calSamplesTotal > 0 ? Math.round((calWeightSum / calSamplesTotal) * 1000) / 1000 : null,
        calibration_samples: calSamplesTotal,
        critical_path_ids: cpIds,
      };
    }

    // Fallback synthesis from allBeads when no top-level summary was returned.
    const beads = Array.isArray(allBeads) ? allBeads : [];
    let curFinish = null;
    let wiFinish = null;
    let maxCurEnd = 0;
    let maxWiEnd = 0;
    let currentBetas = null;
    let whatIfBetas = null;
    const cpSeen = {};
    const cpIds = [];

    for (let i = 0; i < beads.length; i += 1) {
      const b = beads[i];
      if (!b || typeof b !== "object" || isEpicBead(b) || isClosedBead(b)) continue;
      const eta = getBeadEta(b);
      if (!eta) continue;
      curFinish = pickLatestIso(curFinish, eta.current_finish_utc || eta.estimated_landing_at);
      wiFinish = pickLatestIso(wiFinish, eta.what_if_finish_utc);
      const ce = Number(eta.current_end_offset_min);
      const we = Number(eta.what_if_end_offset_min);
      if (Number.isFinite(ce) && ce > maxCurEnd) maxCurEnd = ce;
      if (Number.isFinite(we) && we > maxWiEnd) maxWiEnd = we;
      if (eta.current_betas != null && Number.isFinite(Number(eta.current_betas)) && currentBetas == null) {
        currentBetas = clampWhatIfBetas(eta.current_betas, 2);
      }
      if (eta.what_if_betas != null && Number.isFinite(Number(eta.what_if_betas)) && whatIfBetas == null) {
        whatIfBetas = clampWhatIfBetas(eta.what_if_betas, 3);
      }
      if (eta.is_critical_path && b.id) {
        const id = String(b.id);
        if (!cpSeen[id]) {
          cpSeen[id] = true;
          cpIds.push(id);
        }
      }
    }

    const totalPull = maxCurEnd > maxWiEnd ? Math.round((maxCurEnd - maxWiEnd) * 10) / 10 : 0;
    return {
      generated_at_utc: null,
      current_betas: currentBetas != null ? currentBetas : 2,
      what_if_betas: whatIfBetas != null ? whatIfBetas : 3,
      current_finish_utc: curFinish,
      what_if_finish_utc: wiFinish,
      total_pull_forward_min: totalPull,
      horizon_min: Math.round(Math.max(maxCurEnd, maxWiEnd) * 10) / 10,
      calibration_ratio: null,
      calibration_samples: 0,
      critical_path_ids: cpIds,
    };
  }

  function resolveBlockingDepIds(bead, eta, byId) {
    // wp-06a.100: the shared blockers module (loaded before this file) merges
    // every dep source and drops closed deps from the active list.
    const blockers = (typeof globalThis !== "undefined" && globalThis.WolfeDenBeadBlockers) || null;
    if (blockers && typeof blockers.partitionBlockers === "function") {
      return blockers.partitionBlockers(bead, byId).active;
    }
    if (eta && Array.isArray(eta.blocked_by_ids)) {
      const seenEta = {};
      const outEta = [];
      for (let i = 0; i < eta.blocked_by_ids.length; i += 1) {
        const id = String(eta.blocked_by_ids[i] || "").trim();
        if (id && !seenEta[id]) {
          seenEta[id] = true;
          outEta.push(id);
        }
      }
      return outEta;
    }
    const parentIds = {};
    if (bead && bead.parent) parentIds[String(bead.parent).trim()] = true;
    if (bead && bead.parent_id) parentIds[String(bead.parent_id).trim()] = true;
    if (bead && bead.epic_id) parentIds[String(bead.epic_id).trim()] = true;
    const seen = {};
    const out = [];
    const deps = bead && Array.isArray(bead.dependencies) ? bead.dependencies : [];
    for (let i = 0; i < deps.length; i += 1) {
      const item = deps[i];
      let depId = "";
      let depStatus = "";
      if (typeof item === "string") {
        depId = item.trim();
      } else if (item && typeof item === "object") {
        const kind = String(item.type || item.dependency_type || "").trim().toLowerCase();
        if (kind === "parent-child") continue;
        depId = String(item.depends_on_id || item.bead_id || item.id || item.target || "").trim();
        depStatus = String(item.status || "").trim().toLowerCase();
      }
      if (!depId || seen[depId] || parentIds[depId]) continue;
      const target = byId && byId[depId] ? byId[depId] : null;
      if (!depStatus && target) depStatus = String(target.status || "").trim().toLowerCase();
      if (depStatus === "closed" || depStatus === "done" || depStatus === "completed" || depStatus === "finished") {
        continue;
      }
      seen[depId] = true;
      out.push(depId);
    }
    return out;
  }

  function stateChipLabel(state, eta) {
    if (state === "in_flight") {
      return (eta && String(eta.phase || "").toLowerCase() === "in_review") ? "In Review" : "In Flight";
    }
    if (state === "blocked") return "Blocked";
    if (state === "closed") return "Closed";
    return "Queued";
  }

  function betaLabel(count) {
    return count === 1 ? "1 Beta" : (count + " Betas");
  }

  function formatClosedMetric(bead) {
    const wf = bead && bead.wolfeden && typeof bead.wolfeden === "object" ? bead.wolfeden : null;
    if (wf && wf.est_vs_actual && typeof wf.est_vs_actual === "object") {
      const eva = wf.est_vs_actual;
      const ratio = eva.ratio != null && Number.isFinite(Number(eva.ratio)) ? Number(eva.ratio) : NaN;
      const actual = eva.actual_minutes != null && Number.isFinite(Number(eva.actual_minutes)) ? Number(eva.actual_minutes) : NaN;
      const est = eva.estimated_minutes != null && Number.isFinite(Number(eva.estimated_minutes)) ? Number(eva.estimated_minutes) : NaN;
      if (Number.isFinite(actual) && Number.isFinite(est) && Number.isFinite(ratio)) {
        return formatDurationMin(actual) + " / " + formatDurationMin(est) + " (" + ratio.toFixed(2) + "\u00d7)";
      }
      if (Number.isFinite(ratio)) {
        return ratio.toFixed(2) + "\u00d7 act/est";
      }
    }
    if (wf && wf.est_vs_actual != null && typeof wf.est_vs_actual !== "object" && Number.isFinite(Number(wf.est_vs_actual))) {
      return Number(wf.est_vs_actual).toFixed(2) + "\u00d7 act/est";
    }
    if (wf && wf.cycle_time_sec != null && Number.isFinite(Number(wf.cycle_time_sec)) && Number(wf.cycle_time_sec) > 0) {
      return formatDurationMin(Number(wf.cycle_time_sec) / 60);
    }
    return "\u2014";
  }

  function buildTrackTooltip(bead, eta, geom) {
    const parts = [String((bead && bead.id) || "")];
    if (eta) {
      const curStart = formatDurationMin(eta.current_start_offset_min);
      const curEnd = formatDurationMin(eta.current_end_offset_min);
      const wiStart = formatDurationMin(eta.what_if_start_offset_min);
      const wiEnd = formatDurationMin(eta.what_if_end_offset_min);
      parts.push("Current: +" + curStart + " to +" + curEnd);
      if (geom.hasPullForward) {
        parts.push("What-If: +" + wiStart + " to +" + wiEnd + " (" + formatPullForwardDelta(eta.pull_forward_min) + ")");
      }
      if (eta.is_critical_path) parts.push("Critical path");
    }
    return parts.filter(Boolean).join(" \u00b7 ");
  }

  function bindContainerEvents(container) {
    if (container.getAttribute("data-btl-bound") === "1") return;
    container.setAttribute("data-btl-bound", "1");

    function handleActivateRow(row) {
      if (!row) return;
      const cb = container._btlCallbacks || {};
      const bid = String(row.getAttribute("data-bead-id") || "").trim();
      const pid = String(row.getAttribute("data-project-id") || "").trim();
      if (bid && typeof cb.onOpenBead === "function") {
        cb.onOpenBead(bid, pid);
      }
    }

    container.addEventListener("click", function (ev) {
      const target = ev.target;
      if (!target || typeof target.closest !== "function") return;
      const cb = container._btlCallbacks || {};

      const stepBtn = target.closest(".btl-stepper-btn");
      if (stepBtn && container.contains(stepBtn)) {
        if (stepBtn.disabled) return;
        const delta = Number(stepBtn.getAttribute("data-whatif-step") || 0);
        const valEl = container.querySelector("#beadsWhatIfValue");
        const cur = clampWhatIfBetas(valEl ? valEl.getAttribute("data-whatif-betas") : null, 3);
        const next = clampWhatIfBetas(cur + delta, cur);
        if (next !== cur && typeof cb.onStepWhatIf === "function") {
          cb.onStepWhatIf(next);
        }
        return;
      }

      const closedToggle = target.closest("#beadsTimelineClosedToggle");
      if (closedToggle && container.contains(closedToggle)) {
        const expanded = closedToggle.getAttribute("aria-expanded") === "true";
        if (typeof cb.onToggleClosed === "function") {
          cb.onToggleClosed(!expanded);
        }
        return;
      }

      const depBtn = target.closest(".btl-dep-chip");
      if (depBtn && container.contains(depBtn)) {
        ev.stopPropagation();
        const depId = String(depBtn.getAttribute("data-focus-bead") || "").trim();
        if (depId && typeof cb.onFocusDep === "function") {
          cb.onFocusDep(depId);
        }
        return;
      }

      const row = target.closest(".btl-row, .btl-closed-row");
      if (row && container.contains(row)) {
        handleActivateRow(row);
      }
    });

    container.addEventListener("keydown", function (ev) {
      if (ev.key !== "Enter" && ev.key !== " ") return;
      const target = ev.target;
      if (!target || typeof target.closest !== "function") return;
      if (target.closest("button, a, input, select")) return;
      const row = target.closest(".btl-row, .btl-closed-row");
      if (row && container.contains(row)) {
        ev.preventDefault();
        handleActivateRow(row);
      }
    });
  }

  function renderTimelineView(container, opts) {
    if (!container) return;
    const o = opts && typeof opts === "object" ? opts : {};
    const beads = Array.isArray(o.beads) ? o.beads : [];
    const allBeads = Array.isArray(o.allBeads) ? o.allBeads : beads;
    const byId = o.byId && typeof o.byId === "object" ? o.byId : {};
    const summary = o.summary && typeof o.summary === "object"
      ? o.summary
      : mergeTimelineSummaries([], allBeads);
    const closedExpanded = Boolean(o.closedExpanded);
    const loading = Boolean(o.loading);
    const resolveTitle = typeof o.resolveTitle === "function" ? o.resolveTitle : null;

    container._btlCallbacks = {
      onStepWhatIf: o.onStepWhatIf,
      onOpenBead: o.onOpenBead,
      onToggleClosed: o.onToggleClosed,
      onFocusDep: o.onFocusDep,
    };
    bindContainerEvents(container);

    const partitioned = partitionTimelineBeads(beads, o);
    const active = partitioned.active;
    const closed = partitioned.closed;

    const currentBetas = clampWhatIfBetas(summary.current_betas, 2);
    const activeWhatIf = clampWhatIfBetas(
      o.whatIfBetas != null ? o.whatIfBetas : summary.what_if_betas,
      Math.min(MAX_WHAT_IF_BETAS, currentBetas + 1)
    );
    const horizonMin = Number.isFinite(Number(summary.horizon_min)) && Number(summary.horizon_min) > 0
      ? Number(summary.horizon_min)
      : 0;
    const totalPullMin = Number.isFinite(Number(summary.total_pull_forward_min))
      ? Number(summary.total_pull_forward_min)
      : 0;
    const totalDeltaStr = formatPullForwardDelta(totalPullMin);

    const currentFinishText = active.length > 0
      ? formatLocalFinishTime(summary.current_finish_utc)
      : "All clear";
    const whatIfFinishText = active.length > 0
      ? formatLocalFinishTime(summary.what_if_finish_utc)
      : "All clear";

    const headerHtml =
      '<div class="beads-timeline-header' + (loading ? " is-loading" : "") + '" id="beadsTimelineHeader">'
        + '<div class="btl-summary-group">'
          + '<div class="btl-summary-pill" id="beadsTimelineCurrentPill">'
            + '<span class="btl-pill-label">Current Finish <span class="btl-pill-sub">(' + escapeHtml(betaLabel(currentBetas)) + ")</span></span>"
            + '<span class="btl-pill-value">' + escapeHtml(currentFinishText) + "</span>"
          + "</div>"
          + '<div class="btl-summary-pill is-whatif" id="beadsTimelineWhatIfPill">'
            + '<span class="btl-pill-label">What-If Finish <span class="btl-pill-sub">(' + escapeHtml(betaLabel(activeWhatIf)) + ")</span></span>"
            + '<span class="btl-pill-value-row">'
              + '<span class="btl-pill-value">' + escapeHtml(whatIfFinishText) + "</span>"
              + (totalDeltaStr
                  ? '<span class="btl-delta-badge is-faster" id="beadsTimelineTotalDelta">(' + escapeHtml(totalDeltaStr) + ")</span>"
                  : '<span class="btl-delta-same" id="beadsTimelineTotalDelta">No speedup</span>')
            + "</span>"
          + "</div>"
        + "</div>"
        + '<div class="beads-whatif-stepper" id="beadsWhatIfStepper" role="group" aria-label="What-If Beta concurrency">'
          + '<span class="btl-stepper-label">What-If</span>'
          + '<button type="button" id="beadsWhatIfDecBtn" class="btl-stepper-btn" data-whatif-step="-1" aria-label="Decrease What-If Betas"'
            + (activeWhatIf <= MIN_WHAT_IF_BETAS ? " disabled" : "") + ">&minus;</button>"
          + '<span id="beadsWhatIfValue" class="btl-stepper-val" data-whatif-betas="' + escapeHtml(String(activeWhatIf)) + '">'
            + escapeHtml(betaLabel(activeWhatIf)) + "</span>"
          + '<button type="button" id="beadsWhatIfIncBtn" class="btl-stepper-btn" data-whatif-step="1" aria-label="Increase What-If Betas"'
            + (activeWhatIf >= MAX_WHAT_IF_BETAS ? " disabled" : "") + ">+</button>"
        + "</div>"
      + "</div>";

    const legendHtml =
      '<div class="btl-legend" aria-hidden="true">'
        + '<span class="btl-legend-item"><span class="btl-swatch state-in_flight"></span>In Flight</span>'
        + '<span class="btl-legend-item"><span class="btl-swatch state-queued"></span>Queued</span>'
        + '<span class="btl-legend-item"><span class="btl-swatch state-blocked"></span>Blocked</span>'
        + '<span class="btl-legend-item"><span class="btl-swatch state-saved"></span>Pulled Forward</span>'
        + '<span class="btl-legend-span">Horizon: 0m &ndash; ' + escapeHtml(formatDurationMin(horizonMin)) + "</span>"
      + "</div>";

    let bodyHtml = "";
    if (!active.length) {
      bodyHtml = '<div class="beads-empty">No active beads in the timeline forecast for the current filters.</div>';
    } else {
      const rowsHtml = [];
      for (let i = 0; i < active.length; i += 1) {
        const b = active[i];
        const eta = getBeadEta(b);
        const geom = computeHorizonBarGeometry(eta, horizonMin);
        const bid = String(b.id || "");
        const pid = String(b._project_id || "");
        const title = resolveTitle ? String(resolveTitle(b) || "(untitled)") : String(b.title || "(untitled)");
        const isCp = Boolean(eta && eta.is_critical_path);
        const depIds = resolveBlockingDepIds(b, eta, byId);
        const durText = eta && eta.duration_min != null ? ("~" + formatDurationMin(eta.duration_min)) : "\u2014";
        const curEtaStr = eta ? formatLocalFinishTime(eta.current_finish_utc || eta.estimated_landing_at) : "\u2014";
        const wiEtaStr = eta ? formatLocalFinishTime(eta.what_if_finish_utc || eta.current_finish_utc || eta.estimated_landing_at) : "\u2014";
        const pfStr = eta ? formatPullForwardDelta(eta.pull_forward_min) : "";
        const trackTip = buildTrackTooltip(b, eta, geom);

        let chipsHtml = '<span class="btl-state-chip state-' + escapeHtml(geom.state) + '">'
          + escapeHtml(stateChipLabel(geom.state, eta)) + "</span>";
        for (let d = 0; d < depIds.length; d += 1) {
          chipsHtml += '<button type="button" class="btl-dep-chip" data-focus-bead="' + escapeHtml(depIds[d]) + '">'
            + "Blocked by " + escapeHtml(depIds[d]) + "</button>";
        }

        const barsHtml = geom.hasPullForward
          ? '<span class="btl-bar state-' + escapeHtml(geom.state) + ' is-whatif" data-bar-state="' + escapeHtml(geom.state) + '" style="left:' + geom.wiLeftPct + '%;width:' + geom.wiWidthPct + '%"></span>'
            + '<span class="btl-bar-saved" data-bar-state="pulled-forward" style="left:' + geom.savedLeftPct + '%;width:' + geom.savedWidthPct + '%"></span>'
          : '<span class="btl-bar state-' + escapeHtml(geom.state) + '" data-bar-state="' + escapeHtml(geom.state) + '" style="left:' + geom.curLeftPct + '%;width:' + geom.curWidthPct + '%"></span>';

        rowsHtml.push(
          '<tr class="btl-row" data-bead-id="' + escapeHtml(bid) + '" data-project-id="' + escapeHtml(pid) + '" data-schedule-state="' + escapeHtml(geom.state) + '" tabindex="0">'
            + '<td class="btl-col-id" data-label="Bead">'
              + '<div class="btl-id-cell">'
                + '<span class="btl-status-dot state-' + escapeHtml(geom.state) + '" aria-hidden="true"></span>'
                + '<span class="btl-id-mono">' + escapeHtml(bid) + "</span>"
                + (isCp ? '<span class="btl-cp-badge" data-critical-path="1" title="On the critical path">CP</span>' : "")
              + "</div>"
            + "</td>"
            + '<td class="btl-col-work" data-label="Work">'
              + '<div class="btl-work-title">' + escapeHtml(title) + "</div>"
              + '<div class="btl-work-chips">' + chipsHtml + "</div>"
            + "</td>"
            + '<td class="btl-col-horizon" data-label="Schedule Horizon">'
              + '<div class="btl-bar-track" data-horizon-min="' + escapeHtml(String(horizonMin)) + '" title="' + escapeHtml(trackTip) + '">'
                + barsHtml
              + "</div>"
            + "</td>"
            + '<td class="btl-col-current" data-label="Current ETA">'
              + '<div class="btl-eta-time">' + escapeHtml(curEtaStr) + "</div>"
              + '<div class="btl-eta-dur">' + escapeHtml(durText) + "</div>"
            + "</td>"
            + '<td class="btl-col-whatif" data-label="What-If ETA">'
              + '<div class="btl-eta-time">' + escapeHtml(wiEtaStr) + "</div>"
              + '<div class="btl-eta-dur">'
                + (pfStr
                    ? '<span class="btl-delta-badge is-faster">(' + escapeHtml(pfStr) + ")</span>"
                    : '<span class="btl-delta-same">' + (eta ? "Same" : "\u2014") + "</span>")
              + "</div>"
            + "</td>"
          + "</tr>"
        );
      }

      bodyHtml =
        '<div class="btl-table-shell">'
          + '<table class="beads-timeline-table" id="beadsTimelineTable">'
            + "<thead><tr>"
              + '<th class="btl-col-id">Bead</th>'
              + '<th class="btl-col-work">Work</th>'
              + '<th class="btl-col-horizon">Schedule Horizon</th>'
              + '<th class="btl-col-current">Current ETA</th>'
              + '<th class="btl-col-whatif">What-If ETA</th>'
            + "</tr></thead>"
            + "<tbody>" + rowsHtml.join("") + "</tbody>"
          + "</table>"
        + "</div>";
    }

    const cal = formatCalibrationBadge(summary);
    const closedSlice = closed.slice(0, MAX_CLOSED_ROWS);
    let closedRowsHtml = "";
    if (!closedSlice.length) {
      closedRowsHtml = '<div class="btl-closed-empty">No recently closed beads.</div>';
    } else {
      const items = [];
      for (let i = 0; i < closedSlice.length; i += 1) {
        const cb = closedSlice[i];
        const cTitle = resolveTitle ? String(resolveTitle(cb) || "(untitled)") : String(cb.title || "(untitled)");
        const cTs = formatLocalFinishTime(cb.closed_at || cb.updated_at || cb.created_at || "");
        items.push(
          '<div class="btl-closed-row" data-bead-id="' + escapeHtml(String(cb.id || "")) + '" data-project-id="' + escapeHtml(String(cb._project_id || "")) + '" tabindex="0">'
            + '<span class="btl-id-mono">' + escapeHtml(String(cb.id || "")) + "</span>"
            + '<span class="btl-closed-title">' + escapeHtml(cTitle) + "</span>"
            + '<span class="btl-closed-metric">' + escapeHtml(formatClosedMetric(cb)) + "</span>"
            + '<span class="btl-closed-time">' + escapeHtml(cTs) + "</span>"
          + "</div>"
        );
      }
      closedRowsHtml = items.join("");
    }

    const footerHtml =
      '<div class="beads-timeline-closed" id="beadsTimelineClosed">'
        + '<div class="btl-closed-head">'
          + '<button type="button" id="beadsTimelineClosedToggle" class="btl-closed-toggle" aria-expanded="' + (closedExpanded ? "true" : "false") + '" aria-controls="beadsTimelineClosedBody">'
            + '<span class="btl-closed-caret" aria-hidden="true">' + (closedExpanded ? "&#9662;" : "&#9656;") + "</span>"
            + '<span>Closed (Recent)</span>'
            + '<span id="beadsTimelineClosedCount" class="btl-closed-count">' + escapeHtml(String(closed.length)) + "</span>"
          + "</button>"
          + '<span id="beadsTimelineCalibration" class="btl-calibration-pill tone-' + escapeHtml(cal.tone) + '" title="' + escapeHtml(cal.text) + '">'
            + escapeHtml(cal.text)
          + "</span>"
        + "</div>"
        + '<div id="beadsTimelineClosedBody" class="btl-closed-body"' + (closedExpanded ? "" : " hidden") + ">"
          + closedRowsHtml
        + "</div>"
      + "</div>";

    container.innerHTML = headerHtml + legendHtml + bodyHtml + footerHtml;
  }

  return {
    BEADS_LAYOUT_LS_KEY: BEADS_LAYOUT_LS_KEY,
    VALID_LAYOUTS: VALID_LAYOUTS,
    MIN_WHAT_IF_BETAS: MIN_WHAT_IF_BETAS,
    MAX_WHAT_IF_BETAS: MAX_WHAT_IF_BETAS,
    escapeHtml: escapeHtml,
    normalizeLayout: normalizeLayout,
    clampWhatIfBetas: clampWhatIfBetas,
    formatLocalFinishTime: formatLocalFinishTime,
    formatDurationMin: formatDurationMin,
    formatPullForwardDelta: formatPullForwardDelta,
    computeHorizonBarGeometry: computeHorizonBarGeometry,
    formatCalibrationBadge: formatCalibrationBadge,
    partitionTimelineBeads: partitionTimelineBeads,
    mergeTimelineSummaries: mergeTimelineSummaries,
    renderTimelineView: renderTimelineView,
  };
});
