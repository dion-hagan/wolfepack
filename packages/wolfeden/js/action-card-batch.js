/* ============================================================================
 * WolfeDen Batched Multi-Action-Card Decision Submission (wp-06a.95)
 *
 * Self-contained UMD module (`window.WolfeDenActionCardBatch`) that lets a
 * user stage decisions across 2+ pending `.action-card` elements inside the
 * same assistant turn and submit ONE combined chat reply instead of firing
 * separate interrupted turns.
 *
 * Design guarantees:
 * - Single pending card in a turn -> instant 1-click pass-through (unchanged).
 * - Zero `innerHTML` / `outerHTML` / `insertAdjacentHTML` / `document.write`.
 * - Zero DOM loss: existing `.action-card` nodes stay mounted and interactive
 *   until the combined submission completes.
 * - Strict local `/api/...` validation fallback when host validator is absent.
 * - Double-click safe (`submitting` lock) with per-card API error isolation.
 * ============================================================================ */
(function (root, factory) {
  "use strict";
  var api = factory();
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenActionCardBatch = api;
  }
}(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  var DEFAULT_TURN_SELECTOR = ".msg, .message, [data-msg-id], [data-turn-id]";
  var CARD_SELECTOR = ".action-card";
  var BAR_ATTR = "data-action-card-batch-bar";
  var BAR_SELECTOR = "[" + BAR_ATTR + "]";
  var OPT_SELECTOR = ".action-card-opt";
  var CHECK_OPT_SELECTOR = ".action-card-check-opt";
  var CHECKBOX_SELECTOR = ".action-card-checkbox";
  var NOTE_SELECTOR = ".action-card-note-input";
  var STATUS_SELECTOR = ".action-card-status";
  var ERROR_SELECTOR = ".action-card-error";
  var DECIDED_BANNER_SELECTOR = ".action-card-decided-banner";
  var CONTROLS_SELECTOR = ".action-card-opt, .action-card-btn, .action-card-checkbox, .action-card-note-input";

  var turnStateMap = new WeakMap();
  var defaultDeps = {};

  function safeStr(value) {
    return typeof value === "string" ? value.trim() : (value == null ? "" : String(value).trim());
  }

  function hasClass(el, className) {
    if (!el || !className) return false;
    if (el.classList && typeof el.classList.contains === "function") {
      return el.classList.contains(className);
    }
    var raw = typeof el.className === "string" ? el.className : "";
    return (" " + raw + " ").indexOf(" " + className + " ") !== -1;
  }

  function addClass(el, className) {
    if (!el || !className) return;
    if (el.classList && typeof el.classList.add === "function") {
      el.classList.add(className);
    }
  }

  function removeClass(el, className) {
    if (!el || !className) return;
    if (el.classList && typeof el.classList.remove === "function") {
      el.classList.remove(className);
    }
  }

  function toggleClass(el, className, force) {
    if (!el || !className) return;
    if (el.classList && typeof el.classList.toggle === "function") {
      el.classList.toggle(className, Boolean(force));
    } else if (force) {
      addClass(el, className);
    } else {
      removeClass(el, className);
    }
  }

  function getAttr(el, name) {
    if (!el || typeof el.getAttribute !== "function") return "";
    var v = el.getAttribute(name);
    return v == null ? "" : String(v);
  }

  function setAttr(el, name, value) {
    if (!el || typeof el.setAttribute !== "function") return;
    el.setAttribute(name, String(value));
  }

  function removeAttr(el, name) {
    if (!el || typeof el.removeAttribute !== "function") return;
    el.removeAttribute(name);
  }

  function hasAttr(el, name) {
    if (!el) return false;
    if (typeof el.hasAttribute === "function") return el.hasAttribute(name);
    if (typeof el.getAttribute === "function") return el.getAttribute(name) !== null;
    return false;
  }

  function matchesSimpleToken(el, token) {
    var t = token.trim();
    if (!t || !el || (el.nodeType !== undefined && el.nodeType !== 1)) return false;
    if (t.charAt(0) === ".") return hasClass(el, t.slice(1));
    if (t.charAt(0) === "[" && t.charAt(t.length - 1) === "]") {
      var inner = t.slice(1, -1).trim();
      var eq = inner.indexOf("=");
      if (eq === -1) return hasAttr(el, inner);
      var key = inner.slice(0, eq).trim();
      var val = inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
      return getAttr(el, key) === val;
    }
    return false;
  }

  function matchesSelector(el, selector) {
    if (!el || !selector) return false;
    if (typeof el.matches === "function") {
      try { return Boolean(el.matches(selector)); } catch (_) { /* fallback */ }
    }
    var parts = String(selector).split(",");
    for (var i = 0; i < parts.length; i++) {
      if (matchesSimpleToken(el, parts[i])) return true;
    }
    return false;
  }

  function getDoc(refEl, deps) {
    if (deps && deps.document) return deps.document;
    if (refEl && refEl.ownerDocument) return refEl.ownerDocument;
    if (typeof document !== "undefined") return document;
    return null;
  }

  function mergeDeps(deps) {
    var out = {};
    var k;
    for (k in defaultDeps) {
      if (Object.prototype.hasOwnProperty.call(defaultDeps, k) && defaultDeps[k] !== undefined) {
        out[k] = defaultDeps[k];
      }
    }
    if (deps && typeof deps === "object") {
      for (k in deps) {
        if (Object.prototype.hasOwnProperty.call(deps, k) && deps[k] !== undefined) {
          out[k] = deps[k];
        }
      }
    }
    return out;
  }

  function getTurnState(turnEl) {
    var st = turnStateMap.get(turnEl);
    if (!st) {
      st = {
        entries: new Map(),
        submitting: false,
        lastNotice: "",
        lastError: "",
        deps: {},
      };
      turnStateMap.set(turnEl, st);
    }
    return st;
  }

  function queryAll(rootEl, selector) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return [];
    var list = rootEl.querySelectorAll(selector);
    if (!list) return [];
    var out = [];
    for (var i = 0; i < list.length; i++) {
      if (list[i]) out.push(list[i]);
    }
    return out;
  }

  function queryOne(rootEl, selector) {
    if (!rootEl) return null;
    if (typeof rootEl.querySelector === "function") return rootEl.querySelector(selector);
    var all = queryAll(rootEl, selector);
    return all.length ? all[0] : null;
  }

  function findTurnContainer(cardEl, deps) {
    if (!cardEl) return null;
    var cfg = mergeDeps(deps);
    if (typeof cfg.getTurnContainer === "function") {
      var custom = cfg.getTurnContainer(cardEl);
      if (custom) return custom;
    }
    var selector = safeStr(cfg.turnSelector) || DEFAULT_TURN_SELECTOR;
    var node = cardEl.parentElement || cardEl.parentNode || null;
    while (node) {
      if (matchesSelector(node, selector)) return node;
      node = node.parentElement || node.parentNode || null;
    }
    return null;
  }

  function getCardKey(cardEl) {
    return safeStr(getAttr(cardEl, "data-action-card-key"))
      || safeStr(getAttr(cardEl, "data-card-key"))
      || safeStr(getAttr(cardEl, "data-card-id"));
  }

  function getCardId(card, cardKey) {
    var c = (card && typeof card === "object") ? card : {};
    return safeStr(c.id)
      || safeStr(c.card_id)
      || safeStr(c.commitment_id)
      || safeStr(c.key)
      || safeStr(cardKey);
  }

  function getCardTitle(card, cardEl, cardKey) {
    var c = (card && typeof card === "object") ? card : {};
    var fromCard = safeStr(c.title);
    if (fromCard) return fromCard;
    var fromAttr = safeStr(getAttr(cardEl, "data-action-card-title"));
    if (fromAttr) return fromAttr;
    var titleEl = queryOne(cardEl, ".action-card-title");
    var fromDom = titleEl ? safeStr(titleEl.textContent) : "";
    return fromDom || getCardId(c, cardKey) || "Untitled decision";
  }

  function resolveCardObject(cardEl, deps, cardKey) {
    var cfg = mergeDeps(deps);
    var key = cardKey || getCardKey(cardEl);
    if (typeof cfg.getCard === "function") {
      var fromHost = cfg.getCard(key, cardEl);
      if (fromHost && typeof fromHost === "object" && !Array.isArray(fromHost)) {
        return fromHost;
      }
    }
    var raw = getAttr(cardEl, "data-action-card-payload");
    if (raw) {
      try {
        var parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
      } catch (_) {
        /* ignore malformed payload */
      }
    }
    return null;
  }

  function readNoteFromCard(cardEl) {
    var noteInput = queryOne(cardEl, NOTE_SELECTOR);
    if (!noteInput || typeof noteInput.value !== "string") return "";
    return noteInput.value.trim();
  }

  function setCardStatusText(cardEl, text) {
    var el = queryOne(cardEl, STATUS_SELECTOR);
    if (el) el.textContent = String(text == null ? "" : text);
  }

  function setCardErrorText(cardEl, text) {
    var el = queryOne(cardEl, ERROR_SELECTOR);
    if (el) el.textContent = String(text == null ? "" : text);
  }

  function isCardPending(cardEl, deps) {
    if (!cardEl) return false;
    if (hasClass(cardEl, "is-decided") || hasClass(cardEl, "is-dismissed") || hasClass(cardEl, "is-invalid")) {
      return false;
    }
    var domState = safeStr(getAttr(cardEl, "data-action-state")).toLowerCase();
    if (domState === "decided" || domState === "dismissed" || domState === "invalid") {
      return false;
    }
    if (getAttr(cardEl, "data-action-inflight") === "1") return false;
    var cfg = mergeDeps(deps);
    if (typeof cfg.isCardPending === "function") {
      if (!cfg.isCardPending(cardEl)) return false;
    }
    var key = getCardKey(cardEl);
    if (key && typeof cfg.getCardState === "function") {
      var st = cfg.getCardState(key);
      if (st && (st.status === "decided" || st.status === "dismissed" || st.status === "invalid")) {
        return false;
      }
    }
    return true;
  }

  function getPendingCards(turnEl, deps) {
    if (!turnEl) return [];
    var cards = queryAll(turnEl, CARD_SELECTOR);
    var out = [];
    for (var i = 0; i < cards.length; i++) {
      if (out.indexOf(cards[i]) === -1 && isCardPending(cards[i], deps)) {
        out.push(cards[i]);
      }
    }
    return out;
  }

  function shouldBatchCard(cardEl, deps) {
    if (!cardEl) return false;
    var turnEl = findTurnContainer(cardEl, deps);
    if (!turnEl) return false;
    return getPendingCards(turnEl, deps).length >= 2;
  }

  function normalizeActionType(actionType) {
    var t = safeStr(actionType).toLowerCase();
    if (t === "select") return "option";
    if (t === "submit_multi") return "submit";
    if (t === "option" || t === "submit" || t === "dismiss") return t;
    return "";
  }

  function getOptionElementId(optEl) {
    return safeStr(getAttr(optEl, "data-option-id"))
      || safeStr(getAttr(optEl, "data-opt-id"))
      || safeStr(getAttr(optEl, "data-action-option-id"))
      || safeStr(optEl && optEl.value);
  }

  function defaultValidateApiAction(apiAction) {
    if (!apiAction || typeof apiAction !== "object" || Array.isArray(apiAction)) {
      return { ok: false, error: "api_action must be an object" };
    }
    var method = typeof apiAction.method === "string" ? apiAction.method.trim().toUpperCase() : "";
    var path = typeof apiAction.path === "string" ? apiAction.path.trim() : "";
    if (!method) return { ok: false, error: "api_action.method must be a non-empty string" };
    if (!path) return { ok: false, error: "api_action.path must be a non-empty string" };
    if (path.indexOf("://") !== -1 || path.indexOf("//") === 0 || /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(path)) {
      return { ok: false, error: "Blocked external or non-relative URL in api_action.path" };
    }
    if (path.indexOf("/api/") !== 0) {
      return { ok: false, error: "api_action.path must be a local /api/... path" };
    }
    if (/[\s\x00-\x1f\\?#]/.test(path) || path.indexOf("//") !== -1) {
      return { ok: false, error: "Blocked invalid characters in api_action.path" };
    }
    if (path.indexOf("..") !== -1 || /(^|\/)\.\.?(\/|$)/.test(path) || /(%2e|%2f|%5c|%00)/i.test(path)) {
      return { ok: false, error: "Blocked path traversal in api_action.path" };
    }
    var body = {};
    if (apiAction.body !== undefined && apiAction.body !== null) {
      if (typeof apiAction.body !== "object" || Array.isArray(apiAction.body)) {
        return { ok: false, error: "api_action.body must be an object" };
      }
      body = Object.assign({}, apiAction.body);
    }
    return {
      ok: true,
      method: method,
      path: path,
      body: body,
      label: method + " " + path,
    };
  }

  function validateApiAction(apiAction, deps) {
    var cfg = mergeDeps(deps);
    if (typeof cfg.validateActionCardApiAction === "function") {
      return cfg.validateActionCardApiAction(apiAction);
    }
    return defaultValidateApiAction(apiAction);
  }

  function readErrorResponse(res) {
    if (!res) return Promise.resolve("Request failed");
    if (res.ok) return Promise.resolve("");
    var readPromise;
    if (typeof res.text === "function") {
      readPromise = Promise.resolve().then(function () { return res.text(); }).catch(function () { return ""; });
      return readPromise.then(function (rawText) {
        var data = null;
        if (rawText) {
          try { data = JSON.parse(rawText); } catch (_) { data = null; }
        }
        var dataErr = data && (data.error || data.message || data.detail);
        if (dataErr) return String(dataErr);
        var trimmed = safeStr(rawText);
        if (trimmed) return trimmed.length > 300 ? trimmed.slice(0, 300) + "…" : trimmed;
        return "HTTP " + (res.status || 0);
      });
    }
    if (typeof res.json === "function") {
      return Promise.resolve().then(function () { return res.json(); }).catch(function () { return null; }).then(function (data) {
        var dataErr = data && (data.error || data.message || data.detail);
        if (dataErr) return String(dataErr);
        return "HTTP " + (res.status || 0);
      });
    }
    return Promise.resolve("HTTP " + (res.status || 0));
  }

  function applyCardStagedDom(cardEl, entry) {
    if (!cardEl) return;
    if (!entry) {
      removeClass(cardEl, "is-batch-staged");
      removeClass(cardEl, "is-batch-staged-dismiss");
      removeAttr(cardEl, "data-batch-staged");
      var clearOpts = queryAll(cardEl, OPT_SELECTOR);
      for (var c = 0; c < clearOpts.length; c++) {
        removeClass(clearOpts[c], "is-staged-choice");
        setAttr(clearOpts[c], "aria-pressed", "false");
      }
      var clearChecks = queryAll(cardEl, CHECK_OPT_SELECTOR);
      for (var cc = 0; cc < clearChecks.length; cc++) {
        removeClass(clearChecks[cc], "is-staged-choice");
      }
      return;
    }

    addClass(cardEl, "is-batch-staged");
    setAttr(cardEl, "data-batch-staged", entry.dismissed ? "dismiss" : "selected");
    toggleClass(cardEl, "is-batch-staged-dismiss", Boolean(entry.dismissed));

    var chosenIds = [];
    for (var i = 0; i < entry.selectedOptions.length; i++) {
      var o = entry.selectedOptions[i];
      if (o && o.id != null) chosenIds.push(String(o.id));
    }

    var opts = queryAll(cardEl, OPT_SELECTOR);
    for (var j = 0; j < opts.length; j++) {
      var optEl = opts[j];
      var oid = getOptionElementId(optEl);
      var isChosen = !entry.dismissed && oid !== "" && chosenIds.indexOf(oid) !== -1;
      toggleClass(optEl, "is-staged-choice", isChosen);
      setAttr(optEl, "aria-pressed", isChosen ? "true" : "false");
    }

    var checkRows = queryAll(cardEl, CHECK_OPT_SELECTOR);
    for (var k = 0; k < checkRows.length; k++) {
      var row = checkRows[k];
      var cb = queryOne(row, CHECKBOX_SELECTOR);
      var rowId = cb ? safeStr(cb.value) : getOptionElementId(row);
      var rowChosen = !entry.dismissed && rowId !== "" && chosenIds.indexOf(rowId) !== -1;
      toggleClass(row, "is-staged-choice", rowChosen);
    }

    if (entry.dismissed) {
      setCardStatusText(cardEl, "Staged to dismiss · ready to submit");
    } else if (entry.actionType === "submit" && entry.selectedOptions.length > 1) {
      setCardStatusText(cardEl, "Staged (" + entry.selectedOptions.length + ") · ready to submit");
    } else {
      setCardStatusText(cardEl, "Staged · ready to submit");
    }
    setCardErrorText(cardEl, "");
  }

  function bindNoteSyncListener(cardEl, turnEl, cardKey) {
    var noteInput = queryOne(cardEl, NOTE_SELECTOR);
    if (!noteInput || typeof noteInput.addEventListener !== "function") return;
    if (getAttr(noteInput, "data-batch-note-bound") === "1") return;
    setAttr(noteInput, "data-batch-note-bound", "1");
    noteInput.addEventListener("input", function () {
      var st = turnStateMap.get(turnEl);
      if (!st) return;
      var entry = st.entries.get(cardKey);
      if (!entry) return;
      entry.note = typeof noteInput.value === "string" ? noteInput.value.trim() : "";
      entry.updatedAt = Date.now();
    });
  }

  function getStagedEntries(turnEl, deps) {
    if (!turnEl) return [];
    var st = turnStateMap.get(turnEl);
    if (!st) return [];
    var pending = getPendingCards(turnEl, deps);
    var pendingKeys = new Map();
    for (var i = 0; i < pending.length; i++) {
      var pk = getCardKey(pending[i]);
      if (pk) pendingKeys.set(pk, pending[i]);
    }
    var ordered = [];
    for (var j = 0; j < pending.length; j++) {
      var key = getCardKey(pending[j]);
      if (key && st.entries.has(key)) {
        var entry = st.entries.get(key);
        entry.cardEl = pending[j];
        ordered.push(entry);
      }
    }
    // Prune entries whose cards are no longer pending.
    var toDelete = [];
    st.entries.forEach(function (_, k) {
      if (!pendingKeys.has(k)) toDelete.push(k);
    });
    for (var d = 0; d < toDelete.length; d++) {
      st.entries.delete(toDelete[d]);
    }
    return ordered;
  }

  function removeBatchBar(turnEl) {
    if (!turnEl) return;
    var bar = queryOne(turnEl, BAR_SELECTOR);
    if (!bar) return;
    if (typeof bar.remove === "function") {
      bar.remove();
    } else if (bar.parentNode && typeof bar.parentNode.removeChild === "function") {
      bar.parentNode.removeChild(bar);
    }
  }

  function renderOrUpdateBatchBar(turnEl, deps) {
    if (!turnEl) return null;
    var st = getTurnState(turnEl);
    if (deps && typeof deps === "object") {
      st.deps = mergeDeps(Object.assign({}, st.deps, deps));
    }
    var cfg = mergeDeps(st.deps);
    var pendingCards = getPendingCards(turnEl, cfg);
    if (pendingCards.length < 2) {
      removeBatchBar(turnEl);
      return null;
    }

    var stagedEntries = getStagedEntries(turnEl, cfg);
    var stagedCount = stagedEntries.length;
    var totalPending = pendingCards.length;
    var bar = queryOne(turnEl, BAR_SELECTOR);

    if (!bar) {
      var doc = getDoc(turnEl, cfg);
      if (!doc || typeof doc.createElement !== "function") return null;
      bar = doc.createElement("div");
      bar.className = "action-card-batch-bar";
      setAttr(bar, BAR_ATTR, "1");
      setAttr(bar, "role", "region");
      setAttr(bar, "aria-label", "Batched action card decisions");

      var meta = doc.createElement("div");
      meta.className = "action-card-batch-bar-meta";

      var countEl = doc.createElement("span");
      countEl.className = "action-card-batch-count";
      meta.appendChild(countEl);

      var statusEl = doc.createElement("span");
      statusEl.className = "action-card-batch-status";
      setAttr(statusEl, "role", "status");
      setAttr(statusEl, "aria-live", "polite");
      meta.appendChild(statusEl);

      var actions = doc.createElement("div");
      actions.className = "action-card-batch-bar-actions";

      var clearBtn = doc.createElement("button");
      clearBtn.type = "button";
      clearBtn.className = "action-card-batch-btn action-card-batch-clear";
      clearBtn.textContent = "Clear selections";
      if (typeof clearBtn.addEventListener === "function") {
        clearBtn.addEventListener("click", function () {
          clearTurnSelections(turnEl, st.deps);
        });
      }
      actions.appendChild(clearBtn);

      var submitBtn = doc.createElement("button");
      submitBtn.type = "button";
      submitBtn.className = "action-card-batch-btn action-card-batch-submit";
      if (typeof submitBtn.addEventListener === "function") {
        submitBtn.addEventListener("click", function () {
          submitBatch(turnEl, st.deps);
        });
      }
      actions.appendChild(submitBtn);

      bar.appendChild(meta);
      bar.appendChild(actions);

      var allCards = queryAll(turnEl, CARD_SELECTOR);
      var lastCard = allCards.length ? allCards[allCards.length - 1] : null;
      if (lastCard && lastCard.parentNode && typeof lastCard.parentNode.insertBefore === "function") {
        lastCard.parentNode.insertBefore(bar, lastCard.nextSibling || null);
      } else if (typeof turnEl.appendChild === "function") {
        turnEl.appendChild(bar);
      }
    }

    var countNode = queryOne(bar, ".action-card-batch-count");
    var statusNode = queryOne(bar, ".action-card-batch-status");
    var clearNode = queryOne(bar, ".action-card-batch-clear");
    var submitNode = queryOne(bar, ".action-card-batch-submit");

    if (countNode) {
      if (st.submitting) {
        countNode.textContent = "Sending " + stagedCount + " decision" + (stagedCount === 1 ? "" : "s") + "…";
      } else if (stagedCount === totalPending) {
        countNode.textContent = "Ready to send all " + totalPending;
      } else {
        countNode.textContent = stagedCount + " of " + totalPending + " staged";
      }
    }

    if (statusNode) {
      var msg = st.lastError || st.lastNotice || "";
      statusNode.textContent = msg;
      toggleClass(statusNode, "is-error", Boolean(st.lastError));
    }

    if (clearNode) {
      clearNode.disabled = st.submitting || stagedCount === 0;
    }

    if (submitNode) {
      submitNode.textContent = st.submitting
        ? "Submitting…"
        : ("Submit all decisions (" + stagedCount + "/" + totalPending + ")");
      submitNode.disabled = st.submitting || stagedCount === 0;
      toggleClass(submitNode, "is-ready", !st.submitting && stagedCount === totalPending && totalPending > 0);
    }

    toggleClass(bar, "is-submitting", Boolean(st.submitting));
    toggleClass(bar, "is-ready", !st.submitting && stagedCount === totalPending && totalPending > 0);
    setAttr(bar, "data-staged-count", String(stagedCount));
    setAttr(bar, "data-pending-count", String(totalPending));

    return bar;
  }

  function unstageCardChoice(cardEl, deps) {
    if (!cardEl) return { ok: false, skipped: true };
    var turnEl = findTurnContainer(cardEl, deps);
    if (!turnEl) return { ok: false, skipped: true };
    var cardKey = getCardKey(cardEl);
    var st = getTurnState(turnEl);
    if (cardKey) st.entries.delete(cardKey);
    applyCardStagedDom(cardEl, null);
    setCardStatusText(cardEl, "");
    setCardErrorText(cardEl, "");
    st.lastError = "";
    renderOrUpdateBatchBar(turnEl, deps);
    return {
      ok: true,
      unstaged: true,
      stagedCount: st.entries.size,
      pendingCount: getPendingCards(turnEl, deps).length,
    };
  }

  function stageCardChoice(cardEl, choice, deps) {
    if (!cardEl) return { ok: false, error: "Missing action card element" };
    var c = (choice && typeof choice === "object") ? choice : {};
    var cfg = mergeDeps(deps);
    var turnEl = findTurnContainer(cardEl, cfg);
    if (!turnEl) return { ok: false, error: "No owning turn container found" };
    var st = getTurnState(turnEl);
    if (st.submitting) return { ok: false, skipped: true, reason: "submitting" };

    var cardKey = safeStr(c.cardKey) || getCardKey(cardEl);
    if (!cardKey) return { ok: false, error: "Missing action card key" };

    var actionType = normalizeActionType(c.actionType);
    if (!actionType) return { ok: false, error: "Unsupported action type: " + String(c.actionType) };

    var card = (c.card && typeof c.card === "object" && !Array.isArray(c.card))
      ? c.card
      : (resolveCardObject(cardEl, cfg, cardKey) || {});
    var cardOptions = Array.isArray(card.options) ? card.options : [];
    var note = c.note !== undefined ? safeStr(c.note) : readNoteFromCard(cardEl);
    var selectedOptions = [];
    var dismissed = false;

    if (actionType === "dismiss") {
      dismissed = true;
    } else if (actionType === "option") {
      if (Array.isArray(c.selectedOptions) && c.selectedOptions.length) {
        selectedOptions = [c.selectedOptions[0]];
      } else {
        var wantId = safeStr(c.optionId);
        if (!wantId) return { ok: false, error: "Missing optionId" };
        var existing = st.entries.get(cardKey);
        if (
          c.toggleUnstage === true
          && existing
          && !existing.dismissed
          && existing.selectedOptions.length === 1
          && safeStr(existing.selectedOptions[0].id) === wantId
        ) {
          return unstageCardChoice(cardEl, cfg);
        }
        var found = null;
        for (var i = 0; i < cardOptions.length; i++) {
          if (cardOptions[i] && safeStr(cardOptions[i].id) === wantId) {
            found = cardOptions[i];
            break;
          }
        }
        selectedOptions = [found || { id: wantId, label: wantId }];
      }
    } else if (actionType === "submit") {
      if (Array.isArray(c.selectedOptions) && c.selectedOptions.length) {
        selectedOptions = c.selectedOptions.slice();
      } else {
        var checkedIds = Array.isArray(c.selectedIds) ? c.selectedIds.map(String) : [];
        if (!checkedIds.length) {
          var boxes = queryAll(cardEl, CHECKBOX_SELECTOR);
          for (var b = 0; b < boxes.length; b++) {
            if (boxes[b] && boxes[b].checked === true && boxes[b].value != null) {
              checkedIds.push(String(boxes[b].value));
            }
          }
        }
        if (!checkedIds.length) {
          var emptyMsg = "Select at least one option before staging.";
          setCardErrorText(cardEl, emptyMsg);
          return { ok: false, error: emptyMsg };
        }
        for (var o = 0; o < cardOptions.length; o++) {
          if (cardOptions[o] && checkedIds.indexOf(String(cardOptions[o].id)) !== -1) {
            selectedOptions.push(cardOptions[o]);
          }
        }
        if (!selectedOptions.length) {
          for (var cid = 0; cid < checkedIds.length; cid++) {
            selectedOptions.push({ id: checkedIds[cid], label: checkedIds[cid] });
          }
        }
      }
    }

    var entry = {
      cardKey: cardKey,
      cardId: getCardId(card, cardKey),
      cardTitle: getCardTitle(card, cardEl, cardKey),
      cardEl: cardEl,
      card: card,
      actionType: actionType,
      optionId: (!dismissed && selectedOptions.length === 1) ? safeStr(selectedOptions[0].id) : "",
      selectedOptions: selectedOptions,
      dismissed: dismissed,
      note: note,
      apiResults: [],
      apiErrors: [],
      updatedAt: Date.now(),
    };

    st.entries.set(cardKey, entry);
    st.lastError = "";
    st.lastNotice = "";
    applyCardStagedDom(cardEl, entry);
    bindNoteSyncListener(cardEl, turnEl, cardKey);
    renderOrUpdateBatchBar(turnEl, cfg);

    return {
      ok: true,
      staged: true,
      entry: entry,
      stagedCount: getStagedEntries(turnEl, cfg).length,
      pendingCount: getPendingCards(turnEl, cfg).length,
    };
  }

  function clearTurnSelections(turnEl, deps) {
    if (!turnEl) return { ok: false, skipped: true };
    var cfg = mergeDeps(deps);
    var st = getTurnState(turnEl);
    if (st.submitting) return { ok: false, skipped: true, reason: "submitting" };

    st.entries.forEach(function (entry) {
      if (entry && entry.cardEl) {
        applyCardStagedDom(entry.cardEl, null);
        setCardStatusText(entry.cardEl, "");
        setCardErrorText(entry.cardEl, "");
      }
    });
    var cards = queryAll(turnEl, CARD_SELECTOR);
    for (var i = 0; i < cards.length; i++) {
      if (hasAttr(cards[i], "data-batch-staged")) {
        applyCardStagedDom(cards[i], null);
        setCardStatusText(cards[i], "");
        setCardErrorText(cards[i], "");
      }
    }
    st.entries.clear();
    st.lastError = "";
    st.lastNotice = "";
    renderOrUpdateBatchBar(turnEl, cfg);
    return { ok: true, cleared: true, pendingCount: getPendingCards(turnEl, cfg).length };
  }

  function buildSingleDecisionText(entry, deps) {
    var cfg = mergeDeps(deps);
    if (entry.dismissed) {
      return "Decision (" + entry.cardTitle + "): Dismissed"
        + (entry.note ? "\n\nNote: " + entry.note : "");
    }
    if (typeof cfg.buildActionCardReplyText === "function") {
      return String(cfg.buildActionCardReplyText(entry.card, entry.selectedOptions, entry.note) || "");
    }
    var opts = entry.selectedOptions || [];
    if (!opts.length) return "";
    var text;
    if (opts.length === 1) {
      text = "Decision (" + entry.cardTitle + "): " + String(opts[0].label || opts[0].id || "");
    } else {
      text = "Decision (" + entry.cardTitle + "):\n" + opts.map(function (o) {
        return "- " + String(o.label || o.id || "");
      }).join("\n");
    }
    if (entry.note) text += "\n\nNote: " + entry.note;
    return text;
  }

  function formatApiSummary(apiResults) {
    if (!Array.isArray(apiResults) || !apiResults.length) return "";
    var parts = [];
    for (var i = 0; i < apiResults.length; i++) {
      var r = apiResults[i];
      if (!r) continue;
      parts.push((r.label || (r.method + " " + r.path)) + (r.ok ? " (ok)" : " (failed)"));
    }
    return parts.join(", ");
  }

  function buildCombinedDecisionReply(entries, deps) {
    var list = Array.isArray(entries) ? entries : [];
    var cfg = mergeDeps(deps);
    var totalPending = (typeof cfg.totalPending === "number" && cfg.totalPending >= list.length)
      ? cfg.totalPending
      : list.length;
    var lines = ["Decisions (" + list.length + "/" + totalPending + "):"];
    var decisions = [];

    for (var i = 0; i < list.length; i++) {
      var e = list[i];
      var idPart = e.cardId ? " [" + e.cardId + "]" : "";
      lines.push("- " + e.cardTitle + idPart + ":");

      var optionPayload = [];
      if (e.dismissed) {
        lines.push("  Choice: Dismissed");
      } else {
        var opts = Array.isArray(e.selectedOptions) ? e.selectedOptions : [];
        var labels = [];
        for (var j = 0; j < opts.length; j++) {
          var o = opts[j] || {};
          var oid = safeStr(o.id);
          var olabel = safeStr(o.label) || oid;
          labels.push(oid ? olabel + " (" + oid + ")" : olabel);
          optionPayload.push({
            id: oid,
            label: olabel,
            style: o.style || "secondary",
            reply_text: safeStr(o.reply_text),
          });
        }
        lines.push((opts.length > 1 ? "  Choices: " : "  Choice: ") + labels.join(", "));
      }

      if (e.note) {
        lines.push("  Note: " + e.note);
      }

      var apiSummary = formatApiSummary(e.apiResults);
      if (apiSummary) {
        lines.push("  API: " + apiSummary);
      }

      var decisionMeta = null;
      if (!e.dismissed && typeof cfg.buildActionCardDecisionMeta === "function") {
        var singleText = buildSingleDecisionText(e, cfg);
        decisionMeta = cfg.buildActionCardDecisionMeta(e.card, e.selectedOptions, e.note, singleText);
      }

      decisions.push({
        card_key: e.cardKey,
        card_id: e.cardId,
        card_title: e.cardTitle,
        category: (e.card && e.card.category) || "decision",
        dismissed: Boolean(e.dismissed),
        multi_select: e.actionType === "submit" || optionPayload.length > 1,
        options: optionPayload,
        note: e.note || "",
        api_results: Array.isArray(e.apiResults) ? e.apiResults.slice() : [],
        api_errors: Array.isArray(e.apiErrors) ? e.apiErrors.slice() : [],
        decision_meta: decisionMeta,
      });
    }

    var replyText = lines.join("\n");
    var combinedMeta = {
      batch: true,
      count: list.length,
      total_pending: totalPending,
      decisions: decisions,
      raw_reply_text: replyText,
    };
    return { replyText: replyText, combinedMeta: combinedMeta };
  }

  function applyFallbackConfirmedDom(cardEl, stateObj) {
    if (!cardEl) return;
    var isDecided = stateObj && stateObj.status === "decided";
    var isDismissed = stateObj && stateObj.status === "dismissed";
    toggleClass(cardEl, "is-decided", isDecided);
    toggleClass(cardEl, "is-dismissed", isDismissed);
    removeAttr(cardEl, "data-action-inflight");
    var controls = queryAll(cardEl, CONTROLS_SELECTOR);
    for (var i = 0; i < controls.length; i++) {
      controls[i].disabled = true;
    }
    var label = isDismissed
      ? "Dismissed"
      : ("Decided: " + ((stateObj.optionLabels || []).join(", ") || "Confirmed"));
    var banner = queryOne(cardEl, DECIDED_BANNER_SELECTOR);
    if (banner) banner.textContent = label;
    setCardStatusText(cardEl, label);
    setCardErrorText(cardEl, "");
  }

  async function executeEntryApiActions(entry, cfg, fetchImpl) {
    var priorOk = Array.isArray(entry.apiResults)
      ? entry.apiResults.filter(function (r) { return r && r.ok === true; })
      : [];
    var carriedResults = [];
    entry.apiErrors = [];
    if (entry.dismissed) {
      entry.apiResults = [];
      return { ok: true, results: [], errors: [] };
    }

    var opts = Array.isArray(entry.selectedOptions) ? entry.selectedOptions : [];
    var validated = [];
    for (var i = 0; i < opts.length; i++) {
      var opt = opts[i];
      if (!opt || !opt.api_action) continue;
      var v = validateApiAction(opt.api_action, cfg);
      if (!v || !v.ok) {
        var blockMsg = (v && v.error) ? v.error : "Blocked invalid API action";
        entry.apiResults = priorOk.slice();
        entry.apiErrors.push(blockMsg);
        setCardErrorText(entry.cardEl, blockMsg);
        return { ok: false, blocked: true, results: priorOk.slice(), errors: entry.apiErrors.slice() };
      }
      validated.push(v);
    }

    if (!validated.length) {
      entry.apiResults = [];
      return { ok: true, results: [], errors: [] };
    }
    if (!fetchImpl) {
      var noFetchMsg = "API action unavailable (fetch is missing)";
      entry.apiResults = priorOk.slice();
      entry.apiErrors.push(noFetchMsg);
      setCardErrorText(entry.cardEl, noFetchMsg);
      return { ok: false, results: priorOk.slice(), errors: entry.apiErrors.slice() };
    }

    entry.apiResults = carriedResults;
    for (var j = 0; j < validated.length; j++) {
      var act = validated[j];
      var keptIdx = -1;
      for (var p = 0; p < priorOk.length; p++) {
        if (priorOk[p] && priorOk[p].method === act.method && priorOk[p].path === act.path) {
          keptIdx = p;
          break;
        }
      }
      if (keptIdx !== -1) {
        carriedResults.push(priorOk.splice(keptIdx, 1)[0]);
        continue;
      }
      try {
        var res = await fetchImpl(act.path, {
          method: act.method,
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(act.body),
        });
        var errMsg = await readErrorResponse(res);
        if (errMsg) {
          var fullErr = (act.label || act.path) + ": " + errMsg;
          entry.apiErrors.push(fullErr);
          entry.apiResults.push({
            label: act.label || (act.method + " " + act.path),
            method: act.method,
            path: act.path,
            ok: false,
            error: errMsg,
          });
          setCardErrorText(entry.cardEl, fullErr);
          return { ok: false, results: entry.apiResults.slice(), errors: entry.apiErrors.slice() };
        }
        var data = null;
        if (res && typeof res.json === "function") {
          try { data = await res.json(); } catch (_) { data = null; }
        }
        entry.apiResults.push({
          label: act.label || (act.method + " " + act.path),
          method: act.method,
          path: act.path,
          ok: true,
          status: res ? res.status : 200,
          data: data,
        });
      } catch (err) {
        var caughtMsg = (err && err.message) ? err.message : "API request failed";
        var fullCaught = (act.label || act.path) + ": " + caughtMsg;
        entry.apiErrors.push(fullCaught);
        entry.apiResults.push({
          label: act.label || (act.method + " " + act.path),
          method: act.method,
          path: act.path,
          ok: false,
          error: caughtMsg,
        });
        setCardErrorText(entry.cardEl, fullCaught);
        return { ok: false, results: entry.apiResults.slice(), errors: entry.apiErrors.slice() };
      }
    }

    setCardStatusText(entry.cardEl, "Applied: " + formatApiSummary(entry.apiResults));
    return { ok: true, results: entry.apiResults.slice(), errors: [] };
  }

  async function submitBatch(turnEl, deps) {
    if (!turnEl) return { ok: false, error: "Missing turn container" };
    var st = getTurnState(turnEl);
    if (st.submitting) return { ok: false, skipped: true, reason: "submitting" };

    var cfg = mergeDeps(Object.assign({}, st.deps, deps || {}));
    st.deps = cfg;

    var pendingCards = getPendingCards(turnEl, cfg);
    var entries = getStagedEntries(turnEl, cfg);
    if (!entries.length) {
      st.lastError = "Select at least one decision before submitting.";
      renderOrUpdateBatchBar(turnEl, cfg);
      return { ok: false, skipped: true, reason: "empty" };
    }

    // Refresh notes from live inputs right before sending.
    for (var n = 0; n < entries.length; n++) {
      var noteEl = queryOne(entries[n].cardEl, NOTE_SELECTOR);
      if (noteEl && typeof noteEl.value === "string") {
        entries[n].note = noteEl.value.trim();
      }
    }

    st.submitting = true;
    st.lastError = "";
    st.lastNotice = "";
    renderOrUpdateBatchBar(turnEl, cfg);

    var fetchImpl = cfg.fetchImpl || (typeof fetch === "function" ? fetch : null);
    var deliverable = [];
    var failed = [];
    var allApiResults = [];
    var allApiErrors = [];

    for (var i = 0; i < entries.length; i++) {
      var entry = entries[i];
      var apiOutcome = await executeEntryApiActions(entry, cfg, fetchImpl);
      if (apiOutcome.results.length) {
        allApiResults = allApiResults.concat(apiOutcome.results);
      }
      if (apiOutcome.ok) {
        deliverable.push(entry);
      } else {
        failed.push(entry);
        allApiErrors = allApiErrors.concat(apiOutcome.errors);
      }
    }

    if (!deliverable.length) {
      st.submitting = false;
      st.lastError = allApiErrors.length
        ? ("Fix API error(s) before submitting: " + allApiErrors[0])
        : "No valid decisions could be submitted.";
      renderOrUpdateBatchBar(turnEl, cfg);
      return {
        ok: false,
        error: st.lastError,
        submittedCount: 0,
        failedCount: failed.length,
        apiResults: allApiResults,
        apiErrors: allApiErrors,
      };
    }

    var built = buildCombinedDecisionReply(
      deliverable,
      Object.assign({}, cfg, { totalPending: pendingCards.length })
    );

    if (typeof cfg.sendCombinedReply !== "function") {
      st.submitting = false;
      st.lastError = "sendCombinedReply handler is unavailable.";
      renderOrUpdateBatchBar(turnEl, cfg);
      return {
        ok: false,
        error: st.lastError,
        replyText: built.replyText,
        combinedMeta: built.combinedMeta,
      };
    }

    var sendResult;
    try {
      sendResult = await cfg.sendCombinedReply(built.replyText, built.combinedMeta);
    } catch (err) {
      st.submitting = false;
      st.lastError = (err && err.message) ? err.message : "Failed to send combined decisions.";
      renderOrUpdateBatchBar(turnEl, cfg);
      return {
        ok: false,
        error: st.lastError,
        apiResults: allApiResults,
        apiErrors: allApiErrors,
      };
    }

    if (sendResult && typeof sendResult === "object" && sendResult.ok === false) {
      st.submitting = false;
      st.lastError = sendResult.error
        ? String(sendResult.error)
        : "Failed to send combined decisions.";
      renderOrUpdateBatchBar(turnEl, cfg);
      return {
        ok: false,
        error: st.lastError,
        sendResult: sendResult,
        apiResults: allApiResults,
        apiErrors: allApiErrors,
      };
    }

    for (var s = 0; s < deliverable.length; s++) {
      var doneEntry = deliverable[s];
      var optionIds = doneEntry.selectedOptions.map(function (o) { return String(o.id || ""); });
      var optionLabels = doneEntry.selectedOptions.map(function (o) { return String(o.label || o.id || ""); });
      var apiPathStr = (doneEntry.apiResults || [])
        .filter(function (r) { return r && r.ok; })
        .map(function (r) { return r.method + " " + r.path; })
        .join(", ");
      var stateObj = doneEntry.dismissed
        ? {
            status: "dismissed",
            optionIds: [],
            optionLabels: [],
            note: doneEntry.note,
            mode: "dismiss",
            apiPath: "",
            updatedAt: Date.now(),
          }
        : {
            status: "decided",
            optionIds: optionIds,
            optionLabels: optionLabels,
            note: doneEntry.note,
            mode: doneEntry.actionType === "submit" ? "multi" : "single",
            apiPath: apiPathStr,
            queued: Boolean(sendResult && sendResult.queued),
            updatedAt: Date.now(),
          };

      applyCardStagedDom(doneEntry.cardEl, null);
      if (typeof cfg.markCardConfirmed === "function") {
        cfg.markCardConfirmed(doneEntry.cardEl, stateObj, doneEntry);
      } else {
        applyFallbackConfirmedDom(doneEntry.cardEl, stateObj);
      }
      if (typeof cfg.syncTwins === "function") {
        cfg.syncTwins(doneEntry.cardKey, stateObj, doneEntry.cardEl);
      }
      st.entries.delete(doneEntry.cardKey);
    }

    st.submitting = false;
    if (failed.length) {
      st.lastError = "Submitted " + deliverable.length + "; " + failed.length + " card(s) need attention.";
      st.lastNotice = "";
    } else {
      st.lastError = "";
      st.lastNotice = "Submitted " + deliverable.length + " decision" + (deliverable.length === 1 ? "" : "s") + ".";
    }
    renderOrUpdateBatchBar(turnEl, cfg);

    return {
      ok: true,
      submittedCount: deliverable.length,
      failedCount: failed.length,
      totalPending: pendingCards.length,
      replyText: built.replyText,
      combinedMeta: built.combinedMeta,
      sendResult: sendResult,
      apiResults: allApiResults,
      apiErrors: allApiErrors,
    };
  }

  function maybeHandleAction(cardEl, actionType, optionId, opts, deps) {
    var options = (opts && typeof opts === "object") ? opts : {};
    var cfg = mergeDeps(deps);
    if (!shouldBatchCard(cardEl, cfg)) {
      return { handled: false, batched: false };
    }
    var result = stageCardChoice(cardEl, {
      actionType: actionType,
      optionId: optionId,
      selectedOptions: options.selectedOptions,
      selectedIds: options.selectedIds,
      note: options.note,
      card: options.card,
      cardKey: options.cardKey,
      toggleUnstage: options.toggleUnstage,
    }, cfg);
    return Object.assign({ handled: true, batched: true }, result);
  }

  function createDefaultHostDeps(host) {
    var h = (host && typeof host === "object") ? host : {};
    var opts = (h.options && typeof h.options === "object") ? h.options : {};
    var reg = h.actionCardRegistry;
    var fetchImpl = opts.fetchImpl || h.fetchImpl || (typeof fetch === "function" ? fetch : null);
    function getThreadId(cardEl) {
      var ref = cardEl || h.cardEl || opts.cardEl || null;
      var key = ref ? getCardKey(ref) : "";
      var regEntry = (reg && typeof reg.get === "function" && key) ? reg.get(key) : null;
      var rawTid = (regEntry && typeof regEntry.threadId === "string" && regEntry.threadId)
        || (ref ? getAttr(ref, "data-action-thread-id") : "")
        || "";
      return (typeof h.getActionCardThreadId === "function")
        ? h.getActionCardThreadId(rawTid)
        : safeStr(rawTid);
    }
    return {
      fetchImpl: fetchImpl,
      getCard: function (key) {
        var regEntry = (reg && typeof reg.get === "function" && key) ? reg.get(key) : null;
        return (regEntry && regEntry.card && typeof regEntry.card === "object") ? regEntry.card : null;
      },
      getCardState: typeof h.getActionCardState === "function" ? h.getActionCardState : undefined,
      isCardPending: function (cardEl) {
        if (!h.inFlight || typeof h.inFlight.has !== "function") return true;
        var key = getCardKey(cardEl);
        return !key || !h.inFlight.has(key);
      },
      validateActionCardApiAction: typeof h.validateActionCardApiAction === "function"
        ? h.validateActionCardApiAction
        : undefined,
      buildActionCardReplyText: typeof h.buildActionCardReplyText === "function"
        ? h.buildActionCardReplyText
        : undefined,
      buildActionCardDecisionMeta: typeof h.buildActionCardDecisionMeta === "function"
        ? h.buildActionCardDecisionMeta
        : undefined,
      markCardConfirmed: function (cardEl, stateObj, entry) {
        var key = (entry && entry.cardKey) || getCardKey(cardEl);
        if (typeof h.setActionCardState === "function" && key) {
          h.setActionCardState(key, stateObj);
        }
        if (typeof h.applyActionCardConfirmedDom === "function") {
          h.applyActionCardConfirmedDom(cardEl, stateObj);
        } else {
          applyFallbackConfirmedDom(cardEl, stateObj);
        }
      },
      syncTwins: typeof h.syncActionCardTwins === "function" ? h.syncActionCardTwins : undefined,
      sendCombinedReply: async function (replyText, combinedMeta) {
        if (typeof opts.sendReplyImpl === "function") {
          await opts.sendReplyImpl(replyText, combinedMeta);
          return { ok: true, queued: false };
        }
        var decisions = (combinedMeta && Array.isArray(combinedMeta.decisions)) ? combinedMeta.decisions : [];
        var first = decisions[0] || {};
        var replyThreadId = getThreadId(h.cardEl || opts.cardEl || null);
        if (!replyThreadId) {
          return { ok: false, error: "No active thread to send decision reply" };
        }
        var metaArg = {
          cardKey: first.card_key || "",
          cardId: first.card_id || "",
          decisionMeta: combinedMeta,
        };
        if (typeof h.isTargetBusy === "function" && h.isTargetBusy(replyThreadId, opts)) {
          var qBusy = typeof h.enqueueReply === "function"
            ? h.enqueueReply(replyThreadId, replyText, metaArg, opts)
            : null;
          if (!qBusy) return { ok: false, error: "Message queue unavailable" };
          return { ok: true, queued: true, queueKey: qBusy.queueKey, queuePosition: qBusy.position };
        }
        if (!fetchImpl) return { ok: false, error: "fetch is unavailable" };
        var replyBody = { message: replyText, decision_meta: combinedMeta };
        var replyRes = await fetchImpl("/api/sessions/" + encodeURIComponent(replyThreadId) + "/reply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(replyBody),
        });
        var parsed;
        if (typeof h.readReplyResponse === "function") {
          parsed = await h.readReplyResponse(replyRes);
        } else {
          var errText = await readErrorResponse(replyRes);
          parsed = { ok: !errText, status: replyRes ? Number(replyRes.status || 0) : 0, error: errText, data: null };
        }
        if (parsed && parsed.ok) {
          if (typeof h.pollActive === "function") {
            try { h.pollActive(true); } catch (_) {}
          }
          return { ok: true, queued: false };
        }
        if (typeof h.isBusyResponse === "function" && h.isBusyResponse(parsed.status, parsed.data, parsed.error)) {
          var qConflict = typeof h.enqueueReply === "function"
            ? h.enqueueReply(replyThreadId, replyText, metaArg, opts)
            : null;
          if (!qConflict) return { ok: false, error: parsed.error || "Message queue unavailable" };
          return { ok: true, queued: true, queueKey: qConflict.queueKey, queuePosition: qConflict.position };
        }
        if (typeof h.isShiftRotatedResponse === "function" && h.isShiftRotatedResponse(parsed.status, parsed.data)) {
          var liveTarget = safeStr((parsed.data && (parsed.data.live_target_id || parsed.data.rotated_to)) || "");
          if (liveTarget && liveTarget !== replyThreadId) {
            var qRot = typeof h.enqueueReply === "function"
              ? h.enqueueReply(liveTarget, replyText, metaArg, opts)
              : null;
            if (!qRot) return { ok: false, error: parsed.error || "Message queue unavailable" };
            return { ok: true, queued: true, queueKey: qRot.queueKey, queuePosition: qRot.position };
          }
        }
        return { ok: false, error: (parsed && parsed.error) ? parsed.error : "Failed to send combined decisions." };
      },
    };
  }

  function configure(deps) {
    defaultDeps = mergeDeps(deps);
    return api;
  }

  function installDelegatedBatchInterceptor(deps) {
    var bound = mergeDeps(deps);
    return {
      shouldBatchCard: function (cardEl) { return shouldBatchCard(cardEl, bound); },
      stageCardChoice: function (cardEl, choice) { return stageCardChoice(cardEl, choice, bound); },
      unstageCardChoice: function (cardEl) { return unstageCardChoice(cardEl, bound); },
      clearTurnSelections: function (turnEl) { return clearTurnSelections(turnEl, bound); },
      renderOrUpdateBatchBar: function (turnEl) { return renderOrUpdateBatchBar(turnEl, bound); },
      buildCombinedDecisionReply: function (entries, extra) {
        return buildCombinedDecisionReply(entries, Object.assign({}, bound, extra || {}));
      },
      submitBatch: function (turnEl, extra) {
        return submitBatch(turnEl, Object.assign({}, bound, extra || {}));
      },
      maybeHandleAction: function (cardEl, actionType, optionId, opts) {
        return maybeHandleAction(cardEl, actionType, optionId, opts, bound);
      },
    };
  }

  var api = {
    configure: configure,
    createDefaultHostDeps: createDefaultHostDeps,
    findTurnContainer: findTurnContainer,
    getPendingCards: getPendingCards,
    getStagedEntries: getStagedEntries,
    shouldBatchCard: shouldBatchCard,
    stageCardChoice: stageCardChoice,
    unstageCardChoice: unstageCardChoice,
    clearTurnSelections: clearTurnSelections,
    renderOrUpdateBatchBar: renderOrUpdateBatchBar,
    buildCombinedDecisionReply: buildCombinedDecisionReply,
    submitBatch: submitBatch,
    validateApiAction: validateApiAction,
    maybeHandleAction: maybeHandleAction,
    installDelegatedBatchInterceptor: installDelegatedBatchInterceptor,
  };

  return api;
}));
