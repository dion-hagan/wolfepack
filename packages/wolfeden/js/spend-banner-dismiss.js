/* Spend banner dismiss / snooze state & rendering (wp-06a.44).
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.SpendBannerDismiss`` for the thin hooks in
 * packages/wolfeden/index.html (Monolith Freeze: CLAUDE.md section 22).
 *
 * Contract:
 *   - Every .spend-banner variant rendered from buildSpendBannerModel()
 *     (failover, warn95, lowspend, maint) carries a Dismiss button with:
 *       data-spend-act="dismiss-banner"
 *       data-banner-key="<key>"
 *       data-banner-sig="<escalation-signature>"
 *   - The overload banner retains its existing "Snooze 15m" button
 *     (data-spend-act="snooze-overload") intact.
 *   - Dismissals persist in sessionStorage under STORAGE_KEY (surviving
 *     reloads in the same tab) and degrade cleanly to an in-memory map
 *     when sessionStorage is unavailable (private mode / restricted tests).
 *   - Each dismissal is keyed by banner type + escalation signature
 *     (severity rank, pack id, platform, scope, threshold/trigger state).
 *     If the state escalates (e.g. warn95 -> lowspend -> maint, threshold
 *     crosses 95% -> 98% -> 100%, rate-limit fires, manual -> auto, or a
 *     different pack/failover target triggers), the banner re-appears.
 *   - All dynamic text goes through the host-provided ``esc`` helper (with
 *     an internal HTML-escaper fallback).
 *
 * CSS: packages/wolfeden/css/spend-banner-dismiss.css (loaded by index.html).
 */
(function (global) {
  "use strict";

  var STORAGE_KEY = "wolfeden_spend_banner_dismissed_v1";

  var BANNER_RANKS = {
    warn95: 1,
    failover: 2,
    lowspend: 3,
    maint: 4
  };

  var BANNER_LABELS = {
    warn95: "95% usage warning",
    failover: "failover recommendation",
    lowspend: "Low-Spend Mode",
    maint: "Maintenance Mode"
  };

  var memoryStore = {};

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

  function getSessionStorage() {
    try {
      if (typeof global !== "undefined" && global.sessionStorage) {
        return global.sessionStorage;
      }
    } catch (_) {}
    return null;
  }

  function readStore() {
    var store = getSessionStorage();
    if (!store) return Object.assign({}, memoryStore);
    try {
      var raw = store.getItem(STORAGE_KEY);
      if (!raw) return {};
      var parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        return {};
      }
      return parsed;
    } catch (_) {
      return Object.assign({}, memoryStore);
    }
  }

  function writeStore(map) {
    memoryStore = Object.assign({}, map);
    var store = getSessionStorage();
    if (!store) return false;
    try {
      store.setItem(STORAGE_KEY, JSON.stringify(map));
      return true;
    } catch (_) {
      return false;
    }
  }

  function thresholdBucket(sg) {
    if (!sg || typeof sg !== "object") return "95";
    var raw = sg.primary_peak_pct != null ? sg.primary_peak_pct : sg.peak_pct;
    var pct = Number(raw);
    if (sg.limit_reached || (Number.isFinite(pct) && pct >= 100)) return "100";
    if (Number.isFinite(pct) && pct >= 98) return "98";
    return "95";
  }

  function cleanToken(v) {
    return String(v == null ? "" : v).trim().toLowerCase().replace(/[|\s]+/g, "_");
  }

  function buildSignature(key, sg, bm) {
    var s = sg && typeof sg === "object" ? sg : {};
    var b = bm && typeof bm === "object" ? bm : {};
    var copy = b.copy && typeof b.copy === "object" ? b.copy : {};
    var k = String(key || "").trim().toLowerCase();
    var rank = BANNER_RANKS[k] || 0;
    var activePack = s.active_pack && typeof s.active_pack === "object" ? s.active_pack : {};
    var packId = cleanToken(activePack.id || activePack.name || "");
    var platform = cleanToken(copy.activePlatform || s.active_platform || activePack.platform || "claude");
    var scope = cleanToken(b.scope || s.low_spend_scope || (b.lowOn ? "global" : "none"));

    var parts = [
      "r" + rank,
      "pack=" + packId,
      "plat=" + platform,
      "scope=" + scope
    ];

    if (k === "failover") {
      var rec = s.recommended_failover_pack && typeof s.recommended_failover_pack === "object"
        ? s.recommended_failover_pack
        : {};
      parts.push("rec=" + cleanToken(rec.id || rec.name || ""));
      parts.push("thr=100");
      if (s.rate_limit_detected) parts.push("rl=1");
    } else if (k === "warn95") {
      parts.push("thr=" + thresholdBucket(s));
      if (s.rate_limit_detected) parts.push("rl=1");
    } else if (k === "lowspend") {
      parts.push("trig=" + (s.auto_triggered ? "auto" : "manual"));
    } else if (k === "maint") {
      parts.push("maint=1");
    }
    return parts.join("|");
  }

  function isDismissed(key, sig) {
    var k = String(key || "").trim().toLowerCase();
    var s = String(sig || "");
    if (!k || !s) return false;
    var map = readStore();
    var entry = map[k];
    if (!entry) return false;
    if (typeof entry === "string") return entry === s;
    return Boolean(entry && typeof entry === "object" && entry.sig === s);
  }

  function dismissBanner(key, sig) {
    var k = String(key || "").trim().toLowerCase();
    var s = String(sig || "");
    if (!k || !s) return false;
    var map = readStore();
    map[k] = {
      sig: s,
      rank: BANNER_RANKS[k] || 0,
      at: Date.now()
    };
    writeStore(map);
    return true;
  }

  function clearDismissals() {
    memoryStore = {};
    var store = getSessionStorage();
    if (!store) return;
    try {
      store.removeItem(STORAGE_KEY);
    } catch (_) {}
  }

  function buildDismissButtonHtml(key, sig, esc) {
    var e = makeEsc(esc);
    var label = BANNER_LABELS[key] || key || "banner";
    return '<button type="button" class="btn-ghost spend-banner-dismiss-btn"'
      + ' data-spend-act="dismiss-banner"'
      + ' data-banner-key="' + e(key) + '"'
      + ' data-banner-sig="' + e(sig) + '"'
      + ' aria-label="Dismiss ' + e(label) + ' banner">Dismiss</button>';
  }

  function handleDismissClick(btn) {
    if (!btn || !btn.dataset) return false;
    var key = btn.dataset.bannerKey || "";
    var sig = btn.dataset.bannerSig || "";
    return dismissBanner(key, sig);
  }

  function buildBannersHtml(bm, sg, wg, state, esc) {
    var e = makeEsc(esc);
    var model = bm && typeof bm === "object" ? bm : {};
    var guard = sg && typeof sg === "object" ? sg : {};
    var workload = wg && typeof wg === "object" ? wg : {};
    var st = state && typeof state === "object" ? state : {};
    var bars = [];

    if (model.failoverBanner) {
      var foSig = buildSignature("failover", guard, model);
      if (!isDismissed("failover", foSig)) {
        bars.push(
          '<div class="spend-banner warn95" data-banner-key="failover" data-banner-sig="' + e(foSig) + '" role="status">'
            + '<span class="spend-banner-text"><strong>' + e(model.failoverBanner.title) + '</strong> ' + e(model.failoverBanner.body) + '</span>'
            + '<span class="spend-banner-actions">'
              + '<button type="button" class="btn-ghost" data-spend-act="enable-low">Enable Low-Spend</button>'
              + buildDismissButtonHtml("failover", foSig, e)
            + '</span>'
          + '</div>'
        );
      }
    }

    if (model.warnBanner) {
      var warnSig = buildSignature("warn95", guard, model);
      if (!isDismissed("warn95", warnSig)) {
        bars.push(
          '<div class="spend-banner warn95" data-banner-key="warn95" data-banner-sig="' + e(warnSig) + '" role="status">'
            + '<span class="spend-banner-text"><strong>' + e(model.warnBanner.title) + '</strong> ' + e(model.warnBanner.body) + '</span>'
            + '<span class="spend-banner-actions">'
              + '<button type="button" class="btn-ghost" data-spend-act="enable-low">Enable Low-Spend</button>'
              + buildDismissButtonHtml("warn95", warnSig, e)
            + '</span>'
          + '</div>'
        );
      }
    }

    if (model.lowSpendBanner) {
      var lowSig = buildSignature("lowspend", guard, model);
      if (!isDismissed("lowspend", lowSig)) {
        bars.push(
          '<div class="spend-banner lowspend" data-banner-key="lowspend" data-banner-sig="' + e(lowSig) + '" role="status">'
            + '<span class="spend-banner-text"><strong>' + e(model.lowSpendBanner.title) + ':</strong> ' + e(model.lowSpendBanner.body) + '</span>'
            + '<span class="spend-banner-actions">'
              + '<button type="button" class="btn-ghost" data-spend-act="notify-alpha">Notify Wolfe</button>'
              + '<button type="button" class="btn-ghost" data-spend-act="open-settings">Settings</button>'
              + buildDismissButtonHtml("lowspend", lowSig, e)
            + '</span>'
          + '</div>'
        );
      }
    }

    if (model.maintBanner) {
      var maintSig = buildSignature("maint", guard, model);
      if (!isDismissed("maint", maintSig)) {
        bars.push(
          '<div class="spend-banner maint" data-banner-key="maint" data-banner-sig="' + e(maintSig) + '" role="alert">'
            + '<span class="spend-banner-text"><strong>' + e(model.maintBanner.title) + '</strong> ' + e(model.maintBanner.body) + '</span>'
            + '<span class="spend-banner-actions">'
              + '<button type="button" class="btn-ghost" data-spend-act="notify-alpha">Notify Wolfe</button>'
              + '<button type="button" class="btn-ghost" data-spend-act="exit-maint">Exit Maintenance</button>'
              + buildDismissButtonHtml("maint", maintSig, e)
            + '</span>'
          + '</div>'
        );
      }
    }

    if (workload.overloaded && Date.now() >= (st.overloadSnoozedUntil || 0)) {
      var reasons = Array.isArray(workload.reasons)
        ? workload.reasons.slice(0, 2).map(function (r) { return r.message; }).join(" · ")
        : "";
      var isCrit = workload.level === "critical";
      var badge = isCrit ? "High Overload Risk" : "Over-Leveraged Warning";
      bars.push(
        '<div class="spend-banner overload' + (isCrit ? " critical" : "") + '" data-banner-key="overload" role="status">'
          + '<span class="spend-banner-text"><strong>' + badge + ':</strong> ' + e(reasons || workload.summary || "Too many concurrent tasks.") + '</span>'
          + '<span class="spend-banner-actions">'
            + '<button type="button" class="btn-ghost" data-spend-act="open-tasks">Review Tasks</button>'
            + '<button type="button" class="btn-ghost" data-spend-act="triage-alpha">Ask Alpha to Triage</button>'
            + '<button type="button" class="btn-ghost" data-spend-act="snooze-overload">Snooze 15m</button>'
          + '</span>'
        + '</div>'
      );
    }

    return bars.join("");
  }

  global.SpendBannerDismiss = {
    STORAGE_KEY: STORAGE_KEY,
    BANNER_RANKS: BANNER_RANKS,
    buildSignature: buildSignature,
    isDismissed: isDismissed,
    dismissBanner: dismissBanner,
    clearDismissals: clearDismissals,
    buildDismissButtonHtml: buildDismissButtonHtml,
    handleDismissClick: handleDismissClick,
    buildBannersHtml: buildBannersHtml
  };
})(typeof window !== "undefined" ? window : globalThis);
