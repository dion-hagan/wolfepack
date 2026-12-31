/* WolfePack Founder Mode copy editor (wp-643.40).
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
  var STATUS_URL = "/api/admin/copy-edit/status";
  var PUBLISH_URL = "/api/admin/copy-edit";
  var Z_PILL = 2147483000;
  var Z_MODAL = 2147483600;
  var Z_TOAST = 2147483640;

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
    modal: null,
    toast: null,
    toastTimer: 0
  };

  /* ------------------------------------------------------------------ */
  /* Tiny DOM + CSSOM helpers (no <style> elements: CSP style-src 'self') */
  /* ------------------------------------------------------------------ */

  function css(el, props) {
    for (var k in props) {
      if (Object.prototype.hasOwnProperty.call(props, k)) {
        el.style.setProperty(k, props[k]);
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
      background: "var(--accent, #e8863e)",
      color: "var(--accent-ink, #140c06)",
      border: "1px solid var(--accent, #e8863e)",
      fontWeight: "600"
    });
    b.addEventListener("mouseenter", function () {
      b.style.background = "var(--accent-strong, #f2a163)";
    });
    b.addEventListener("mouseleave", function () {
      b.style.background = "var(--accent, #e8863e)";
    });
    return b;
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
      outline = "2px solid var(--accent, #e8863e)";
    } else if (isDirty(b)) {
      outline = "1px dashed var(--accent-strong, var(--accent, #e8863e))";
      background = "var(--accent-soft, rgba(232, 134, 62, 0.08))";
    } else if (b.hover) {
      outline = "1px dashed var(--accent, #e8863e)";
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
      border: "1px solid var(--accent, #e8863e)",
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
          : "var(--accent, #e8863e)",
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
        ? { background: "var(--accent, #e8863e)", color: "var(--accent-ink, #140c06)", fontWeight: "600" }
        : { background: "var(--surface, #191613)", color: "var(--text-soft, #cdc4b7)", fontWeight: "400" });
    }
    if (state.mainBtn) {
      css(state.mainBtn, state.publishMode === "main"
        ? { background: "var(--accent, #e8863e)", color: "var(--accent-ink, #140c06)", fontWeight: "600" }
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
      color: "var(--accent, #e8863e)",
      padding: "2px 6px",
      whiteSpace: "nowrap"
    });
    pill.appendChild(badge);

    var count = make("span", "no edits");
    css(count, { color: "var(--text-soft, #cdc4b7)", whiteSpace: "nowrap" });
    pill.appendChild(count);
    state.countEl = count;

    var revertAll = button("Revert All", revertAll);
    pill.appendChild(revertAll);
    state.revertAllBtn = revertAll;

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

    var publish = accentButton("Publish", publish);
    pill.appendChild(publish);
    state.publishBtn = publish;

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
      } else {
        state.tokenError.textContent = "Invalid token (HTTP " + res.status + ").";
        state.tokenError.style.display = "inline";
      }
    }).catch(function () {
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
        color: "var(--accent, #e8863e)",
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
        color: "var(--accent, #e8863e)",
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
      [state.revertAllBtn, state.reviewBtn, state.publishBtn, state.modeRow].forEach(function (el) {
        if (el && el.parentNode) el.parentNode.removeChild(el);
      });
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
    var elements = document.querySelectorAll("[data-copy-key]");
    if (!elements.length) {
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
    if (!state.blocks.length) return;

    buildPill();
    refreshStatusFromServer().then(applyServerStateToPill);
  }

  init();
})();