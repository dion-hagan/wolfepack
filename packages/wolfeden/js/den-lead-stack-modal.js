/* Den Lead Model Stack switch modal (wp-bl9.9) — the standing two-action
 * confirmation for the Settings -> Den Lead -> Model Stack save flow.
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfeDenLeadStackModal`` so index.html can gate the stack save
 * behind one dialog with three exits:
 *
 *   "rotate"   — Save & Rotate Seat to <Stack> (primary, recommended): the
 *                call site PATCHes /api/den-lead metadata and then POSTs
 *                /api/den-lead/launch with force_new: true, handing the
 *                durable context and the seat's custom title to a fresh
 *                seat on the new stack. The old seat is never killed
 *                abruptly; it retires after its current turn.
 *   "metadata" — Save Metadata Only (secondary): PATCH /api/den-lead only;
 *                the live seat keeps running on the current stack.
 *   "cancel"   — Cancel, Escape or a backdrop click: nothing is saved.
 *
 * Contract (mirrors js/impact-confirm.js):
 *   - needsModal(currentStackId, targetStackId, seatLive) is the pure gate:
 *     true ONLY when the stack actually changed AND a Den Lead seat is live,
 *     so the no-seat / no-change flow keeps saving directly with no dialog.
 *   - askStackSwitch(spec) resolves "rotate" | "metadata" | "cancel".
 *   - The module never fetches and never touches anything except its own
 *     overlay DOM; the call site performs the mutation.
 *   - Single instance: a second askStackSwitch while one is open resolves
 *     "cancel" (fail-safe — a double click can never arm two dialogs or
 *     double-fire the save/rotate behind them).
 *   - Escape is captured with stopPropagation so the global bubble-phase
 *     modal chain in index.html never sees it while this dialog is open.
 *   - Focus is saved on open, trapped inside the dialog (Cancel / Save
 *     Metadata Only / Save & Rotate Seat), and restored on close.
 *   - All dynamic text goes through textContent — never innerHTML — so a
 *     stack or seat name containing markup renders literally (zero XSS).
 *
 * CSS: the overlay reuses packages/wolfeden/css/impact-confirm.css (already
 * linked from index.html): the wd-ic-* base classes plus the wd-ic-stack-*
 * and wd-ic-secondary additions appended for this two-action variant. The
 * module injects no CSS of its own. tests/test_den_lead_stack_rotate_modal.py
 * guards the wiring and the modal logic under a fake DOM.
 */
(function (global) {
  "use strict";

  var RESULT_ROTATE = "rotate";
  var RESULT_METADATA = "metadata";
  var RESULT_CANCEL = "cancel";

  function normStr(v) { return v == null ? "" : String(v); }
  function normId(v) { return normStr(v).trim(); }

  // Pure gate: the modal is needed ONLY when the stack truly changed AND a
  // Den Lead seat is live. Every other combination saves directly.
  function needsModal(currentStackId, targetStackId, seatLive) {
    if (!seatLive) return false;
    var target = normId(targetStackId);
    if (!target) return false;
    return normId(currentStackId) !== target;
  }

  function defaultImpacts(targetStackName) {
    var t = normId(targetStackName) || "the new stack";
    return [
      "Nothing is killed abruptly — a running Den Lead turn finishes on its current stack; the old seat retires after it.",
      "Save & Rotate Seat boots a fresh seat on " + t + " and hands over the durable context (persona, rules, seat identity).",
      "Your custom seat title, pin and durable context carry over to the new seat.",
      "Save Metadata Only writes den-lead.json now; the live seat keeps the current stack until you relaunch it manually.",
    ];
  }

  function normalizeSpec(spec) {
    var s = (spec && typeof spec === "object") ? spec : {};
    var targetStackName = normId(s.targetStackName);
    var seatStatus = normId(s.seatStatus);
    var impacts = [];
    if (Array.isArray(s.impacts)) {
      for (var i = 0; i < s.impacts.length; i++) {
        var t = normStr(s.impacts[i]).trim();
        if (t) impacts.push(t);
      }
    }
    if (!impacts.length) impacts = defaultImpacts(targetStackName);
    var detail = normStr(s.detail).trim();
    if (!detail) {
      detail = "You picked " + (targetStackName || "a new stack")
        + " for the Den Lead in Settings → Den Lead while the seat is live"
        + (seatStatus ? " (" + seatStatus + ")" : "") + ". Choose how to apply it.";
    }
    return {
      currentStackName: normId(s.currentStackName),
      targetStackName: targetStackName,
      seatTitle: normId(s.seatTitle),
      title: normStr(s.title).trim() || "Switch Den Lead Model Stack?",
      detail: detail,
      impacts: impacts,
      rotateLabel: normStr(s.rotateLabel).trim() || ("Save & Rotate Seat to " + (targetStackName || "the new stack")),
      metadataLabel: normStr(s.metadataLabel).trim() || "Save Metadata Only",
      cancelLabel: normStr(s.cancelLabel).trim() || "Cancel",
    };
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
    return [els.cancelBtn, els.metadataBtn, els.rotateBtn].filter(function (n) {
      return n && !n.disabled;
    });
  }

  function openDialog(nspec, resolve) {
    var d = doc();
    idSeq += 1;
    var uid = "wd-ic-stack-" + idSeq;
    var prevFocus = d.activeElement;

    var backdrop = makeEl("div", "wd-ic-backdrop");
    var modal = makeEl("div", "wd-ic-modal wd-ic-sev-moderate");
    modal.setAttribute("role", "alertdialog");
    modal.setAttribute("aria-modal", "true");
    modal.setAttribute("aria-labelledby", uid + "-title");

    var descIds = [];
    modal.appendChild(makeEl("span", "wd-ic-pill", "Moderate impact"));

    var title = makeEl("h2", "wd-ic-title", nspec.title);
    title.setAttribute("id", uid + "-title");
    modal.appendChild(title);

    // Current -> target stack comparison (textContent only; the target cell
    // carries the accent border via .is-target).
    var compare = makeEl("div", "wd-ic-stack-compare");
    compare.setAttribute("id", uid + "-compare");
    descIds.push(uid + "-compare");
    var curCell = makeEl("div", "wd-ic-stack-cell");
    curCell.appendChild(makeEl("span", "wd-ic-stack-label", "Current stack"));
    curCell.appendChild(makeEl("span", "wd-ic-stack-name", nspec.currentStackName || "—"));
    var tgtCell = makeEl("div", "wd-ic-stack-cell is-target");
    tgtCell.appendChild(makeEl("span", "wd-ic-stack-label", "Target stack"));
    tgtCell.appendChild(makeEl("span", "wd-ic-stack-name", nspec.targetStackName || "—"));
    compare.appendChild(curCell);
    compare.appendChild(makeEl("div", "wd-ic-stack-arrow", "→"));
    compare.appendChild(tgtCell);
    modal.appendChild(compare);

    if (nspec.seatTitle) {
      var seat = makeEl("span", "wd-ic-target-name", nspec.seatTitle);
      seat.setAttribute("id", uid + "-seat");
      descIds.push(uid + "-seat");
      modal.appendChild(seat);
    }
    var detail = makeEl("p", "wd-ic-detail", nspec.detail);
    detail.setAttribute("id", uid + "-detail");
    descIds.push(uid + "-detail");
    modal.appendChild(detail);

    var ul = makeEl("ul", "wd-ic-impacts");
    ul.setAttribute("id", uid + "-impacts");
    descIds.push(uid + "-impacts");
    for (var k = 0; k < nspec.impacts.length; k++) {
      ul.appendChild(makeEl("li", null, nspec.impacts[k]));
    }
    modal.appendChild(ul);
    modal.setAttribute("aria-describedby", descIds.join(" "));

    var actions = makeEl("div", "wd-ic-actions");
    var cancelBtn = makeEl("button", "wd-ic-btn wd-ic-cancel", nspec.cancelLabel);
    cancelBtn.setAttribute("type", "button");
    var metadataBtn = makeEl("button", "wd-ic-btn wd-ic-secondary", nspec.metadataLabel);
    metadataBtn.setAttribute("type", "button");
    var rotateBtn = makeEl("button", "wd-ic-btn wd-ic-confirm", nspec.rotateLabel);
    rotateBtn.setAttribute("type", "button");
    // DOM order: Cancel | Save Metadata Only | Save & Rotate Seat. On phones
    // the CSS flips .wd-ic-actions to column-reverse, so the primary rotate
    // action sits closest to the thumb there too.
    actions.appendChild(cancelBtn);
    actions.appendChild(metadataBtn);
    actions.appendChild(rotateBtn);
    modal.appendChild(actions);

    var els = { cancelBtn: cancelBtn, metadataBtn: metadataBtn, rotateBtn: rotateBtn };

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
      resolve(result);
    }

    function onDocKeydown(ev) {
      if (!current || current.modal !== modal) return;
      var key = ev && ev.key;
      if (key === "Escape") {
        if (ev.preventDefault) ev.preventDefault();
        if (ev.stopPropagation) ev.stopPropagation();
        settle(RESULT_CANCEL);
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
      }
    }
    d.addEventListener("keydown", onDocKeydown, true);

    cancelBtn.addEventListener("click", function () { settle(RESULT_CANCEL); });
    metadataBtn.addEventListener("click", function () { settle(RESULT_METADATA); });
    rotateBtn.addEventListener("click", function () { settle(RESULT_ROTATE); });
    backdrop.addEventListener("click", function (ev) {
      if (ev && ev.target === backdrop) settle(RESULT_CANCEL);
    });

    current = {
      spec: nspec,
      backdrop: backdrop,
      modal: modal,
      els: els,
      prevFocus: prevFocus,
      settle: settle,
    };

    // Focus the least destructive entry point: Cancel.
    try { cancelBtn.focus(); } catch (_) {}
  }

  function askStackSwitch(spec) {
    return new Promise(function (resolve) {
      var d = doc();
      // Single instance: a second ask while one is open resolves "cancel" so
      // a double click can never arm two dialogs (and never double-fires the
      // save/rotate behind them).
      if (current || !d || !d.body) { resolve(RESULT_CANCEL); return; }
      var nspec = normalizeSpec(spec);
      try {
        openDialog(nspec, resolve);
      } catch (_) {
        current = null;
        resolve(RESULT_CANCEL);
      }
    });
  }

  function isOpen() { return Boolean(current); }

  function close() {
    if (current && typeof current.settle === "function") current.settle(RESULT_CANCEL);
  }

  global.WolfeDenLeadStackModal = {
    needsModal: needsModal,
    askStackSwitch: askStackSwitch,
    isOpen: isOpen,
    close: close,
    normalizeSpec: normalizeSpec,
    RESULTS: { ROTATE: RESULT_ROTATE, METADATA: RESULT_METADATA, CANCEL: RESULT_CANCEL },
  };
})(typeof window !== "undefined" ? window : globalThis);