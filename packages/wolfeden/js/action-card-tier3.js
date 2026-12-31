/* Tier-3 Action Card helpers (wp-06a.94) — the "Tier-3 · Human Only" lock.
 *
 * Self-contained UMD module with zero external dependencies: the browser gets
 * ``window.WolfeDenActionCardTier3``; Node (the hermetic test suite) gets
 * ``module.exports``. It mirrors the backend classifier ``task_ledger.
 * is_tier3_card`` field-for-field, so a card the server refuses to auto-pick
 * (403 ``tier3_autopick_forbidden``) is exactly the card the UI badges and
 * never countdowns.
 *
 * Contract:
 *   - isTier3Card(card) is TRUE for any explicit Tier-3 claim: ``tier`` /
 *     ``approval_tier`` in {tier3, tier_3, tier-3, 3, "3"} (the numeric 3
 *     counts too), ``human_only === true``, ``requires_human_approval ===
 *     true``, or a captured record's ``meta.tier3 === true``.
 *     Escalation-only, like the backend scope merge: a card can raise a
 *     record to Tier-3 but never un-mark one.
 *   - shouldSuppressAutoPick(card) is ALWAYS true for a Tier-3 card: the
 *     >=10m auto-pick countdown and any auto-pick UI must be suppressed, and
 *     the server refuses every automated attempt even when Auto
 *     Decision-Card Mode is globally enabled. A human CEO answering the card
 *     directly is the approval path and is never suppressed.
 *   - renderTier3BadgeHtml() returns one static, escaped badge pill — no DOM
 *     sinks, no innerHTML writes, no listeners; the call site inserts it.
 *
 * CSS: the badge and the ``.action-card.is-tier3`` accent are styled by
 * packages/wolfeden/css/action-card-tier3.css, served by routes_static.py
 * (serve_css, fenced to CSS_DIR) and loaded from index.html with a
 * <link rel="stylesheet"> tag — the module injects nothing itself.
 */
(function (root, factory) {
  "use strict";
  var api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.WolfeDenActionCardTier3 = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : null), function () {
  "use strict";

  var TIER3_BADGE_LABEL = "Tier-3 · Human Only";

  // Mirrors task_ledger._TIER3_CARD_TOKENS exactly.
  var TIER3_TOKENS = { tier3: 1, tier_3: 1, "tier-3": 1, "3": 1 };

  function normalizeToken(value) {
    if (value === null || value === undefined || typeof value === "boolean") return "";
    return String(value).trim().toLowerCase();
  }

  function normalizeCardTier(card) {
    if (!card || typeof card !== "object") return "";
    var tierTok = normalizeToken(card.tier);
    var approvalTok = normalizeToken(card.approval_tier);
    if (TIER3_TOKENS[tierTok] || TIER3_TOKENS[approvalTok]) return "tier3";
    if (card.human_only === true) return "tier3";
    if (card.requires_human_approval === true) return "tier3";
    var meta = card.meta;
    if (meta && typeof meta === "object" && meta.tier3 === true) return "tier3";
    return "";
  }

  function isTier3Card(card) {
    return normalizeCardTier(card) === "tier3";
  }

  function shouldSuppressAutoPick(card) {
    // Tier-3 decisions require explicit human CEO approval: the auto-pick
    // countdown/chip is ALWAYS suppressed for them, and the server
    // additionally refuses every automated attempt with
    // 403 tier3_autopick_forbidden.
    return isTier3Card(card);
  }

  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function renderTier3BadgeHtml() {
    var label = escapeHtml(TIER3_BADGE_LABEL);
    return '<span class="action-card-tier3-badge" role="note" title="' + label + '">' + label + "</span>";
  }

  return {
    TIER3_BADGE_LABEL: TIER3_BADGE_LABEL,
    normalizeCardTier: normalizeCardTier,
    isTier3Card: isTier3Card,
    shouldSuppressAutoPick: shouldSuppressAutoPick,
    renderTier3BadgeHtml: renderTier3BadgeHtml,
  };
});