/* Pack failover warning UI (wp-bl9.4) — Pack Bar badge + diagnostic banner.
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.PackFailoverBanner`` for the thin hooks in
 * packages/wolfeden/index.html (Monolith Freeze: the host delegates here
 * instead of growing inline logic):
 *
 *   buildPackBarWarningBadge(proj, esc)                   -> HTML string | ""
 *   renderDiagnosticBanner(banner, activeProj, state, esc) -> boolean
 *   buildWindowMetaHtml(fo, esc)                          -> HTML string
 *   formatResetTimeLocal(isoStr)                          -> string
 *   renderBanner(...)                                     -> renderDiagnosticBanner alias
 *
 * Contract (wp-bl9.4):
 *   - Reads ``proj.failover_status`` exactly as projects.py
 *     ``evaluate_project_failover`` builds it (show_banner, next_pack_id,
 *     config_warning, auto_failover_skip_reason, exhausted_window,
 *     exhausted_resets_at, emergency_standby, trigger_code, triggered,
 *     reason, ...).
 *   - The Pack Bar badge surfaces the config warning even on single-pack
 *     projects where the policy controls are hidden: 1-click
 *     ``+ Add Pack`` (data-open-add-pack, handled by the host's existing
 *     pack-bar listener) or ``Switch to Failover``
 *     (data-switch-failover-mode, handled by the host's pack-bar listener).
 *   - renderDiagnosticBanner owns #projectFailoverBanner ONLY when there is
 *     no next_pack_id and the status asks for a banner or carries a config
 *     warning. It returns false (after clearing its own classes) so the
 *     host falls back to the multi-pack banner or hides the strip.
 *   - Dismiss keys are ``<project-id>:diag:<skip-reason|trigger-code|warn>``
 *     and are honoured from the host-owned ``state.failoverDismissedKeys``.
 *   - Reset times are ALWAYS rendered in the browser's local timezone
 *     (never hardcode a timezone); an Intl failure degrades to the raw
 *     ISO string.
 *   - All dynamic text goes through the host-provided ``esc`` (a safe
 *     internal escaper is the fallback).
 *
 * CSS: styled by packages/wolfeden/css/pack-failover-banner.css (served by
 * routes_static.serve_css and linked by the host page). The module injects
 * nothing itself. tests/test_wp_bl9_4_ui_docs.py guards the contract.
 */
(function (global) {
  "use strict";

  // exhausted_window -> compact pill label (mirrors the projects.py windows).
  var WINDOW_LABELS = {
    five_hour: "5h burst cap",
    seven_day: "7d weekly cap",
    spend_guard: "Spend guard",
    manual: "Manual exhaust"
  };

  function escFallback(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function makeEsc(esc) {
    return typeof esc === "function" ? esc : escFallback;
  }

  // Browser-local formatting only — the user's timezone decides, never a
  // hardcoded one. Bad/missing input degrades to the raw ISO string.
  function formatResetTimeLocal(isoStr) {
    if (isoStr == null || isoStr === "") return "";
    var raw = String(isoStr);
    try {
      var d = new Date(raw);
      if (isNaN(d.getTime())) return raw;
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
        timeZoneName: "short"
      }).format(d);
    } catch (e) {
      return raw;
    }
  }

  // Compact pills: which quota window exhausted the primary, when it resets
  // (local time), and the emergency-standby (< 98% headroom) promotion.
  function buildWindowMetaHtml(fo, esc) {
    if (!fo || typeof fo !== "object") return "";
    var e = makeEsc(esc);
    var parts = [];
    var winLabel = WINDOW_LABELS[String(fo.exhausted_window || "")];
    if (winLabel) parts.push('<span class="pfb-window-pill">' + e(winLabel) + "</span>");
    var resetText = formatResetTimeLocal(fo.exhausted_resets_at);
    if (resetText) parts.push('<span class="pfb-window-pill">Resets ' + e(resetText) + "</span>");
    if (fo.emergency_standby) {
      parts.push(
        '<span class="pfb-emergency-pill" title="No Pack is below the failover threshold; the highest-priority standby with &lt;98% headroom was promoted instead.">'
        + "Emergency standby (&lt;98%)</span>"
      );
    }
    return parts.join("");
  }

  // Pack Bar warning pill. Renders even when policyControls is hidden
  // (single-pack projects), so an inert Auto-Failover is never silent.
  function buildPackBarWarningBadge(proj, esc) {
    var fo = proj && proj.failover_status;
    if (!fo || typeof fo !== "object") return "";
    var e = makeEsc(esc);
    var warn = String(fo.config_warning || "");
    var skip = String(fo.auto_failover_skip_reason || "");
    if (warn) {
      var label;
      var action = "";
      if (skip === "single_pack_no_standby") {
        label = "⚠ Auto-Failover inert (1 pack) · + Add Pack";
        action = ' data-open-add-pack="1"';
      } else if (skip === "policy_mode_single") {
        label = "⚠ Auto-Failover inert (Single mode) · Switch to Failover";
        action = ' data-switch-failover-mode="1"';
      } else {
        label = "⚠ " + warn;
      }
      return '<button class="proj-fo-warn-badge" type="button"' + action
        + ' title="' + e(warn) + '">' + e(label) + "</button>";
    }
    if (fo.show_banner && !fo.next_pack_id) {
      return '<button class="proj-fo-warn-badge" type="button" data-open-add-pack="1"'
        + ' title="Primary pack exhausted and no standby Pack is configured — add a Pack to restore automatic failover.">'
        + "⚠ Primary pack exhausted · + Add Pack</button>";
    }
    return "";
  }

  // Diagnostic banner for the no-standby / misconfigured / single-pack
  // exhausted cases (no next_pack_id to fail over to). Returns false when
  // it does not apply (or the dismiss key was honoured) so the host keeps
  // its own fallbacks: the multi-pack banner or a hidden strip.
  function renderDiagnosticBanner(banner, activeProj, state, esc) {
    if (!banner || !activeProj) return false;
    var fo = activeProj.failover_status;
    if (!fo || typeof fo !== "object" || fo.next_pack_id || !(fo.show_banner || fo.config_warning)) {
      banner.classList.remove("pfb-warn", "pfb-danger");
      return false;
    }
    var e = makeEsc(esc);
    var skip = String(fo.auto_failover_skip_reason || "");
    var diagKey = String(activeProj.id || "") + ":diag:"
      + (skip || String(fo.trigger_code || "") || "warn");
    if (state && state.failoverDismissedKeys && state.failoverDismissedKeys[diagKey]) {
      banner.classList.remove("pfb-warn", "pfb-danger");
      return false;
    }
    var badgeText;
    var danger;
    if (skip === "single_pack_no_standby") {
      badgeText = fo.triggered ? "Single-Pack Exhausted" : "Auto-Failover Inert";
      danger = Boolean(fo.triggered);
    } else if (skip === "policy_mode_single") {
      badgeText = fo.triggered ? "Single-Mode Exhausted" : "Failover Misconfigured";
      danger = Boolean(fo.triggered);
    } else if (fo.triggered) {
      badgeText = "No Healthy Standby";
      danger = true;
    } else {
      badgeText = "Failover Misconfigured";
      danger = false;
    }
    var bodyText = String(fo.reason || fo.config_warning
      || "Primary pack hit its quota limit and no standby Pack is ready.");
    var packs = Array.isArray(activeProj.packs) ? activeProj.packs : [];
    var actions = [];
    if (skip === "single_pack_no_standby" || packs.length < 2) {
      actions.push('<button class="btn-send" type="button" data-proj-failover-add-pack="1">+ Add Pack</button>');
    }
    if (skip === "policy_mode_single") {
      actions.push('<button class="btn-send" type="button" data-proj-failover-switch-mode="1">Switch to Failover</button>');
    }
    actions.push('<button class="btn-ghost" type="button" data-proj-failover-dismiss="' + e(diagKey) + '">Dismiss</button>');

    banner.classList.remove("audit-ok");
    banner.classList.toggle("pfb-danger", danger);
    banner.classList.toggle("pfb-warn", !danger);
    banner.innerHTML =
      '<div class="pfb-body">'
        + '<span class="pfb-badge">' + e(badgeText) + "</span>"
        + "<span>" + e(bodyText) + "</span>"
        + buildWindowMetaHtml(fo, esc)
      + "</div>"
      + '<div class="pfb-actions">' + actions.join("") + "</div>";
    banner.style.display = "flex";
    return true;
  }

  global.PackFailoverBanner = {
    formatResetTimeLocal: formatResetTimeLocal,
    buildWindowMetaHtml: buildWindowMetaHtml,
    buildPackBarWarningBadge: buildPackBarWarningBadge,
    renderDiagnosticBanner: renderDiagnosticBanner,
    renderBanner: renderDiagnosticBanner
  };
})(window);