/* WolfeDen Dockable Authenticated Browser Workspace (wp-3xg.3)
 * UMD module exporting window.WolfeDenBrowserWorkspace in the browser and
 * module.exports for hermetic Node.js DOM unit tests.
 *
 * Implements the workspace.dock exclusive slot UI specified for wp-3xg.3:
 * - Zero external CDNs and zero third-party iframe embedding; live viewport
 *   frames render exclusively onto <canvas id="wdBrowserCanvas">.
 * - Strict semantic control-owner state machine:
 *   agent | takeover | human | gate | stopped
 * - Hard input-forwarding gate: canvas pointer/wheel/key/touch events forward
 *   to WS or POST /api/browser/sessions/:id/input ONLY when state === "human".
 * - Tier-3 human-only gate modal (#wdBrowserGateDialog, role="alertdialog")
 *   with strictly auto_pick: false (zero auto-pick countdown).
 * - Browser-local audit timestamps formatted with Intl.DateTimeFormat
 *   (zero hardcoded timezone abbreviations).
 * - Safe DOM construction via createElement + textContent (no raw HTML injection).
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenBrowserWorkspace = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const VALID_STATES = Object.freeze(["agent", "takeover", "human", "gate", "stopped"]);
  const VALID_STATE_SET = new Set(VALID_STATES);
  const MIN_DOCK_WIDTH_PX = 360;
  const MAX_DOCK_VIEWPORT_RATIO = 0.55;
  const DEFAULT_DOCK_WIDTH = "48%";
  const DEFAULT_AUDIT_LIMIT = 200;

  const BROKER_STATE_MAP = Object.freeze({
    AGENT_CONTROL: "agent",
    AGENT: "agent",
    HUMAN_TAKEOVER: "human",
    HUMAN: "human",
    TAKEOVER_NEEDED: "takeover",
    TAKEOVER: "takeover",
    MFA_REQUIRED: "takeover",
    PAUSED_APPROVAL: "gate",
    GATE: "gate",
    STOPPED: "stopped",
    IDLE: "stopped",
  });

  const STATE_META = Object.freeze({
    agent: Object.freeze({
      pillLabel: "Agent Driving",
      ctaLabel: "Take Over",
      ctaClass: "wd-bw-btn wd-bw-btn-primary",
      tag: "AGENT",
      bannerPrefix: "Agent Driving: ",
      bannerBody: "Navigating within the allowed profile scope. Click Take Over anytime.",
      footerHint: "Cookies: OS-Locked · Input: Agent",
    }),
    takeover: Object.freeze({
      pillLabel: "Takeover Needed",
      ctaLabel: "Take Over Now",
      ctaClass: "wd-bw-btn wd-bw-btn-primary",
      tag: "ACTION NEEDED",
      bannerPrefix: "Takeover Needed: ",
      bannerBody: "Sign-in, MFA, or challenge detected. Take over to continue privately.",
      footerHint: "Agent Screenshots: Paused · Cookies: OS-Locked",
    }),
    human: Object.freeze({
      pillLabel: "Human Control",
      ctaLabel: "Resume Agent",
      ctaClass: "wd-bw-btn wd-bw-btn-ok",
      tag: "HUMAN CONTROL",
      bannerPrefix: "Human Control: ",
      bannerBody: "Agent is hard-locked. Pointer and keyboard input go straight to the profile.",
      footerHint: "Keystrokes: Redacted · Agent RPC: Locked",
    }),
    gate: Object.freeze({
      pillLabel: "Tier-3 Gate",
      ctaLabel: "Take Over",
      ctaClass: "wd-bw-btn wd-bw-btn-primary",
      tag: "TIER-3 LOCK",
      bannerPrefix: "Tier-3 Human-Only Gate: ",
      bannerBody: "Sensitive action paused for manual review. Auto-pick is disabled.",
      footerHint: "Policy: Human-Only · Auto-Pick: Disabled",
    }),
    stopped: Object.freeze({
      pillLabel: "Stopped",
      ctaLabel: "Take Over",
      ctaClass: "wd-bw-btn",
      tag: "STOPPED",
      bannerPrefix: "Session Stopped: ",
      bannerBody: "Isolated browser exited cleanly. Profile state remains OS-locked.",
      footerHint: "Session Closed · Profile: Zone C",
    }),
  });

  // ---- Module state ----
  let cfg = null;
  let initialized = false;
  let els = null;
  let ws = null;
  let resizeDragging = false;
  let listeners = [];
  let state = _initialState();

  function _initialState() {
    return {
      open: false,
      controlState: "stopped",
      sessionId: "",
      profileId: "",
      domain: "No active session",
      url: "",
      auditEntries: [],
      auditOpen: false,
      overflowOpen: false,
      gateOpen: false,
      gateInfo: {
        approvalId: "",
        title: "Tier-3 Human-Only Gate",
        description: "This action requires explicit human confirmation. Auto-pick is disabled.",
        detail: "",
      },
      popoutVisible: false,
      dockWidth: DEFAULT_DOCK_WIDTH,
      lastFrameSeq: 0,
      hasFrame: false,
      forwardedInputCount: 0,
      streamConnected: false,
      lastError: "",
      lastFocusEl: null,
      isLocalhost: false,
      reason: "",
    };
  }

  function _doc() {
    return (cfg && cfg.doc) || (typeof document !== "undefined" ? document : null);
  }

  function _win() {
    return (cfg && cfg.win) || (typeof window !== "undefined" ? window : root);
  }

  function _fetch() {
    if (cfg && typeof cfg.fetchImpl === "function") return cfg.fetchImpl;
    const w = _win();
    if (w && typeof w.fetch === "function") return w.fetch.bind(w);
    if (typeof fetch === "function") return fetch;
    return null;
  }

  function _wsCtor() {
    if (cfg && typeof cfg.WebSocketImpl === "function") return cfg.WebSocketImpl;
    const w = _win();
    if (w && typeof w.WebSocket === "function") return w.WebSocket;
    return null;
  }

  function _clearChildren(node) {
    if (!node) return;
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function _makeEl(doc, tag, attrs, text) {
    const el = doc.createElement(tag);
    if (attrs && typeof attrs === "object") {
      const keys = Object.keys(attrs);
      for (let i = 0; i < keys.length; i += 1) {
        const k = keys[i];
        const v = attrs[k];
        if (v === undefined || v === null || v === false) continue;
        if (k === "className") {
          el.className = String(v);
        } else if (k === "hidden") {
          el.hidden = Boolean(v);
        } else if (k === "textContent") {
          el.textContent = String(v);
        } else {
          el.setAttribute(k, v === true ? "" : String(v));
        }
      }
    }
    if (text !== undefined && text !== null) {
      el.textContent = String(text);
    }
    return el;
  }

  function _bind(target, type, fn, opts) {
    if (!target || typeof target.addEventListener !== "function") return;
    target.addEventListener(type, fn, opts);
    listeners.push({ target: target, type: type, fn: fn, opts: opts });
  }

  function _unbindAll() {
    for (let i = listeners.length - 1; i >= 0; i -= 1) {
      const rec = listeners[i];
      if (rec.target && typeof rec.target.removeEventListener === "function") {
        try { rec.target.removeEventListener(rec.type, rec.fn, rec.opts); } catch (_) {}
      }
    }
    listeners = [];
  }

  function _extractDomain(rawUrl) {
    const s = String(rawUrl || "").trim();
    if (!s || s === "about:blank") return "No active session";
    try {
      const parsed = new URL(s);
      if (parsed.hostname) return parsed.hostname;
    } catch (_) {}
    return s.replace(/^https?:\/\//i, "").split("/")[0] || s;
  }

  function _normalizeState(rawState) {
    const raw = String(rawState || "").trim();
    if (!raw) return "stopped";
    const lower = raw.toLowerCase();
    if (VALID_STATE_SET.has(lower)) return lower;
    const upper = raw.toUpperCase();
    if (Object.prototype.hasOwnProperty.call(BROKER_STATE_MAP, upper)) {
      return BROKER_STATE_MAP[upper];
    }
    return "stopped";
  }

  function isLocalhostClient(locOverride) {
    const w = _win();
    const loc = locOverride || (cfg && cfg.location) || (w && w.location) || null;
    if (!loc || !loc.hostname) return false;
    const host = String(loc.hostname).trim().toLowerCase();
    return (
      host === "localhost" ||
      host === "127.0.0.1" ||
      host === "::1" ||
      host === "[::1]" ||
      host.endsWith(".localhost")
    );
  }

  function formatAuditTimestamp(value) {
    if (value === undefined || value === null || value === "") return "";
    const date = value instanceof Date ? value : new Date(value);
    if (!Number.isFinite(date.getTime())) {
      return String(value);
    }
    if (typeof Intl !== "undefined" && typeof Intl.DateTimeFormat === "function") {
      try {
        return new Intl.DateTimeFormat(undefined, {
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
          timeZoneName: "short",
        }).format(date);
      } catch (_) {}
    }
    return date.toISOString();
  }

  function _setBodyDockClass(isOpen) {
    const doc = _doc();
    if (!doc || !doc.body || !doc.body.classList) return;
    if (isOpen) {
      doc.body.classList.add("wd-bw-dock-open");
    } else {
      doc.body.classList.remove("wd-bw-dock-open");
    }
  }

  function _apiUrl(suffix) {
    const sid = encodeURIComponent(state.sessionId);
    return "/api/browser/sessions/" + sid + suffix;
  }

  function _requestJson(method, url, body) {
    const fetchImpl = _fetch();
    if (!fetchImpl) {
      return Promise.reject(new Error("Fetch unavailable"));
    }
    const init = {
      method: method,
      headers: { Accept: "application/json" },
    };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    try {
      return Promise.resolve(fetchImpl(url, init)).then(function (resp) {
        const status = resp && typeof resp.status === "number" ? resp.status : 0;
        const ok = Boolean(resp && resp.ok);
        const parse = resp && typeof resp.json === "function"
          ? resp.json().catch(function () { return {}; })
          : Promise.resolve({});
        return parse.then(function (data) {
          if (!ok) {
            const msg = (data && (data.message || data.error)) || ("Request failed (" + status + ")");
            const err = new Error(String(msg));
            err.status = status;
            err.data = data;
            throw err;
          }
          return data;
        });
      });
    } catch (syncErr) {
      return Promise.reject(syncErr);
    }
  }

  function _closeStream() {
    if (ws) {
      try { ws.close(); } catch (_) {}
      ws = null;
    }
    state.streamConnected = false;
  }

  function _openStream() {
    _closeStream();
    if (!state.sessionId || (cfg && cfg.connectStream === false)) return;
    const WsImpl = _wsCtor();
    const w = _win();
    const loc = (cfg && cfg.location) || (w && w.location) || null;
    if (!WsImpl || !loc || !loc.host) return;
    const proto = String(loc.protocol || "http:") === "https:" ? "wss:" : "ws:";
    const url = proto + "//" + loc.host + _apiUrl("/stream");
    try {
      const socket = new WsImpl(url);
      ws = socket;
      const onOpen = function () {
        if (ws !== socket) return;
        state.streamConnected = true;
        _renderChrome();
      };
      const onClose = function () {
        if (ws !== socket) return;
        ws = null;
        state.streamConnected = false;
        _renderChrome();
      };
      const onMsg = function (ev) {
        if (ws !== socket || !ev || !ev.data) return;
        let msg = null;
        try { msg = JSON.parse(String(ev.data)); } catch (_) { return; }
        if (!msg || typeof msg !== "object") return;
        if (msg.type === "frame") {
          renderFrame(msg);
        } else if (msg.type === "state" && msg.session) {
          _applySessionPayload(msg.session);
        }
      };
      if (typeof socket.addEventListener === "function") {
        socket.addEventListener("open", onOpen);
        socket.addEventListener("close", onClose);
        socket.addEventListener("error", onClose);
        socket.addEventListener("message", onMsg);
      } else {
        socket.onopen = onOpen;
        socket.onclose = onClose;
        socket.onerror = onClose;
        socket.onmessage = onMsg;
      }
    } catch (_) {
      ws = null;
      state.streamConnected = false;
    }
  }

  function _applySessionPayload(session) {
    if (!session || typeof session !== "object") return;
    if (session.session_id) state.sessionId = String(session.session_id);
    if (session.profile_id) state.profileId = String(session.profile_id);
    if (session.url !== undefined) {
      state.url = String(session.url || "");
      state.domain = _extractDomain(state.url);
    }
    if (session.popout_visible !== undefined) {
      state.popoutVisible = Boolean(session.popout_visible);
    }
    if (session.state !== undefined) {
      const next = _normalizeState(session.state);
      const gateMeta = next === "gate" ? {
        approvalId: String(session.pending_approval_id || ""),
        detail: session.blocked_action ? String(session.blocked_action) : "",
      } : undefined;
      setState(next, gateMeta);
    } else {
      _renderChrome();
    }
  }

  function _renderAuditList() {
    if (!els || !els.auditList) return;
    const doc = _doc();
    _clearChildren(els.auditList);
    const items = state.auditEntries;
    if (!items || items.length === 0) {
      els.auditList.appendChild(
        _makeEl(doc, "li", { className: "wd-bw-audit-row" }, "No audit events yet.")
      );
      return;
    }
    for (let i = 0; i < items.length; i += 1) {
      const entry = items[i] || {};
      const row = _makeEl(doc, "li", { className: "wd-bw-audit-row" });
      const tsText = formatAuditTimestamp(entry.ts_utc || entry.ts || entry.timestamp || "");
      const evText = String(entry.event || entry.action || entry.state || "event");
      const actorParts = [];
      if (entry.actor_tier) actorParts.push(String(entry.actor_tier));
      if (entry.actor_handle) actorParts.push("@" + String(entry.actor_handle).replace(/^@/, ""));
      row.appendChild(_makeEl(doc, "span", { className: "wd-bw-audit-time" }, tsText));
      row.appendChild(_makeEl(doc, "span", { className: "wd-bw-audit-event" }, evText));
      row.appendChild(_makeEl(doc, "span", { className: "wd-bw-audit-actor" }, actorParts.join(" ") || "system"));
      els.auditList.appendChild(row);
    }
  }

  function _renderChrome() {
    if (!els) return;
    const meta = STATE_META[state.controlState] || STATE_META.stopped;

    // Dock container
    els.dock.setAttribute("data-state", state.controlState);
    els.dock.setAttribute("data-dock-open", state.open ? "true" : "false");
    if (els.dock.style) {
      els.dock.style.setProperty("--wd-bw-dock-width", state.dockWidth);
    }
    if (els.backdrop) {
      els.backdrop.setAttribute("data-open", state.open ? "true" : "false");
    }
    _setBodyDockClass(state.open);

    // Header pill
    if (els.headerPill) {
      els.headerPill.setAttribute("data-state", state.controlState);
      els.headerPill.setAttribute("aria-expanded", state.open ? "true" : "false");
      if (els.headerPillText) {
        const domainShort = state.sessionId ? state.domain : "Idle";
        els.headerPillText.textContent = "Browser · " + domainShort + " · " + meta.pillLabel;
      }
    }

    // Trust pill
    els.trustDomain.textContent = state.domain || "No active session";
    els.trustBadge.textContent = state.profileId
      ? "Zone C · OS-Locked · " + state.profileId
      : "Zone C · OS-Locked";

    // Primary CTA
    els.takeoverBtn.textContent = meta.ctaLabel;
    els.takeoverBtn.className = meta.ctaClass;
    els.takeoverBtn.setAttribute("data-action", state.controlState === "human" ? "resume" : "takeover");

    // Stop button
    els.stopBtn.disabled = state.controlState === "stopped" || !state.sessionId;

    // Popout visibility (strictly localhost clients only)
    const canPopout = state.isLocalhost;
    if (els.popoutBtn) {
      els.popoutBtn.hidden = !canPopout;
      if (els.popoutBtn.classList) {
        if (canPopout) {
          els.popoutBtn.classList.remove("wd-bw-popout-hidden");
        } else {
          els.popoutBtn.classList.add("wd-bw-popout-hidden");
        }
      }
      els.popoutBtn.textContent = state.popoutVisible
        ? "Dock Back Inside WolfeDen"
        : "Pop Out Native Window";
    }

    // Overflow menu
    els.overflowMenu.hidden = !state.overflowOpen;
    els.overflowBtn.setAttribute("aria-expanded", state.overflowOpen ? "true" : "false");

    // Ownership Banner (role="status", aria-live="polite")
    els.bannerLead.textContent = meta.bannerPrefix;
    els.bannerBody.textContent = state.reason || meta.bannerBody;
    els.bannerTag.textContent = meta.tag;

    // Canvas interactivity attribute
    els.canvas.setAttribute("tabindex", state.controlState === "human" ? "0" : "-1");
    els.canvas.setAttribute("data-input-active", state.controlState === "human" ? "true" : "false");
    els.canvasEmpty.hidden = state.hasFrame;

    // Audit drawer
    els.auditDrawer.hidden = !state.auditOpen;
    els.auditToggleBtn.textContent = state.auditOpen ? "Hide Audit Drawer" : "Audit Drawer";

    // Footer
    const streamLabel = state.streamConnected ? "Stream: Live" : "Stream: Standby";
    els.footerMeta.textContent =
      "Audit: " + state.auditEntries.length + " events · " + meta.footerHint + " · " + streamLabel;
    els.footerError.textContent = state.lastError || "";

    // Tier-3 gate dialog (strictly zero auto-pick countdown)
    els.gateDialog.hidden = !state.gateOpen;
    els.gateTitle.textContent = state.gateInfo.title;
    els.gateBody.textContent = state.gateInfo.description;
    els.gateDetail.textContent = state.gateInfo.detail || "auto_pick: false · human_only: true";
    els.gateDetail.hidden = false;
  }

  function _canvasCoords(ev) {
    const canvas = els && els.canvas;
    if (!canvas) return { x: 0, y: 0 };
    let rect = { left: 0, top: 0, width: canvas.width || 1, height: canvas.height || 1 };
    if (typeof canvas.getBoundingClientRect === "function") {
      try {
        const measured = canvas.getBoundingClientRect();
        if (measured && measured.width > 0 && measured.height > 0) rect = measured;
      } catch (_) {}
    }
    const clientX = typeof ev.clientX === "number" ? ev.clientX
      : (ev.touches && ev.touches[0] && typeof ev.touches[0].clientX === "number" ? ev.touches[0].clientX : 0);
    const clientY = typeof ev.clientY === "number" ? ev.clientY
      : (ev.touches && ev.touches[0] && typeof ev.touches[0].clientY === "number" ? ev.touches[0].clientY : 0);
    const scaleX = (canvas.width || rect.width) / (rect.width || 1);
    const scaleY = (canvas.height || rect.height) / (rect.height || 1);
    return {
      x: Math.round((clientX - rect.left) * scaleX),
      y: Math.round((clientY - rect.top) * scaleY),
    };
  }

  function _forwardCanvasInput(kind, ev) {
    // Hard control-ownership fence: forward input ONLY during human control.
    if (state.controlState !== "human" || !state.sessionId) return false;
    const payload = { kind: kind };
    if (kind === "keydown" || kind === "keyup") {
      payload.key = String(ev && ev.key ? ev.key : "");
      payload.code = String(ev && ev.code ? ev.code : "");
      if (ev && ev.shiftKey) payload.shiftKey = true;
      if (ev && ev.ctrlKey) payload.ctrlKey = true;
      if (ev && ev.altKey) payload.altKey = true;
      if (ev && ev.metaKey) payload.metaKey = true;
    } else if (kind === "wheel") {
      const pt = _canvasCoords(ev || {});
      payload.x = pt.x;
      payload.y = pt.y;
      payload.deltaX = Number(ev && ev.deltaX ? ev.deltaX : 0);
      payload.deltaY = Number(ev && ev.deltaY ? ev.deltaY : 0);
    } else {
      const pt = _canvasCoords(ev || {});
      payload.x = pt.x;
      payload.y = pt.y;
      if (ev && typeof ev.button === "number") payload.button = ev.button;
    }

    state.forwardedInputCount += 1;

    if (ws && ws.readyState === 1 && typeof ws.send === "function") {
      try {
        ws.send(JSON.stringify({ type: "input", event: payload }));
        return true;
      } catch (_) {}
    }
    _requestJson("POST", _apiUrl("/input"), { event: payload }).catch(function () {});
    return true;
  }

  function _onCanvasPointer(kind) {
    return function (ev) {
      if (state.controlState !== "human") return;
      _forwardCanvasInput(kind, ev);
    };
  }

  function _onKeyDownGlobal(ev) {
    if (!ev) return;
    const key = String(ev.key || "").toLowerCase();
    // Ctrl+Shift+B or Cmd+Shift+B toggles dock
    if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && key === "b") {
      if (typeof ev.preventDefault === "function") ev.preventDefault();
      toggle();
      return;
    }
    // Escape closes overflow menu first, or closes dock when not in Tier-3 gate
    if (key === "escape") {
      if (state.overflowOpen) {
        state.overflowOpen = false;
        _renderChrome();
      } else if (state.open && !state.gateOpen) {
        close();
      }
      return;
    }
    // Focus trap inside Tier-3 gate alertdialog
    if (state.gateOpen && key === "tab" && els && els.gateDialog) {
      const focusables = [els.gateApproveBtn, els.gateTakeoverBtn, els.gateDenyBtn].filter(Boolean);
      if (focusables.length === 0) return;
      const doc = _doc();
      const active = doc && doc.activeElement;
      const idx = focusables.indexOf(active);
      if (ev.shiftKey) {
        if (idx <= 0) {
          if (typeof ev.preventDefault === "function") ev.preventDefault();
          if (typeof focusables[focusables.length - 1].focus === "function") {
            focusables[focusables.length - 1].focus();
          }
        }
      } else if (idx === -1 || idx === focusables.length - 1) {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        if (typeof focusables[0].focus === "function") {
          focusables[0].focus();
        }
      }
    }
  }

  function _startResize(ev) {
    resizeDragging = true;
    if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
  }

  function _moveResize(ev) {
    if (!resizeDragging) return;
    const w = _win();
    const vw = (w && Number(w.innerWidth)) || 1280;
    const clientX = ev && typeof ev.clientX === "number" ? ev.clientX : vw * 0.52;
    const minPx = MIN_DOCK_WIDTH_PX;
    const maxPx = Math.max(minPx, Math.round(vw * MAX_DOCK_VIEWPORT_RATIO));
    const nextPx = Math.max(minPx, Math.min(maxPx, Math.round(vw - clientX)));
    state.dockWidth = nextPx + "px";
    _renderChrome();
  }

  function _endResize() {
    resizeDragging = false;
  }

  function _buildDom(doc) {
    const backdrop = _makeEl(doc, "div", {
      className: "wd-bw-backdrop",
      "data-open": "false",
      "aria-hidden": "true",
    });

    let headerPill = doc.getElementById ? doc.getElementById("wdBrowserHeaderPill") : null;
    let headerPillText = null;
    let headerPillCreated = false;
    if (!headerPill) {
      headerPill = _makeEl(doc, "button", {
        id: "wdBrowserHeaderPill",
        type: "button",
        className: "wd-bw-header-pill",
        "data-state": state.controlState,
        "aria-controls": "wdWorkspaceDock",
        "aria-expanded": "false",
      });
      headerPill.appendChild(_makeEl(doc, "span", { className: "wd-bw-dot", "aria-hidden": "true" }));
      headerPillText = _makeEl(doc, "span", { className: "wd-bw-pill-text" }, "Browser · Idle · Stopped");
      headerPill.appendChild(headerPillText);
      headerPillCreated = true;

      const mountHost = (cfg && cfg.headerContainer) || null;
      if (mountHost && typeof mountHost.appendChild === "function") {
        mountHost.appendChild(headerPill);
      } else if (doc.body && typeof doc.body.appendChild === "function") {
        headerPill.className += " wd-bw-pill-floating";
        doc.body.appendChild(headerPill);
      }
    } else {
      headerPillText = headerPill.querySelector ? headerPill.querySelector(".wd-bw-pill-text") : headerPill;
    }

    const dock = _makeEl(doc, "aside", {
      id: "wdWorkspaceDock",
      "data-state": state.controlState,
      "data-dock-open": "false",
      "aria-label": "Authenticated Browser Workspace",
    });

    const resizeHandle = _makeEl(doc, "div", {
      id: "wdBrowserResizeHandle",
      role: "separator",
      "aria-orientation": "vertical",
      "aria-label": "Resize browser workspace pane",
      tabindex: "0",
    });
    dock.appendChild(resizeHandle);

    // 4-item toolbar
    const toolbar = _makeEl(doc, "header", { className: "wd-bw-toolbar" });

    // 1. Domain + Profile Trust Pill
    const trustPill = _makeEl(doc, "div", { className: "wd-bw-trust-pill" });
    const trustDomain = _makeEl(doc, "span", { className: "wd-bw-trust-domain" }, state.domain);
    const trustBadge = _makeEl(doc, "span", { className: "wd-bw-trust-badge" }, "Zone C · OS-Locked");
    trustPill.appendChild(trustDomain);
    trustPill.appendChild(trustBadge);
    toolbar.appendChild(trustPill);

    // 2. Primary CTA (Take Over / Resume Agent)
    const takeoverBtn = _makeEl(doc, "button", {
      id: "wdBrowserTakeoverBtn",
      type: "button",
      className: "wd-bw-btn wd-bw-btn-primary",
    }, "Take Over");
    toolbar.appendChild(takeoverBtn);

    // 3. Instant Kill/Cancel (Stop)
    const stopBtn = _makeEl(doc, "button", {
      id: "wdBrowserStopBtn",
      type: "button",
      className: "wd-bw-btn wd-bw-btn-danger",
    }, "Stop");
    toolbar.appendChild(stopBtn);

    // 4. Compact Overflow Menu
    const overflowWrap = _makeEl(doc, "div", { className: "wd-bw-overflow-wrap" });
    const overflowBtn = _makeEl(doc, "button", {
      id: "wdBrowserOverflowBtn",
      type: "button",
      className: "wd-bw-btn wd-bw-btn-ghost wd-bw-overflow-btn",
      "aria-label": "Browser workspace options",
      "aria-haspopup": "menu",
      "aria-expanded": "false",
    }, "···");
    const overflowMenu = _makeEl(doc, "div", {
      id: "wdBrowserOverflowMenu",
      className: "wd-bw-overflow-menu",
      role: "menu",
      hidden: true,
    });
    const popoutBtn = _makeEl(doc, "button", {
      id: "wdBrowserPopoutBtn",
      type: "button",
      className: "wd-bw-menu-item",
      role: "menuitem",
    }, "Pop Out Native Window");
    const auditToggleBtn = _makeEl(doc, "button", {
      id: "wdBrowserAuditToggleBtn",
      type: "button",
      className: "wd-bw-menu-item",
      role: "menuitem",
    }, "Audit Drawer");
    const closeBtn = _makeEl(doc, "button", {
      id: "wdBrowserCloseBtn",
      type: "button",
      className: "wd-bw-menu-item",
      role: "menuitem",
    }, "Undock / Close");
    overflowMenu.appendChild(popoutBtn);
    overflowMenu.appendChild(auditToggleBtn);
    overflowMenu.appendChild(closeBtn);
    overflowWrap.appendChild(overflowBtn);
    overflowWrap.appendChild(overflowMenu);
    toolbar.appendChild(overflowWrap);
    dock.appendChild(toolbar);

    // Ownership banner
    const ownerBanner = _makeEl(doc, "div", {
      id: "wdBrowserOwnerBanner",
      role: "status",
      "aria-live": "polite",
    });
    const bannerWrap = _makeEl(doc, "div", { className: "wd-bw-banner-lead" });
    bannerWrap.appendChild(_makeEl(doc, "span", { className: "wd-bw-banner-dot", "aria-hidden": "true" }));
    const bannerCopy = _makeEl(doc, "span", { className: "wd-bw-banner-text" });
    const bannerLead = _makeEl(doc, "strong", null, "");
    const bannerBody = _makeEl(doc, "span", null, "");
    bannerCopy.appendChild(bannerLead);
    bannerCopy.appendChild(bannerBody);
    bannerWrap.appendChild(bannerCopy);
    const bannerTag = _makeEl(doc, "span", { className: "wd-bw-tag" }, "STOPPED");
    ownerBanner.appendChild(bannerWrap);
    ownerBanner.appendChild(bannerTag);
    dock.appendChild(ownerBanner);

    // Streamed viewport well + canvas (zero third-party iframes)
    const viewportWell = _makeEl(doc, "div", { className: "wd-bw-viewport-well" });
    const canvas = _makeEl(doc, "canvas", {
      id: "wdBrowserCanvas",
      width: "1280",
      height: "800",
      tabindex: "-1",
      "aria-label": "Authenticated browser live canvas",
    });
    const canvasEmpty = _makeEl(doc, "div", { className: "wd-bw-canvas-empty" });
    canvasEmpty.appendChild(_makeEl(doc, "strong", null, "Streamed Browser Canvas"));
    canvasEmpty.appendChild(_makeEl(doc, "span", null, "Waiting for same-origin frames from isolated Chromium profile."));
    viewportWell.appendChild(canvas);
    viewportWell.appendChild(canvasEmpty);
    dock.appendChild(viewportWell);

    // Collapsible read-only Audit Drawer
    const auditDrawer = _makeEl(doc, "section", {
      id: "wdBrowserAuditDrawer",
      "aria-label": "Browser session audit timeline",
      hidden: true,
    });
    const auditHead = _makeEl(doc, "div", { className: "wd-bw-audit-head" });
    auditHead.appendChild(_makeEl(doc, "span", null, "Session Audit Timeline"));
    auditHead.appendChild(_makeEl(doc, "span", null, "Browser-Local Time"));
    const auditList = _makeEl(doc, "ul", { className: "wd-bw-audit-list" });
    auditDrawer.appendChild(auditHead);
    auditDrawer.appendChild(auditList);
    dock.appendChild(auditDrawer);

    // Quiet 1-line footer
    const footer = _makeEl(doc, "footer", { className: "wd-bw-footer" });
    const footerMeta = _makeEl(doc, "span", { className: "wd-bw-footer-meta" }, "");
    const footerError = _makeEl(doc, "span", { className: "wd-bw-error-note" }, "");
    footer.appendChild(footerMeta);
    footer.appendChild(footerError);
    dock.appendChild(footer);

    // Tier-3 Human-Only Gate Alertdialog (strictly zero auto-pick)
    const gateDialog = _makeEl(doc, "div", {
      id: "wdBrowserGateDialog",
      role: "alertdialog",
      "aria-modal": "true",
      "aria-labelledby": "wdBrowserGateTitle",
      "aria-describedby": "wdBrowserGateBody",
      hidden: true,
    });
    const gateCard = _makeEl(doc, "div", { className: "wd-bw-gate-card" });
    gateCard.appendChild(_makeEl(doc, "div", { className: "wd-bw-gate-eyebrow" }, "Tier-3 · Human Owner Required"));
    const gateTitle = _makeEl(doc, "h2", { id: "wdBrowserGateTitle", className: "wd-bw-gate-title" }, "");
    const gateBody = _makeEl(doc, "p", { id: "wdBrowserGateBody", className: "wd-bw-gate-body" }, "");
    const gateDetail = _makeEl(doc, "div", { className: "wd-bw-gate-detail" }, "");
    const gateActions = _makeEl(doc, "div", { className: "wd-bw-gate-actions" });
    const gateDenyBtn = _makeEl(doc, "button", {
      id: "wdBrowserGateDenyBtn",
      type: "button",
      className: "wd-bw-btn wd-bw-btn-danger",
    }, "Deny & Cancel");
    const gateTakeoverBtn = _makeEl(doc, "button", {
      id: "wdBrowserGateTakeoverBtn",
      type: "button",
      className: "wd-bw-btn",
    }, "Take Over Browser");
    const gateApproveBtn = _makeEl(doc, "button", {
      id: "wdBrowserGateApproveBtn",
      type: "button",
      className: "wd-bw-btn wd-bw-btn-primary",
    }, "Approve Once");
    gateActions.appendChild(gateDenyBtn);
    gateActions.appendChild(gateTakeoverBtn);
    gateActions.appendChild(gateApproveBtn);
    gateCard.appendChild(gateTitle);
    gateCard.appendChild(gateBody);
    gateCard.appendChild(gateDetail);
    gateCard.appendChild(gateActions);
    gateDialog.appendChild(gateCard);

    if (doc.body && typeof doc.body.appendChild === "function") {
      doc.body.appendChild(backdrop);
      doc.body.appendChild(dock);
      doc.body.appendChild(gateDialog);
    }

    return {
      backdrop: backdrop,
      headerPill: headerPill,
      headerPillText: headerPillText,
      headerPillCreated: headerPillCreated,
      dock: dock,
      resizeHandle: resizeHandle,
      trustDomain: trustDomain,
      trustBadge: trustBadge,
      takeoverBtn: takeoverBtn,
      stopBtn: stopBtn,
      overflowBtn: overflowBtn,
      overflowMenu: overflowMenu,
      popoutBtn: popoutBtn,
      auditToggleBtn: auditToggleBtn,
      closeBtn: closeBtn,
      ownerBanner: ownerBanner,
      bannerLead: bannerLead,
      bannerBody: bannerBody,
      bannerTag: bannerTag,
      canvas: canvas,
      canvasEmpty: canvasEmpty,
      auditDrawer: auditDrawer,
      auditList: auditList,
      footerMeta: footerMeta,
      footerError: footerError,
      gateDialog: gateDialog,
      gateTitle: gateTitle,
      gateBody: gateBody,
      gateDetail: gateDetail,
      gateApproveBtn: gateApproveBtn,
      gateTakeoverBtn: gateTakeoverBtn,
      gateDenyBtn: gateDenyBtn,
    };
  }

  function _wireEvents() {
    const doc = _doc();
    const w = _win();

    _bind(els.headerPill, "click", function () { toggle(); });
    _bind(els.backdrop, "click", function () { close(); });
    _bind(els.closeBtn, "click", function () {
      state.overflowOpen = false;
      close();
    });
    _bind(els.overflowBtn, "click", function () {
      state.overflowOpen = !state.overflowOpen;
      _renderChrome();
    });
    _bind(els.takeoverBtn, "click", function () {
      if (state.controlState === "human") {
        resume();
      } else {
        takeover("human_requested");
      }
    });
    _bind(els.stopBtn, "click", function () { cancel("user_stop"); });
    _bind(els.popoutBtn, "click", function () {
      state.overflowOpen = false;
      popout(!state.popoutVisible);
    });
    _bind(els.auditToggleBtn, "click", function () {
      state.overflowOpen = false;
      state.auditOpen = !state.auditOpen;
      _renderChrome();
      if (state.auditOpen && state.sessionId) {
        loadAudit(DEFAULT_AUDIT_LIMIT);
      }
    });

    // Gate modal buttons (strictly zero auto-pick)
    _bind(els.gateApproveBtn, "click", function () { approveGate("approve_once"); });
    _bind(els.gateTakeoverBtn, "click", function () { approveGate("takeover"); });
    _bind(els.gateDenyBtn, "click", function () { approveGate("deny"); });

    // Resize drag handle
    _bind(els.resizeHandle, "pointerdown", _startResize);
    _bind(els.resizeHandle, "mousedown", _startResize);
    _bind(w, "pointermove", _moveResize);
    _bind(w, "mousemove", _moveResize);
    _bind(w, "pointerup", _endResize);
    _bind(w, "mouseup", _endResize);

    // Canvas input listeners (hard-gated on controlState === "human")
    _bind(els.canvas, "pointerdown", _onCanvasPointer("pointerdown"));
    _bind(els.canvas, "pointerup", _onCanvasPointer("pointerup"));
    _bind(els.canvas, "pointermove", _onCanvasPointer("pointermove"));
    _bind(els.canvas, "wheel", _onCanvasPointer("wheel"));
    _bind(els.canvas, "keydown", _onCanvasPointer("keydown"));
    _bind(els.canvas, "keyup", _onCanvasPointer("keyup"));
    _bind(els.canvas, "touchstart", _onCanvasPointer("touchstart"));
    _bind(els.canvas, "touchmove", _onCanvasPointer("touchmove"));
    _bind(els.canvas, "touchend", _onCanvasPointer("touchend"));

    // Global keyboard shortcut (Ctrl/Cmd+Shift+B) + Escape + Gate focus trap
    _bind(doc, "keydown", _onKeyDownGlobal);
  }

  // ---- Public API ----

  function init(opts) {
    if (initialized) {
      if (opts && typeof opts === "object") {
        cfg = Object.assign({}, cfg, opts);
        state.isLocalhost = isLocalhostClient();
        _renderChrome();
      }
      return api;
    }
    cfg = opts && typeof opts === "object" ? Object.assign({}, opts) : {};
    const doc = _doc();
    if (!doc || typeof doc.createElement !== "function") {
      return api;
    }
    state = _initialState();
    state.isLocalhost = isLocalhostClient();
    els = _buildDom(doc);
    _wireEvents();
    initialized = true;
    _renderAuditList();
    _renderChrome();
    return api;
  }

  function open(session) {
    if (!initialized) init();
    if (session && typeof session === "object") {
      attachSession(session);
    }
    state.open = true;
    _renderChrome();
    return api;
  }

  function close() {
    state.open = false;
    state.overflowOpen = false;
    _renderChrome();
    return api;
  }

  function toggle() {
    return state.open ? close() : open();
  }

  function attachSession(session) {
    if (!initialized) init();
    if (!session || typeof session !== "object") return api;
    state.lastError = "";
    state.hasFrame = false;
    state.lastFrameSeq = 0;
    state.auditEntries = [];
    _applySessionPayload(session);
    _renderAuditList();
    _openStream();
    return api;
  }

  function setState(nextState, meta) {
    if (!initialized) init();
    const norm = _normalizeState(nextState);
    const info = meta && typeof meta === "object" ? meta : {};
    const doc = _doc();

    state.controlState = norm;
    state.reason = info.reason !== undefined ? String(info.reason || "") : "";
    if (info.lastError !== undefined) {
      state.lastError = String(info.lastError || "");
    }

    if (norm === "gate") {
      if (!state.gateOpen && doc && doc.activeElement) {
        state.lastFocusEl = doc.activeElement;
      }
      state.gateOpen = true;
      state.gateInfo = {
        approvalId: String(info.approvalId || info.approval_id || state.gateInfo.approvalId || ""),
        title: String(info.title || "Tier-3 Human-Only Gate"),
        description: String(
          info.description || "Sensitive action blocked for manual review. Auto-pick is disabled."
        ),
        detail: String(info.detail || "auto_pick: false · human_only: true"),
      };
      _renderChrome();
      if (els && els.gateApproveBtn && typeof els.gateApproveBtn.focus === "function") {
        try { els.gateApproveBtn.focus(); } catch (_) {}
      }
    } else {
      const wasGateOpen = state.gateOpen;
      state.gateOpen = false;
      _renderChrome();
      if (wasGateOpen && state.lastFocusEl && typeof state.lastFocusEl.focus === "function") {
        try { state.lastFocusEl.focus(); } catch (_) {}
        state.lastFocusEl = null;
      }
    }
    return api;
  }

  function renderFrame(frame) {
    if (!initialized) init();
    if (!frame || typeof frame !== "object" || !els || !els.canvas) return false;
    const width = Number(frame.width);
    const height = Number(frame.height);
    if (Number.isFinite(width) && width > 0) els.canvas.width = Math.round(width);
    if (Number.isFinite(height) && height > 0) els.canvas.height = Math.round(height);
    if (Number.isFinite(Number(frame.seq))) state.lastFrameSeq = Number(frame.seq);
    state.hasFrame = true;

    const dataB64 = typeof frame.data_b64 === "string" ? frame.data_b64 : "";
    const mime = typeof frame.mime === "string" && frame.mime ? frame.mime : "image/jpeg";
    const w = _win();
    if (dataB64 && w && typeof w.Image === "function" && typeof els.canvas.getContext === "function") {
      try {
        const ctx = els.canvas.getContext("2d");
        if (ctx && typeof ctx.drawImage === "function") {
          const img = new w.Image();
          img.onload = function () {
            try { ctx.drawImage(img, 0, 0, els.canvas.width, els.canvas.height); } catch (_) {}
          };
          img.src = "data:" + mime + ";base64," + dataB64;
        }
      } catch (_) {}
    }
    _renderChrome();
    return true;
  }

  function takeover(reason) {
    if (!initialized) init();
    if (!state.sessionId) {
      setState("human", { reason: reason || "Manual control active." });
      return Promise.resolve({ ok: false, error: "no_session" });
    }
    state.lastError = "";
    return _requestJson("POST", _apiUrl("/takeover"), {
      reason: String(reason || "human_requested"),
    })
      .then(function (res) {
        if (res && res.session) {
          _applySessionPayload(res.session);
        } else {
          setState("human");
        }
        return res;
      })
      .catch(function (err) {
        state.lastError = err && err.message ? err.message : "Takeover failed";
        _renderChrome();
        return { ok: false, error: state.lastError };
      });
  }

  function resume() {
    if (!initialized) init();
    if (!state.sessionId) {
      return Promise.resolve({ ok: false, error: "no_session" });
    }
    state.lastError = "";
    return _requestJson("POST", _apiUrl("/resume"), {})
      .then(function (res) {
        if (res && res.session) {
          _applySessionPayload(res.session);
        } else {
          setState("agent");
        }
        return res;
      })
      .catch(function (err) {
        state.lastError = err && err.message ? err.message : "Resume failed";
        _renderChrome();
        return { ok: false, error: state.lastError };
      });
  }

  function cancel(reason) {
    if (!initialized) init();
    if (!state.sessionId) {
      _closeStream();
      setState("stopped");
      return Promise.resolve({ ok: false, error: "no_session" });
    }
    state.lastError = "";
    return _requestJson("POST", _apiUrl("/cancel"), {
      reason: String(reason || "cancelled"),
    })
      .then(function (res) {
        _closeStream();
        if (res && res.session) {
          _applySessionPayload(res.session);
        } else {
          setState("stopped");
        }
        return res;
      })
      .catch(function (err) {
        state.lastError = err && err.message ? err.message : "Stop failed";
        _renderChrome();
        return { ok: false, error: state.lastError };
      });
  }

  function popout(visible) {
    if (!initialized) init();
    if (!state.isLocalhost) {
      state.lastError = "Pop Out is available on localhost desktop only.";
      _renderChrome();
      return Promise.resolve({ ok: false, error: "non_localhost" });
    }
    if (!state.sessionId) {
      return Promise.resolve({ ok: false, error: "no_session" });
    }
    state.lastError = "";
    const nextVisible = visible === undefined ? !state.popoutVisible : Boolean(visible);
    return _requestJson("POST", _apiUrl("/popout"), { visible: nextVisible })
      .then(function (res) {
        if (res && res.session) {
          _applySessionPayload(res.session);
        } else {
          state.popoutVisible = nextVisible;
          _renderChrome();
        }
        return res;
      })
      .catch(function (err) {
        state.lastError = err && err.message ? err.message : "Popout toggle failed";
        _renderChrome();
        return { ok: false, error: state.lastError };
      });
  }

  function approveGate(decision, extra) {
    if (!initialized) init();
    const norm = String(decision || "approve_once").trim().toLowerCase();
    if (norm === "takeover") {
      state.gateOpen = false;
      return takeover("tier3_gate_takeover");
    }
    if (!state.sessionId) {
      state.gateOpen = false;
      setState(norm === "deny" ? "stopped" : "agent");
      return Promise.resolve({ ok: false, error: "no_session", auto_pick: false });
    }
    state.lastError = "";
    const payload = Object.assign(
      {
        decision: norm === "deny" ? "deny" : "approve_once",
        auto_pick: false,
        approval_id: state.gateInfo.approvalId || "",
      },
      extra && typeof extra === "object" ? extra : {}
    );
    // Hard invariant: Tier-3 approvals must NEVER set auto_pick to true.
    payload.auto_pick = false;
    return _requestJson("POST", _apiUrl("/approve"), payload)
      .then(function (res) {
        state.gateOpen = false;
        if (res && res.session) {
          _applySessionPayload(res.session);
        } else {
          setState(payload.decision === "deny" ? "stopped" : "agent");
        }
        return res;
      })
      .catch(function (err) {
        state.lastError = err && err.message ? err.message : "Gate decision failed";
        _renderChrome();
        return { ok: false, error: state.lastError, auto_pick: false };
      });
  }

  function loadAudit(limit) {
    if (!initialized) init();
    if (!state.sessionId) {
      state.auditEntries = [];
      _renderAuditList();
      _renderChrome();
      return Promise.resolve({ ok: true, entries: [] });
    }
    const cap = Math.max(1, Math.min(1000, Number(limit) || DEFAULT_AUDIT_LIMIT));
    return _requestJson("GET", _apiUrl("/audit?limit=" + cap))
      .then(function (res) {
        const entries = res && Array.isArray(res.entries) ? res.entries : [];
        state.auditEntries = entries;
        _renderAuditList();
        _renderChrome();
        return res;
      })
      .catch(function (err) {
        state.lastError = err && err.message ? err.message : "Failed to load audit";
        _renderChrome();
        return { ok: false, error: state.lastError, entries: [] };
      });
  }

  function getState() {
    return {
      open: state.open,
      state: state.controlState,
      sessionId: state.sessionId,
      profileId: state.profileId,
      domain: state.domain,
      url: state.url,
      auditCount: state.auditEntries.length,
      auditEntries: state.auditEntries.slice(),
      auditOpen: state.auditOpen,
      overflowOpen: state.overflowOpen,
      gateOpen: state.gateOpen,
      streamConnected: state.streamConnected,
      popoutVisible: state.popoutVisible,
      dockWidth: state.dockWidth,
      lastFrameSeq: state.lastFrameSeq,
      hasFrame: state.hasFrame,
      forwardedInputCount: state.forwardedInputCount,
      lastError: state.lastError,
      isLocalhost: state.isLocalhost,
    };
  }

  function destroy() {
    _closeStream();
    _unbindAll();
    _setBodyDockClass(false);
    if (els) {
      if (els.backdrop && els.backdrop.parentNode) els.backdrop.parentNode.removeChild(els.backdrop);
      if (els.dock && els.dock.parentNode) els.dock.parentNode.removeChild(els.dock);
      if (els.gateDialog && els.gateDialog.parentNode) els.gateDialog.parentNode.removeChild(els.gateDialog);
      if (els.headerPillCreated && els.headerPill && els.headerPill.parentNode) {
        els.headerPill.parentNode.removeChild(els.headerPill);
      }
    }
    els = null;
    cfg = null;
    initialized = false;
    resizeDragging = false;
    state = _initialState();
    return api;
  }

  const api = {
    init: init,
    open: open,
    close: close,
    toggle: toggle,
    attachSession: attachSession,
    setState: setState,
    renderFrame: renderFrame,
    takeover: takeover,
    resume: resume,
    cancel: cancel,
    popout: popout,
    approveGate: approveGate,
    loadAudit: loadAudit,
    formatAuditTimestamp: formatAuditTimestamp,
    isLocalhostClient: isLocalhostClient,
    getState: getState,
    destroy: destroy,
  };

  // Auto-init cleanly in real browsers when DOM is ready (skipped under Node tests).
  if (typeof module === "undefined" && typeof document !== "undefined" && typeof window !== "undefined") {
    const boot = function () {
      if (!initialized && !window.__wdBrowserWorkspaceNoAutoInit) {
        init();
      }
    };
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", boot, { once: true });
    } else {
      boot();
    }
  }

  return api;
});
