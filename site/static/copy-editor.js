/* WolfePack Founder Mode copy editor (wp-643.40; Markdown drawer wp-643.41).
 *
 * Lazily loaded ONLY when the founder activates editing (?edit=1, the session
 * flag, Ctrl/Cmd+Shift+E, or window.__wolfepackEnableCopyEditor()). Normal
 * visitors never fetch this file, see no login UI, set no cookies, and the
 * site CSP stays strict (script-src 'self'; connect-src 'self').
 *
 * Styling is applied through the CSSOM (el.style.setProperty) and site CSS
 * variables, so no <style> block or inline style attribute is ever inserted
 * (style-src 'self' stays intact) and dark/light themes are honored live.
 * All network calls are same-origin fetches with credentials omitted.
 */
(function () {
  "use strict";

  if (window.__wolfepackCopyEditorLoaded) return;
  window.__wolfepackCopyEditorLoaded = true;

  var TOKEN_KEY = "wolfepack-editor-token";
  var ACCENT_KEY = "wolfepack-founder-accent";
  var FOUNDER_ACCENTS = [
    { id: "emerald", label: "Emerald (live default)", swatch: "#34d399", lightSwatch: "#0e7a52" },
    { id: "copper", label: "Copper preview", swatch: "#e8863e", lightSwatch: "#bf4f12" },
    { id: "cobalt", label: "Cobalt preview", swatch: "#5ba8ff", lightSwatch: "#1b5fd1" },
    { id: "violet", label: "Violet preview", swatch: "#b185ff", lightSwatch: "#6b38d4" }
  ];
  var STATUS_URL = "/api/admin/copy-edit/status";
  var PUBLISH_URL = "/api/admin/copy-edit";
  var MD_URL = "/api/admin/copy-edit/markdown";
  var Z_PILL = 2147483000;
  var Z_MODAL = 2147483600;
  var Z_TOAST = 2147483640;
  var MD_MAX_DIFF_LINES = 5000;

  var state = {
    enabled: false,
    localEdit: false,
    unlocked: false,
    token: "",
    publishMode: "pr",
    note: "",
    blocks: [],
    editing: null,
    pill: null,
    countEl: null,
    revertAllBtn: null,
    reviewBtn: null,
    modeRow: null,
    prBtn: null,
    mainBtn: null,
    publishBtn: null,
    lockBtn: null,
    tokenRow: null,
    tokenInput: null,
    tokenError: null,
    accentBtns: [],
    accentTag: null,
    modal: null,
    toast: null,
    toastTimer: 0,
    // Phase 3 Markdown quick-edit drawer (wp-643.41)
    md: null,
    mdBtn: null,
    mdKey: "",
    mdFile: "",
    mdPendingOpen: false,
    mdLoading: false
  };

  /* ------------------------------------------------------------------ */
  /* Tiny DOM + CSSOM helpers (no <style> elements: CSP style-src 'self') */
  /* ------------------------------------------------------------------ */

  function css(el, props) {
    for (var k in props) {
      if (Object.prototype.hasOwnProperty.call(props, k)) {
        var prop = k.indexOf("-") === -1
          ? k.replace(/[A-Z]/g, function (m) { return "-" + m.toLowerCase(); })
          : k;
        el.style.setProperty(prop, props[k]);
      }
    }
    return el;
  }

  function make(tag, text) {
    var el = document.createElement(tag);
    if (text != null) el.textContent = text;
    return el;
  }

  function button(label, onClick) {
    var b = make("button", label);
    b.type = "button";
    css(b, {
      font: "inherit",
      fontSize: "13px",
      lineHeight: "1.4",
      padding: "6px 12px",
      minHeight: "32px",
      borderRadius: "8px",
      border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
      background: "var(--surface, #191613)",
      color: "var(--text, #f4eee5)",
      cursor: "pointer"
    });
    b.addEventListener("mouseenter", function () {
      b.style.background = "var(--surface-hover, rgba(245, 239, 230, 0.06))";
    });
    b.addEventListener("mouseleave", function () {
      b.style.background = "var(--surface, #191613)";
    });
    b.addEventListener("click", onClick);
    return b;
  }

  function accentButton(label, onClick) {
    var b = button(label, onClick);
    css(b, {
      background: "var(--accent, #34d399)",
      color: "var(--accent-ink, #061b14)",
      border: "1px solid var(--accent, #34d399)",
      fontWeight: "600"
    });
    b.addEventListener("mouseenter", function () {
      b.style.background = "var(--accent-strong, #5ee3b3)";
    });
    b.addEventListener("mouseleave", function () {
      b.style.background = "var(--accent, #34d399)";
    });
    return b;
  }

  /* ------------------------------------------------------------------ */
  /* Founder Mode 4-accent preview switcher (wp-643.47)                 */
  /* ------------------------------------------------------------------ */

  function activeFounderAccent() {
    var attr = document.documentElement.getAttribute("data-accent");
    if (attr === "copper" || attr === "cobalt" || attr === "violet") return attr;
    return "emerald";
  }

  function updateAccentButtons() {
    var active = activeFounderAccent();
    var isLight = document.documentElement.getAttribute("data-theme") === "light";
    state.accentBtns.forEach(function (entry) {
      var selected = entry.id === active;
      var color = isLight ? entry.lightSwatch : entry.swatch;
      entry.btn.setAttribute("aria-pressed", selected ? "true" : "false");
      css(entry.btn, {
        background: color,
        opacity: selected ? "1" : "0.72",
        transform: selected ? "scale(1.08)" : "scale(1)",
        boxShadow: selected
          ? "0 0 0 2px var(--bg-elevated, #12100e), 0 0 0 3.5px " + color
          : "none"
      });
    });
    if (state.accentTag) {
      state.accentTag.textContent = active === "emerald" ? "live" : active;
      state.accentTag.title = active === "emerald"
        ? "Emerald is the live default accent for all visitors"
        : "Local preview only (" + active + "); regular visitors still see Emerald";
    }
  }

  function setFounderAccent(id) {
    if (id === "copper" || id === "cobalt" || id === "violet") {
      document.documentElement.setAttribute("data-accent", id);
      try {
        window.localStorage.setItem(ACCENT_KEY, id);
      } catch (_err) {
        /* ignore storage errors */
      }
    } else {
      document.documentElement.removeAttribute("data-accent");
      try {
        window.localStorage.removeItem(ACCENT_KEY);
      } catch (_err) {
        /* ignore storage errors */
      }
    }
    updateAccentButtons();
  }

  function buildAccentSwitcher() {
    var group = make("div");
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", "Founder accent preview (Emerald is live default)");
    css(group, {
      display: "inline-flex",
      alignItems: "center",
      gap: "6px",
      padding: "3px 8px",
      borderRadius: "999px",
      border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
      background: "var(--surface, #191613)"
    });

    state.accentBtns = [];
    FOUNDER_ACCENTS.forEach(function (item) {
      var b = make("button");
      b.type = "button";
      b.setAttribute("data-accent-choice", item.id);
      b.setAttribute("aria-label", item.label);
      b.title = item.label;
      css(b, {
        width: "18px",
        height: "18px",
        minWidth: "18px",
        minHeight: "18px",
        padding: "0",
        margin: "0",
        borderRadius: "999px",
        border: "1px solid rgba(255, 255, 255, 0.22)",
        background: item.swatch,
        cursor: "pointer",
        flexShrink: "0",
        transition: "transform 120ms ease, opacity 120ms ease, box-shadow 120ms ease"
      });
      b.addEventListener("click", function () {
        setFounderAccent(item.id);
      });
      group.appendChild(b);
      state.accentBtns.push({
        id: item.id,
        btn: b,
        swatch: item.swatch,
        lightSwatch: item.lightSwatch
      });
    });

    var tag = make("span", "live");
    css(tag, {
      fontSize: "11px",
      fontWeight: "600",
      letterSpacing: "0.04em",
      textTransform: "uppercase",
      color: "var(--text-soft, #cdc4b7)",
      paddingLeft: "2px",
      whiteSpace: "nowrap"
    });
    group.appendChild(tag);
    state.accentTag = tag;

    updateAccentButtons();
    if (typeof MutationObserver === "function") {
      try {
        var obs = new MutationObserver(function () {
          updateAccentButtons();
        });
        obs.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ["data-theme", "data-accent"]
        });
      } catch (_err) {
        /* ignore observer errors */
      }
    }
    return group;
  }

  /* ------------------------------------------------------------------ */
  /* Copy blocks: hover/edit/dirty painting, per-block revert chips       */
  /* ------------------------------------------------------------------ */

  function serializeInline(el) {
    var clone = el.cloneNode(true);
    var terms = clone.querySelectorAll("button.term[data-term], button[data-term]");
    Array.prototype.forEach.call(terms, function (btn) {
      var label = btn.textContent || "";
      if (btn.parentNode) {
        btn.parentNode.replaceChild(document.createTextNode("{{term:" + label + "}}"), btn);
      }
    });
    return clone.innerHTML;
  }

  function blockValue(b) {
    if (b.mode === "inline") return serializeInline(b.el);
    return typeof b.el.innerText === "string" ? b.el.innerText : b.el.textContent;
  }

  function isDirty(b) {
    return blockValue(b) !== b.original;
  }

  function restoreBlock(b) {
    // text-mode originals are rendered text: assign via textContent so stray
    // "<" characters can never be re-parsed as markup inside the editor.
    if (b.mode === "inline") {
      b.el.innerHTML = b.originalHtml;
    } else {
      b.el.textContent = b.original;
    }
  }

  function paintBlock(b) {
    var el = b.el;
    var outline = "none";
    var background = "";
    if (b === state.editing) {
      outline = "2px solid var(--accent, #34d399)";
    } else if (isDirty(b)) {
      outline = "1px dashed var(--accent-strong, var(--accent, #34d399))";
      background = "var(--accent-soft, rgba(52, 211, 153, 0.09))";
    } else if (b.hover) {
      outline = "1px dashed var(--accent, #34d399)";
    }
    css(el, {
      outline: outline,
      "outline-offset": "2px",
      background: background || "",
      cursor: b === state.editing ? "text" : "pointer"
    });
    if (!b.chip && isDirty(b)) {
      attachChip(b);
    } else if (b.chip && !isDirty(b)) {
      detachChip(b);
    }
  }

  function attachChip(b) {
    var el = b.el;
    if (getComputedStyle(el).position === "static") {
      el.style.position = "relative";
    }
    var chip = make("button", "↩ revert");
    chip.type = "button";
    chip.title = "Revert this block";
    css(chip, {
      position: "absolute",
      top: "-12px",
      right: "4px",
      zIndex: String(Z_PILL),
      font: "inherit",
      fontSize: "11px",
      lineHeight: "1",
      padding: "3px 7px",
      borderRadius: "999px",
      border: "1px solid var(--accent, #34d399)",
      background: "var(--bg-elevated, #12100e)",
      color: "var(--text, #f4eee5)",
      cursor: "pointer"
    });
    chip.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      revertBlock(b);
    });
    el.parentNode.insertBefore(chip, el.nextSibling);
    b.chip = chip;
  }

  function detachChip(b) {
    if (b.chip && b.chip.parentNode) b.chip.parentNode.removeChild(b.chip);
    b.chip = null;
  }

  function revertBlock(b) {
    commitEditing();
    restoreBlock(b);
    paintBlock(b);
    updatePill();
  }

  function revertAll() {
    commitEditing();
    state.blocks.forEach(function (b) {
      if (isDirty(b)) {
        restoreBlock(b);
      }
      paintBlock(b);
    });
    updatePill();
  }

  /* ------------------------------------------------------------------ */
  /* Inline editing (contenteditable)                                     */
  /* ------------------------------------------------------------------ */

  function caretToEnd(el) {
    try {
      var range = document.createRange();
      range.selectNodeContents(el);
      range.collapse(false);
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    } catch (_err) { /* focus still works without caret placement */ }
  }

  function startEditing(b) {
    if (state.editing === b) return;
    commitEditing();
    b.editing = true;
    state.editing = b;
    b.el.setAttribute("contenteditable", "true");
    b.el.focus();
    caretToEnd(b.el);
    paintBlock(b);
  }

  function commitEditing() {
    var b = state.editing;
    if (!b) return;
    state.editing = null;
    b.el.removeAttribute("contenteditable");
    paintBlock(b);
    updatePill();
  }

  function cancelEditing() {
    var b = state.editing;
    if (!b) return;
    state.editing = null;
    b.el.removeAttribute("contenteditable");
    restoreBlock(b);
    paintBlock(b);
    updatePill();
  }

  function wireBlock(b) {
    var el = b.el;
    el.addEventListener("mouseenter", function () {
      b.hover = true;
      if (!b.editing) paintBlock(b);
    });
    el.addEventListener("mouseleave", function () {
      b.hover = false;
      if (!b.editing) paintBlock(b);
    });
    el.addEventListener("click", function (ev) {
      // Never navigate a link inside an edited block; start/continue editing.
      if (b.editing && ev.target && ev.target.closest && ev.target.closest("a")) {
        ev.preventDefault();
        return;
      }
      if (!b.editing) {
        ev.preventDefault();
        startEditing(b);
      }
    });
    el.addEventListener("keydown", function (ev) {
      if (!b.editing) return;
      if (ev.key === "Escape") {
        ev.preventDefault();
        cancelEditing();
      } else if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) {
        ev.preventDefault();
        commitEditing();
      }
    });
    el.addEventListener("blur", function () {
      if (b.editing) commitEditing();
    });
    el.addEventListener("paste", function (ev) {
      // Plain-text paste only: keeps stored copy clean; the server re-sanitizes.
      if (!b.editing || !ev.clipboardData) return;
      ev.preventDefault();
      var text = ev.clipboardData.getData("text/plain") || "";
      try { document.execCommand("insertText", false, text); } catch (_err) { /* ignore */ }
    });
  }

  /* ------------------------------------------------------------------ */
  /* Floating pill (bottom-center, iOS safe-area aware)                   */
  /* ------------------------------------------------------------------ */

  function dirtyBlocks() {
    return state.blocks.filter(function (b) { return isDirty(b); });
  }

  function updatePill() {
    var dirty = dirtyBlocks().length;
    if (state.countEl) {
      state.countEl.textContent = dirty === 0 ? "no edits" : dirty + " edited";
      css(state.countEl, {
        color: dirty === 0
          ? "var(--text-soft, #cdc4b7)"
          : "var(--accent, #34d399)",
        fontWeight: "600"
      });
    }
    if (state.revertAllBtn) state.revertAllBtn.disabled = dirty === 0;
    if (state.reviewBtn) state.reviewBtn.disabled = dirty === 0;
    if (state.publishBtn) {
      css(state.publishBtn, { opacity: dirty === 0 ? "0.55" : "1" });
    }
  }

  function setPublishMode(mode) {
    state.publishMode = mode === "main" ? "main" : "pr";
    if (state.prBtn) {
      css(state.prBtn, state.publishMode === "pr"
        ? { background: "var(--accent, #34d399)", color: "var(--accent-ink, #061b14)", fontWeight: "600" }
        : { background: "var(--surface, #191613)", color: "var(--text-soft, #cdc4b7)", fontWeight: "400" });
    }
    if (state.mainBtn) {
      css(state.mainBtn, state.publishMode === "main"
        ? { background: "var(--accent, #34d399)", color: "var(--accent-ink, #061b14)", fontWeight: "600" }
        : { background: "var(--surface, #191613)", color: "var(--text-soft, #cdc4b7)", fontWeight: "400" });
    }
  }

  function buildPill() {
    var pill = make("div");
    css(pill, {
      position: "fixed",
      left: "50%",
      bottom: "0",
      transform: "translateX(-50%)",
      zIndex: String(Z_PILL),
      display: "flex",
      flexWrap: "wrap",
      alignItems: "center",
      justifyContent: "center",
      gap: "8px",
      maxWidth: "calc(100vw - 16px)",
      padding: "8px 12px",
      paddingBottom: "calc(8px + env(safe-area-inset-bottom, 0px))",
      background: "var(--bg-elevated, #12100e)",
      border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
      borderBottom: "none",
      borderRadius: "14px 14px 0 0",
      boxShadow: "0 -4px 24px rgba(0, 0, 0, 0.35)",
      font: "inherit",
      fontSize: "13px",
      color: "var(--text, #f4eee5)"
    });

    var badge = make("span", "✎ Founder Mode");
    css(badge, {
      fontWeight: "700",
      color: "var(--accent, #34d399)",
      padding: "2px 6px",
      whiteSpace: "nowrap"
    });
    pill.appendChild(badge);
    pill.appendChild(buildAccentSwitcher());

    // Phase 3 (wp-643.41): Markdown quick-edit entry for pages stamped with
    // data-md-source; present even when the page has no [data-copy-key] blocks.
    if (state.mdKey) {
      var mdBtn = button("Edit Markdown", openMdDrawer);
      pill.appendChild(mdBtn);
      state.mdBtn = mdBtn;
    }

    if (state.blocks.length) {
      var count = make("span", "no edits");
      css(count, { color: "var(--text-soft, #cdc4b7)", whiteSpace: "nowrap" });
      pill.appendChild(count);
      state.countEl = count;

      var revertAllBtn = button("Revert All", revertAll);
      pill.appendChild(revertAllBtn);
      state.revertAllBtn = revertAllBtn;

      var review = button("Review Diff", openModal);
      pill.appendChild(review);
      state.reviewBtn = review;

      var modeRow = make("div");
      css(modeRow, { display: "flex", gap: "4px", alignItems: "center" });
      var prBtn = button("Open PR", function () { setPublishMode("pr"); });
      var mainBtn = button("Commit to main", function () { setPublishMode("main"); });
      modeRow.appendChild(prBtn);
      modeRow.appendChild(mainBtn);
      pill.appendChild(modeRow);
      state.modeRow = modeRow;
      state.prBtn = prBtn;
      state.mainBtn = mainBtn;

      var publishBtn = accentButton("Publish", publish);
      pill.appendChild(publishBtn);
      state.publishBtn = publishBtn;
    }

    var lock = button("Unlock", toggleLock);
    pill.appendChild(lock);
    state.lockBtn = lock;

    // Token row (hidden until Unlock is pressed on a token-gated server).
    var tokenRow = make("div");
    css(tokenRow, {
      display: "none",
      flexBasis: "100%",
      alignItems: "center",
      justifyContent: "center",
      gap: "6px",
      flexWrap: "wrap"
    });
    var tokenInput = document.createElement("input");
    tokenInput.type = "password";
    tokenInput.placeholder = "SITE_EDITOR_TOKEN";
    tokenInput.setAttribute("autocomplete", "off");
    css(tokenInput, {
      font: "inherit",
      fontSize: "13px",
      padding: "6px 10px",
      minHeight: "32px",
      borderRadius: "8px",
      border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
      background: "var(--surface-inset, #100e0c)",
      color: "var(--text, #f4eee5)",
      minWidth: "220px"
    });
    tokenInput.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") { ev.preventDefault(); confirmUnlock(); }
    });
    var unlockConfirm = button("Unlock", confirmUnlock);
    var tokenCancel = button("Cancel", hideTokenRow);
    tokenRow.appendChild(tokenInput);
    tokenRow.appendChild(unlockConfirm);
    tokenRow.appendChild(tokenCancel);
    var tokenError = make("span", "");
    css(tokenError, { color: "#e05c4b", fontSize: "12px", display: "none" });
    tokenRow.appendChild(tokenError);
    pill.appendChild(tokenRow);
    state.tokenRow = tokenRow;
    state.tokenInput = tokenInput;
    state.tokenError = tokenError;

    document.body.appendChild(pill);
    state.pill = pill;
    setPublishMode("pr");
  }

  function showTokenRow() {
    state.tokenError.style.display = "none";
    state.tokenRow.style.display = "flex";
    state.tokenInput.value = "";
    state.tokenInput.focus();
  }

  function hideTokenRow() {
    state.tokenRow.style.display = "none";
    state.tokenError.style.display = "none";
  }

  function updateLockButton() {
    if (!state.lockBtn) return;
    if (state.localEdit) {
      state.lockBtn.parentNode.removeChild(state.lockBtn);
      state.lockBtn = null;
      return;
    }
    state.lockBtn.textContent = state.unlocked ? "Lock (Sign Out)" : "Unlock";
  }

  function toggleLock() {
    if (state.unlocked) {
      lockSession();
    } else {
      showTokenRow();
    }
  }

  function lockSession() {
    state.unlocked = false;
    state.token = "";
    try { window.localStorage.removeItem(TOKEN_KEY); } catch (_err) { /* ignore */ }
    // The drawer holds server content + sha fetched with the old token.
    if (state.md) destroyMdDrawer();
    hideTokenRow();
    updateLockButton();
    toast("Copy editor locked.", "info");
  }

  function confirmUnlock() {
    var token = (state.tokenInput.value || "").trim();
    if (!token) {
      state.tokenError.textContent = "Enter the editor token.";
      state.tokenError.style.display = "inline";
      return;
    }
    fetch(STATUS_URL, {
      method: "GET",
      credentials: "omit",
      headers: { Authorization: "Bearer " + token }
    }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (body) {
        return { status: resp.status, body: body };
      });
    }).then(function (res) {
      if (res.status === 200 && res.body && res.body.authenticated) {
        state.unlocked = true;
        state.token = token;
        try { window.localStorage.setItem(TOKEN_KEY, token); } catch (_err) { /* ignore */ }
        hideTokenRow();
        updateLockButton();
        toast("Unlocked. Edits publish as " + (state.publishMode === "pr" ? "a pull request" : "a direct main commit") + ".", "info");
        if (state.mdPendingOpen) {
          state.mdPendingOpen = false;
          openMdDrawer();
        }
      } else {
        state.mdPendingOpen = false;
        state.tokenError.textContent = "Invalid token (HTTP " + res.status + ").";
        state.tokenError.style.display = "inline";
      }
    }).catch(function () {
      state.mdPendingOpen = false;
      state.tokenError.textContent = "Network error — could not reach the server.";
      state.tokenError.style.display = "inline";
    });
  }

  /* ------------------------------------------------------------------ */
  /* Review Diff modal                                                    */
  /* ------------------------------------------------------------------ */

  function closeToast() {
    if (state.toast && state.toast.parentNode) {
      state.toast.parentNode.removeChild(state.toast);
    }
    state.toast = null;
    if (state.toastTimer) {
      window.clearTimeout(state.toastTimer);
      state.toastTimer = 0;
    }
  }

  function toast(message, link) {
    closeToast();
    var box = make("div");
    css(box, {
      position: "fixed",
      top: "calc(12px + env(safe-area-inset-top, 0px))",
      left: "50%",
      transform: "translateX(-50%)",
      zIndex: String(Z_TOAST),
      display: "flex",
      alignItems: "center",
      gap: "10px",
      maxWidth: "calc(100vw - 24px)",
      padding: "10px 14px",
      borderRadius: "10px",
      background: "var(--bg-elevated, #12100e)",
      border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
      boxShadow: "0 6px 24px rgba(0, 0, 0, 0.4)",
      font: "inherit",
      fontSize: "13px",
      color: "var(--text, #f4eee5)"
    });
    var msg = make("span", message);
    css(msg, { flexShrink: "1", wordBreak: "break-word" });
    box.appendChild(msg);
    if (link && link.href) {
      var a = make("a", link.label);
      a.href = link.href;
      if (link.reload) {
        a.addEventListener("click", function (ev) {
          ev.preventDefault();
          window.location.reload();
        });
      } else {
        a.target = "_blank";
        a.rel = "noopener noreferrer";
      }
      css(a, {
        color: "var(--accent, #34d399)",
        fontWeight: "600",
        whiteSpace: "nowrap",
        cursor: "pointer"
      });
      box.appendChild(a);
    }
    var close = make("button", "×");
    close.type = "button";
    close.setAttribute("aria-label", "Dismiss");
    css(close, {
      font: "inherit",
      fontSize: "15px",
      lineHeight: "1",
      padding: "2px 6px",
      background: "transparent",
      border: "none",
      color: "var(--text-soft, #cdc4b7)",
      cursor: "pointer"
    });
    close.addEventListener("click", closeToast);
    box.appendChild(close);
    document.body.appendChild(box);
    state.toast = box;
    state.toastTimer = window.setTimeout(closeToast, 15000);
  }

  function closeModal() {
    if (state.modal && state.modal.parentNode) {
      state.modal.parentNode.removeChild(state.modal);
    }
    state.modal = null;
    document.removeEventListener("keydown", modalKeydown);
  }

  function modalKeydown(ev) {
    if (ev.key === "Escape") {
      ev.preventDefault();
      closeModal();
    }
  }

  function diffBox(label, text) {
    var wrap = make("div");
    css(wrap, { flex: "1 1 240px", minWidth: "0" });
    var head = make("div", label);
    css(head, {
      fontSize: "11px",
      fontWeight: "700",
      textTransform: "uppercase",
      letterSpacing: "0.06em",
      color: "var(--text-soft, #cdc4b7)",
      marginBottom: "4px"
    });
    wrap.appendChild(head);
    var body = make("div", text);
    css(body, {
      padding: "8px 10px",
      borderRadius: "8px",
      border: "1px solid var(--border, rgba(245, 239, 230, 0.10))",
      background: "var(--surface-inset, #100e0c)",
      fontSize: "12px",
      lineHeight: "1.5",
      whiteSpace: "pre-wrap",
      wordBreak: "break-word",
      maxHeight: "160px",
      overflowY: "auto",
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    });
    wrap.appendChild(body);
    return wrap;
  }

  function openModal() {
    commitEditing();
    var dirty = dirtyBlocks();
    if (!dirty.length) {
      toast("No changes to review yet — click any copy block to edit it.", null);
      return;
    }
    closeModal();

    var overlay = make("div");
    css(overlay, {
      position: "fixed",
      top: "0",
      left: "0",
      right: "0",
      bottom: "0",
      zIndex: String(Z_MODAL),
      background: "rgba(0, 0, 0, 0.55)",
      display: "flex",
      alignItems: "center",
      justifyContent: "center",
      padding: "16px"
    });
    var panel = make("div");
    css(panel, {
      background: "var(--surface, #191613)",
      color: "var(--text, #f4eee5)",
      border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
      borderRadius: "12px",
      maxWidth: "760px",
      width: "100%",
      maxHeight: "82vh",
      overflowY: "auto",
      padding: "16px",
      font: "inherit",
      fontSize: "13px"
    });
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-label", "Review copy changes");

    var headRow = make("div");
    css(headRow, { display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: "10px" });
    var title = make("strong", "Review copy changes (" + dirty.length + ")");
    css(title, { fontSize: "15px" });
    var closeBtn = make("button", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "Close");
    css(closeBtn, {
      font: "inherit", fontSize: "18px", lineHeight: "1", padding: "2px 8px",
      background: "transparent", border: "none",
      color: "var(--text-soft, #cdc4b7)", cursor: "pointer"
    });
    closeBtn.addEventListener("click", closeModal);
    headRow.appendChild(title);
    headRow.appendChild(closeBtn);
    panel.appendChild(headRow);

    dirty.forEach(function (b) {
      var card = make("div");
      css(card, {
        border: "1px solid var(--border, rgba(245, 239, 230, 0.10))",
        borderRadius: "10px",
        padding: "10px",
        marginBottom: "10px"
      });
      var keyRow = make("div");
      css(keyRow, { display: "flex", gap: "8px", alignItems: "center", marginBottom: "8px", flexWrap: "wrap" });
      var keyLabel = make("code", b.key);
      css(keyLabel, {
        fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
        fontSize: "12px",
        color: "var(--accent, #34d399)",
        fontWeight: "700"
      });
      var modeBadge = make("span", b.mode);
      css(modeBadge, {
        fontSize: "10px",
        textTransform: "uppercase",
        letterSpacing: "0.06em",
        padding: "2px 6px",
        borderRadius: "999px",
        border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
        color: "var(--text-soft, #cdc4b7)"
      });
      keyRow.appendChild(keyLabel);
      keyRow.appendChild(modeBadge);
      card.appendChild(keyRow);

      var pair = make("div");
      css(pair, { display: "flex", gap: "8px", flexWrap: "wrap" });
      pair.appendChild(diffBox("Before", b.original));
      pair.appendChild(diffBox("After", blockValue(b)));
      card.appendChild(pair);
      panel.appendChild(card);
    });

    var noteLabel = make("label", "Commit note (optional)");
    css(noteLabel, { display: "block", fontSize: "12px", color: "var(--text-soft, #cdc4b7)", margin: "4px 0 6px" });
    panel.appendChild(noteLabel);
    var noteInput = document.createElement("input");
    noteInput.type = "text";
    noteInput.value = state.note;
    noteInput.placeholder = "e.g. Sharpen the hero deck";
    css(noteInput, {
      font: "inherit",
      fontSize: "13px",
      width: "100%",
      padding: "8px 10px",
      borderRadius: "8px",
      border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
      background: "var(--surface-inset, #100e0c)",
      color: "var(--text, #f4eee5)",
      boxSizing: "border-box"
    });
    noteInput.addEventListener("input", function () { state.note = noteInput.value; });
    panel.appendChild(noteInput);

    var footer = make("div");
    css(footer, { display: "flex", gap: "8px", justifyContent: "flex-end", marginTop: "12px" });
    var cancelBtn = button("Close", closeModal);
    var publishBtn = accentButton("Publish", function () {
      closeModal();
      publish();
    });
    footer.appendChild(cancelBtn);
    footer.appendChild(publishBtn);
    panel.appendChild(footer);

    overlay.appendChild(panel);
    overlay.addEventListener("click", function (ev) {
      if (ev.target === overlay) closeModal();
    });
    document.body.appendChild(overlay);
    state.modal = overlay;
    document.addEventListener("keydown", modalKeydown);
    noteInput.focus();
  }

  /* ------------------------------------------------------------------ */
  /* Markdown quick-edit drawer (wp-643.41)                              */
  /*                                                                     */
  /* Right-hand slide-over for pages stamped [data-md-source]: fetches   */
  /* the allow-listed .md source, edits it in a monospace textarea with  */
  /* live line/char counts, shows a line-by-line diff, and publishes via */
  /* a GitHub PR / main commit or the loopback --local-edit writer.      */
  /* CSSOM-only styling (no <style> elements, no style= attributes) and  */
  /* textContent/DOM APIs only (no HTML-injection sinks): style-src 'self' */
  /* stays strict and the drawer cannot inject markup.                   */
  /* ------------------------------------------------------------------ */

  function mdHeaders(withBody) {
    var headers = { "X-Wolfepack-Copy-Edit": "1" };
    if (withBody) headers["Content-Type"] = "application/json";
    if (state.token && !state.localEdit) {
      headers.Authorization = "Bearer " + state.token;
    }
    return headers;
  }

  function mdToggleStyles(active) {
    return active
      ? { background: "var(--accent, #34d399)", color: "var(--accent-ink, #061b14)", fontWeight: "600" }
      : { background: "var(--surface, #191613)", color: "var(--text-soft, #cdc4b7)", fontWeight: "400" };
  }

  function openMdDrawer() {
    if (!state.enabled || !state.mdKey) return;
    if (!state.unlocked && !state.localEdit) {
      state.mdPendingOpen = true;
      showTokenRow();
      toast("Unlock with your editor token first.", null);
      return;
    }
    if (state.md) {
      showMdDrawer();
      return;
    }
    if (state.mdLoading) return;
    state.mdLoading = true;
    fetch(MD_URL + "?key=" + encodeURIComponent(state.mdKey), {
      method: "GET",
      credentials: "omit",
      headers: mdHeaders(false)
    }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (body) {
        return { status: resp.status, body: body };
      });
    }).then(function (res) {
      state.mdLoading = false;
      var data = res.body || {};
      if (res.status === 200 && data.ok) {
        state.md = {
          key: data.key || state.mdKey,
          file: data.file || state.mdFile,
          kind: data.kind || "",
          route: data.route || "",
          title: data.title || "",
          original: typeof data.content === "string" ? data.content : "",
          sha: data.sha || "",
          mode: "pr",
          view: "edit",
          note: "",
          shown: false,
          scrim: null,
          panel: null,
          textarea: null,
          diffView: null,
          editBtn: null,
          diffBtn: null,
          dirtyEl: null,
          countEl: null,
          modeRow: null,
          prBtn: null,
          mainBtn: null,
          publishBtn: null
        };
        buildMdDrawer();
        showMdDrawer();
        return;
      }
      if (res.status === 401) {
        state.unlocked = false;
        state.token = "";
        try { window.localStorage.removeItem(TOKEN_KEY); } catch (_err) { /* ignore */ }
        updateLockButton();
        toast(data.message || "Token rejected. Unlock again to retry.", null);
        return;
      }
      if (res.status === 429) {
        toast("Too many attempts — wait a minute, then retry.", null);
        return;
      }
      toast(data.message || ("Could not load the Markdown source (HTTP " + res.status + ")."), null);
    }).catch(function () {
      state.mdLoading = false;
      toast("Network error — could not reach the server.", null);
    });
  }

  function buildMdDrawer() {
    var md = state.md;
    if (!md) return;

    var scrim = make("div");
    css(scrim, {
      position: "fixed",
      top: "0",
      left: "0",
      right: "0",
      bottom: "0",
      zIndex: String(Z_MODAL),
      background: "rgba(0, 0, 0, 0.45)",
      opacity: "0",
      transition: "opacity 180ms ease",
      display: "none"
    });
    scrim.addEventListener("click", hideMdDrawer);

    var panel = make("div");
    css(panel, {
      position: "fixed",
      top: "0",
      right: "0",
      bottom: "0",
      zIndex: String(Z_MODAL + 1),
      width: "min(560px, 100vw)",
      maxWidth: "100vw",
      display: "none",
      flexDirection: "column",
      background: "var(--bg-elevated, #12100e)",
      color: "var(--text, #f4eee5)",
      borderLeft: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
      boxShadow: "-8px 0 32px rgba(0, 0, 0, 0.45)",
      font: "inherit",
      fontSize: "13px",
      transform: "translateX(100%)",
      transition: "transform 180ms ease",
      paddingBottom: "env(safe-area-inset-bottom, 0px)"
    });
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-label", "Edit Markdown source");

    /* Header: title + repo-relative file badge + close. */
    var head = make("div");
    css(head, {
      display: "flex",
      alignItems: "center",
      gap: "8px",
      flexWrap: "wrap",
      padding: "12px 14px 8px",
      flexShrink: "0"
    });
    var title = make("strong", "Edit Markdown");
    css(title, { fontSize: "15px", whiteSpace: "nowrap" });
    var fileBadge = make("code", md.file);
    css(fileBadge, {
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      fontSize: "11px",
      fontWeight: "700",
      color: "var(--accent, #34d399)",
      border: "1px solid var(--border, rgba(245, 239, 230, 0.10))",
      background: "var(--surface-inset, #100e0c)",
      padding: "2px 6px",
      borderRadius: "6px",
      maxWidth: "100%",
      overflow: "hidden",
      textOverflow: "ellipsis",
      whiteSpace: "nowrap"
    });
    fileBadge.title = md.title || md.file;
    var closeBtn = make("button", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "Close");
    css(closeBtn, {
      font: "inherit",
      fontSize: "18px",
      lineHeight: "1",
      padding: "2px 8px",
      marginLeft: "auto",
      background: "transparent",
      border: "none",
      color: "var(--text-soft, #cdc4b7)",
      cursor: "pointer"
    });
    closeBtn.addEventListener("click", hideMdDrawer);
    head.appendChild(title);
    head.appendChild(fileBadge);
    head.appendChild(closeBtn);
    panel.appendChild(head);

    /* Meta: kind badge + public route (plain text, same-origin page). */
    var meta = make("div");
    css(meta, {
      display: "flex",
      alignItems: "center",
      gap: "8px",
      flexWrap: "wrap",
      padding: "0 14px 8px",
      flexShrink: "0"
    });
    if (md.kind) {
      var kindBadge = make("span", md.kind);
      css(kindBadge, {
        fontSize: "10px",
        textTransform: "uppercase",
        letterSpacing: "0.06em",
        padding: "2px 6px",
        borderRadius: "999px",
        border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
        color: "var(--text-soft, #cdc4b7)"
      });
      meta.appendChild(kindBadge);
    }
    if (md.route) {
      var routeLabel = make("span", md.route);
      css(routeLabel, {
        fontSize: "12px",
        color: "var(--text-soft, #cdc4b7)",
        overflow: "hidden",
        textOverflow: "ellipsis",
        whiteSpace: "nowrap"
      });
      meta.appendChild(routeLabel);
    }
    panel.appendChild(meta);

    /* Toolbar: Edit/Diff toggle + dirty state + line/char counts. */
    var toolbar = make("div");
    css(toolbar, {
      display: "flex",
      alignItems: "center",
      gap: "6px",
      flexWrap: "wrap",
      padding: "6px 14px",
      flexShrink: "0",
      borderTop: "1px solid var(--border, rgba(245, 239, 230, 0.10))",
      borderBottom: "1px solid var(--border, rgba(245, 239, 230, 0.10))"
    });
    var editBtn = button("Edit", function () { setMdView("edit"); });
    var diffBtn = button("Diff", function () { setMdView("diff"); });
    toolbar.appendChild(editBtn);
    toolbar.appendChild(diffBtn);
    var dirtyEl = make("span", "");
    css(dirtyEl, { fontSize: "12px", whiteSpace: "nowrap" });
    toolbar.appendChild(dirtyEl);
    var countEl = make("span", "");
    css(countEl, {
      fontSize: "12px",
      color: "var(--text-soft, #cdc4b7)",
      whiteSpace: "nowrap",
      marginLeft: "auto"
    });
    toolbar.appendChild(countEl);
    panel.appendChild(toolbar);

    /* Body: monospace textarea (edit view) + diff view. */
    var body = make("div");
    css(body, {
      flex: "1 1 auto",
      minHeight: "0",
      display: "flex",
      flexDirection: "column"
    });
    var textarea = document.createElement("textarea");
    textarea.value = md.original;
    textarea.setAttribute("spellcheck", "false");
    textarea.setAttribute("aria-label", "Markdown source for " + md.file);
    css(textarea, {
      flex: "1 1 auto",
      width: "100%",
      boxSizing: "border-box",
      margin: "0",
      padding: "12px 14px",
      border: "none",
      outline: "none",
      resize: "none",
      background: "var(--surface-inset, #100e0c)",
      color: "var(--text, #f4eee5)",
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      fontSize: window.innerWidth <= 640 ? "16px" : "13px",
      lineHeight: "1.55",
      tabSize: "2"
    });
    textarea.addEventListener("input", function () {
      updateMdCounts();
      if (md.view === "diff") renderMdDiff(md);
    });
    md.textarea = textarea;
    body.appendChild(textarea);

    var diffView = make("div");
    css(diffView, {
      flex: "1 1 auto",
      minHeight: "0",
      display: "none",
      overflow: "auto",
      padding: "8px 0",
      background: "var(--surface-inset, #100e0c)",
      fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
      fontSize: "12px",
      lineHeight: "1.5"
    });
    md.diffView = diffView;
    body.appendChild(diffView);
    panel.appendChild(body);

    /* Footer: commit note, publish target (hidden in --local-edit), actions. */
    var footer = make("div");
    css(footer, {
      flexShrink: "0",
      display: "flex",
      flexDirection: "column",
      gap: "8px",
      padding: "10px 14px 12px",
      borderTop: "1px solid var(--border, rgba(245, 239, 230, 0.10))"
    });
    var noteLabel = make("label", "Commit note (optional)");
    css(noteLabel, { fontSize: "12px", color: "var(--text-soft, #cdc4b7)" });
    var noteInput = document.createElement("input");
    noteInput.type = "text";
    noteInput.placeholder = "e.g. Fix the quick-start steps";
    css(noteInput, {
      font: "inherit",
      fontSize: "13px",
      width: "100%",
      boxSizing: "border-box",
      padding: "7px 10px",
      borderRadius: "8px",
      border: "1px solid var(--border-strong, rgba(245, 239, 230, 0.20))",
      background: "var(--surface-inset, #100e0c)",
      color: "var(--text, #f4eee5)"
    });
    noteInput.addEventListener("input", function () { md.note = noteInput.value; });
    footer.appendChild(noteLabel);
    footer.appendChild(noteInput);

    var modeRow = null;
    var prBtn = null;
    var mainBtn = null;
    if (!state.localEdit) {
      modeRow = make("div");
      css(modeRow, { display: "flex", gap: "4px", alignItems: "center", flexWrap: "wrap" });
      var modeLabel = make("span", "Publish as:");
      css(modeLabel, { fontSize: "12px", color: "var(--text-soft, #cdc4b7)" });
      prBtn = button("Open PR", function () { setMdPublishMode("pr"); });
      mainBtn = button("Commit to main", function () { setMdPublishMode("main"); });
      modeRow.appendChild(modeLabel);
      modeRow.appendChild(prBtn);
      modeRow.appendChild(mainBtn);
      footer.appendChild(modeRow);
    }
    md.modeRow = modeRow;
    md.prBtn = prBtn;
    md.mainBtn = mainBtn;

    var actions = make("div");
    css(actions, { display: "flex", gap: "8px", justifyContent: "flex-end", flexWrap: "wrap" });
    var revertBtn = button("Revert", revertMd);
    var closeFooterBtn = button("Close", hideMdDrawer);
    var publishBtn = accentButton("Publish", publishMarkdown);
    actions.appendChild(revertBtn);
    actions.appendChild(closeFooterBtn);
    actions.appendChild(publishBtn);
    footer.appendChild(actions);
    panel.appendChild(footer);

    md.editBtn = editBtn;
    md.diffBtn = diffBtn;
    md.dirtyEl = dirtyEl;
    md.countEl = countEl;
    md.publishBtn = publishBtn;
    md.scrim = scrim;
    md.panel = panel;

    document.body.appendChild(scrim);
    document.body.appendChild(panel);

    setMdView("edit");
    setMdPublishMode("pr");
    updateMdCounts();
  }

  function showMdDrawer() {
    var md = state.md;
    if (!md || !md.panel || !md.scrim) return;
    if (md.shown) {
      if (md.textarea) md.textarea.focus();
      return;
    }
    md.shown = true;
    md.scrim.style.display = "block";
    md.panel.style.display = "flex";
    // Force reflow so the slide-in transition animates from translateX(100%).
    void md.panel.offsetWidth;
    md.panel.style.transform = "translateX(0)";
    md.scrim.style.opacity = "1";
    document.addEventListener("keydown", mdKeydown);
    if (md.textarea) md.textarea.focus();
  }

  function hideMdDrawer() {
    var md = state.md;
    if (!md || !md.panel || !md.scrim || !md.shown) return;
    md.shown = false;
    document.removeEventListener("keydown", mdKeydown);
    if (md.textarea) md.textarea.blur();
    md.panel.style.transform = "translateX(100%)";
    md.scrim.style.opacity = "0";
    window.setTimeout(function () {
      // Skip when the drawer was re-opened (or destroyed) mid-animation.
      if (state.md !== md || md.shown) return;
      md.panel.style.display = "none";
      md.scrim.style.display = "none";
    }, 220);
  }

  function destroyMdDrawer() {
    var md = state.md;
    state.md = null;
    if (!md) return;
    document.removeEventListener("keydown", mdKeydown);
    if (md.scrim && md.scrim.parentNode) md.scrim.parentNode.removeChild(md.scrim);
    if (md.panel && md.panel.parentNode) md.panel.parentNode.removeChild(md.panel);
  }

  function mdKeydown(ev) {
    if (ev.key === "Escape") {
      ev.preventDefault();
      hideMdDrawer();
    }
  }

  function computeLineDiff(before, after) {
    var a = before.split("\n");
    var b = after.split("\n");
    var start = 0;
    var maxStart = Math.min(a.length, b.length);
    while (start < maxStart && a[start] === b[start]) start += 1;
    var endA = a.length;
    var endB = b.length;
    while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
      endA -= 1;
      endB -= 1;
    }
    var midA = a.slice(start, endA);
    var midB = b.slice(start, endB);
    var ops = [];
    var i;
    for (i = 0; i < start; i += 1) ops.push({ type: "same", text: a[i] });
    if (midA.length * midB.length > 1000000) {
      // Pathological middle: skip the O(n*m) LCS and show a block replacement.
      for (i = 0; i < midA.length; i += 1) ops.push({ type: "del", text: midA[i] });
      for (i = 0; i < midB.length; i += 1) ops.push({ type: "add", text: midB[i] });
    } else {
      ops = ops.concat(lcsOps(midA, midB));
    }
    for (i = endA; i < a.length; i += 1) ops.push({ type: "same", text: a[i] });
    return ops;
  }

  function lcsOps(a, b) {
    var n = a.length;
    var m = b.length;
    var dp = [];
    var i;
    var j;
    for (i = 0; i <= n; i += 1) dp.push(new Array(m + 1).fill(0));
    for (i = n - 1; i >= 0; i -= 1) {
      for (j = m - 1; j >= 0; j -= 1) {
        dp[i][j] = a[i] === b[j]
          ? dp[i + 1][j + 1] + 1
          : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    var ops = [];
    i = 0;
    j = 0;
    while (i < n && j < m) {
      if (a[i] === b[j]) {
        ops.push({ type: "same", text: a[i] });
        i += 1;
        j += 1;
      } else if (dp[i + 1][j] >= dp[i][j + 1]) {
        ops.push({ type: "del", text: a[i] });
        i += 1;
      } else {
        ops.push({ type: "add", text: b[j] });
        j += 1;
      }
    }
    while (i < n) {
      ops.push({ type: "del", text: a[i] });
      i += 1;
    }
    while (j < m) {
      ops.push({ type: "add", text: b[j] });
      j += 1;
    }
    return ops;
  }

  function renderMdDiff(md) {
    var view = md.diffView;
    if (!view) return;
    while (view.firstChild) view.removeChild(view.firstChild);
    var current = md.textarea ? md.textarea.value : md.original;
    var ops = computeLineDiff(md.original, current);
    var shown = 0;
    var i;
    for (i = 0; i < ops.length && shown < MD_MAX_DIFF_LINES; i += 1, shown += 1) {
      var op = ops[i];
      var prefix = op.type === "add" ? "+ " : op.type === "del" ? "- " : "  ";
      var row = make("div", prefix + op.text);
      css(row, {
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
        padding: "0 14px",
        background: op.type === "add"
          ? "rgba(63, 185, 80, 0.16)"
          : op.type === "del"
            ? "rgba(248, 81, 73, 0.16)"
            : "transparent",
        color: op.type === "same" ? "var(--text-soft, #cdc4b7)" : "var(--text, #f4eee5)"
      });
      view.appendChild(row);
    }
    if (shown < ops.length) {
      var more = make("div", "… " + (ops.length - shown) + " more lines omitted …");
      css(more, { padding: "4px 14px", color: "var(--text-soft, #cdc4b7)", fontStyle: "italic" });
      view.appendChild(more);
    }
    if (!ops.length) {
      var empty = make("div", "No changes.");
      css(empty, { padding: "8px 14px", color: "var(--text-soft, #cdc4b7)" });
      view.appendChild(empty);
    }
  }

  function setMdView(view) {
    var md = state.md;
    if (!md) return;
    md.view = view === "diff" ? "diff" : "edit";
    var editing = md.view === "edit";
    if (md.textarea) md.textarea.style.display = editing ? "block" : "none";
    if (md.diffView) md.diffView.style.display = editing ? "none" : "block";
    if (md.editBtn) css(md.editBtn, mdToggleStyles(editing));
    if (md.diffBtn) css(md.diffBtn, mdToggleStyles(!editing));
    if (!editing) renderMdDiff(md);
  }

  function updateMdCounts() {
    var md = state.md;
    if (!md || !md.countEl || !md.dirtyEl) return;
    var value = md.textarea ? md.textarea.value : md.original;
    var lines = value === "" ? 0 : value.split("\n").length;
    var chars = value.length;
    var dirty = value !== md.original;
    md.countEl.textContent = lines + " lines · " + chars + " chars";
    md.dirtyEl.textContent = dirty ? "● unsaved changes" : "no changes";
    css(md.dirtyEl, {
      color: dirty ? "var(--accent, #34d399)" : "var(--text-soft, #cdc4b7)",
      fontWeight: dirty ? "600" : "400"
    });
    if (md.publishBtn) css(md.publishBtn, { opacity: dirty ? "1" : "0.55" });
  }

  function revertMd() {
    var md = state.md;
    if (!md || !md.textarea) return;
    if (md.textarea.value === md.original) return;
    md.textarea.value = md.original;
    updateMdCounts();
    if (md.view === "diff") renderMdDiff(md);
    toast("Markdown reverted to the server version.", null);
  }

  function setMdPublishMode(mode) {
    var md = state.md;
    if (!md) return;
    md.mode = mode === "main" ? "main" : "pr";
    if (md.prBtn) css(md.prBtn, mdToggleStyles(md.mode === "pr"));
    if (md.mainBtn) css(md.mainBtn, mdToggleStyles(md.mode === "main"));
  }

  function publishMarkdown() {
    var md = state.md;
    if (!md) return;
    if (!state.enabled) {
      toast("Copy editing is not enabled on this server.", null);
      return;
    }
    if (!state.unlocked && !state.localEdit) {
      hideMdDrawer();
      showTokenRow();
      toast("Unlock with your editor token first.", null);
      return;
    }
    var content = md.textarea ? md.textarea.value : md.original;
    if (content === md.original) {
      toast("No Markdown changes to publish.", null);
      return;
    }
    var body = JSON.stringify({
      key: md.key,
      content: content,
      expected_sha: md.sha,
      message: md.note || "",
      mode: state.localEdit ? "pr" : md.mode
    });
    if (md.publishBtn) css(md.publishBtn, { opacity: "0.55" });
    fetch(MD_URL, {
      method: "POST",
      credentials: "omit",
      headers: mdHeaders(true),
      body: body
    }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (parsed) {
        return { status: resp.status, body: parsed };
      });
    }).then(function (res) {
      if (state.md !== md) return; // drawer was closed or destroyed meanwhile
      if (md.publishBtn) css(md.publishBtn, { opacity: "1" });
      var data = res.body || {};
      if (res.status === 200 && data.ok) {
        destroyMdDrawer();
        if (data.url) {
          toast(
            data.mode === "main" ? "Markdown committed to main." : "Markdown pull request opened.",
            { href: data.url, label: data.mode === "main" ? "View commit ↗" : "Open PR ↗" }
          );
        } else if (data.local_edit) {
          toast("Markdown saved and the site was rebuilt locally.", { href: "#", label: "Reload ↻", reload: true });
        } else {
          toast("Markdown saved.", null);
        }
        return;
      }
      if (res.status === 401) {
        state.unlocked = false;
        state.token = "";
        try { window.localStorage.removeItem(TOKEN_KEY); } catch (_err) { /* ignore */ }
        updateLockButton();
        destroyMdDrawer();
        showTokenRow();
        toast((data.message || "Token rejected.") + " Unlock again to retry.", null);
        return;
      }
      if (res.status === 409) {
        toast(data.message || "The file changed on the server — close and reopen the drawer to reload it.", null);
        return;
      }
      if (res.status === 429) {
        toast("Too many attempts — wait a minute, then retry.", null);
        return;
      }
      toast(data.message || ("Publish failed (HTTP " + res.status + ")."), null);
    }).catch(function () {
      if (state.md !== md) return;
      if (md.publishBtn) css(md.publishBtn, { opacity: "1" });
      toast("Network error — could not reach the server.", null);
    });
  }

  /* ------------------------------------------------------------------ */
  /* Publish                                                              */
  /* ------------------------------------------------------------------ */

  function publish() {
    if (!state.enabled) {
      toast("Copy editing is not enabled on this server.", null);
      return;
    }
    if (!state.unlocked && !state.localEdit) {
      showTokenRow();
      toast("Unlock with your editor token first.", null);
      return;
    }
    commitEditing();
    var dirty = dirtyBlocks();
    if (!dirty.length) {
      toast("No changes to publish.", null);
      return;
    }
    var edits = dirty.map(function (b) {
      return { key: b.key, value: blockValue(b) };
    });
    var headers = {
      "Content-Type": "application/json",
      "X-Wolfepack-Copy-Edit": "1"
    };
    if (state.token && !state.localEdit) {
      headers.Authorization = "Bearer " + state.token;
    }
    var body = JSON.stringify({
      edits: edits,
      message: state.note,
      mode: state.localEdit ? "pr" : state.publishMode
    });

    if (state.publishBtn) css(state.publishBtn, { opacity: "0.55" });
    fetch(PUBLISH_URL, {
      method: "POST",
      credentials: "omit",
      headers: headers,
      body: body
    }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (parsed) {
        return { status: resp.status, body: parsed };
      });
    }).then(function (res) {
      if (state.publishBtn) css(state.publishBtn, { opacity: "1" });
      var data = res.body || {};
      if (res.status === 200 && data.ok) {
        if (data.url) {
          toast(
            data.mode === "main" ? "Committed to main." : "Pull request opened.",
            { href: data.url, label: data.mode === "main" ? "View commit ↗" : "Open PR ↗" }
          );
        } else {
          toast("Copy saved and the site was rebuilt locally.", { href: "#", label: "Reload ↻", reload: true });
        }
        // Page state returns to server truth until the edit lands.
        state.note = "";
        revertAll();
        return;
      }
      if (res.status === 401) {
        state.unlocked = false;
        state.token = "";
        try { window.localStorage.removeItem(TOKEN_KEY); } catch (_err) { /* ignore */ }
        updateLockButton();
        toast((data.message || "Token rejected.") + " Unlock again to retry.", null);
        return;
      }
      if (res.status === 429) {
        toast("Too many attempts — wait a minute, then retry.", null);
        return;
      }
      toast(data.message || ("Publish failed (HTTP " + res.status + ")."), null);
    }).catch(function () {
      if (state.publishBtn) css(state.publishBtn, { opacity: "1" });
      toast("Network error — could not reach the server.", null);
    });
  }

  /* ------------------------------------------------------------------ */
  /* Boot                                                                 */
  /* ------------------------------------------------------------------ */

  function refreshStatusFromServer() {
    return fetch(STATUS_URL, { method: "GET", credentials: "omit" })
      .then(function (resp) {
        return resp.json().catch(function () { return {}; }).then(function (body) {
          return { status: resp.status, body: body };
        });
      })
      .then(function (res) {
        var data = res.body || {};
        if (res.status === 503 || data.enabled === false) {
          state.enabled = false;
          state.localEdit = false;
          return;
        }
        state.enabled = true;
        state.localEdit = Boolean(data.local_edit);
        if (state.localEdit) {
          state.unlocked = true; // local dev: no token prompt
          return;
        }
        var stored = null;
        try { stored = window.localStorage.getItem(TOKEN_KEY); } catch (_err) { stored = null; }
        if (stored) {
          state.token = stored;
          return fetch(STATUS_URL, {
            method: "GET",
            credentials: "omit",
            headers: { Authorization: "Bearer " + stored }
          }).then(function (resp2) {
            return resp2.json().catch(function () { return {}; }).then(function (body2) {
              if (resp2.status === 200 && body2 && body2.authenticated) {
                state.unlocked = true;
              } else {
                state.token = "";
                try { window.localStorage.removeItem(TOKEN_KEY); } catch (_e) { /* ignore */ }
              }
            });
          }).catch(function () {
            state.token = "";
            try { window.localStorage.removeItem(TOKEN_KEY); } catch (_e) { /* ignore */ }
          });
        }
      })
      .catch(function () {
        state.enabled = false;
      });
  }

  function applyServerStateToPill() {
    updateLockButton();
    if (state.localEdit && state.modeRow) {
      state.modeRow.parentNode.removeChild(state.modeRow);
      state.modeRow = null;
    }
    if (!state.enabled) {
      [state.revertAllBtn, state.reviewBtn, state.publishBtn, state.modeRow, state.mdBtn].forEach(function (el) {
        if (el && el.parentNode) el.parentNode.removeChild(el);
      });
      state.mdBtn = null;
      if (state.md) destroyMdDrawer();
      if (state.countEl) state.countEl.textContent = "server editing disabled";
      return;
    }
    updatePill();
  }

  function init() {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
      return;
    }
    // Phase 3 (wp-643.41): /blog, /docs and /concepts pages stamp their article
    // container with data-md-source / data-md-file. The drawer works even when
    // the page carries no [data-copy-key] blocks.
    var mdEl = document.querySelector("[data-md-source]");
    if (mdEl) {
      state.mdKey = mdEl.getAttribute("data-md-source") || "";
      state.mdFile = mdEl.getAttribute("data-md-file") || "";
    }

    var elements = document.querySelectorAll("[data-copy-key]");
    if (!elements.length && !state.mdKey) {
      // Nothing editable on this page; stay invisible.
      return;
    }
    Array.prototype.forEach.call(elements, function (el, i) {
      var key = el.getAttribute("data-copy-key");
      if (!key) return;
      var b = {
        el: el,
        key: key,
        mode: el.getAttribute("data-copy-mode") === "inline" ? "inline" : "text",
        original: "",
        originalHtml: el.innerHTML,
        hover: false,
        editing: false,
        chip: null
      };
      b.original = blockValue(b);
      wireBlock(b);
      paintBlock(b);
      state.blocks.push(b);
    });
    if (!state.blocks.length && !state.mdKey) return;

    buildPill();
    refreshStatusFromServer().then(applyServerStateToPill);
  }

  init();
})();