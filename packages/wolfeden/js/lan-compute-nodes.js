/* LAN Compute Nodes UI (Apple M4 Pro · 48 GB) — wp-1j5.12.
 *
 * Mounts:
 *   1. Settings card (#sec-lan-compute-nodes) right before #sec-lan-hub
 *      (or inside #settingsView .settings-inner).
 *   2. Compact live LAN slot status pills alongside RTX 5090 local-basalt
 *      in Fleet Capacity (#usageFleetPanel and #beadsFleetStrip) when
 *      lan_compute nodes are configured.
 *
 * Security invariants:
 *   - Strictly $0 lan_compute only; rented GPU remains spend-locked.
 *   - Never accepts or renders raw secret tokens; env var name + present/missing badge only.
 *   - Zero innerHTML usage (createElement / textContent only).
 */
(function (global) {
  "use strict";

  var CARD_ID = "sec-lan-compute-nodes";
  var NAV_ID = "lanComputeNavBtn";
  var FLEET_PILLS_USAGE_ID = "lanComputeUsagePills";
  var FLEET_PILLS_BEADS_ID = "lanComputeBeadsPills";

  var DEFAULT_PROFILE = {
    node_kind: "lan_compute",
    engine: "llama-cpp",
    port: 8086,
    max_slots: 2,
    context_length: 65536,
    auth_token_env: "WOLFEPACK_LAN_M4_TOKEN",
    hardware_profile: "Apple M4 Pro · 48 GB",
    cost_tier: "$0 LAN",
  };

  var state = {
    nodes: [],
    defaultProfile: Object.assign({}, DEFAULT_PROFILE),
    contextPresets: [],  // wp-1j5.16: canonical context presets from API
    rentedSpendLocked: true,
    demoMode: false,
    editingNodeId: null,
    probes: {},
    draftProbe: null,
    statusText: "",
    statusKind: "",
    pendingDeleteId: null,
    busy: false,
    loaded: false,
  };

  function d() {
    return typeof document !== "undefined" ? document : null;
  }

  function el(tag, cls, text) {
    var doc = d();
    var node = doc.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function apiFetch(url, opts) {
    var options = Object.assign({ credentials: "same-origin" }, opts || {});
    options.headers = Object.assign({ Accept: "application/json" }, options.headers || {});
    if (options.body && !options.headers["Content-Type"]) {
      options.headers["Content-Type"] = "application/json";
    }
    return fetch(url, options).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        return { ok: resp.ok, status: resp.status, data: data };
      });
    });
  }

  function setStatus(text, kind) {
    state.statusText = text || "";
    state.statusKind = kind || "";
    updateStatusLine();
  }

  function updateStatusLine() {
    var doc = d();
    if (!doc) return;
    var node = doc.getElementById("lanNodesStatusLine");
    if (!node) return;
    node.textContent = state.statusText;
    node.className = "lan-status-msg" + (state.statusKind === "err" ? " is-err" : state.statusKind === "ok" ? " is-ok" : "");
  }

  function ensureCardMounted() {
    var doc = d();
    if (!doc) return null;
    var existing = doc.getElementById(CARD_ID);
    if (existing) return existing;

    var anchor = doc.getElementById("sec-lan-hub");
    var parent = anchor && anchor.parentNode
      ? anchor.parentNode
      : doc.querySelector("#settingsView .settings-inner");
    if (!parent) return null;

    var card = el("div", "settings-card lan-nodes-card");
    card.id = CARD_ID;
    card.setAttribute("data-keywords", "lan compute apple m4 pro 48gb llama-cpp tailscale remote node slots token probe");

    if (anchor && anchor.parentNode === parent) {
      parent.insertBefore(card, anchor);
    } else {
      parent.appendChild(card);
    }

    var nav = doc.getElementById("settingsNav");
    if (nav && !doc.getElementById(NAV_ID)) {
      var navBtn = el("button", "settings-nav-item", "LAN Compute (M4)");
      navBtn.id = NAV_ID;
      navBtn.type = "button";
      navBtn.setAttribute("data-settings-jump", CARD_ID);
      navBtn.addEventListener("click", function () {
        card.scrollIntoView({ behavior: "smooth", block: "start" });
      });
      var lanHubBtn = nav.querySelector('[data-settings-jump="sec-lan-hub"]');
      if (lanHubBtn && lanHubBtn.parentNode === nav) {
        nav.insertBefore(navBtn, lanHubBtn);
      } else {
        nav.appendChild(navBtn);
      }
    }

    return card;
  }

  function renderProbeBox(result, savedContextLength) {
    if (!result) return null;
    var isOk = Boolean(result.ok);
    var box = el("div", "lan-probe-result " + (isOk ? "is-ok" : "is-err"));
    var parts = [];
    parts.push(isOk ? "Online" : "Probe failed");
    if (result.latency_ms != null) parts.push(result.latency_ms + " ms");
    if (result.slots != null) parts.push(result.slots + " slots");
    if (Array.isArray(result.models) && result.models.length > 0) {
      parts.push("models: " + result.models.slice(0, 3).join(", "));
    }
    if (!isOk && result.error) {
      parts.push(result.error);
    }
    if (result.token_env_name) {
      parts.push(result.token_env_present ? result.token_env_name + ": present" : result.token_env_name + ": missing");
    }
    box.textContent = parts.join(" · ");

    // wp-1j5.16: live n_ctx drift hint when running llama-server context differs from saved.
    if (result.live_context_length != null && savedContextLength != null && result.live_context_length !== savedContextLength) {
      var driftBanner = el("div", "lan-ctx-drift-banner");
      var driftMsg = "Running llama-server at " + Math.round(result.live_context_length / 1024) + "K vs saved " + Math.round(savedContextLength / 1024) + "K — restart to apply";
      driftBanner.appendChild(el("span", "lan-ctx-drift-msg", driftMsg));

      // Copyable restart command
      var cmdWrap = el("div", "lan-ctx-drift-cmd");
      var cmdText = "howl node serve --ctx " + savedContextLength + " / python scripts/m4-lan-server.py --ctx " + savedContextLength;
      var cmdEl = el("code", "lan-ctx-drift-cmd-text", cmdText);
      cmdWrap.appendChild(cmdEl);

      var copyBtn = el("button", "lan-btn lan-ctx-copy-btn", "Copy");
      copyBtn.type = "button";
      copyBtn.addEventListener("click", function () {
        navigator.clipboard.writeText(cmdText).then(function () {
          copyBtn.textContent = "Copied!";
          setTimeout(function () { copyBtn.textContent = "Copy"; }, 2000);
        }).catch(function () {
          copyBtn.textContent = "Failed";
          setTimeout(function () { copyBtn.textContent = "Copy"; }, 2000);
        });
      });
      cmdWrap.appendChild(copyBtn);
      driftBanner.appendChild(cmdWrap);

      box.appendChild(driftBanner);
    }

    return box;
  }

  function buildFormValues(editingNode) {
    var prof = state.defaultProfile || DEFAULT_PROFILE;
    if (editingNode) {
      return {
        node_id: editingNode.node_id || "",
        label: editingNode.label || prof.hardware_profile,
        base_url: editingNode.base_url || "",
        engine: editingNode.engine || prof.engine,
        max_slots: String(editingNode.max_slots || prof.max_slots),
        context_length: String(editingNode.context_length || editingNode.context_ceiling || prof.context_length),
        auth_token_env: editingNode.auth_token_env || editingNode.credential_env_ref || prof.auth_token_env,
        enabled: Boolean(editingNode.enabled),
      };
    }
    return {
      node_id: "",
      label: prof.hardware_profile || "Apple M4 Pro · 48 GB",
      base_url: "",
      engine: prof.engine || "llama-cpp",
      max_slots: String(prof.max_slots || 2),
      context_length: String(prof.context_length || 65536),
      auth_token_env: prof.auth_token_env || "WOLFEPACK_LAN_M4_TOKEN",
      enabled: false,
    };
  }

  function readFormPayload(form) {
    var label = (form.querySelector('[name="label"]').value || "").trim();
    var baseUrl = (form.querySelector('[name="base_url"]').value || "").trim();
    var engine = (form.querySelector('[name="engine"]').value || "llama-cpp").trim();
    var maxSlots = parseInt(form.querySelector('[name="max_slots"]').value, 10);
    var ctxLen = parseInt(form.querySelector('[name="context_length"]').value, 10);
    var envName = (form.querySelector('[name="auth_token_env"]').value || "").trim();
    var payload = {
      node_kind: "lan_compute",
      label: label,
      base_url: baseUrl,
      engine: engine,
      max_slots: isNaN(maxSlots) ? 2 : maxSlots,
      context_length: isNaN(ctxLen) ? 65536 : ctxLen,
      auth_token_env: envName || null,
    };
    if (state.editingNodeId) {
      payload.node_id = state.editingNodeId;
    }
    return payload;
  }

  function renderFleetPills() {
    var doc = d();
    if (!doc) return;
    var lanNodes = (state.nodes || []).filter(function (n) {
      return (n.node_kind || n.node_class) === "lan_compute";
    });

    function mountPills(container, pillsId) {
      var prev = doc.getElementById(pillsId);
      if (prev && prev.parentNode) prev.parentNode.removeChild(prev);
      if (!container || lanNodes.length === 0) return;
      var wrap = el("span", "lan-fleet-pills");
      wrap.id = pillsId;
      lanNodes.forEach(function (n) {
        var probe = state.probes[n.node_id];
        var cls = "lan-pill ";
        // wp-1j5.15: live active-slot counts when the API supplies them.
        var hasLive = n.active_slots != null && n.enabled;
        var liveAct = hasLive ? Number(n.active_slots) || 0 : 0;
        var slotTxt = n.max_slots + " slots";
        var stateTxt;
        if (!n.enabled) {
          cls += "lan-pill-muted";
          stateTxt = "off";
        } else if (probe && !probe.ok) {
          cls += "lan-pill-danger";
          stateTxt = "unreachable";
        } else if (hasLive) {
          slotTxt = liveAct + "/" + n.max_slots + " slots";
          if (liveAct > 0) {
            cls += "lan-pill-ok";
            stateTxt = "active · LAN";
          } else {
            cls += "lan-pill-accent";
            stateTxt = "idle · LAN";
          }
        } else if (probe && probe.ok) {
          cls += "lan-pill-ok";
          stateTxt = "online";
        } else {
          cls += "lan-pill-accent";
          stateTxt = "ready";
        }
        var label = (n.label || n.node_id) + " · " + slotTxt + " · " + stateTxt;
        wrap.appendChild(el("span", cls, label));
      });
      container.appendChild(wrap);
    }

    var usagePill = doc.getElementById("usageFleetStatusPill");
    mountPills(usagePill ? usagePill.parentNode : null, FLEET_PILLS_USAGE_ID);

    var beadsStrip = doc.getElementById("beadsFleetStrip");
    var beadsMetrics = beadsStrip ? beadsStrip.querySelector(".fleet-strip-metrics") : null;
    mountPills(beadsMetrics || beadsStrip, FLEET_PILLS_BEADS_ID);
  }

  function renderCard() {
    var card = ensureCardMounted();
    if (!card) return;
    clearNode(card);

    var head = el("div", "lan-nodes-head");
    var titleWrap = el("div");
    titleWrap.appendChild(el("h2", "", "LAN Compute Nodes (Apple M4 Pro · 48 GB)"));
    titleWrap.appendChild(
      el(
        "p",
        "settings-card-sub",
        "Configure trusted $0 local Apple Silicon nodes over LAN or Tailscale (100.64.0.0/10, .ts.net, .local). Raw tokens are never stored—only the environment variable name."
      )
    );
    head.appendChild(titleWrap);

    var badges = el("div", "lan-nodes-badges");
    badges.appendChild(el("span", "lan-pill lan-pill-ok", "$0 LAN Compute"));
    if (state.rentedSpendLocked) {
      badges.appendChild(el("span", "lan-pill lan-pill-warn", "Rented GPU Spend-Locked"));
    }
    var refreshBtn = el("button", "lan-btn", "Refresh");
    refreshBtn.type = "button";
    refreshBtn.disabled = state.busy;
    refreshBtn.addEventListener("click", function () {
      loadNodes();
    });
    badges.appendChild(refreshBtn);
    head.appendChild(badges);
    card.appendChild(head);

    var list = el("div", "lan-nodes-list");
    list.id = "lanNodesList";
    if (!state.nodes || state.nodes.length === 0) {
      list.appendChild(
        el(
          "div",
          "lan-nodes-empty",
          "No LAN compute nodes configured yet. Use the Apple M4 Pro · 48 GB form below to add your node (default llama-cpp on port 8086)."
        )
      );
    } else {
      state.nodes.forEach(function (node) {
        list.appendChild(renderNodeRow(node));
      });
    }
    card.appendChild(list);

    card.appendChild(renderForm());

    var statusLine = el("div", "lan-status-msg");
    statusLine.id = "lanNodesStatusLine";
    card.appendChild(statusLine);
    updateStatusLine();

    renderFleetPills();
  }

  function renderNodeRow(node) {
    var isRented = (node.node_kind || node.node_class) === "rented_gpu";
    var row = el("div", "lan-node-row");
    row.setAttribute("data-node-id", node.node_id);

    var top = el("div", "lan-node-row-top");
    var idWrap = el("div", "lan-node-identity");
    var titleLine = el("div", "lan-node-title");
    titleLine.appendChild(el("span", "", node.label || node.node_id));
    titleLine.appendChild(
      el(
        "span",
        "lan-pill " + (isRented ? "lan-pill-warn" : "lan-pill-accent"),
        isRented ? "rented_gpu · locked" : "$0 LAN · " + (node.engine || "llama-cpp")
      )
    );
    var envName = node.auth_token_env || node.credential_env_ref;
    if (envName) {
      titleLine.appendChild(
        el(
          "span",
          "lan-pill " + (node.token_env_present ? "lan-pill-ok" : "lan-pill-warn"),
          envName + ": " + (node.token_env_present ? "present" : "missing")
        )
      );
    }
    idWrap.appendChild(titleLine);

    var meta = el("div", "lan-node-meta");
    meta.appendChild(el("span", "lan-node-url", node.base_url || ""));
    // wp-1j5.15: live active-slot count when the API supplies it.
    if (!isRented && node.enabled !== false && node.active_slots != null) {
      var liveAct = Number(node.active_slots) || 0;
      meta.appendChild(el(
        "span",
        "lan-pill " + (liveAct > 0 ? "lan-pill-ok" : "lan-pill-accent"),
        liveAct + "/" + (node.max_slots || 0) + " slots · " + (liveAct > 0 ? "active" : "idle") + " · LAN"
      ));
    } else {
      meta.appendChild(el("span", "", (node.max_slots || 0) + " slot" + (node.max_slots === 1 ? "" : "s")));
    }
    var ctxLen = node.context_length || node.context_ceiling || 65536;
    meta.appendChild(el("span", "", Math.round(ctxLen / 1024) + "k ctx"));

    // wp-1j5.16: inline context preset quick-switcher on saved node rows.
    if (!isRented) {
      var quickSwitcher = el("select", "lan-ctx-quick-switcher");
      quickSwitcher.setAttribute("aria-label", "Context preset for " + (node.label || node.node_id));
      var ctxPresets = state.contextPresets || [];
      var isPresetVal = false;
      ctxPresets.forEach(function (p) {
        var opt = el("option", "", p.short_label || p.label);
        opt.value = String(p.value);
        if (p.value === ctxLen) {
          opt.selected = true;
          isPresetVal = true;
        }
        quickSwitcher.appendChild(opt);
      });
      // Custom option if current value is not a preset
      if (!isPresetVal) {
        var customQuick = el("option", "", "Custom (" + Math.round(ctxLen / 1024) + "K)");
        customQuick.value = String(ctxLen);
        customQuick.selected = true;
        quickSwitcher.appendChild(customQuick);
      }
      quickSwitcher.disabled = state.demoMode || state.busy;
      quickSwitcher.addEventListener("change", function () {
        var newCtx = parseInt(quickSwitcher.value, 10);
        if (!isNaN(newCtx) && newCtx !== ctxLen) {
          patchNodeContext(node.node_id, newCtx);
        }
      });
      meta.appendChild(quickSwitcher);
    }

    idWrap.appendChild(meta);
    top.appendChild(idWrap);

    var actions = el("div", "lan-node-actions");

    var toggleLabel = el("label", "lan-node-toggle");
    var toggle = el("input");
    toggle.type = "checkbox";
    toggle.checked = Boolean(node.enabled) && !isRented;
    toggle.disabled = isRented || state.demoMode || state.busy;
    toggle.setAttribute("aria-label", "Enable " + (node.label || node.node_id));
    toggle.addEventListener("change", function () {
      toggleNodeEnabled(node.node_id, toggle.checked);
    });
    toggleLabel.appendChild(toggle);
    toggleLabel.appendChild(el("span", "", toggle.checked ? "Enabled" : "Disabled"));
    actions.appendChild(toggleLabel);

    var probeBtn = el("button", "lan-btn", "Test / Probe");
    probeBtn.type = "button";
    probeBtn.disabled = isRented || state.demoMode || state.busy;
    probeBtn.addEventListener("click", function () {
      probeSavedNode(node.node_id);
    });
    actions.appendChild(probeBtn);

    if (!isRented) {
      var editBtn = el("button", "lan-btn", "Edit");
      editBtn.type = "button";
      editBtn.disabled = state.demoMode || state.busy;
      editBtn.addEventListener("click", function () {
        state.editingNodeId = node.node_id;
        state.draftProbe = null;
        renderCard();
      });
      actions.appendChild(editBtn);
    }

    var isPendingDel = state.pendingDeleteId === node.node_id;
    var removeBtn = el("button", "lan-btn lan-btn-danger", isPendingDel ? "Confirm Remove" : "Remove");
    removeBtn.type = "button";
    removeBtn.disabled = state.demoMode || state.busy;
    removeBtn.addEventListener("click", function () {
      removeNode(node);
    });
    actions.appendChild(removeBtn);

    top.appendChild(actions);
    row.appendChild(top);

    // wp-1j5.16: pass saved context_length for drift detection.
    var probeBox = renderProbeBox(state.probes[node.node_id], node.context_length || node.context_ceiling);
    if (probeBox) row.appendChild(probeBox);

    return row;
  }

  function renderForm() {
    var editingNode = null;
    if (state.editingNodeId) {
      for (var i = 0; i < state.nodes.length; i++) {
        if (state.nodes[i].node_id === state.editingNodeId) {
          editingNode = state.nodes[i];
          break;
        }
      }
    }
    var vals = buildFormValues(editingNode);

    var form = el("form", "lan-form");
    form.id = "lanNodeForm";
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      saveNode(form);
    });

    var titleRow = el("div", "lan-form-title");
    titleRow.appendChild(el("span", "", editingNode ? "Edit LAN Node: " + editingNode.node_id : "Add Apple M4 Pro · 48 GB Node"));
    if (editingNode) {
      var cancelBtn = el("button", "lan-btn", "Cancel Edit");
      cancelBtn.type = "button";
      cancelBtn.addEventListener("click", function () {
        state.editingNodeId = null;
        state.draftProbe = null;
        renderCard();
      });
      titleRow.appendChild(cancelBtn);
    }
    form.appendChild(titleRow);

    var grid = el("div", "lan-form-grid");

    function addField(labelText, inputEl) {
      var wrap = el("div", "lan-field");
      wrap.appendChild(el("label", "", labelText));
      wrap.appendChild(inputEl);
      grid.appendChild(wrap);
    }

    var labelInput = el("input");
    labelInput.name = "label";
    labelInput.type = "text";
    labelInput.value = vals.label;
    labelInput.placeholder = "Apple M4 Pro · 48 GB";
    labelInput.required = true;
    addField("Display Label", labelInput);

    var urlInput = el("input");
    urlInput.name = "base_url";
    urlInput.type = "url";
    urlInput.value = vals.base_url;
    urlInput.placeholder = "http://100.x.y.z:8086 or http://m4.local:8086";
    urlInput.required = true;
    addField("Base URL (LAN / Tailscale)", urlInput);

    var engineSel = el("select");
    engineSel.name = "engine";
    ["llama-cpp", "mlx-lm", "basalt", "ollama", "vllm"].forEach(function (eng) {
      var opt = el("option", "", eng);
      opt.value = eng;
      if (eng === vals.engine) opt.selected = true;
      engineSel.appendChild(opt);
    });
    addField("Engine", engineSel);

    var slotsInput = el("input");
    slotsInput.name = "max_slots";
    slotsInput.type = "number";
    slotsInput.min = "1";
    slotsInput.max = "2";
    slotsInput.value = vals.max_slots;
    addField("Max Slots (1–2)", slotsInput);

    // wp-1j5.16: context preset selector with custom option + per-slot readout + tooltip.
    var ctxField = el("div", "lan-field");
    var ctxLabelRow = el("div", "lan-ctx-label-row");
    ctxLabelRow.appendChild(el("label", "", "Context Length"));
    // Accessible tradeoff tooltip trigger
    var tooltipBtn = el("button", "lan-ctx-tooltip-btn", "?");
    tooltipBtn.type = "button";
    tooltipBtn.setAttribute("aria-label", "Context length tradeoffs");
    tooltipBtn.setAttribute("aria-expanded", "false");
    tooltipBtn.setAttribute("aria-describedby", "lan-ctx-tooltip-popover");
    tooltipBtn.addEventListener("click", function () {
      var popover = ctxField.querySelector(".lan-ctx-tooltip");
      if (popover) {
        var isHidden = popover.getAttribute("aria-hidden") === "true";
        popover.setAttribute("aria-hidden", isHidden ? "false" : "true");
        tooltipBtn.setAttribute("aria-expanded", isHidden ? "true" : "false");
      }
    });
    ctxLabelRow.appendChild(tooltipBtn);
    ctxField.appendChild(ctxLabelRow);

    // Preset select
    var ctxPresetSel = el("select");
    ctxPresetSel.name = "context_preset";
    ctxPresetSel.id = "lanCtxPresetSel";
    var ctxPresets = state.contextPresets || [];
    var currentCtx = parseInt(vals.context_length, 10);
    var isPreset = false;
    ctxPresets.forEach(function (p) {
      var opt = el("option", "", p.label);
      opt.value = String(p.value);
      if (p.value === currentCtx) {
        opt.selected = true;
        isPreset = true;
      }
      ctxPresetSel.appendChild(opt);
    });
    // Custom option
    var customOpt = el("option", "", "Custom...");
    customOpt.value = "custom";
    if (!isPreset) {
      customOpt.selected = true;
    }
    ctxPresetSel.appendChild(customOpt);

    // Per-slot readout
    var perSlotReadout = el("span", "lan-ctx-per-slot", "");
    perSlotReadout.id = "lanCtxPerSlotReadout";
    ctxField.appendChild(perSlotReadout);

    // Tooltip popover
    var tooltip = el("div", "lan-ctx-tooltip");
    tooltip.id = "lan-ctx-tooltip-popover";
    tooltip.setAttribute("role", "tooltip");
    tooltip.setAttribute("aria-hidden", "true");
    tooltip.textContent = "Higher context (128K–256K) fits bigger files but uses more RAM for KV cache and slows prefill. Lower context (32K–64K) is faster and cooler. In llama.cpp, -c is shared across slots: 64K at 2 slots = 32K/slot. Changes require restarting llama-server.";
    ctxField.appendChild(tooltip);

    // Escape closes the open tooltip. The trigger click leaves focus inside the
    // form, so a form-level keydown catches it; the listener dies with the form
    // on re-render (no document-level listener to leak across renders).
    form.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") return;
      var openTip = ctxField.querySelector(".lan-ctx-tooltip[aria-hidden='false']");
      if (openTip) {
        openTip.setAttribute("aria-hidden", "true");
        tooltipBtn.setAttribute("aria-expanded", "false");
      }
    });

    ctxField.appendChild(ctxPresetSel);

    // Custom numeric input (hidden by default)
    var ctxCustomInput = el("input");
    ctxCustomInput.name = "context_length";
    ctxCustomInput.type = "number";
    ctxCustomInput.min = "2048";
    ctxCustomInput.max = "262144";
    ctxCustomInput.step = "1024";
    ctxCustomInput.value = vals.context_length;
    ctxCustomInput.id = "lanCtxCustomInput";
    ctxCustomInput.className = "lan-ctx-custom-input";
    if (isPreset) {
      ctxCustomInput.style.display = "none";
    }
    ctxField.appendChild(ctxCustomInput);

    grid.appendChild(ctxField);

    // Wire up preset change to show/hide custom input and update per-slot readout
    function updateCtxUI() {
      var presetVal = ctxPresetSel.value;
      var slots = parseInt(slotsInput.value, 10) || 2;
      if (presetVal === "custom") {
        ctxCustomInput.style.display = "";
      } else {
        ctxCustomInput.style.display = "none";
        ctxCustomInput.value = presetVal;
      }
      // Update per-slot readout
      var effectiveCtx = parseInt(ctxCustomInput.value, 10) || parseInt(presetVal, 10) || 65536;
      var perSlot = Math.floor(effectiveCtx / slots);
      perSlotReadout.textContent = Math.round(effectiveCtx / 1024) + "K total · " + Math.round(perSlot / 1024) + "K/slot (" + slots + " slots)";
      // Warning cue for heavy KV at 2 slots
      if (effectiveCtx >= 131072 && slots >= 2) {
        perSlotReadout.className = "lan-ctx-per-slot lan-ctx-warn";
      } else {
        perSlotReadout.className = "lan-ctx-per-slot";
      }
    }
    ctxPresetSel.addEventListener("change", updateCtxUI);
    slotsInput.addEventListener("change", updateCtxUI);
    slotsInput.addEventListener("input", updateCtxUI);
    // Initial update
    setTimeout(updateCtxUI, 0);

    var envInput = el("input");
    envInput.name = "auth_token_env";
    envInput.type = "text";
    envInput.value = vals.auth_token_env;
    envInput.placeholder = "WOLFEPACK_LAN_M4_TOKEN";
    addField("Token Env Var Name (not secret)", envInput);

    form.appendChild(grid);

    var foot = el("div", "lan-form-foot");
    foot.appendChild(
      el(
        "span",
        "lan-form-hint",
        "Default port 8086 · loopback, RFC1918, Tailscale CGNAT, .ts.net & .local only."
      )
    );
    var btns = el("div", "lan-form-actions");
    var testDraftBtn = el("button", "lan-btn", "Test / Probe");
    testDraftBtn.id = "lanDraftProbeBtn";
    testDraftBtn.type = "button";
    testDraftBtn.disabled = state.demoMode || state.busy;
    testDraftBtn.addEventListener("click", function () {
      probeDraft(form);
    });
    btns.appendChild(testDraftBtn);

    var saveBtn = el("button", "lan-btn lan-btn-primary", editingNode ? "Save Changes" : "Add LAN Node");
    saveBtn.id = "lanNodeSaveBtn";
    saveBtn.type = "submit";
    saveBtn.disabled = state.demoMode || state.busy;
    btns.appendChild(saveBtn);

    foot.appendChild(btns);
    form.appendChild(foot);

    var draftProbeBox = renderProbeBox(state.draftProbe);
    if (draftProbeBox) form.appendChild(draftProbeBox);

    return form;
  }

  function loadNodes() {
    state.busy = true;
    return apiFetch("/api/remote-nodes", { method: "GET" })
      .then(function (res) {
        state.busy = false;
        if (!res.ok || !res.data || !res.data.ok) {
          setStatus((res.data && res.data.error) || "Failed to load LAN compute nodes.", "err");
          renderCard();
          return;
        }
        state.nodes = Array.isArray(res.data.nodes) ? res.data.nodes : [];
        if (res.data.default_profile) {
          state.defaultProfile = Object.assign({}, DEFAULT_PROFILE, res.data.default_profile);
        }
        // wp-1j5.16: store context presets from API for UI selector
        state.contextPresets = Array.isArray(res.data.context_presets) ? res.data.context_presets : [];
        state.rentedSpendLocked = res.data.rented_gpu_spend_locked !== false;
        state.demoMode = Boolean(res.data.demo_mode);
        state.loaded = true;
        renderCard();
      })
      .catch(function () {
        state.busy = false;
        setStatus("Network error loading LAN compute nodes.", "err");
        renderCard();
      });
  }

  function saveNode(form) {
    var payload = readFormPayload(form);
    var isEdit = Boolean(state.editingNodeId);
    var url = isEdit ? "/api/remote-nodes/" + encodeURIComponent(state.editingNodeId) : "/api/remote-nodes";
    var method = isEdit ? "PATCH" : "POST";
    state.busy = true;
    setStatus(isEdit ? "Saving node changes…" : "Adding LAN node…", "");
    return apiFetch(url, { method: method, body: JSON.stringify(payload) })
      .then(function (res) {
        state.busy = false;
        if (!res.ok || !res.data || !res.data.ok) {
          setStatus((res.data && res.data.error) || "Could not save node.", "err");
          renderCard();
          return;
        }
        state.editingNodeId = null;
        state.draftProbe = null;
        setStatus(isEdit ? "Node updated." : "LAN node saved.", "ok");
        return loadNodes();
      })
      .catch(function () {
        state.busy = false;
        setStatus("Network error saving node.", "err");
        renderCard();
      });
  }

  function toggleNodeEnabled(nodeId, enabled) {
    state.busy = true;
    setStatus((enabled ? "Enabling " : "Disabling ") + nodeId + "…", "");
    return apiFetch("/api/remote-nodes/" + encodeURIComponent(nodeId), {
      method: "PATCH",
      body: JSON.stringify({ enabled: Boolean(enabled) }),
    }).then(function (res) {
      state.busy = false;
      if (!res.ok || !res.data || !res.data.ok) {
        setStatus((res.data && res.data.error) || "Failed to update node status.", "err");
        renderCard();
        return;
      }
      setStatus(nodeId + (enabled ? " enabled." : " disabled."), "ok");
      return loadNodes();
    });
  }

  // wp-1j5.16: inline context preset quick-switcher PATCH handler.
  function patchNodeContext(nodeId, contextLength) {
    state.busy = true;
    setStatus("Updating context for " + nodeId + "…", "");
    return apiFetch("/api/remote-nodes/" + encodeURIComponent(nodeId), {
      method: "PATCH",
      body: JSON.stringify({ context_length: contextLength }),
    }).then(function (res) {
      state.busy = false;
      if (!res.ok || !res.data || !res.data.ok) {
        setStatus((res.data && res.data.error) || "Failed to update context.", "err");
        renderCard();
        return;
      }
      setStatus("Context updated for " + nodeId + ".", "ok");
      return loadNodes();
    }).catch(function () {
      state.busy = false;
      setStatus("Network error updating context.", "err");
      renderCard();
    });
  }

  function probeSavedNode(nodeId) {
    state.busy = true;
    setStatus("Probing " + nodeId + "…", "");
    return apiFetch("/api/remote-nodes/" + encodeURIComponent(nodeId) + "/probe", {
      method: "POST",
      body: JSON.stringify({}),
    }).then(function (res) {
      state.busy = false;
      state.probes[nodeId] = res.data || { ok: false, error: "Probe failed" };
      if (res.ok && res.data && res.data.ok) {
        setStatus("Probe succeeded for " + nodeId + ".", "ok");
      } else {
        setStatus((res.data && res.data.error) || "Probe failed for " + nodeId + ".", "err");
      }
      renderCard();
    });
  }

  function probeDraft(form) {
    var payload = readFormPayload(form);
    if (!payload.base_url) {
      setStatus("Enter a LAN/Tailscale base URL before probing.", "err");
      return Promise.resolve();
    }
    state.busy = true;
    setStatus("Probing draft URL…", "");
    return apiFetch("/api/remote-nodes/probe", {
      method: "POST",
      body: JSON.stringify({
        base_url: payload.base_url,
        auth_token_env: payload.auth_token_env,
        max_slots: payload.max_slots,
      }),
    }).then(function (res) {
      state.busy = false;
      state.draftProbe = res.data || { ok: false, error: "Probe failed" };
      if (res.ok && res.data && res.data.ok) {
        setStatus("Draft URL is reachable.", "ok");
      } else {
        setStatus((res.data && res.data.error) || "Draft probe failed.", "err");
      }
      renderCard();
    });
  }

  function removeNode(node) {
    var proceed = function () {
      state.busy = true;
      state.pendingDeleteId = null;
      return apiFetch("/api/remote-nodes/" + encodeURIComponent(node.node_id), {
        method: "DELETE",
      }).then(function (res) {
        state.busy = false;
        if (!res.ok || !res.data || !res.data.ok) {
          setStatus((res.data && res.data.error) || "Failed to remove node.", "err");
          renderCard();
          return;
        }
        delete state.probes[node.node_id];
        setStatus("Removed " + node.node_id + ".", "ok");
        return loadNodes();
      });
    };

    if (global.WolfeDenImpactConfirm && typeof global.WolfeDenImpactConfirm.ask === "function") {
      global.WolfeDenImpactConfirm.ask({
        title: "Remove LAN Compute Node",
        summary: "Remove " + (node.label || node.node_id) + " (" + node.base_url + ") from remote-nodes.json?",
        confirmLabel: "Remove Node",
        danger: true,
      }).then(function (ok) {
        if (ok) proceed();
      });
      return;
    }

    if (state.pendingDeleteId === node.node_id) {
      proceed();
    } else {
      state.pendingDeleteId = node.node_id;
      setStatus("Click Confirm Remove again to delete " + node.node_id + ".", "");
      renderCard();
    }
  }

  function init() {
    if (!ensureCardMounted()) return;
    renderCard();
    loadNodes();
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }

  global.WolfeDenLanComputeNodes = {
    refresh: loadNodes,
    render: renderCard,
    renderFleetPills: renderFleetPills,
  };
})(typeof window !== "undefined" ? window : globalThis);
