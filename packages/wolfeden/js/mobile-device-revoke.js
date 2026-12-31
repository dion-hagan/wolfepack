/* Mobile Companion M4: Device & Privacy sheet + Self-Service Unlink (wp-kzl.5).
 * App Store Guideline 5.1.1(v): lets any paired device (Read-only or Operator)
 * inspect its pairing state, review local-first privacy guarantees, and unlink
 * itself immediately. Strictly DOM-safe (textContent-only nodes), zero external
 * URLs, zero hardcoded colors, and >=44px touch targets.
 */
(function () {
  "use strict";

  var PRIVACY_SUMMARY =
    "Zero tracking \u00b7 Keys stay on your machine \u00b7 Tier-3 actions blocked on mobile";

  var DEVICE_TOKEN_STORAGE_KEYS = [
    "wolfeden_mobile_device_token",
    "wolfeden_mobile_session_token",
    "wolfeden_mobile_refresh_token",
    "wolfeden_mobile_device_info",
  ];

  var state = {
    open: false,
    loading: false,
    unlinking: false,
    confirming: false,
    unlinked: false,
    paired: false,
    device: null,
    error: "",
  };

  var backdropEl = null;
  var contentEl = null;

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node && node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function readStoredToken() {
    var keys = ["wolfeden_mobile_device_token", "wolfeden_mobile_session_token"];
    var i;
    for (i = 0; i < keys.length; i += 1) {
      try {
        var ls = window.localStorage ? window.localStorage.getItem(keys[i]) : null;
        if (ls && String(ls).trim()) return String(ls).trim();
      } catch (e) { /* private mode */ }
      try {
        var ss = window.sessionStorage ? window.sessionStorage.getItem(keys[i]) : null;
        if (ss && String(ss).trim()) return String(ss).trim();
      } catch (e) { /* private mode */ }
    }
    return "";
  }

  function buildAuthHeaders(extra) {
    var headers = {};
    var k;
    if (extra) {
      for (k in extra) {
        if (Object.prototype.hasOwnProperty.call(extra, k)) {
          headers[k] = extra[k];
        }
      }
    }
    var tok = readStoredToken();
    if (tok) {
      headers.Authorization = "Bearer " + tok;
    }
    return headers;
  }

  function clearLocalTokens() {
    var i;
    for (i = 0; i < DEVICE_TOKEN_STORAGE_KEYS.length; i += 1) {
      var key = DEVICE_TOKEN_STORAGE_KEYS[i];
      try {
        if (window.localStorage) window.localStorage.removeItem(key);
      } catch (e) { /* private mode */ }
      try {
        if (window.sessionStorage) window.sessionStorage.removeItem(key);
      } catch (e) { /* private mode */ }
    }
  }

  function scopeLabel(scopes) {
    if (Array.isArray(scopes) && scopes.indexOf("operate") !== -1) {
      return "Operator (24h)";
    }
    return "Read-only";
  }

  function ensureModal() {
    if (backdropEl && contentEl) return;

    backdropEl = document.getElementById("mcPrivacyBackdrop");
    if (!backdropEl) {
      backdropEl = el("div", "mc-modal-backdrop");
      backdropEl.id = "mcPrivacyBackdrop";
      backdropEl.setAttribute("role", "dialog");
      backdropEl.setAttribute("aria-modal", "true");
      backdropEl.setAttribute("aria-labelledby", "mcPrivacyTitle");
      backdropEl.hidden = true;

      var card = el("div", "mc-modal-card mc-privacy-card");
      var head = el("div", "mc-modal-head");
      var title = el("h2", "mc-modal-title", "Device & Privacy");
      title.id = "mcPrivacyTitle";
      var closeBtn = el("button", "mc-icon-btn", "\u2715");
      closeBtn.id = "mcPrivacyClose";
      closeBtn.type = "button";
      closeBtn.setAttribute("aria-label", "Close Device and Privacy");
      closeBtn.addEventListener("click", close);

      head.appendChild(title);
      head.appendChild(closeBtn);

      contentEl = el("div", "mc-privacy-body");
      contentEl.id = "mcPrivacyBody";

      card.appendChild(head);
      card.appendChild(contentEl);
      backdropEl.appendChild(card);

      backdropEl.addEventListener("click", function (ev) {
        if (ev.target === backdropEl) close();
      });

      var host = document.getElementById("mcApp") || document.body;
      host.appendChild(backdropEl);
    } else {
      contentEl = document.getElementById("mcPrivacyBody");
    }
  }

  function render() {
    ensureModal();
    if (!contentEl) return;
    clearNode(contentEl);

    var summaryBox = el("div", "mc-privacy-summary");
    summaryBox.appendChild(el("p", "mc-privacy-summary-text", PRIVACY_SUMMARY));
    contentEl.appendChild(summaryBox);

    if (state.unlinked) {
      var doneBox = el("div", "mc-privacy-status mc-badge-ok");
      doneBox.setAttribute("role", "status");
      doneBox.appendChild(el("p", "mc-privacy-status-title", "Device unlinked"));
      doneBox.appendChild(
        el(
          "p",
          "mc-privacy-status-desc",
          "Local tokens were cleared and this device can no longer access WolfeDen until re-paired."
        )
      );
      contentEl.appendChild(doneBox);

      var doneActions = el("div", "mc-action-row");
      var doneCloseBtn = el("button", "mc-btn", "Close");
      doneCloseBtn.type = "button";
      doneCloseBtn.addEventListener("click", close);
      doneActions.appendChild(doneCloseBtn);
      contentEl.appendChild(doneActions);
      return;
    }

    var card = el("div", "mc-privacy-device-card");
    if (state.loading) {
      card.appendChild(el("p", "mc-detail-meta", "Checking pairing status\u2026"));
    } else if (state.paired && state.device) {
      var devRow = el("div", "mc-privacy-device-head");
      var label = String(state.device.label || state.device.name || "Paired device");
      devRow.appendChild(el("strong", "mc-privacy-device-label", label));
      var badge = el("span", "mc-badge", scopeLabel(state.device.effective_scopes || state.device.scopes));
      devRow.appendChild(badge);
      card.appendChild(devRow);
      if (state.device.device_id) {
        card.appendChild(el("p", "mc-detail-meta", "ID: " + String(state.device.device_id)));
      }
      card.appendChild(
        el(
          "p",
          "mc-detail-body",
          "Unlinking revokes this device's session and refresh tokens immediately. Other paired devices stay connected."
        )
      );
    } else {
      card.appendChild(el("strong", "mc-privacy-device-label", "Not paired"));
      card.appendChild(
        el(
          "p",
          "mc-detail-body",
          "Viewing locally or without an active mobile device token. Pair from desktop Settings to manage this device."
        )
      );
    }
    contentEl.appendChild(card);

    if (state.error) {
      var errEl = el("p", "mc-privacy-error", state.error);
      errEl.setAttribute("role", "alert");
      contentEl.appendChild(errEl);
    }

    if (state.paired && state.device) {
      if (state.confirming) {
        var confirmBox = el("div", "mc-privacy-confirm");
        confirmBox.appendChild(
          el(
            "p",
            "mc-privacy-confirm-text",
            "Unlink this device now? You will need to scan a new pairing code to reconnect."
          )
        );
        var confirmRow = el("div", "mc-action-row");
        var cancelBtn = el("button", "mc-btn", "Cancel");
        cancelBtn.type = "button";
        cancelBtn.disabled = state.unlinking;
        cancelBtn.addEventListener("click", function () {
          state.confirming = false;
          state.error = "";
          render();
        });

        var confirmBtn = el(
          "button",
          "mc-btn mc-btn-danger",
          state.unlinking ? "Unlinking\u2026" : "Confirm Unlink"
        );
        confirmBtn.id = "mcPrivacyConfirmUnlinkBtn";
        confirmBtn.type = "button";
        confirmBtn.disabled = state.unlinking;
        confirmBtn.addEventListener("click", function () {
          unlinkThisDevice();
        });

        confirmRow.appendChild(cancelBtn);
        confirmRow.appendChild(confirmBtn);
        confirmBox.appendChild(confirmRow);
        contentEl.appendChild(confirmBox);
      } else {
        var actionRow = el("div", "mc-action-row");
        var unlinkBtn = el("button", "mc-btn mc-btn-danger", "Unlink This Device");
        unlinkBtn.id = "mcPrivacyUnlinkBtn";
        unlinkBtn.type = "button";
        unlinkBtn.addEventListener("click", function () {
          state.confirming = true;
          state.error = "";
          render();
        });
        actionRow.appendChild(unlinkBtn);
        contentEl.appendChild(actionRow);
      }
    }
  }

  function refreshDeviceInfo() {
    if (typeof window.fetch !== "function") {
      state.loading = false;
      state.paired = false;
      state.device = null;
      render();
      return Promise.resolve(state);
    }

    state.loading = true;
    state.error = "";
    render();

    return window
      .fetch("/api/mobile/me", {
        method: "GET",
        headers: buildAuthHeaders({ Accept: "application/json" }),
      })
      .then(function (resp) {
        if (!resp || !resp.ok) {
          state.paired = false;
          state.device = null;
          state.loading = false;
          render();
          return state;
        }
        return resp.json().then(function (data) {
          if (data && data.ok && data.device_id) {
            state.paired = true;
            state.device = data;
          } else {
            state.paired = false;
            state.device = null;
          }
          state.loading = false;
          render();
          return state;
        });
      })
      .catch(function () {
        state.paired = false;
        state.device = null;
        state.loading = false;
        render();
        return state;
      });
  }

  function unlinkThisDevice() {
    if (state.unlinking) return Promise.resolve(false);
    if (typeof window.fetch !== "function") {
      state.error = "Unable to reach WolfeDen to unlink this device.";
      render();
      return Promise.resolve(false);
    }

    state.unlinking = true;
    state.error = "";
    render();

    return window
      .fetch("/api/mobile/me/revoke", {
        method: "POST",
        headers: buildAuthHeaders({
          "Content-Type": "application/json",
          Accept: "application/json",
        }),
        body: JSON.stringify({ confirm: true }),
      })
      .then(function (resp) {
        return resp
          .json()
          .catch(function () { return {}; })
          .then(function (data) {
            if (resp && resp.ok && data && data.ok && data.revoked) {
              clearLocalTokens();
              state.unlinking = false;
              state.confirming = false;
              state.paired = false;
              state.device = null;
              state.unlinked = true;
              state.error = "";
              render();
              return true;
            }
            state.unlinking = false;
            state.error =
              (data && (data.message || data.error)) ||
              "Could not unlink this device. Please try again.";
            render();
            return false;
          });
      })
      .catch(function () {
        state.unlinking = false;
        state.error = "Network error while unlinking device. Please try again.";
        render();
        return false;
      });
  }

  function open() {
    ensureModal();
    state.open = true;
    state.confirming = false;
    state.unlinked = false;
    state.error = "";
    if (backdropEl) backdropEl.hidden = false;
    render();
    refreshDeviceInfo();
    var closeBtn = document.getElementById("mcPrivacyClose");
    if (closeBtn && typeof closeBtn.focus === "function") closeBtn.focus();
  }

  function close() {
    state.open = false;
    state.confirming = false;
    if (backdropEl) backdropEl.hidden = true;
  }

  function bindTriggers() {
    var btn = document.getElementById("mcPrivacyBtn");
    if (btn) {
      btn.addEventListener("click", open);
    }
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && state.open) {
        close();
      }
    });
  }

  window.WolfeDenMobilePrivacy = {
    open: open,
    close: close,
    refreshDeviceInfo: refreshDeviceInfo,
    unlinkThisDevice: unlinkThisDevice,
    clearLocalTokens: clearLocalTokens,
    getState: function () { return state; },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindTriggers);
  } else {
    bindTriggers();
  }
})();
