/* ==========================================================================
   shift-continuity.js — Shift divider + prior-shift continuity (wp-06a.47)
   + Wolf GIF restart cards (wp-06a.52)
   ==========================================================================
   Companion to css/shift-continuity.css. Keeps internal session prompts
   (bootstrap contracts, Pulse checkpoints, rotation/compaction handoff
   envelopes) out of chat bubbles, renders the minimal shift-divider pill in
   place of the old bulky rotation notice, and hydrates a read-only preview
   of the previous shift's last exchange above the divider. wp-06a.52 adds
   the Wolf GIF restart card: Pulse auto-resume and graceful-server-restart
   prompts render as one cozy card (autoplaying GIF, caption, viewer-local
   timestamp, collapsed Details with the raw text) instead of a raw dump.

   Design constraints honoured here:
   - Mirrors packages/wolfeden/shift_prompt_visibility.py rules so cached and
     legacy transcripts (stored before server-side annotation) are cleaned
     retroactively on the client. Legitimate traffic is NEVER hidden: Bridge
     dispatches, Beta callbacks, decision responses and real human messages
     ride through untouched.
   - The prior-shift preview never touches state.threadItems/state.totalItems,
     renders zero interactive controls, and is idempotent per
     (activeId, priorId) with a monotonic request sequence so fast thread
     switches can never stamp stale messages.
   - UMD tail so tests can require() the pure helpers in Node.
   ========================================================================== */
(function () {
  "use strict";

  var root = typeof window !== "undefined" ? window
    : (typeof globalThis !== "undefined" ? globalThis : {});

  /* Wrapper markers — keep in sync with shift_prompt_visibility.py. */
  var BOOTSTRAP_MARKER = "[Session Bootstrap]";
  var BOOTSTRAP_END_MARKER = "[/Session Bootstrap]";
  var SESSION_CONTEXT_MARKER = "[Session Context]";
  var SESSION_CONTEXT_END_MARKER = "[/Session Context]";
  var INIT_REMINDER_MARKER = "[Session Init Reminder]";
  var CLEAR_HANDOFF_MARKER = "[Clear Handoff]";
  var COMPACTED_CONTEXT_HEADING = "# Compacted Context";
  var PULSE_AUTO_RESUME_PREFIX = "[Pulse Auto-Resume";
  /* wp-06a.52: seat/standing-rule preamble wrappers + restart dispatches. */
  var ALPHA_STANDING_RULE_MARKER = "[ALPHA STANDING RULE";
  var DEN_LEAD_SEAT_MARKER = "[WolfeDen Den Lead Seat";
  var PROJECT_SEAT_MARKERS = ["[Project Lead Alpha Seat]", "[Project Lead Seat"];
  /* Line-anchored so prose mentions never card. The optional "subject:" prefix
     and one-or-two "**" cover the raw envelope line and the distilled body
     ("**<subject>**\n\n<body>") the transcript parser builds. */
  var SERVER_RESTART_RE = /(?:^|\n)[ \t]*(?:subject:[ \t]*)?\*{0,2}Graceful[ \t]+Server[ \t]+Restart[ \t]+Requested\b/i;
  var ENVELOPE_PREFIXES = [
    "This is a fresh shift automatically rotated",
    "This conversation was compacted in place",
    "This session was cleared in place",
    "Context was just compacted/rotated"
  ];
  var USER_MESSAGE_MARKERS = [
    "\n\nUser message:\n",
    "\n\nContinue from here with the message below.\n\n"
  ];
  var PROTECTED_TEXT_RE = /^\s*\[\s*(Cross-Project\s+Bridge|Beta\s+Completed|Session\s+Idle|Ready\s+Queue\s+Auto-Wake)\b/i;
  var PULSE_BANNER_RE = /^\s*\[Pulse:[^\]\n]*\][ \t]*\r?\n?/;
  var PROTECTED_SENDER_TYPES = {
    beta_callback: 1, bridge_dispatch: 1, bridge_reply: 1, mention_consult: 1
  };
  /* Protected senders are only hidden for purely-system payloads. */
  var PROTECTED_HIDEABLE_KINDS = { bootstrap: 1, pulse_resume: 1, server_restart: 1 };
  /* Sentinel: an envelope frame exists but carries no real user message. */
  var ENVELOPE_NO_MESSAGE = { envelopeNoMessage: true };

  function _hasDoc() {
    return typeof document !== "undefined" && document
      && typeof document.createElement === "function";
  }

  function _extractEnvelopeUserMessage(text) {
    var probe = String(text || "").replace(/^\s+/, "");
    var isEnvelope = false;
    var i;
    for (i = 0; i < ENVELOPE_PREFIXES.length; i++) {
      if (probe.indexOf(ENVELOPE_PREFIXES[i]) === 0) { isEnvelope = true; break; }
    }
    if (!isEnvelope) return null;
    var bestIdx = -1;
    var bestLen = 0;
    for (i = 0; i < USER_MESSAGE_MARKERS.length; i++) {
      var idx = probe.lastIndexOf(USER_MESSAGE_MARKERS[i]);
      if (idx > bestIdx) {
        bestIdx = idx;
        bestLen = USER_MESSAGE_MARKERS[i].length;
      }
    }
    if (bestIdx < 0) return ENVELOPE_NO_MESSAGE;
    return probe.slice(bestIdx + bestLen);
  }

  function _stripBulletBlock(text) {
    var lines = String(text || "").split("\n");
    var idx = 1;
    while (idx < lines.length) {
      var line = lines[idx];
      if (!line.trim()) break;
      if (/^\s*-/.test(line)) { idx += 1; continue; }
      break;
    }
    return lines.slice(idx).join("\n");
  }

  /* Generic preamble-block stripper: drops a leading marker line plus its
     contiguous non-blank lines (wp-06a.52 reuses it for seat wrappers). */
  function _stripNoteBlock(text) {
    var lines = String(text || "").split("\n");
    var idx = 1;
    while (idx < lines.length && lines[idx].trim()) idx += 1;
    return lines.slice(idx).join("\n");
  }

  function _isProjectSeatMarker(line) {
    for (var i = 0; i < PROJECT_SEAT_MARKERS.length; i++) {
      if (line.indexOf(PROJECT_SEAT_MARKERS[i]) === 0) return true;
    }
    return false;
  }

  function _stripLeadingWrappers(text) {
    var current = String(text || "");
    var kind = "";
    for (var guard = 0; guard < 24; guard++) {  // Bounded: each pass shrinks or breaks.
      var env = _extractEnvelopeUserMessage(current);
      if (env === ENVELOPE_NO_MESSAGE) return { hidden: true, text: "", kind: "rotation_handoff" };
      if (env !== null) {
        var extracted = String(env).replace(/^\s+/, "").replace(/\s+$/, "");
        if (!extracted) return { hidden: true, text: "", kind: "rotation_handoff" };
        current = extracted;
        continue;
      }
      if (current.indexOf(BOOTSTRAP_MARKER) === 0) {
        var bEnd = current.indexOf(BOOTSTRAP_END_MARKER, BOOTSTRAP_MARKER.length);
        current = bEnd >= 0 ? current.slice(bEnd + BOOTSTRAP_END_MARKER.length) : "";
        kind = "bootstrap";
        continue;
      }
      if (current.indexOf(SESSION_CONTEXT_MARKER) === 0) {
        var cEnd = current.indexOf(SESSION_CONTEXT_END_MARKER, SESSION_CONTEXT_MARKER.length);
        current = cEnd >= 0 ? current.slice(cEnd + SESSION_CONTEXT_END_MARKER.length) : "";
        kind = "bootstrap";
        continue;
      }
      if (current.indexOf(INIT_REMINDER_MARKER) === 0) {
        current = _stripBulletBlock(current);
        kind = "bootstrap";
        continue;
      }
      if (current.indexOf(CLEAR_HANDOFF_MARKER) === 0) {
        current = _stripNoteBlock(current);
        kind = "rotation_handoff";
        continue;
      }
      if (current.indexOf(ALPHA_STANDING_RULE_MARKER) === 0
          || current.indexOf(DEN_LEAD_SEAT_MARKER) === 0
          || _isProjectSeatMarker(current)) {
        current = _stripNoteBlock(current);
        kind = "bootstrap";
        continue;
      }
      var pm = PULSE_BANNER_RE.exec(current);
      if (pm) {
        current = current.slice(pm[0].length);
        kind = "pulse_resume";
        continue;
      }
      var stripped = current.replace(/^\s+/, "");
      if (stripped !== current) { current = stripped; continue; }
      break;
    }
    var probe = current.replace(/^\s+/, "");
    if (probe.indexOf(PULSE_AUTO_RESUME_PREFIX) === 0) {
      return { hidden: true, text: "", kind: "pulse_resume" };
    }
    if (probe.indexOf(COMPACTED_CONTEXT_HEADING) === 0) {
      return { hidden: true, text: "", kind: "compaction_handoff" };
    }
    if (!probe) return { hidden: true, text: "", kind: kind || "bootstrap" };
    /* Untouched input keeps its exact text; cleaned input is trimmed. */
    var display = current === text ? text : probe.replace(/\s+$/, "");
    return { hidden: false, text: display, kind: "" };
  }

  /**
   * Classify one transcript user item for chat-bubble display.
   * Returns {hidden, text, reason}. Mirrors shift_prompt_visibility.py:
   * honours server-side hidden flags immediately, prefers display_text when
   * present, and never hides protected inter-agent traffic or real messages.
   */
  function classifyUserItemForDisplay(item) {
    if (!item || typeof item !== "object") return { hidden: false, text: "", reason: "" };
    if (item.hidden_in_ui === true || item.is_system_prompt === true) {
      return { hidden: true, text: "", reason: String(item.system_prompt_kind || "system_prompt") };
    }
    var raw = typeof item.text === "string" ? item.text : String(item.text || "");
    if (!raw.trim()) return { hidden: false, text: "", reason: "" };
    /* Parity with shift_prompt_visibility.annotate_user_item: only user-kind
       items are ever classified; other kinds ride through untouched. */
    var itemKind = String(item.kind || "");
    if (itemKind && itemKind !== "user") return { hidden: false, text: raw, reason: "" };
    var senderType = String(item.sender_type || "").trim().toLowerCase();
    var protectedSender = Boolean(PROTECTED_SENDER_TYPES[senderType])
      || Boolean(item.decision_meta && typeof item.decision_meta === "object");
    var base = (typeof item.display_text === "string" && item.display_text.trim())
      ? item.display_text : raw;
    /* wp-06a.52: graceful-restart dispatches classify before the protected
       prefix check so bridge-wrapped restart envelopes card too; parity with
       shift_prompt_visibility.annotate_user_item. The restart subject can
       ride in sender_meta alone once the envelope parser distills the body. */
    var subjMeta = (item.sender_meta && typeof item.sender_meta === "object")
      ? String(item.sender_meta.subject || "") : "";
    if (SERVER_RESTART_RE.test(base) || (subjMeta && SERVER_RESTART_RE.test(subjMeta))) {
      return { hidden: true, text: "", reason: "server_restart" };
    }
    if (PROTECTED_TEXT_RE.test(base)) return { hidden: false, text: base, reason: "" };
    var res = _stripLeadingWrappers(base);
    if (res.hidden) {
      if (protectedSender && !PROTECTED_HIDEABLE_KINDS[res.kind]) {
        return { hidden: false, text: base, reason: "" };
      }
      return { hidden: true, text: "", reason: res.kind || "system_prompt" };
    }
    return { hidden: false, text: res.text, reason: "" };
  }

  /**
   * Last N visible user/assistant turns of a thread, for the prior-shift
   * preview. Hidden system prompts and non-chat kinds (tool_use, thinking,
   * rotation, ...) are excluded; an orphan leading assistant is trimmed so
   * the preview starts on a user turn when possible.
   */
  function extractLastExchange(items, opts) {
    var o = opts || {};
    var maxTurns = Math.floor(Number(o.maxTurns));
    if (!isFinite(maxTurns) || maxTurns <= 0) maxTurns = 8;
    var list = Array.isArray(items) ? items : [];
    var visible = [];
    var i;
    for (i = 0; i < list.length; i++) {
      var it = list[i];
      if (!it || typeof it !== "object") continue;
      var kind = String(it.kind || "");
      if (kind === "user") {
        var cls = classifyUserItemForDisplay(it);
        if (cls.hidden) continue;
        if (!String(cls.text || "").trim()) continue;
        visible.push(it);
      } else if (kind === "assistant") {
        if (!String(it.text || "").trim()) continue;
        visible.push(it);
      }
    }
    var total = visible.length;
    var tail = total > maxTurns ? visible.slice(total - maxTurns) : visible.slice();
    if (tail.length > 1 && String(tail[0].kind || "") === "assistant") {
      tail = tail.slice(1);
    }
    return { messages: tail, totalVisible: total, priorThreadItems: list };
  }

  /**
   * Minimal shift-divider pill (replaces the old bulky rotation notice +
   * handoff-brief dump). started: "Shift #N · Fresh context" with a
   * "View Shift #(N-1) →" jump to the archived previous session; retired:
   * "Shift #(N-1) archived · Continued in Shift #N" with "Open Shift #N →".
   */
  function renderShiftDivider(item, opts) {
    if (!_hasDoc()) return null;
    var o = opts || {};
    var it = item && typeof item === "object" ? item : {};
    var direction = String(it.direction || "started").toLowerCase() === "retired" ? "retired" : "started";
    var shiftNum = Math.floor(Number(it.shift_number));
    if (!isFinite(shiftNum) || shiftNum <= 0) shiftNum = 2;
    var prevNum = shiftNum - 1;
    var fromId = String(it.from_id || "").trim();
    var toId = String(it.to_id || "").trim();
    var reason = String(it.reason_text || it.reason || "").trim();

    var div = document.createElement("div");
    div.className = "shift-divider";
    div.setAttribute("data-shift-divider", "1");
    div.setAttribute("data-direction", direction);
    div.setAttribute("data-shift-number", String(shiftNum));
    if (reason) div.setAttribute("title", reason);

    var pill = document.createElement("span");
    pill.className = "shift-divider-pill";
    pill.textContent = direction === "retired"
      ? (prevNum >= 1
        ? "Shift #" + prevNum + " archived · Continued in Shift #" + shiftNum
        : "Shift archived · Continued in Shift #" + shiftNum)
      : "Shift #" + shiftNum + " · Fresh context";
    div.appendChild(pill);

    var clockStr = "";
    if (typeof o.fmtClock === "function" && it.timestamp) {
      try { clockStr = String(o.fmtClock(it.timestamp) || ""); } catch (_) { clockStr = ""; }
    }
    if (clockStr) {
      var clock = document.createElement("span");
      clock.className = "shift-divider-clock";
      clock.textContent = clockStr;
      div.appendChild(clock);
    }

    var onOpen = typeof o.onOpenShift === "function" ? o.onOpenShift : null;
    var targetId = direction === "retired" ? toId : fromId;
    var btnLabel = "";
    var btnAria = "";
    if (onOpen && targetId) {
      if (direction === "retired") {
        btnLabel = "Open Shift #" + shiftNum + " →";
        btnAria = "Open active shift";
      } else if (prevNum >= 1) {
        btnLabel = "View Shift #" + prevNum + " →";
        btnAria = "View archived shift";
      }
    }
    if (btnLabel) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "shift-divider-btn";
      btn.textContent = btnLabel;
      btn.setAttribute("aria-label", btnAria);
      btn.addEventListener("click", function () { onOpen(targetId); });
      div.appendChild(btn);
    }
    return div;
  }

  /* --- Prior-shift preview hydration ------------------------------------ */

  var _priorState = { reqSeq: 0, abortController: null, hydratedKey: "", inFlightKey: "" };

  /** Abort any in-flight preview and clear memo keys (called on thread switch). */
  function resetForSession(_nextId) {
    if (_priorState.abortController) {
      try { _priorState.abortController.abort(); } catch (_) {}
      _priorState.abortController = null;
    }
    _priorState.reqSeq += 1;
    _priorState.hydratedKey = "";
    _priorState.inFlightKey = "";
  }

  function _shiftNumOr(value) {
    var n = Math.floor(Number(value));
    return isFinite(n) && n > 0 ? n : null;
  }

  function _priorBlockExists(container, activeId) {
    if (!container || typeof container.querySelectorAll !== "function") return false;
    var nodes = container.querySelectorAll('[data-prior-preview="1"]');
    var len = nodes ? nodes.length : 0;
    for (var i = 0; i < len; i++) {
      var n = nodes[i];
      if (n && n.getAttribute && String(n.getAttribute("data-prior-for") || "") === String(activeId || "")) {
        return true;
      }
    }
    return false;
  }

  function _fmtTime(o, ts) {
    if (typeof o.fmtLocalMessageTime === "function") {
      try {
        var s = o.fmtLocalMessageTime(ts);
        return s == null ? "" : String(s);
      } catch (_) { return String(ts || ""); }
    }
    return String(ts || "");
  }

  function _escapeHtml(o, text) {
    var s = String(text == null ? "" : text);
    if (typeof o.esc === "function") {
      try { return String(o.esc(s)); } catch (_) {}
    }
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function _renderMd(o, text) {
    if (typeof o.renderMarkdown === "function") {
      try {
        var html = o.renderMarkdown(text);
        return html == null ? "" : String(html);
      } catch (_) { return _escapeHtml(o, text); }
    }
    return _escapeHtml(o, text);
  }

  function _roleRow(o, name, ts) {
    var role = document.createElement("div");
    role.className = "msg-role";
    var left = document.createElement("span");
    left.className = "msg-role-left";
    var nameEl = document.createElement("span");
    nameEl.className = "msg-sender-name";
    nameEl.textContent = name;
    left.appendChild(nameEl);
    role.appendChild(left);
    var right = document.createElement("span");
    right.className = "msg-role-right";
    var tsEl = document.createElement("span");
    tsEl.className = "ts";
    tsEl.textContent = _fmtTime(o, ts);
    right.appendChild(tsEl);
    role.appendChild(right);
    return role;
  }

  /* Read-only bubble: markdown body only, no buttons, no decision cards. */
  function _renderPriorBubble(msg, o) {
    if (!_hasDoc()) return null;
    var kind = String(msg.kind || "");
    var div;
    if (kind === "assistant") {
      var aText = String(msg.text || "");
      if (!aText.trim()) return null;
      div = document.createElement("div");
      div.className = "msg-assistant msg-prior-item";
      div.appendChild(_roleRow(o, String(msg.model || "Assistant").trim() || "Assistant", msg.timestamp));
      var abody = document.createElement("div");
      abody.className = "msg-prior-body";
      abody.innerHTML = _renderMd(o, aText);
      div.appendChild(abody);
      return div;
    }
    if (kind === "user") {
      var cls = classifyUserItemForDisplay(msg);
      if (cls.hidden) return null;
      var uText = String(cls.text || "");
      if (!uText.trim()) return null;
      var senderType = String(msg.sender_type || "").trim().toLowerCase();
      var isAgent = Boolean(senderType && senderType !== "user");
      div = document.createElement("div");
      div.className = (isAgent ? "msg-agent" : "msg-user") + " msg-prior-item";
      var senderLabel = isAgent ? (String(msg.sender || "").trim() || "Agent") : "You";
      div.appendChild(_roleRow(o, senderLabel, msg.timestamp));
      var ubody = document.createElement("div");
      ubody.className = "msg-prior-body";
      ubody.innerHTML = _renderMd(o, uText);
      div.appendChild(ubody);
      return div;
    }
    return null;
  }

  function _renderPriorBlock(exchange, o, activeId, priorId) {
    if (!_hasDoc()) return null;
    var block = document.createElement("div");
    block.className = "shift-prior-context";
    block.setAttribute("data-prior-for", activeId);
    block.setAttribute("data-prior-shift-id", priorId);
    block.setAttribute("data-prior-preview", "1");

    var head = document.createElement("div");
    head.className = "shift-prior-head";
    var headText = document.createElement("span");
    headText.className = "shift-prior-head-text";
    var priorNum = _shiftNumOr(o.priorShiftNum);
    headText.textContent = "Previous shift"
      + (priorNum ? " (Shift #" + priorNum + ")" : "")
      + " · Last " + exchange.messages.length + " messages";
    head.appendChild(headText);
    if (typeof o.onOpenShift === "function") {
      var viewBtn = document.createElement("button");
      viewBtn.type = "button";
      viewBtn.className = "shift-divider-btn shift-prior-view-btn";
      viewBtn.textContent = priorNum
        ? "View full Shift #" + priorNum + " →"
        : "View full previous shift →";
      viewBtn.setAttribute("aria-label", priorNum
        ? "View full Shift #" + priorNum
        : "View full previous shift");
      viewBtn.addEventListener("click", function () { o.onOpenShift(priorId); });
      head.appendChild(viewBtn);
    }
    block.appendChild(head);

    var msgs = document.createElement("div");
    msgs.className = "shift-prior-msgs";
    var rendered = 0;
    for (var i = 0; i < exchange.messages.length; i++) {
      var bubble = _renderPriorBubble(exchange.messages[i], o);
      if (bubble) { msgs.appendChild(bubble); rendered += 1; }
    }
    if (!rendered) return null;
    block.appendChild(msgs);

    if (typeof o.reconcileCards === "function") {
      try { o.reconcileCards(block, exchange.priorThreadItems); } catch (_) {}
    }
    return block;
  }

  function _insertPriorBlock(threadInner, block, o, activeId, priorId) {
    var sc = o.threadScroll;
    var nearBottom = false;
    if (sc) {
      var gap = (Number(sc.scrollHeight) || 0) - (Number(sc.scrollTop) || 0) - (Number(sc.clientHeight) || 0);
      nearBottom = gap < 80;
    }
    var divider = (typeof threadInner.querySelector === "function")
      ? threadInner.querySelector(".shift-divider") : null;
    if (divider && divider.parentNode === threadInner) {
      threadInner.insertBefore(block, divider);
    } else {
      /* Pulse/takeover shift with no explicit rotation item: put the preview
         at the top and add a minimal divider right beneath it. */
      var before = (threadInner.children && threadInner.children[0]) || null;
      threadInner.insertBefore(block, before);
      var meta = o.activeMeta && typeof o.activeMeta === "object" ? o.activeMeta : null;
      var hasPriorMeta = Boolean(meta) && Boolean(
        meta.rotated_from || meta.rotatedFrom
        || (Array.isArray(meta.prior_session_ids) && meta.prior_session_ids.length)
      );
      if (hasPriorMeta) {
        var dividerEl = renderShiftDivider({
          direction: "started",
          shift_number: o.currentShiftNum,
          from_id: priorId,
          to_id: activeId,
          timestamp: (meta && meta.updated_at) || ""
        }, o);
        if (dividerEl) {
          var kids = threadInner.children || [];
          var pos = Array.prototype.indexOf.call(kids, block);
          if (pos >= 0 && pos + 1 < kids.length) threadInner.insertBefore(dividerEl, kids[pos + 1]);
          else threadInner.appendChild(dividerEl);
        }
      }
    }
    if (sc) {
      var added = Number(block.offsetHeight) || 0;
      if (nearBottom) {
        sc.scrollTop = Number(sc.scrollHeight) || ((Number(sc.scrollTop) || 0) + added);
      } else if (added > 0) {
        sc.scrollTop = (Number(sc.scrollTop) || 0) + added;
      }
    }
  }

  /**
   * Hydrate a read-only preview of the previous shift's last exchange above
   * the shift divider. Idempotent per (activeId, priorId); a monotonic
   * request sequence plus AbortController guarantees fast A→B→C thread
   * switches never stamp a stale response. Resolves true when rendered.
   */
  function hydratePriorShiftPreview(opts) {
    var o = opts || {};
    var activeId = String(o.activeId || "").trim();
    var priorId = String(o.priorId || "").trim();
    var threadInner = o.threadInner;
    if (!activeId || !priorId || !threadInner) return Promise.resolve(false);
    var key = activeId + "|" + priorId;
    if (_priorState.hydratedKey === key || _priorState.inFlightKey === key) {
      return Promise.resolve(false);
    }
    _priorState.reqSeq += 1;
    var mySeq = _priorState.reqSeq;
    if (_priorState.abortController) {
      try { _priorState.abortController.abort(); } catch (_) {}
    }
    var ctrl = null;
    try {
      if (typeof AbortController === "function") ctrl = new AbortController();
    } catch (_) { ctrl = null; }
    _priorState.abortController = ctrl;
    _priorState.inFlightKey = key;

    var fetchSession = typeof o.fetchSession === "function" ? o.fetchSession : null;
    if (!fetchSession) {
      if (typeof fetch !== "function") {
        if (_priorState.inFlightKey === key) _priorState.inFlightKey = "";
        return Promise.resolve(false);
      }
      fetchSession = function () {
        return fetch("/api/sessions/" + encodeURIComponent(priorId) + "?after=0",
          ctrl ? { signal: ctrl.signal } : undefined);
      };
    }
    var isStillActive = typeof o.isStillActive === "function" ? o.isStillActive : null;

    function stale() {
      if (mySeq !== _priorState.reqSeq) return true;
      if (isStillActive && !isStillActive()) return true;
      return false;
    }

    var cancelled = false;
    return Promise.resolve()
      .then(function () { return fetchSession(); })
      .then(function (res) {
        if (stale()) { cancelled = true; return null; }
        if (res && typeof res.json === "function") {
          if (res.ok === false) throw new Error("prior shift fetch failed");
          return res.json();
        }
        return res;
      })
      .then(function (payload) {
        if (cancelled || stale()) { cancelled = true; return false; }
        if (_priorState.inFlightKey === key) _priorState.inFlightKey = "";
        if (_priorBlockExists(threadInner, activeId)) {
          _priorState.hydratedKey = key;
          return false;
        }
        var items = payload && Array.isArray(payload.items) ? payload.items
          : (Array.isArray(payload) ? payload : []);
        var exchange = extractLastExchange(items, { maxTurns: o.maxTurns });
        if (!exchange.messages.length) {
          _priorState.hydratedKey = key;  // Nothing to show, but do not retry-loop.
          return false;
        }
        var block = _renderPriorBlock(exchange, o, activeId, priorId);
        if (!block) {
          _priorState.hydratedKey = key;
          return false;
        }
        _priorState.hydratedKey = key;
        _insertPriorBlock(threadInner, block, o, activeId, priorId);
        return true;
      })
      .catch(function () {
        /* Network/abort error: leave the key un-hydrated so the next call retries. */
        if (!cancelled && mySeq === _priorState.reqSeq && _priorState.inFlightKey === key) {
          _priorState.inFlightKey = "";
        }
        return false;
      });
  }

  /* --- Wolf GIF restart cards (wp-06a.52) ----------------------------------
     Pulse auto-resume and graceful-restart dispatches never render as raw
     prompt dumps: they become one compact, theme-safe card with an
     autoplaying reaction GIF, a plain-English caption, a viewer-local
     timestamp and a collapsed Details toggle carrying the raw text. The
     manifest (/api/assets/wolf-gifs) is fetched once and cached; an empty
     list or a network error degrades to the static wolf badge. */

  var WOLF_GIF_CAPTIONS = {
    server_restart: "Restarting WolfeDen",
    pulse_resume: "Back online after Pulse restart"
  };
  var _wolfGifState = { urls: null, inflight: false, pending: [] };

  /* djb2-style stable hash: the same seed always picks the same GIF so page
     reloads and live polls never flicker between reaction images. */
  function _stableHash(str) {
    var s = String(str == null ? "" : str);
    var h = 5381;
    for (var i = 0; i < s.length; i++) {
      h = (((h << 5) + h) + s.charCodeAt(i)) >>> 0;
    }
    return h;
  }

  function pickWolfGifUrl(urls, seed) {
    var list = Array.isArray(urls) ? urls : [];
    if (!list.length) return "";
    var u = list[_stableHash(seed) % list.length];
    return typeof u === "string" ? u : "";
  }

  function _restartSeed(item) {
    var id = String((item && item.id) || "").trim();
    if (id) return id;
    var ts = String((item && item.timestamp) || "").trim();
    var txt = String((item && item.text) || "");
    return ts + "|" + txt.slice(0, 100);
  }

  /* Viewer-local time (Standing Rule #10): caller formatter first, then
     Intl.DateTimeFormat in the viewer's own locale/timezone. Never PT/UTC. */
  function _fmtRestartTs(item, o) {
    var ts = (item && item.timestamp) || "";
    if (o && typeof o.fmtTime === "function") {
      try {
        var s = o.fmtTime(ts);
        if (s != null && String(s)) return String(s);
      } catch (_) { /* fall through to Intl */ }
    }
    if (!ts) return "";
    var d = new Date(ts);
    if (isNaN(d.getTime())) return String(ts);
    try {
      return new Intl.DateTimeFormat(undefined, {
        month: "short", day: "numeric", hour: "numeric", minute: "2-digit"
      }).format(d);
    } catch (_) {
      try { return d.toLocaleString(); } catch (_2) { return String(ts); }
    }
  }

  function _makeWolfGifEl(url, alt) {
    var img = document.createElement("img");
    img.className = "wolf-restart-gif";
    img.setAttribute("src", url);
    img.setAttribute("alt", alt);
    img.setAttribute("loading", "lazy");
    img.setAttribute("decoding", "async");
    return img;
  }

  function _upgradePendingWolfCards() {
    var urls = Array.isArray(_wolfGifState.urls) ? _wolfGifState.urls : [];
    var pending = _wolfGifState.pending;
    _wolfGifState.pending = [];
    if (!urls.length) return;
    for (var i = 0; i < pending.length; i++) {
      var p = pending[i];
      if (!p || !p.media || !p.seed) continue;
      var url = pickWolfGifUrl(urls, p.seed);
      if (!url) continue;
      p.media.insertBefore(_makeWolfGifEl(url, p.alt || ""), p.media.firstChild || null);
      if (p.card) p.card.setAttribute("data-has-gif", "1");
    }
  }

  /** Fetch the reaction-GIF manifest once; later calls reuse the cache. */
  function primeWolfGifs(fetchFn) {
    if (_wolfGifState.urls !== null || _wolfGifState.inflight) return;
    var doFetch = typeof fetchFn === "function" ? fetchFn
      : (typeof fetch === "function"
        ? function () { return fetch("/api/assets/wolf-gifs"); }
        : null);
    if (!doFetch) { _wolfGifState.urls = []; return; }
    _wolfGifState.inflight = true;
    Promise.resolve().then(doFetch).then(function (res) {
      if (res && res.ok === false) throw new Error("wolf-gif manifest failed");
      if (!res || typeof res.json !== "function") throw new Error("no json body");
      return res.json();
    }).then(function (payload) {
      var urls = payload && Array.isArray(payload.urls) ? payload.urls : [];
      _wolfGifState.urls = urls.filter(function (u) {
        return typeof u === "string" && u.indexOf("/assets/wolf-gifs/") === 0;
      });
      _upgradePendingWolfCards();
    }).catch(function () {
      /* Empty list or network error: cards keep the wolf-badge fallback. */
      _wolfGifState.urls = [];
    });
  }

  /**
   * Build one Wolf GIF restart card for a classified pulse_resume /
   * server_restart item. `opts.urls` injects the manifest (tests); otherwise
   * the cached fetch is used and a pending card upgrades in place once it
   * lands. Raw prompt text goes into the collapsed Details toggle via
   * textContent only — never innerHTML.
   */
  function renderWolfRestartCard(item, kind, opts) {
    if (!_hasDoc()) return null;
    var o = opts || {};
    var k = String(kind || "").toLowerCase() === "server_restart" ? "server_restart" : "pulse_resume";
    var raw = String((item && item.text) || "");
    var caption = WOLF_GIF_CAPTIONS[k];

    var known = Array.isArray(o.urls) ? o.urls
      : (Array.isArray(_wolfGifState.urls) ? _wolfGifState.urls : null);
    var seed = _restartSeed(item);
    var url = known ? pickWolfGifUrl(known, seed) : "";
    var hasGif = Boolean(url);

    var card = document.createElement("div");
    card.className = "wolf-restart-card";
    card.setAttribute("data-wolf-restart-card", "1");
    card.setAttribute("data-restart-kind", k);
    card.setAttribute("data-has-gif", hasGif ? "1" : "0");

    var media = document.createElement("div");
    media.className = "wolf-restart-media";
    if (hasGif) {
      var img = _makeWolfGifEl(url, caption);
      img.addEventListener("error", function () {
        card.setAttribute("data-has-gif", "0");
      });
      media.appendChild(img);
    }
    var badge = document.createElement("span");
    badge.className = "wolf-restart-static";
    badge.textContent = "🐺";
    badge.setAttribute("aria-hidden", "true");
    media.appendChild(badge);
    card.appendChild(media);

    var info = document.createElement("div");
    info.className = "wolf-restart-info";
    var cap = document.createElement("div");
    cap.className = "wolf-restart-caption";
    cap.textContent = caption;
    info.appendChild(cap);
    var tsStr = _fmtRestartTs(item, o);
    if (tsStr) {
      var tsEl = document.createElement("div");
      tsEl.className = "wolf-restart-ts";
      tsEl.textContent = tsStr;
      info.appendChild(tsEl);
    }
    var det = document.createElement("details");
    det.className = "wolf-restart-details";
    var sum = document.createElement("summary");
    sum.textContent = "Details";
    det.appendChild(sum);
    var pre = document.createElement("pre");
    pre.className = "wolf-restart-raw";
    pre.textContent = raw;
    det.appendChild(pre);
    info.appendChild(det);
    card.appendChild(info);

    if (known === null) {
      /* Manifest not fetched yet: cozy fallback for now, in-place upgrade
         when /api/assets/wolf-gifs resolves. */
      primeWolfGifs(o.fetchFn);
      _wolfGifState.pending.push({ card: card, media: media, seed: seed, alt: caption });
    }
    return card;
  }

  var api = {
    classifyUserItemForDisplay: classifyUserItemForDisplay,
    extractLastExchange: extractLastExchange,
    renderShiftDivider: renderShiftDivider,
    resetForSession: resetForSession,
    hydratePriorShiftPreview: hydratePriorShiftPreview,
    renderWolfRestartCard: renderWolfRestartCard,
    pickWolfGifUrl: pickWolfGifUrl,
    primeWolfGifs: primeWolfGifs
  };
  root.WolfeDenShiftContinuity = api;
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = api;
  }
})();