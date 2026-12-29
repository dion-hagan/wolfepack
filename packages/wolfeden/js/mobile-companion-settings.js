/* Mobile Companion M3-A Device Pairing Settings Card (wp-kzl.6).
 *
 * Mounts inside #sec-mobile-companion in Settings.
 * - Shows bind mode (loopback / Tailscale / LAN) + Pair a device action.
 * - Renders 60s single-use QR SVG + 8-char SAS (XXXX-XXXX) + live countdown
 *   + Regenerate button + explicit expired state.
 * - Lists paired devices with Read-only scope badge + Revoke action gated
 *   behind window.WolfeDenImpactConfirm.ask with exact case-sensitive
 *   type-to-confirm of the device label.
 * - Displays collapsible redacted audit trail (last 20 events).
 * - All dynamic text uses textContent; SVG QR is parsed via DOMParser and
 *   restricted to safe SVG geometry elements.
 */
(function (global) {
  "use strict";

  var SECTION_ID = "sec-mobile-companion";
  var SAFE_SVG_TAGS = { svg: true, rect: true, path: true, g: true, title: true };

  var state = {
    devices: [],
    audit: [],
    bindMode: null,
    challenge: null,
    countdownTimer: null,
    statusText: "",
    statusError: false,
    auditOpen: false,
    busy: false,
  };

  function doc() {
    return typeof document !== "undefined" ? document : null;
  }

  function el(tag, cls, text) {
    var d = doc();
    var node = d.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function stopCountdown() {
    if (state.countdownTimer) {
      clearInterval(state.countdownTimer);
      state.countdownTimer = null;
    }
  }

  function buildSafeSvg(svgString) {
    if (!svgString || typeof DOMParser === "undefined") return null;
    try {
      var parser = new DOMParser();
      var parsed = parser.parseFromString(String(svgString), "image/svg+xml");
      var root = parsed && parsed.documentElement;
      if (!root || String(root.nodeName).toLowerCase() !== "svg") return null;
      var walk = root.querySelectorAll("*");
      for (var i = 0; i < walk.length; i++) {
        var tag = String(walk[i].nodeName).toLowerCase();
        if (!SAFE_SVG_TAGS[tag]) return null;
        var attrs = walk[i].attributes;
        for (var j = attrs.length - 1; j >= 0; j--) {
          var name = String(attrs[j].name).toLowerCase();
          if (name.indexOf("on") === 0 || name === "href" || name === "xlink:href") {
            walk[i].removeAttribute(attrs[j].name);
          }
        }
      }
      return doc().importNode(root, true);
    } catch (_) {
      return null;
    }
  }

  function formatBindNotice(bindMode) {
    if (!bindMode || !bindMode.mode) return { pill: "Loopback", text: "Local-only bind. Enable LAN Hub or Tailscale to pair from your phone." };
    var mode = String(bindMode.mode);
    if (mode === "tailscale") {
      return { pill: "Tailscale", text: "Tailscale interface detected (" + (bindMode.host_hint || bindMode.bound_host || "") + ")." };
    }
    if (mode === "lan_and_tailscale") {
      return { pill: "LAN + Tailscale", text: "Reachable on local network and Tailscale (" + (bindMode.host_hint || "") + ")." };
    }
    if (mode === "lan") {
      return { pill: "LAN", text: "LAN Hub bound (" + (bindMode.host_hint || bindMode.bound_host || "") + ")." };
    }
    return { pill: "Loopback", text: "Loopback-only (" + (bindMode.bound_host || "127.0.0.1") + "). Phone pairing requires LAN Hub or Tailscale." };
  }

  function setStatus(msg, isError) {
    state.statusText = msg ? String(msg) : "";
    state.statusError = Boolean(isError);
  }

  function remainingSeconds() {
    if (!state.challenge) return 0;
    var expMs = Number(state.challenge.expires_at) * 1000;
    return Math.max(0, Math.ceil((expMs - Date.now()) / 1000));
  }

  function renderCountdown() {
    var d = doc();
    if (!d) return;
    var box = d.getElementById("mcChallengeBox");
    var cd = d.getElementById("mcCountdownText");
    if (!box || !cd || !state.challenge) return;
    var rem = remainingSeconds();
    if (rem <= 0) {
      box.classList.add("is-expired");
      cd.classList.add("is-expired");
      cd.textContent = "Code expired — click Regenerate for a fresh 60s code.";
      stopCountdown();
    } else {
      box.classList.remove("is-expired");
      cd.classList.remove("is-expired");
      cd.textContent = "Expires in " + rem + "s (single use)";
    }
  }

  function startCountdown() {
    stopCountdown();
    renderCountdown();
    state.countdownTimer = setInterval(renderCountdown, 500);
  }

  function formatOperatorRemaining(dev) {
    if (!dev || !dev.operator_expires_at) return "";
    var expMs = Number(dev.operator_expires_at) * 1000;
    if (!isFinite(expMs)) return "";
    var remMs = expMs - Date.now();
    if (remMs <= 0) return "";
    var remHours = Math.ceil(remMs / 3600000);
    if (remHours <= 1) {
      var remMins = Math.max(1, Math.ceil(remMs / 60000));
      return remMins < 60 ? (remMins + "m left") : "1h left";
    }
    return remHours + "h left";
  }

  function isDeviceOperator(dev) {
    var scopes = (dev && Array.isArray(dev.effective_scopes))
      ? dev.effective_scopes
      : (dev && Array.isArray(dev.scopes) ? dev.scopes : ["read"]);
    if (scopes.indexOf("operate") === -1) return false;
    return Boolean(formatOperatorRemaining(dev));
  }

  function render() {
    var d = doc();
    if (!d) return;
    var root = d.getElementById(SECTION_ID);
    if (!root) return;
    clearNode(root);

    // Header
    var head = el("div", "settings-card-head mc-head");
    var titleWrap = el("div", "");
    titleWrap.appendChild(el("h2", "", "Mobile Companion"));
    titleWrap.appendChild(el("p", "settings-card-sub", "Pair your phone using a 60-second single-use QR code and 8-character SAS verification. Newly paired devices start Read-only."));
    var pairBtn = el("button", "mc-btn mc-btn-primary", state.busy ? "Working..." : "Pair a device");
    pairBtn.type = "button";
    pairBtn.disabled = state.busy;
    pairBtn.addEventListener("click", function () { startPairingChallenge(); });
    head.appendChild(titleWrap);
    head.appendChild(pairBtn);
    root.appendChild(head);

    // Bind mode banner
    var notice = formatBindNotice(state.bindMode);
    var bindRow = el("div", "mc-bind-row");
    bindRow.appendChild(el("span", "mc-pill mc-pill-mode", notice.pill));
    bindRow.appendChild(el("span", "", notice.text));
    root.appendChild(bindRow);

    if (state.statusText) {
      root.appendChild(el("div", "mc-status-msg" + (state.statusError ? " is-error" : ""), state.statusText));
    }

    // Active challenge QR + SAS box
    if (state.challenge) {
      var box = el("div", "mc-challenge-box");
      box.id = "mcChallengeBox";
      var qrWrap = el("div", "mc-qr-wrap");
      var safeSvg = buildSafeSvg(state.challenge.qr_svg);
      if (safeSvg) {
        qrWrap.appendChild(safeSvg);
      } else {
        qrWrap.appendChild(el("span", "", "QR unavailable"));
      }
      box.appendChild(qrWrap);

      var sasPanel = el("div", "mc-sas-panel");
      sasPanel.appendChild(el("span", "mc-sas-label", "Match this 8-character code on your phone"));
      sasPanel.appendChild(el("div", "mc-sas-code", state.challenge.sas || "---- ----"));
      var cd = el("div", "mc-countdown", "");
      cd.id = "mcCountdownText";
      sasPanel.appendChild(cd);

      var actions = el("div", "mc-challenge-actions");
      var regenBtn = el("button", "mc-btn", "Regenerate");
      regenBtn.type = "button";
      regenBtn.disabled = state.busy;
      regenBtn.addEventListener("click", function () { startPairingChallenge(); });
      var dismissBtn = el("button", "mc-btn", "Dismiss");
      dismissBtn.type = "button";
      dismissBtn.addEventListener("click", function () {
        stopCountdown();
        state.challenge = null;
        render();
      });
      actions.appendChild(regenBtn);
      actions.appendChild(dismissBtn);
      sasPanel.appendChild(actions);

      box.appendChild(sasPanel);
      root.appendChild(box);
      renderCountdown();
    }

    // Paired devices list
    var devHeader = el("h3", "", "Paired Devices (" + state.devices.length + ")");
    devHeader.style.fontSize = "13px";
    devHeader.style.margin = "14px 0 6px";
    root.appendChild(devHeader);

    var list = el("div", "mc-device-list");
    if (!state.devices.length) {
      list.appendChild(el("div", "mc-empty", "No mobile devices paired yet."));
    } else {
      for (var i = 0; i < state.devices.length; i++) {
        (function (dev) {
          var row = el("div", "mc-device-row");
          var meta = el("div", "mc-device-meta");
          var titleLine = el("div", "mc-device-title-line");
          titleLine.appendChild(el("span", "mc-device-label", dev.label || dev.device_id));
          var isOp = isDeviceOperator(dev);
          var opRem = isOp ? formatOperatorRemaining(dev) : "";
          titleLine.appendChild(
            el(
              "span",
              "mc-pill " + (isOp ? "mc-pill-op" : "mc-pill-ro"),
              isOp ? ("Operator \u00b7 " + opRem) : "Read-only"
            )
          );
          meta.appendChild(titleLine);
          meta.appendChild(
            el(
              "span",
              "mc-device-dates",
              "Paired: " + (dev.created_at || "unknown") + " \u2022 Last seen: " + (dev.last_seen || "unknown")
            )
          );
          var rowActions = el("div", "mc-device-actions");
          var scopeBtn = el(
            "button",
            "mc-btn " + (isOp ? "mc-btn-op-active" : ""),
            isOp ? "Switch to Read-only" : "Enable 24h Operator"
          );
          scopeBtn.type = "button";
          scopeBtn.disabled = state.busy;
          scopeBtn.addEventListener("click", function () {
            toggleDeviceScope(dev, isOp ? "read" : "operate");
          });
          var revokeBtn = el("button", "mc-btn mc-btn-danger", "Revoke");
          revokeBtn.type = "button";
          revokeBtn.disabled = state.busy;
          revokeBtn.addEventListener("click", function () { revokeDevice(dev); });
          rowActions.appendChild(scopeBtn);
          rowActions.appendChild(revokeBtn);
          row.appendChild(meta);
          row.appendChild(rowActions);
          list.appendChild(row);
        })(state.devices[i]);
      }
    }
    root.appendChild(list);

    // Collapsible audit events
    var details = el("details", "mc-audit");
    details.open = state.auditOpen;
    details.addEventListener("toggle", function () { state.auditOpen = details.open; });
    details.appendChild(el("summary", "", "Recent pairing & revoke audit (" + state.audit.length + ")"));
    var auditList = el("div", "mc-audit-list");
    if (!state.audit.length) {
      auditList.appendChild(el("div", "mc-empty", "No audit events recorded yet."));
    } else {
      for (var k = 0; k < state.audit.length; k++) {
        var ev = state.audit[k];
        var aRow = el("div", "mc-audit-row");
        var left = String(ev.event || "event");
        if (ev.device_id) left += " • " + ev.device_id;
        if (ev.label) left += " (" + ev.label + ")";
        if (ev.reason) left += " [" + ev.reason + "]";
        aRow.appendChild(el("span", "", left));
        aRow.appendChild(el("span", "", ev.ts || ""));
        auditList.appendChild(aRow);
      }
    }
    details.appendChild(auditList);
    root.appendChild(details);
  }

  function loadDevices() {
    if (typeof fetch !== "function") return Promise.resolve();
    return fetch("/api/mobile/devices", { credentials: "same-origin" })
      .then(function (res) {
        return res.json().then(function (data) { return { ok: res.ok, data: data }; });
      })
      .then(function (out) {
        if (!out.ok || !out.data || !out.data.ok) {
          setStatus((out.data && (out.data.message || out.data.error)) || "Unable to load paired devices.", true);
        } else {
          state.devices = Array.isArray(out.data.devices) ? out.data.devices : [];
          state.audit = Array.isArray(out.data.audit) ? out.data.audit : [];
          state.bindMode = out.data.bind_mode || null;
        }
        render();
      })
      .catch(function () {
        setStatus("Network error loading paired devices.", true);
        render();
      });
  }

  function startPairingChallenge() {
    if (state.busy || typeof fetch !== "function") return Promise.resolve();
    state.busy = true;
    setStatus("Generating 60-second pairing code...", false);
    render();
    return fetch("/api/mobile/pair/challenge", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    })
      .then(function (res) {
        return res.json().then(function (data) { return { ok: res.ok, data: data }; });
      })
      .then(function (out) {
        state.busy = false;
        if (!out.ok || !out.data || !out.data.ok) {
          setStatus((out.data && (out.data.message || out.data.error)) || "Could not create pairing challenge.", true);
        } else {
          state.challenge = out.data;
          if (out.data.bind_mode) state.bindMode = out.data.bind_mode;
          setStatus("Scan the QR code with your phone and confirm the 8-character code matches.", false);
          startCountdown();
        }
        render();
      })
      .catch(function () {
        state.busy = false;
        setStatus("Network error generating pairing code.", true);
        render();
      });
  }

  function confirmOperatorOptIn(dev) {
    var ask = global.WolfeDenImpactConfirm && global.WolfeDenImpactConfirm.ask;
    if (typeof ask !== "function") {
      setStatus("Confirmation modal unavailable — Operator opt-in blocked for safety.", true);
      render();
      return Promise.resolve(false);
    }
    return ask({
      title: "Enable 24h Operator mode",
      target: dev.label || dev.device_id,
      severity: "warning",
      confirmLabel: "Enable 24h Operator",
      impacts: [
        "Allows this device to invoke allowlisted Tier-2 actions (approve asks, reply to threads, create/close beads) for 24 hours.",
        "Tier-3 admin, secret, policy, restart, and delete routes remain permanently blocked on mobile.",
        "Automatically downgrades back to Read-only when the 24-hour window expires.",
      ],
    });
  }

  function toggleDeviceScope(dev, targetMode) {
    if (!dev || !dev.device_id || state.busy || typeof fetch !== "function") return Promise.resolve();
    var mode = targetMode === "operate" ? "operate" : "read";
    var gate = mode === "operate" ? confirmOperatorOptIn(dev) : Promise.resolve(true);
    return gate.then(function (confirmed) {
      if (!confirmed) return;
      state.busy = true;
      render();
      return fetch("/api/mobile/devices/" + encodeURIComponent(dev.device_id) + "/scope", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          mode: mode,
          ttl_hours: 24,
          confirm: true,
        }),
      })
        .then(function (res) {
          return res.json().then(function (data) { return { ok: res.ok, data: data }; });
        })
        .then(function (out) {
          state.busy = false;
          if (!out.ok || !out.data || !out.data.ok) {
            setStatus((out.data && (out.data.message || out.data.error)) || "Failed to update device permissions.", true);
            render();
            return;
          }
          setStatus(
            mode === "operate"
              ? ("Enabled 24h Operator mode for " + (dev.label || dev.device_id) + ".")
              : ("Switched " + (dev.label || dev.device_id) + " back to Read-only."),
            false
          );
          return loadDevices();
        })
        .catch(function () {
          state.busy = false;
          setStatus("Network error updating device permissions.", true);
          render();
        });
    });
  }

  function confirmRevoke(dev) {
    var ask = global.WolfeDenImpactConfirm && global.WolfeDenImpactConfirm.ask;
    if (typeof ask !== "function") {
      setStatus("Confirmation modal unavailable — revoke blocked for safety.", true);
      render();
      return Promise.resolve(false);
    }
    return ask({
      title: "Revoke paired device",
      target: dev.label || dev.device_id,
      severity: "critical",
      confirmName: dev.label || "",
      confirmLabel: "Revoke Device",
      impacts: [
        "This device loses access immediately on its next API call.",
        "Existing session and refresh tokens for this device are invalidated.",
        "Other paired devices remain unaffected.",
      ],
    });
  }

  function revokeDevice(dev) {
    if (!dev || !dev.device_id || state.busy) return Promise.resolve();
    return confirmRevoke(dev).then(function (confirmed) {
      if (!confirmed) return;
      state.busy = true;
      render();
      return fetch("/api/mobile/devices/" + encodeURIComponent(dev.device_id) + "/revoke", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm_label: dev.label || "" }),
      })
        .then(function (res) {
          return res.json().then(function (data) { return { ok: res.ok, data: data }; });
        })
        .then(function (out) {
          state.busy = false;
          if (!out.ok || !out.data || !out.data.ok) {
            setStatus((out.data && (out.data.message || out.data.error)) || "Failed to revoke device.", true);
            render();
            return;
          }
          setStatus("Revoked device: " + (dev.label || dev.device_id), false);
          return loadDevices();
        })
        .catch(function () {
          state.busy = false;
          setStatus("Network error revoking device.", true);
          render();
        });
    });
  }

  function init() {
    var d = doc();
    if (!d || !d.getElementById(SECTION_ID)) return;
    render();
    loadDevices();
  }

  global.WolfeDenMobileCompanion = {
    init: init,
    refresh: loadDevices,
    startPairingChallenge: startPairingChallenge,
    toggleDeviceScope: toggleDeviceScope,
    revokeDevice: revokeDevice,
  };

  var d = doc();
  if (d) {
    if (d.readyState === "loading") {
      d.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }
})(typeof window !== "undefined" ? window : globalThis);
