/* ==========================================================================
   live-checklists.js — Cross-provider live task checklists (wp-06a.54)
   ==========================================================================
   Companion to css/live-checklists.css. Centralizes progress-meta tool
   classification (suppressing raw tool rows from the activity accordion),
   Codex `update_plan` step parsing, `.live-steps-card` rendering with a
   header counter and progress bar, and muted `Details · N steps` labels for
   collapsed work-group disclosures.

   UMD tail so Node unit tests can require() every pure helper directly.
   ========================================================================== */
(function () {
  "use strict";

  var PROGRESS_META_TOOLS = [
    "update_steps",
    "update_focus",
    "todowrite",
    "taskcreate",
    "taskupdate",
    "update_plan"
  ];

  var _PROGRESS_TOOL_SET = {};
  for (var _i = 0; _i < PROGRESS_META_TOOLS.length; _i += 1) {
    _PROGRESS_TOOL_SET[PROGRESS_META_TOOLS[_i]] = true;
  }

  function _defaultEsc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normalizeToolName(rawName) {
    return String(rawName || "")
      .replace(/^default_api:/i, "")
      .trim()
      .toLowerCase();
  }

  function isProgressMetaTool(rawName) {
    return Boolean(_PROGRESS_TOOL_SET[normalizeToolName(rawName)]);
  }

  function normalizeStepStatus(raw) {
    var s = String(raw || "pending").trim().toLowerCase();
    if (s === "completed" || s === "done" || s === "finished") return "done";
    if (s === "in_progress" || s === "running" || s === "active") return "in_progress";
    if (s === "failed" || s === "error") return "failed";
    if (s === "skipped" || s === "cancelled" || s === "canceled") return "skipped";
    return "pending";
  }

  function _parseArrayField(raw) {
    var val = raw;
    if (typeof val === "string") {
      try {
        val = JSON.parse(val);
      } catch (_) {
        return null;
      }
    }
    return Array.isArray(val) ? val : null;
  }

  function _normalizeStepEntry(entry) {
    var obj = entry && typeof entry === "object" ? entry : {};
    var title = String(obj.step || obj.title || obj.content || obj.name || "").trim();
    var activeForm = String(obj.activeForm || "").trim();
    return {
      title: title,
      activeForm: activeForm,
      status: normalizeStepStatus(obj.status)
    };
  }

  function parseUpdatePlanSteps(input) {
    var inp = input && typeof input === "object" ? input : {};
    var raw = _parseArrayField(inp.plan);
    if (!raw) raw = _parseArrayField(inp.steps);
    if (!raw) raw = _parseArrayField(inp.todos);
    if (!raw) return null;
    var out = [];
    for (var i = 0; i < raw.length; i += 1) {
      out.push(_normalizeStepEntry(raw[i]));
    }
    return out;
  }

  function stepStatusIconHtml(status) {
    if (status === "in_progress") {
      return '<span class="live-step-ico" title="In progress">' +
        '<span class="step-ico-active" aria-hidden="true">' +
        '<span></span><span></span><span></span><span></span>' +
        '</span></span>';
    }
    if (status === "done") {
      return '<span class="live-step-ico" title="Done">' +
        '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">' +
        '<circle cx="8" cy="8" r="6.5" stroke="var(--ok, #6bc48c)" stroke-width="1.35"/>' +
        '<path d="M5.2 8.2l1.9 1.9 3.8-4" stroke="var(--ok, #6bc48c)" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"/>' +
        '</svg></span>';
    }
    if (status === "failed") {
      return '<span class="live-step-ico" title="Failed">' +
        '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">' +
        '<circle cx="8" cy="8" r="6.5" stroke="var(--danger, #e47470)" stroke-width="1.35"/>' +
        '<path d="M5.6 5.6l4.8 4.8M10.4 5.6l-4.8 4.8" stroke="var(--danger, #e47470)" stroke-width="1.35" stroke-linecap="round"/>' +
        '</svg></span>';
    }
    if (status === "skipped") {
      return '<span class="live-step-ico" title="Skipped">' +
        '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">' +
        '<circle cx="8" cy="8" r="6.5" stroke="var(--dim, #85786c)" stroke-width="1.25"/>' +
        '<path d="M5.5 8h5" stroke="var(--dim, #85786c)" stroke-width="1.35" stroke-linecap="round"/>' +
        '</svg></span>';
    }
    return '<span class="live-step-ico" title="Pending">' +
      '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">' +
      '<circle cx="8" cy="8" r="6.2" stroke="var(--border-strong, rgba(255,245,234,0.32))" stroke-width="1.25"/>' +
      '</svg></span>';
  }

  function summarizeStepCounts(steps, finalizeInProgress) {
    var list = Array.isArray(steps) ? steps : [];
    var total = list.length;
    var done = 0;
    var failed = 0;
    var skipped = 0;
    var inProgress = 0;
    var pending = 0;
    for (var i = 0; i < total; i += 1) {
      var raw = list[i] && list[i].status;
      var eff = (finalizeInProgress && raw === "in_progress") ? "done" : normalizeStepStatus(raw);
      if (eff === "done") done += 1;
      else if (eff === "failed") failed += 1;
      else if (eff === "skipped") skipped += 1;
      else if (eff === "in_progress") inProgress += 1;
      else pending += 1;
    }
    var settled = done + skipped;
    var pct = total > 0 ? Math.round((settled / total) * 100) : 0;
    var allDone = total > 0 && done === total && failed === 0;
    var label;
    if (allDone) {
      label = total === 1 ? "Task done" : ("All " + total + " tasks done");
    } else {
      label = "Tasks \u00b7 " + done + " of " + total;
      if (failed > 0) label += " \u00b7 " + failed + " failed";
      else if (skipped > 0 && settled === total) label += " \u00b7 " + skipped + " skipped";
    }
    return {
      total: total,
      done: done,
      failed: failed,
      skipped: skipped,
      inProgress: inProgress,
      pending: pending,
      pct: pct,
      allDone: allDone,
      label: label
    };
  }

  function buildStepsCardHtml(steps, finalizeInProgress, escFn) {
    var esc = typeof escFn === "function" ? escFn : _defaultEsc;
    var list = Array.isArray(steps) ? steps : [];
    if (!list.length) return "";
    var summary = summarizeStepCounts(list, Boolean(finalizeInProgress));
    var completeCls = summary.allDone ? " is-complete" : "";
    var html =
      '<div class="live-steps-header' + completeCls + '">' +
        '<span class="live-steps-title">' + esc(summary.label) + '</span>' +
        '<span class="live-steps-pct">' + summary.pct + '%</span>' +
      '</div>' +
      '<div class="live-steps-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + summary.pct + '">' +
        '<div class="live-steps-progress-fill' + completeCls + '" style="width:' + summary.pct + '%"></div>' +
      '</div>' +
      '<div class="live-steps-list">';
    for (var i = 0; i < list.length; i += 1) {
      var st = list[i] || {};
      var effSt = (finalizeInProgress && st.status === "in_progress") ? "done" : normalizeStepStatus(st.status);
      html += '<div class="live-step-row ' + esc(effSt) + '">' +
        stepStatusIconHtml(effSt) +
        '<span class="live-step-label">' + esc(st.title || "(step)") + '</span>' +
      '</div>';
    }
    html += '</div>';
    return html;
  }

  function formatWorkGroupDetailsLabel(group, durTxt) {
    var g = group || {};
    var tools = Number(g.toolCount || 0);
    var skills = Number(g.skillCount || 0);
    var thoughts = Number(g.thoughtCount || 0);
    var errors = Number(g.errorCount || 0);
    var pending = Number(g.pendingTools || 0);
    var totalSteps = tools + skills + thoughts;
    var dur = String(durTxt || "").trim();
    var metaParts = [];

    if (pending > 0 && !g.settledStopped) {
      if (totalSteps > 0) metaParts.push(totalSteps + (totalSteps === 1 ? " step" : " steps"));
      if (errors > 0) metaParts.push(errors + (errors === 1 ? " error" : " errors"));
      return {
        label: dur ? ("Working \u00b7 " + dur) : "Working\u2026",
        meta: metaParts.length ? ("\u00b7 " + metaParts.join(" \u00b7 ")) : "",
        isMuted: false
      };
    }

    var label;
    if (totalSteps > 0) {
      label = "Details \u00b7 " + totalSteps + (totalSteps === 1 ? " step" : " steps");
    } else {
      label = "Details";
    }
    if (dur) metaParts.push(dur);
    if (errors > 0) metaParts.push(errors + (errors === 1 ? " error" : " errors"));
    return {
      label: label,
      meta: metaParts.length ? ("\u00b7 " + metaParts.join(" \u00b7 ")) : "",
      isMuted: true
    };
  }

  var api = {
    PROGRESS_META_TOOLS: PROGRESS_META_TOOLS,
    normalizeToolName: normalizeToolName,
    isProgressMetaTool: isProgressMetaTool,
    normalizeStepStatus: normalizeStepStatus,
    parseUpdatePlanSteps: parseUpdatePlanSteps,
    stepStatusIconHtml: stepStatusIconHtml,
    summarizeStepCounts: summarizeStepCounts,
    buildStepsCardHtml: buildStepsCardHtml,
    formatWorkGroupDetailsLabel: formatWorkGroupDetailsLabel
  };

  if (typeof window !== "undefined") {
    window.WolfeDenLiveChecklists = api;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})();
