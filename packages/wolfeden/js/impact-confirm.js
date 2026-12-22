/* Impact confirmation modal (wp-06a.13) — one reusable, theme-safe confirmation.
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfeDenImpactConfirm`` so index.html call sites can gate every
 * destructive or high-impact action behind a single dialog: explicit target,
 * severity pill, bulleted impacts, Cancel + action-verb buttons, and optional
 * exact (case-sensitive) type-to-confirm for project / pack / profile deletes.
 *
 * Contract:
 *   - ask(spec) resolves true ONLY when the user confirmed; every other exit
 *     (Cancel, Escape, backdrop click, a second concurrent ask) resolves false.
 *   - Cancel makes zero mutations: this module never fetches and never touches
 *     anything except its own overlay DOM; the call site performs the mutation.
 *   - Escape is handled in the capture phase with stopPropagation so the
 *     global bubble-phase modal chain in index.html never sees it while this
 *     dialog is open (Escape closes only the topmost dialog).
 *   - Focus is saved on open, trapped inside the dialog, and restored on close.
 *   - All dynamic text goes through textContent — never innerHTML — so a
 *     resource name containing markup renders literally.
 *
 * CSS: the overlay is styled by packages/wolfeden/css/impact-confirm.css,
 * served by routes_static.py (serve_css, fenced to CSS_DIR) and loaded from
 * index.html with a <link rel="stylesheet"> tag — the module injects nothing
 * itself. tests/test_impact_confirm_ui.py guards the wiring.
 */
(function (global) {
  "use strict";

  var SEVERITIES = ["low", "moderate", "high", "critical"];
  var SEV_META = {
    low: { label: "Low impact", cls: "wd-ic-sev-low" },
    moderate: { label: "Moderate impact", cls: "wd-ic-sev-moderate" },
    high: { label: "High impact", cls: "wd-ic-sev-high" },
    critical: { label: "Critical impact", cls: "wd-ic-sev-critical" },
  };

  function normStr(v) { return v == null ? "" : String(v); }

  function severityMeta(sev) {
    return SEV_META[normStr(sev)] || SEV_META.moderate;
  }

  function normalizeSpec(spec) {
    var s = (spec && typeof spec === "object") ? spec : {};
    var impacts = [];
    if (Array.isArray(s.impacts)) {
      for (var i = 0; i < s.impacts.length; i++) {
        var t = normStr(s.impacts[i]).trim();
        if (t) impacts.push(t);
      }
    }
    var sev = normStr(s.severity);
    return {
      title: normStr(s.title).trim() || "Confirm action",
      target: normStr(s.target).trim(),
      severity: SEVERITIES.indexOf(sev) >= 0 ? sev : "moderate",
      impacts: impacts,
      detail: normStr(s.detail).trim(),
      confirmLabel: normStr(s.confirmLabel).trim() || "Confirm",
      cancelLabel: normStr(s.cancelLabel).trim() || "Cancel",
      confirmName: typeof s.confirmName === "string" ? s.confirmName : "",
      legacyMessage: normStr(s.legacyMessage),
    };
  }

  // Exact, case-sensitive resource-name match: no trim, no case folding, no
  // normalization. An empty expected name means "no type-to-confirm gate".
  function matchesName(typed, expected) {
    if (!expected) return true;
    return typed === expected;
  }

  var current = null; // { spec, backdrop, modal, els, prevFocus, settle }
  var idSeq = 0;

  function doc() {
    return (typeof document !== "undefined") ? document : null;
  }

  function makeEl(tag, classes, text) {
    var d = doc();
    var n = d.createElement(tag);
    if (classes) {
      var parts = String(classes).split(/\s+/);
      for (var i = 0; i < parts.length; i++) {
        if (parts[i]) n.classList.add(parts[i]);
      }
    }
    if (text != null) n.textContent = String(text);
    return n;
  }

  function focusables(els) {
    var list = [];
    if (els.input) list.push(els.input);
    list.push(els.cancelBtn);
    list.push(els.confirmBtn);
    return list.filter(function (n) { return n && !n.disabled; });
  }

  function openDialog(nspec, resolve) {
    var d = doc();
    idSeq += 1;
    var uid = "wd-ic-" + idSeq;
    var meta = severityMeta(nspec.severity);
    var prevFocus = d.activeElement;

    var backdrop = makeEl("div", "wd-ic-backdrop");
    var modal = makeEl("div", "wd-ic-modal " + meta.cls);
    modal.setAttribute("role", "alertdialog");
    modal.setAttribute("aria-modal", "true");
    modal.setAttribute("aria-labelledby", uid + "-title");

    var descIds = [];
    modal.appendChild(makeEl("span", "wd-ic-pill", meta.label));

    var title = makeEl("h2", "wd-ic-title", nspec.title);
    title.setAttribute("id", uid + "-title");
    modal.appendChild(title);

    if (nspec.target) {
      var targetName = makeEl("span", "wd-ic-target-name", nspec.target);
      targetName.setAttribute("id", uid + "-target");
      descIds.push(uid + "-target");
      modal.appendChild(targetName);
    }
    if (nspec.detail) {
      var detail = makeEl("p", "wd-ic-detail", nspec.detail);
      detail.setAttribute("id", uid + "-detail");
      descIds.push(uid + "-detail");
      modal.appendChild(detail);
    }
    if (nspec.impacts.length) {
      var ul = makeEl("ul", "wd-ic-impacts");
      ul.setAttribute("id", uid + "-impacts");
      descIds.push(uid + "-impacts");
      for (var k = 0; k < nspec.impacts.length; k++) {
        ul.appendChild(makeEl("li", null, nspec.impacts[k]));
      }
      modal.appendChild(ul);
    }
    if (descIds.length) modal.setAttribute("aria-describedby", descIds.join(" "));

    var els = { input: null, typebox: null, typeHint: null, confirmBtn: null, cancelBtn: null };

    if (nspec.confirmName) {
      var typebox = makeEl("div", "wd-ic-typebox");
      var label = makeEl("label", null);
      label.appendChild(makeEl("span", null, "Type "));
      label.appendChild(makeEl("span", "wd-ic-type-name", nspec.confirmName));
      label.appendChild(makeEl("span", null, " exactly (case-sensitive) to continue:"));
      var input = makeEl("input", "wd-ic-type-input");
      input.setAttribute("type", "text");
      input.setAttribute("autocomplete", "off");
      input.setAttribute("spellcheck", "false");
      input.setAttribute("aria-label", "Type the resource name exactly to enable the action");
      var hint = makeEl("div", "wd-ic-type-hint", "The action stays disabled until the name matches exactly.");
      typebox.appendChild(label);
      typebox.appendChild(input);
      typebox.appendChild(hint);
      modal.appendChild(typebox);
      els.input = input;
      els.typebox = typebox;
      els.typeHint = hint;
    }

    var actions = makeEl("div", "wd-ic-actions");
    var cancelBtn = makeEl("button", "wd-ic-btn wd-ic-cancel", nspec.cancelLabel);
    cancelBtn.setAttribute("type", "button");
    var confirmBtn = makeEl("button", "wd-ic-btn wd-ic-confirm", nspec.confirmLabel);
    confirmBtn.setAttribute("type", "button");
    if (nspec.confirmName) confirmBtn.disabled = true;
    actions.appendChild(cancelBtn);
    actions.appendChild(confirmBtn);
    modal.appendChild(actions);
    els.cancelBtn = cancelBtn;
    els.confirmBtn = confirmBtn;

    backdrop.appendChild(modal);
    d.body.appendChild(backdrop);

    var settled = false;
    function settle(result) {
      if (settled) return;
      settled = true;
      try { d.removeEventListener("keydown", onDocKeydown, true); } catch (_) {}
      try {
        if (backdrop.parentNode) backdrop.parentNode.removeChild(backdrop);
      } catch (_) {}
      current = null;
      if (prevFocus && typeof d.contains === "function" && d.contains(prevFocus) && typeof prevFocus.focus === "function") {
        try { prevFocus.focus(); } catch (_) {}
      }
      resolve(result === true);
    }

    function updateMatch() {
      if (!els.input) return;
      var matched = matchesName(els.input.value, nspec.confirmName);
      confirmBtn.disabled = !matched;
      els.typebox.classList.toggle("is-match", matched);
      els.typeHint.textContent = matched
        ? "Name matches exactly — you can confirm now."
        : "The action stays disabled until the name matches exactly (case-sensitive).";
    }

    function onDocKeydown(ev) {
      if (!current || current.modal !== modal) return;
      var key = ev && ev.key;
      if (key === "Escape") {
        if (ev.preventDefault) ev.preventDefault();
        if (ev.stopPropagation) ev.stopPropagation();
        settle(false);
        return;
      }
      if (key === "Tab") {
        var f = focusables(els);
        if (!f.length) return;
        var idx = f.indexOf(d.activeElement);
        if (ev.preventDefault) ev.preventDefault();
        var next;
        if (ev.shiftKey) next = (idx <= 0) ? f.length - 1 : idx - 1;
        else next = (idx === -1 || idx === f.length - 1) ? 0 : idx + 1;
        try { f[next].focus(); } catch (_) {}
        return;
      }
      if (key === "Enter" && els.input && d.activeElement === els.input && !confirmBtn.disabled) {
        if (ev.preventDefault) ev.preventDefault();
        if (ev.stopPropagation) ev.stopPropagation();
        settle(true);
      }
    }
    d.addEventListener("keydown", onDocKeydown, true);

    cancelBtn.addEventListener("click", function () { settle(false); });
    confirmBtn.addEventListener("click", function () { if (!confirmBtn.disabled) settle(true); });
    backdrop.addEventListener("click", function (ev) {
      if (ev && ev.target === backdrop) settle(false);
    });
    if (els.input) {
      els.input.addEventListener("input", function () { updateMatch(); });
    }

    current = {
      spec: nspec,
      backdrop: backdrop,
      modal: modal,
      els: els,
      prevFocus: prevFocus,
      settle: settle,
    };

    // Focus the least destructive entry point: the type-to-confirm box when
    // present (Enter is gated by the exact match, so a stray Enter is inert),
    // otherwise Cancel.
    try {
      if (els.input) els.input.focus();
      else cancelBtn.focus();
    } catch (_) {}
  }

  function ask(spec) {
    return new Promise(function (resolve) {
      var d = doc();
      // Single instance: a second ask while one is open resolves false so a
      // double click can never arm two dialogs (and never double-fires the
      // mutation behind them).
      if (current || !d || !d.body) { resolve(false); return; }
      var nspec = normalizeSpec(spec);
      try {
        openDialog(nspec, resolve);
      } catch (_) {
        current = null;
        resolve(false);
      }
    });
  }

  function isOpen() { return Boolean(current); }

  function close() {
    if (current && typeof current.settle === "function") current.settle(false);
  }

  global.WolfeDenImpactConfirm = {
    ask: ask,
    isOpen: isOpen,
    close: close,
    severityMeta: severityMeta,
    normalizeSpec: normalizeSpec,
    matchesName: matchesName,
  };
})(typeof window !== "undefined" ? window : globalThis);