/* WolfeDen UI/UX Polish Sprint — Wave 1 Controller (wp-06a.78)
 *
 * UMD module exporting pure helpers for Node/pytest tests (module.exports)
 * and registering idempotent DOM enhancements in the browser
 * (window.WolfeDenUiPolishWave1).
 *
 * Zero DOM deletion: every legacy button/container stays mounted in the DOM.
 * Keeps wp-06a.54 live-checklists.js 100% untouched.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenUiPolishWave1 = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const INIT_BAR_LS_KEY = "wolfeden.initiativesBarCollapsed";
  const TRUNCATED_MARKER_RE = /<truncated\s+(\d+)\s+bytes?>/gi;
  const RAW_MD_IMG_RE = /!\[([^\]]*)\]\((?!https?:\/\/|\/api\/|\/assets\/|data:)([^)\s]+)\)/g;
  const TOC_NUMBER_PREFIX_RE = /^\s*\d+\.\s+/;

  /* --- Pure helpers (DOM-free, unit-tested in Node) ------------------------ */

  function stripLeadingTocNumber(label) {
    const s = String(label == null ? "" : label);
    return s.replace(TOC_NUMBER_PREFIX_RE, "").trim();
  }

  function computeJanitorSafetyCopy(isDryRunDefault) {
    if (isDryRunDefault) {
      return {
        modeLabel: "Dry-Run Default",
        html: 'Scheduled ticks stay dry-run only (preview mode); a live pass only happens when you press <strong style="color:var(--text)">Run Live Now</strong>.',
        text: "Scheduled ticks stay dry-run only (preview mode); a live pass only happens when you press Run Live Now.",
      };
    }
    return {
      modeLabel: "Live Cleanup",
      html: 'Scheduled ticks run <strong style="color:var(--warn, #e8b85c)">live cleanup</strong> automatically; use <strong style="color:var(--text)">Dry Run (Preview)</strong> to inspect changes safely first.',
      text: "Scheduled ticks run live cleanup automatically; use Dry Run (Preview) to inspect changes safely first.",
    };
  }

  function formatStaleQuotaText(rawText) {
    const s = String(rawText == null ? "" : rawText).trim();
    if (!s) return s;
    const isStale = /\bstale\b/i.test(s) || /\blast cached\b/i.test(s);
    if (!isStale) return s;
    // When a stale cache reports 0% used, it misleads users into thinking quota is fresh & unused.
    if (/^0(?:\.0+)?%\s*used\b/i.test(s)) {
      return "Unknown (stale)";
    }
    return s;
  }

  function humanizeTechnicalError(rawMessage) {
    const raw = String(rawMessage == null ? "" : rawMessage).trim();
    if (!raw) return { isHumanized: false, summary: "", details: "" };
    if (/hue binary not found|\[WinError 2\]/i.test(raw) && /hue/i.test(raw)) {
      return {
        isHumanized: true,
        summary: "Hue lights are unavailable because the local Hue CLI tool isn't installed on this machine.",
        details: raw,
      };
    }
    if (/\[WinError 2\]/i.test(raw)) {
      return {
        isHumanized: true,
        summary: "A local helper command couldn't be found on this system.",
        details: raw,
      };
    }
    if (/(basalt|gpu|vllm|ollama|engine).*(timed?\s*out|timeout|120s)/i.test(raw) ||
        /(timed?\s*out|timeout|120s).*(basalt|gpu|vllm|ollama|engine)/i.test(raw)) {
      return {
        isHumanized: true,
        summary: "The local GPU engine took too long to respond. Retry in a moment or check Performance.",
        details: raw,
      };
    }
    return { isHumanized: false, summary: raw, details: "" };
  }

  function isReadOnlyIdeTranscript(info) {
    const src = info && typeof info === "object" ? info : {};
    const id = String(src.id || "").toLowerCase();
    const source = String(src.source || "").toLowerCase();
    const placeholder = String(src.placeholder || "").toLowerCase();
    const badge = String(src.badge || "").toLowerCase();
    if (id.indexOf("antigravity:") === 0) return true;
    if (source === "antigravity" && src.canReply === false) return true;
    if (/read[- ]?only.*antigravity|antigravity ide transcript/i.test(placeholder)) return true;
    if (/read[- ]?only.*ide/i.test(badge)) return true;
    return false;
  }

  function computeUpwardPopoverPosition(triggerRect, popWidth, popHeight, viewportW, viewportH) {
    const vw = Number(viewportW) || 1024;
    const vh = Number(viewportH) || 768;
    const pw = Math.min(Number(popWidth) || 292, Math.max(220, vw - 16));
    const ph = Number(popHeight) || 320;
    const margin = 8;
    const rect = triggerRect || { left: margin, top: vh - 48, bottom: vh - 12 };
    const left = Math.max(margin, Math.min(Number(rect.left) || margin, vw - pw - margin));
    const spaceAbove = (Number(rect.top) || 0) - margin;
    const spaceBelow = vh - (Number(rect.bottom) || 0) - margin;
    let top;
    if (spaceAbove >= Math.min(ph, 220) || spaceAbove >= spaceBelow) {
      top = Math.max(margin, (Number(rect.top) || vh) - ph - margin);
    } else {
      top = Math.max(margin, Math.min((Number(rect.bottom) || 0) + margin, vh - ph - margin));
    }
    return {
      left: Math.round(left),
      top: Math.round(Math.max(margin, Math.min(top, Math.max(margin, vh - ph - margin)))),
      placement: (spaceAbove >= Math.min(ph, 220) || spaceAbove >= spaceBelow) ? "top" : "bottom",
    };
  }

  function buildTruncatedDisclosureHtml(byteCount) {
    const n = String(byteCount || "").replace(/[^\d]/g, "");
    const label = n ? ("Output trimmed (" + n + " bytes omitted)") : "Output trimmed";
    return '<details class="wd-truncated-disclosure">' +
      '<summary>' + label + ' &middot; Show details</summary>' +
      '<div class="wd-truncated-disclosure-body">Long tool output was shortened to keep this thread fast and readable.</div>' +
      '</details>';
  }

  function formatBrokenImageFallback(altText, relPath) {
    const alt = String(altText || "").trim();
    const path = String(relPath || "").trim();
    return alt ? ("Image unavailable: " + alt) : ("Image unavailable (" + (path || "missing file") + ")");
  }

  /* --- DOM enhancements (safe, idempotent, zero DOM deletion) -------------- */

  let _initialized = false;

  function safeEl(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function stripSettingsTocNumbers() {
    const nav = document.getElementById("settingsNav");
    if (!nav) return;
    const items = nav.querySelectorAll(".settings-nav-item");
    for (let i = 0; i < items.length; i++) {
      const btn = items[i];
      const next = stripLeadingTocNumber(btn.textContent);
      if (next && next !== btn.textContent.trim()) {
        btn.textContent = next;
      }
    }
  }

  function ensureSettingsRestartControl() {
    const card = document.getElementById("sec-updates");
    if (!card || document.getElementById("settingsRestartServerRow")) return;
    const row = safeEl("div", "wd-wave1-server-restart-row");
    row.id = "settingsRestartServerRow";
    row.setAttribute("data-setting-row", "server-restart");
    row.setAttribute("data-keywords", "restart server graceful reload reboot wolfeden");

    const copy = safeEl("div", "wd-wave1-server-restart-copy");
    copy.appendChild(safeEl("strong", "", "Restart WolfeDen Server"));
    copy.appendChild(safeEl("span", "", "Safely restarts the local server with a confirmation prompt and reconnects automatically."));

    const btn = safeEl("button", "btn-ghost wd-wave1-restart-btn", "Restart WolfeDen Server");
    btn.id = "settingsRestartServerBtn";
    btn.type = "button";
    btn.setAttribute("aria-label", "Restart WolfeDen Server");
    btn.addEventListener("click", function () {
      const helpers = window._wolfedenRestartHelpers;
      if (helpers && typeof helpers.handleRestartButtonClick === "function") {
        helpers.handleRestartButtonClick();
        return;
      }
      if (helpers && typeof helpers.openRestartChoiceModal === "function") {
        helpers.openRestartChoiceModal();
        return;
      }
      const legacy = document.getElementById("hdrRestartBtn");
      if (legacy) legacy.click();
    });

    row.appendChild(copy);
    row.appendChild(btn);
    card.appendChild(row);
  }

  function setupMentionPopoverAndReadonlyFooter() {
    const wrap = document.getElementById("composerWrap");
    const mentionRow = document.getElementById("mentionChipsRow");
    const replyInput = document.getElementById("replyInput");
    if (!wrap || !mentionRow) return;

    wrap.classList.add("wd-wave1-mention-collapsed");

    let bar = document.getElementById("wave1MentionBar");
    if (!bar) {
      bar = safeEl("div", "wd-wave1-mention-bar");
      bar.id = "wave1MentionBar";

      const trigger = safeEl("button", "wd-wave1-mention-trigger", "@ Mention / # Bridge");
      trigger.id = "wave1MentionTriggerBtn";
      trigger.type = "button";
      trigger.setAttribute("aria-expanded", "false");
      trigger.setAttribute("aria-controls", "mentionChipsRow");
      trigger.title = "Insert an @alpha mention or #bridge channel (or type @ / # directly)";

      const hint = safeEl("span", "wd-wave1-mention-hint", "Tip: type @ or # in the message box");

      function closeMentionTray() {
        mentionRow.classList.remove("is-open");
        trigger.setAttribute("aria-expanded", "false");
      }

      trigger.addEventListener("click", function (ev) {
        ev.stopPropagation();
        const willOpen = !mentionRow.classList.contains("is-open");
        mentionRow.classList.toggle("is-open", willOpen);
        trigger.setAttribute("aria-expanded", willOpen ? "true" : "false");
      });

      mentionRow.addEventListener("click", function (ev) {
        if (ev.target && ev.target.closest && ev.target.closest("[data-mention], [data-bridge-chip]")) {
          closeMentionTray();
        }
      });

      document.addEventListener("keydown", function (ev) {
        if (ev && ev.key === "Escape" && mentionRow.classList.contains("is-open")) {
          closeMentionTray();
          trigger.focus();
        }
      });

      document.addEventListener("click", function (ev) {
        if (!mentionRow.classList.contains("is-open")) return;
        const t = ev.target;
        if (mentionRow.contains(t) || trigger.contains(t)) return;
        closeMentionTray();
      }, true);

      bar.appendChild(trigger);
      bar.appendChild(hint);
      mentionRow.parentNode.insertBefore(bar, mentionRow);
    }

    let roFooter = document.getElementById("wave1ReadonlyFooter");
    if (!roFooter) {
      roFooter = safeEl("div", "wd-wave1-readonly-footer");
      roFooter.id = "wave1ReadonlyFooter";
      roFooter.setAttribute("role", "status");
      roFooter.setAttribute("aria-live", "polite");

      const left = safeEl("span", "wd-wave1-readonly-footer-left");
      left.appendChild(safeEl("span", "wd-wave1-readonly-dot"));
      left.appendChild(safeEl("span", "", "Read-only Antigravity IDE transcript — replies are disabled here."));

      const right = safeEl("span", "", "Open a WolfeDen thread to continue chatting.");
      right.style.color = "var(--dim)";
      right.style.fontSize = "11.5px";

      roFooter.appendChild(left);
      roFooter.appendChild(right);
      const inner = wrap.querySelector(".composer-inner") || wrap;
      inner.appendChild(roFooter);
    }

    function syncReadonlyState() {
      const hdrTitle = document.getElementById("hdrTitle");
      const activeRow = document.querySelector(".session-item.active[data-id]");
      const activeId = activeRow ? (activeRow.getAttribute("data-id") || "") : "";
      const ro = Boolean(replyInput && replyInput.disabled) && isReadOnlyIdeTranscript({
        id: activeId,
        placeholder: replyInput ? replyInput.getAttribute("placeholder") : "",
        badge: hdrTitle ? hdrTitle.textContent : "",
      });
      if (wrap.classList.contains("is-ide-readonly") !== ro) {
        wrap.classList.toggle("is-ide-readonly", ro);
      }
      if (ro) {
        if (mentionRow.classList.contains("is-open")) {
          mentionRow.classList.remove("is-open");
        }
        const trig = document.getElementById("wave1MentionTriggerBtn");
        if (trig && trig.getAttribute("aria-expanded") !== "false") {
          trig.setAttribute("aria-expanded", "false");
        }
      }
      // Hide mention trigger bar when there are no chips populated yet.
      const hasChips = Boolean(mentionRow.querySelector("[data-mention], [data-bridge-chip]"));
      const nextDisp = (!ro && hasChips) ? "flex" : "none";
      if (bar.style.display !== nextDisp) {
        bar.style.display = nextDisp;
      }
    }

    syncReadonlyState();
    if (typeof MutationObserver === "function") {
      const obs = new MutationObserver(syncReadonlyState);
      if (replyInput) {
        obs.observe(replyInput, { attributes: true, attributeFilter: ["disabled", "placeholder"] });
      }
      if (mentionRow) {
        obs.observe(mentionRow, { childList: true, subtree: false });
      }
      const hdrTitleEl = document.getElementById("hdrTitle");
      if (hdrTitleEl) {
        obs.observe(hdrTitleEl, { childList: true, characterData: true, subtree: true });
      }
    }
    document.addEventListener("click", function () {
      setTimeout(syncReadonlyState, 60);
    }, true);
  }

  function setupJanitorSafetyCopySync() {
    const section = document.getElementById("schedSectionJanitor");
    const chk = document.getElementById("janitorDryRunDefaultChk");
    const pill = document.getElementById("janitorModePill");
    if (!section || !chk) return;

    let copyEl = document.getElementById("janitorSafetyCopy");
    if (!copyEl) {
      const subEls = section.querySelectorAll(".janitor-subsection > div");
      for (let i = 0; i < subEls.length; i++) {
        if (/Scheduled ticks stay dry-run|Scheduled ticks run/i.test(subEls[i].textContent || "")) {
          copyEl = subEls[i];
          copyEl.id = "janitorSafetyCopy";
          break;
        }
      }
    }
    if (!copyEl) return;

    function syncCopy() {
      const dry = Boolean(chk.checked);
      const spec = computeJanitorSafetyCopy(dry);
      if (copyEl.innerHTML !== spec.html) copyEl.innerHTML = spec.html;
      if (pill && pill.textContent.trim() !== spec.modeLabel) {
        pill.textContent = spec.modeLabel;
      }
    }

    chk.addEventListener("change", syncCopy);
    if (typeof MutationObserver === "function" && pill) {
      new MutationObserver(function () {
        const isLivePill = /live/i.test(pill.textContent || "");
        const expectedDry = !isLivePill;
        if (chk.checked !== expectedDry && document.activeElement !== chk) {
          // Trust whichever state matches the live mode pill on server refresh.
          const spec = computeJanitorSafetyCopy(expectedDry);
          if (copyEl.innerHTML !== spec.html) copyEl.innerHTML = spec.html;
          return;
        }
        syncCopy();
      }).observe(pill, { childList: true, characterData: true, subtree: true });
    }
    syncCopy();
  }

  function setupInitiativesDefaultCollapse() {
    const bar = document.getElementById("beadsInitiativeBar");
    const btn = document.getElementById("beadsInitCollapseBtn");
    const body = document.getElementById("beadsInitCollapsibleBody");
    const sel = document.getElementById("beadsInitQuickSelect");
    if (!bar || !btn) return;
    let hasOverride = false;
    try {
      const raw = localStorage.getItem(INIT_BAR_LS_KEY);
      hasOverride = (raw === "1" || raw === "0");
    } catch (_) {
      hasOverride = false;
    }
    const isIdle = !sel || !sel.value || sel.value === "all";
    if (!hasOverride && isIdle && bar.getAttribute("data-collapsed") !== "true") {
      bar.classList.add("is-collapsed");
      bar.setAttribute("data-collapsed", "true");
      btn.setAttribute("aria-expanded", "false");
      btn.setAttribute("aria-label", "Expand initiatives bar");
      btn.setAttribute("title", "Expand initiatives bar");
      if (body) {
        body.setAttribute("aria-hidden", "true");
        if ("inert" in body) body.inert = true;
      }
    }
  }

  function normalizeStaleQuotaLabels() {
    const ids = ["dailyQuotaText", "weeklyQuotaText"];
    for (let i = 0; i < ids.length; i++) {
      const node = document.getElementById(ids[i]);
      if (!node) continue;
      const next = formatStaleQuotaText(node.textContent);
      if (next !== node.textContent) node.textContent = next;
    }
    const grid = document.getElementById("usageProviderQuotaGrid");
    if (grid) {
      const cards = grid.querySelectorAll(".pq-item");
      for (let i = 0; i < cards.length; i++) {
        const card = cards[i];
        const statusEl = card.querySelector(".pq-status");
        const isStale = statusEl && (statusEl.classList.contains("stale") || /stale/i.test(statusEl.textContent || ""));
        if (!isStale) continue;
        const vals = card.querySelectorAll(".pq-bar-row .mono");
        for (let j = 0; j < vals.length; j++) {
          const txt = String(vals[j].textContent || "").trim();
          if (/^0(?:\.0+)?%\s*used\b/i.test(txt)) {
            vals[j].textContent = "Unknown (stale)";
          }
        }
      }
    }
    // Keep Usage overage legend aligned with the active provider label when mixed.
    const savTitle = document.getElementById("savingsCardTitle");
    const ovLegend = document.getElementById("trendOverageLegend");
    if (savTitle && ovLegend) {
      const ovTxt = ovLegend.textContent || "";
      const savTxt = savTitle.textContent || "";
      if (/Gemini/i.test(ovTxt) && /Claude Cloud API Savings/i.test(savTxt)) {
        savTitle.innerHTML = "<strong>Gemini Cloud API Savings</strong> (packrun OpenRouter + Local vs. Google Gemini API)";
      } else if (/Codex|GPT/i.test(ovTxt) && /Claude Cloud API Savings/i.test(savTxt)) {
        savTitle.innerHTML = "<strong>Codex Cloud API Savings</strong> (packrun OpenRouter + Local vs. OpenAI API)";
      }
    }
  }

  function scrubTruncatedAndBrokenImages(root) {
    const scope = root || document;
    if (!scope || !scope.querySelectorAll) return;

    // 1. Replace raw `<truncated N bytes>` markers in prose nodes with calm disclosures.
    const mdNodes = scope.querySelectorAll(".md, .msg-body, .inbox-md-stage");
    for (let i = 0; i < mdNodes.length; i++) {
      const node = mdNodes[i];
      if (!node || !node.innerHTML) continue;
      const html = node.innerHTML;
      if (html.indexOf("&lt;truncated ") !== -1 || html.indexOf("<truncated ") !== -1) {
        const next = html
          .replace(/&lt;truncated\s+(\d+)\s+bytes?&gt;/gi, function (_, n) { return buildTruncatedDisclosureHtml(n); })
          .replace(TRUNCATED_MARKER_RE, function (_, n) { return buildTruncatedDisclosureHtml(n); });
        if (next !== html) node.innerHTML = next;
      }
      // 2. Replace unresolvable raw markdown `![alt](assets/...)` leaks cleanly.
      const curHtml = node.innerHTML;
      if (curHtml.indexOf("![") !== -1) {
        const fixed = curHtml.replace(RAW_MD_IMG_RE, function (_, alt, rel) {
          return '<span class="wd-broken-img-fallback">' +
            String(formatBrokenImageFallback(alt, rel)).replace(/</g, "&lt;").replace(/>/g, "&gt;") +
            "</span>";
        });
        if (fixed !== curHtml) node.innerHTML = fixed;
      }
    }

    // 3. Attach graceful fallback on broken Inbox/chat relative <img> elements.
    const imgs = scope.querySelectorAll(".inbox-md-stage img, .inbox-viewer-img");
    for (let i = 0; i < imgs.length; i++) {
      const img = imgs[i];
      if (img.dataset.wdWave1ImgGuarded) continue;
      img.dataset.wdWave1ImgGuarded = "1";
      img.addEventListener("error", function () {
        if (img.dataset.wdWave1ImgReplaced) return;
        img.dataset.wdWave1ImgReplaced = "1";
        const fb = safeEl("span", "wd-broken-img-fallback", formatBrokenImageFallback(img.getAttribute("alt"), img.getAttribute("src")));
        if (img.parentNode) img.parentNode.replaceChild(fb, img);
      });
    }
  }

  function setupDynamicObservers() {
    if (typeof MutationObserver !== "function") return;
    let rafPending = false;
    function schedulePass() {
      if (rafPending) return;
      rafPending = true;
      const run = function () {
        rafPending = false;
        normalizeStaleQuotaLabels();
        const threadInner = document.getElementById("threadInner");
        const inboxStage = document.getElementById("inboxViewerStage");
        if (threadInner) scrubTruncatedAndBrokenImages(threadInner);
        if (inboxStage) scrubTruncatedAndBrokenImages(inboxStage);
      };
      if (typeof requestAnimationFrame === "function") requestAnimationFrame(run);
      else setTimeout(run, 16);
    }

    const targets = [
      document.getElementById("usageView"),
      document.getElementById("threadInner"),
      document.getElementById("inboxViewerStage"),
    ].filter(Boolean);
    const obs = new MutationObserver(schedulePass);
    for (let i = 0; i < targets.length; i++) {
      obs.observe(targets[i], { childList: true, subtree: true });
    }
  }

  function init() {
    if (_initialized) return;
    if (typeof document === "undefined" || !document) return;
    _initialized = true;
    stripSettingsTocNumbers();
    ensureSettingsRestartControl();
    setupMentionPopoverAndReadonlyFooter();
    setupJanitorSafetyCopySync();
    setupInitiativesDefaultCollapse();
    normalizeStaleQuotaLabels();
    scrubTruncatedAndBrokenImages(document);
    setupDynamicObservers();
  }

  if (typeof document !== "undefined" && document) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }

  return {
    INIT_BAR_LS_KEY: INIT_BAR_LS_KEY,
    stripLeadingTocNumber: stripLeadingTocNumber,
    computeJanitorSafetyCopy: computeJanitorSafetyCopy,
    formatStaleQuotaText: formatStaleQuotaText,
    humanizeTechnicalError: humanizeTechnicalError,
    isReadOnlyIdeTranscript: isReadOnlyIdeTranscript,
    computeUpwardPopoverPosition: computeUpwardPopoverPosition,
    buildTruncatedDisclosureHtml: buildTruncatedDisclosureHtml,
    formatBrokenImageFallback: formatBrokenImageFallback,
    init: init,
  };
});
