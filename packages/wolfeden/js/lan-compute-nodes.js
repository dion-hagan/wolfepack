/* Compute Nodes UI — hardware-neutral (LAN, local, Ollama, LM Studio, etc.) — wp-pi2.1.
 *
 * Mounts:
 *   1. Settings card (#sec-lan-compute-nodes) right before #sec-lan-hub
 *      (or inside #settingsView .settings-inner).
 *   2. Compact live slot status pills in Fleet Capacity
 *      (#usageFleetPanel and #beadsFleetStrip) when compute nodes are configured.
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
    hardware_profile: "Custom / Auto-Detect",
    cost_tier: "$0 LAN",
  };

  var ALL_ENGINES = ["llama-cpp", "mlx-lm", "basalt", "vllm", "ollama", "lmstudio", "openai-compat"];

  var state = {
    nodes: [],
    defaultProfile: Object.assign({}, DEFAULT_PROFILE),
    contextPresets: [],  // wp-1j5.16: canonical context presets from API
    hardwarePresets: [], // wp-pi2.1: starter preset catalog from API
    // wp-pi2.3: unified pool topology reported by /api/remote-nodes.
    computeMode: "",             // hybrid | local_only | lan_only | cloud_only
    localRuntimeAvailable: null, // true | false | null (unknown)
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

  // wp-pi2.3: unified local + LAN compute pool. A node's `location` says where
  // its compute physically runs; the pool *mode* is the shape of the whole fleet
  // and drives the zero-GPU ("Cloud / Subscription") copy below.
  var POOL_MODE_LABELS = {
    hybrid: "Hybrid Local + LAN",
    local_only: "Local Only",
    lan_only: "LAN Only",
    cloud_only: "Cloud / Subscription Only — zero local GPU required",
  };

  // Compact header-badge forms of the same four topologies.
  var POOL_MODE_BADGES = {
    hybrid: "Hybrid Local + LAN",
    local_only: "Local Only",
    lan_only: "LAN Only",
    cloud_only: "Cloud / Subscription Only",
  };

  var LOCATION_URL_PLACEHOLDERS = {
    local: "http://127.0.0.1:8085",
    lan: "http://100.x.y.z:8086 or http://node.local:8086",
  };

  function nodeLocation(node) {
    if (!node) return "lan";
    if ((node.node_kind || node.node_class) === "rented_gpu") return "rented";
    var loc = String(node.location || "").trim().toLowerCase();
    return loc === "local" ? "local" : "lan";
  }

  function locationBadgeText(node) {
    var loc = nodeLocation(node);
    if (loc === "rented") return "rented_gpu · locked";
    return (loc === "local" ? "$0 Local · " : "$0 LAN · ") + (node.engine || "llama-cpp");
  }

  function locationPillClass(loc) {
    if (loc === "local") return "lan-pill-local";
    if (loc === "rented") return "lan-pill-warn";
    return "lan-pill-accent";
  }

  // Counts derived from the nodes already in hand, so the card stays correct
  // against an older API that does not report the pool fields yet.
  function poolCounts() {
    var local = 0;
    var lan = 0;
    (state.nodes || []).forEach(function (n) {
      if (!n || n.enabled === false) return;
      if ((n.node_kind || n.node_class) === "rented_gpu") return;
      if (nodeLocation(n) === "local") local += 1;
      else lan += 1;
    });
    return { local: local, lan: lan };
  }

  function poolMode() {
    if (state.computeMode) return state.computeMode;
    var counts = poolCounts();
    if (counts.local > 0 && counts.lan > 0) return "hybrid";
    if (counts.local > 0) return "local_only";
    if (counts.lan > 0) return "lan_only";
    return "cloud_only";
  }

  function poolModeLabel(mode) {
    return POOL_MODE_LABELS[mode] || POOL_MODE_LABELS.cloud_only;
  }

  // Zero enabled local/LAN nodes: the fleet runs on subscriptions or rented
  // capacity alone. That is a legitimate topology, not an outage — the copy and
  // styling stay calm on purpose (no red "local GPU offline" alarm).
  function isCloudOnlyPool() {
    return poolMode() === "cloud_only";
  }

  var CLOUD_MODE_PILL_TEXT = "Cloud / Subscription Mode";

  function shouldShowCloudModePill() {
    if (!state.loaded) return false;
    if (!isCloudOnlyPool()) return false;
    // A local runtime that is positively available means the fleet is not
    // subscription-only; stay quiet rather than mislabel it.
    if (state.localRuntimeAvailable === true) return false;
    return true;
  }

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
    card.setAttribute("data-keywords", "compute nodes lan local ollama lmstudio llama-cpp vllm basalt apple silicon nvidia amd tailscale remote node slots token probe memory preset");

    if (anchor && anchor.parentNode === parent) {
      parent.insertBefore(card, anchor);
    } else {
      parent.appendChild(card);
    }

    var nav = doc.getElementById("settingsNav");
    if (nav && !doc.getElementById(NAV_ID)) {
      var navBtn = el("button", "settings-nav-item", "Compute Nodes");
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

      // Copyable restart command — hardware-neutral entrypoints (wp-pi2.3).
      var cmdWrap = el("div", "lan-ctx-drift-cmd");
      var cmdText = "howl node serve --ctx " + savedContextLength
        + " / python scripts/compute-server.py --ctx " + savedContextLength;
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
        label: editingNode.label || "",
        base_url: editingNode.base_url || "",
        location: nodeLocation(editingNode),
        engine: editingNode.engine || prof.engine,
        max_slots: String(editingNode.max_slots || prof.max_slots),
        context_length: String(editingNode.context_length || editingNode.context_ceiling || prof.context_length),
        auth_token_env: editingNode.auth_token_env || editingNode.credential_env_ref || "",
        memory_gb: editingNode.memory_gb != null ? String(editingNode.memory_gb) : "",
        enabled: Boolean(editingNode.enabled),
      };
    }
    return {
      node_id: "",
      label: "My Compute Node",
      base_url: "",
      // wp-pi2.3: a new node defaults to the LAN pool; "Local (This Machine)"
      // is an explicit choice, matching the registry's own default.
      location: "lan",
      engine: prof.engine || "llama-cpp",
      max_slots: String(prof.max_slots || 2),
      context_length: String(prof.context_length || 65536),
      auth_token_env: "",
      memory_gb: "",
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
    var memRaw = form.querySelector('[name="memory_gb"]');
    var memVal = memRaw ? (memRaw.value || "").trim() : "";
    var memGb = memVal ? parseInt(memVal, 10) : null;
    var locRaw = form.querySelector('[name="location"]');
    var location = locRaw ? String(locRaw.value || "").trim().toLowerCase() : "lan";
    if (location !== "local") location = "lan";
    var payload = {
      node_kind: "lan_compute",
      label: label,
      base_url: baseUrl,
      location: location,
      engine: engine,
      max_slots: isNaN(maxSlots) ? 2 : maxSlots,
      context_length: isNaN(ctxLen) ? 65536 : ctxLen,
      auth_token_env: envName || null,
    };
    // wp-pi2.1: include memory_gb when set; send explicit null when cleared on edit.
    if (memGb != null && !isNaN(memGb) && memGb >= 4 && memGb <= 2048) {
      payload.memory_gb = memGb;
    } else if (state.editingNodeId) {
      payload.memory_gb = null;
    }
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
      if (!container) return;
      if (lanNodes.length === 0) {
        // Zero enabled local/LAN nodes is a topology, not an outage: one calm
        // muted pill beats leaving the strip to a red "local GPU offline" alarm.
        if (!shouldShowCloudModePill()) return;
        var cloud = el("span", "lan-fleet-pills");
        cloud.id = pillsId;
        cloud.appendChild(el("span", "lan-pill lan-pill-cloud", CLOUD_MODE_PILL_TEXT));
        container.appendChild(cloud);
        return;
      }
      var wrap = el("span", "lan-fleet-pills");
      wrap.id = pillsId;
      lanNodes.forEach(function (n) {
        var probe = state.probes[n.node_id];
        var cls = "lan-pill ";
        // wp-pi2.3: the live-count pills carry the pool location, so a Local
        // node reads "· Local" and a LAN node "· LAN" instead of both reading
        // "· LAN". The transient online/ready/off states stay un-suffixed.
        var locSuffix = nodeLocation(n) === "local" ? "Local" : "LAN";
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
            stateTxt = "active · " + locSuffix;
          } else {
            cls += "lan-pill-accent";
            stateTxt = "idle · " + locSuffix;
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
    titleWrap.appendChild(el("h2", "", "Local & LAN Compute Nodes"));
    titleWrap.appendChild(
      el(
        "p",
        "settings-card-sub",
        "Configure trusted $0 compute nodes — Apple Silicon, NVIDIA, AMD, Ollama, LM Studio, or custom engines, on this machine or over LAN / Tailscale (100.64.0.0/10, .ts.net, .local). Raw tokens are never stored—only the environment variable name."
      )
    );
    head.appendChild(titleWrap);

    var badges = el("div", "lan-nodes-badges");
    // wp-pi2.3: one badge for the shape of the whole pool. A zero-GPU fleet
    // reads as "Cloud / Subscription Only", never as a broken local engine.
    var mode = poolMode();
    var modeBadge = el(
      "span",
      "lan-pill " + (mode === "cloud_only" ? "lan-pill-cloud" : "lan-pill-local"),
      POOL_MODE_BADGES[mode] || POOL_MODE_BADGES.cloud_only
    );
    modeBadge.id = "lcnPoolModeBadge";
    modeBadge.setAttribute("data-pool-mode", mode);
    modeBadge.title = poolModeLabel(mode);
    badges.appendChild(modeBadge);
    if (mode !== "cloud_only") {
      var counts = poolCounts();
      var countsBadge = el(
        "span",
        "lan-pill lan-pill-muted",
        counts.local + " Local · " + counts.lan + " LAN"
      );
      countsBadge.id = "lcnPoolCounts";
      badges.appendChild(countsBadge);
    }
    badges.appendChild(el("span", "lan-pill lan-pill-ok", "$0 Compute Pool"));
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
      // wp-pi2.3: with no local/LAN node the pool is subscription-backed — say
      // so plainly instead of implying something is missing or broken.
      list.appendChild(
        el(
          "div",
          "lan-nodes-empty",
          shouldShowCloudModePill()
            ? "No local or LAN compute nodes — this fleet runs in Cloud / Subscription mode. Add a node below to bring local or LAN compute into the pool, or keep using subscriptions."
            : "No compute nodes configured yet. Use the form below to add a node, or pick a Starter Preset for a one-click setup (Ollama, LM Studio, Apple Silicon, NVIDIA, AMD, or Custom)."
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
    // wp-pi2.3: crisp location badge — "$0 Local · <engine>", "$0 LAN · <engine>"
    // or the spend-locked rented pill.
    var loc = nodeLocation(node);
    var locBadge = el("span", "lan-pill " + locationPillClass(loc), locationBadgeText(node));
    locBadge.setAttribute("data-node-location", loc);
    titleLine.appendChild(locBadge);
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
        liveAct + "/" + (node.max_slots || 0) + " slots · " + (liveAct > 0 ? "active" : "idle")
          + " · " + (loc === "local" ? "Local" : "LAN")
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
    titleRow.appendChild(el("span", "", editingNode ? "Edit Compute Node" : "Add Compute Node"));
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

    // wp-pi2.1: Starter Preset dropdown for one-click hardware setup.
    var presetsWrap = el("div", "lan-field");
    presetsWrap.appendChild(el("label", "", "Starter Preset"));
    var presetSelect = el("select");
    presetSelect.id = "lcnPresetSelect";
    presetSelect.setAttribute("data-testid", "lcn-preset-select");
    var defaultOpt = el("option", "", "— Pick a preset —");
    defaultOpt.value = "";
    presetSelect.appendChild(defaultOpt);
    var hwPresets = state.hardwarePresets || [];
    hwPresets.forEach(function (p) {
      var opt = el("option", "", p.label);
      opt.value = p.id;
      presetSelect.appendChild(opt);
    });
    presetsWrap.appendChild(presetSelect);
    form.appendChild(presetsWrap);

    var grid = el("div", "lan-form-grid");

    function addField(labelText, inputEl) {
      var wrap = el("div", "lan-field");
      var labelEl = el("label", "", labelText);
      wrap.appendChild(labelEl);
      wrap.appendChild(inputEl);
      grid.appendChild(wrap);
      return { wrap: wrap, label: labelEl };
    }

    var labelInput = el("input");
    labelInput.name = "label";
    labelInput.type = "text";
    labelInput.value = vals.label;
    labelInput.placeholder = "My Compute Node";
    labelInput.required = true;
    addField("Display Label", labelInput);

    // wp-pi2.3: Location — where the compute physically runs. The Base URL
    // placeholder and label follow the choice, so a "Local" node is never
    // pointed at a tailnet address by accident (the registry refuses a
    // non-loopback base_url for location=local).
    var locationSel = el("select");
    locationSel.name = "location";
    locationSel.id = "lcnLocationSelect";
    locationSel.setAttribute("data-testid", "lcn-location-select");
    [
      { value: "lan", label: "LAN / Tailscale" },
      { value: "local", label: "Local (This Machine)" },
    ].forEach(function (optDef) {
      var opt = el("option", "", optDef.label);
      opt.value = optDef.value;
      if (optDef.value === vals.location) opt.selected = true;
      locationSel.appendChild(opt);
    });
    addField("Location", locationSel);

    var urlInput = el("input");
    urlInput.name = "base_url";
    urlInput.type = "url";
    urlInput.value = vals.base_url;
    urlInput.required = true;
    var urlField = addField("Base URL (LAN / Tailscale)", urlInput);

    function syncUrlField() {
      var isLocal = locationSel.value === "local";
      urlInput.placeholder = LOCATION_URL_PLACEHOLDERS[isLocal ? "local" : "lan"];
      urlField.label.textContent = isLocal ? "Base URL (Local)" : "Base URL (LAN / Tailscale)";
    }
    locationSel.addEventListener("change", syncUrlField);
    syncUrlField();

    var engineSel = el("select");
    engineSel.name = "engine";
    ALL_ENGINES.forEach(function (eng) {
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
    slotsInput.max = "16";
    slotsInput.value = vals.max_slots;
    addField("Max Slots (1–16)", slotsInput);

    // wp-pi2.1: optional Memory (GB) input for dynamic advisory.
    var memoryInput = el("input");
    memoryInput.name = "memory_gb";
    memoryInput.type = "number";
    memoryInput.min = "4";
    memoryInput.max = "2048";
    memoryInput.value = vals.memory_gb || "";
    memoryInput.placeholder = "optional";
    memoryInput.id = "lcnMemoryInput";
    addField("Memory (GB)", memoryInput);

    // wp-pi2.1: dynamic memory advisory badge.
    var advisoryBadge = el("div", "lan-memory-advisory");
    advisoryBadge.id = "lcnMemoryAdvisory";
    advisoryBadge.style.display = "none";
    var memoryFieldWrap = grid.querySelector('[name="memory_gb"]');
    if (memoryFieldWrap) {
      memoryFieldWrap.parentNode.appendChild(advisoryBadge);
    }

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

    // Tooltip popover — hardware-neutral copy (wp-pi2.1).
    var tooltip = el("div", "lan-ctx-tooltip");
    tooltip.id = "lan-ctx-tooltip-popover";
    tooltip.setAttribute("role", "tooltip");
    tooltip.setAttribute("aria-hidden", "true");
    tooltip.textContent = "Higher context fits bigger files but uses more RAM/VRAM for KV cache and slows prefill. Lower context is faster and cooler. Slot-splitting engines (llama.cpp, Ollama) share context across slots: 64K at 2 slots = 32K/slot. Paged-KV engines (vLLM, Basalt) give each slot its own pool. Changes require restarting the inference server.";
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
      // Warning cue for heavy KV at 2+ slots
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

    // wp-pi2.1: dynamic memory advisory updater.
    function updateMemoryAdvisory() {
      var eng = engineSel.value;
      var slots = parseInt(slotsInput.value, 10) || 2;
      var ctx = parseInt(ctxCustomInput.value, 10) || parseInt(ctxPresetSel.value, 10) || 65536;
      var mem = parseInt(memoryInput.value, 10);
      if (isNaN(mem) || mem < 4) {
        advisoryBadge.style.display = "none";
        return;
      }
      // Compute advisory locally (mirrors backend logic).
      var slotSplitting = ["llama-cpp", "mlx-lm", "ollama", "lmstudio"].indexOf(eng) !== -1;
      var effectiveCtx = slotSplitting ? ctx : ctx * slots;
      var estKvGb = effectiveCtx / 1024 * 0.1;
      var availGb = mem * 0.4;
      var status, msg;
      if (estKvGb > availGb) {
        status = "Swap Risk";
        msg = "KV cache (~" + estKvGb.toFixed(1) + " GB) may exceed available memory (~" + availGb.toFixed(1) + " GB).";
      } else if (estKvGb > availGb * 0.5) {
        status = "Tight";
        msg = "KV cache (~" + estKvGb.toFixed(1) + " GB) uses most available memory (~" + availGb.toFixed(1) + " GB).";
      } else {
        status = "Healthy";
        msg = "KV cache (~" + estKvGb.toFixed(1) + " GB) fits comfortably (~" + availGb.toFixed(1) + " GB available).";
      }
      var cls = "lan-pill lan-memory-advisory-pill ";
      if (status === "Swap Risk") cls += "lan-pill-danger";
      else if (status === "Tight") cls += "lan-pill-warn";
      else cls += "lan-pill-ok";
      clearNode(advisoryBadge);
      advisoryBadge.appendChild(el("span", cls, status));
      advisoryBadge.appendChild(el("span", "lan-memory-advisory-msg", msg));
      advisoryBadge.style.display = "";
    }
    memoryInput.addEventListener("input", updateMemoryAdvisory);
    memoryInput.addEventListener("change", updateMemoryAdvisory);
    engineSel.addEventListener("change", updateMemoryAdvisory);
    slotsInput.addEventListener("change", updateMemoryAdvisory);
    slotsInput.addEventListener("input", updateMemoryAdvisory);
    // Initial advisory update
    setTimeout(updateMemoryAdvisory, 0);

    // wp-pi2.1: generic token env var suggestion based on node ID/label.
    var envInput = el("input");
    envInput.name = "auth_token_env";
    envInput.type = "text";
    envInput.value = vals.auth_token_env;
    // Suggest WOLFEPACK_NODE_<UPPER_ID>_TOKEN for new nodes; preserve existing for edits.
    if (editingNode) {
      envInput.placeholder = vals.auth_token_env || "WOLFEPACK_NODE_TOKEN";
    } else {
      var suggestedEnv = "WOLFEPACK_NODE_" + (labelInput.value || "MY_NODE").replace(/[^a-zA-Z0-9]+/g, "_").toUpperCase() + "_TOKEN";
      envInput.placeholder = suggestedEnv;
    }
    addField("Token Env Var Name (not secret)", envInput);

    form.appendChild(grid);

    var foot = el("div", "lan-form-foot");
    foot.appendChild(
      el(
        "span",
        "lan-form-hint",
        "Loopback, RFC1918, Tailscale CGNAT, .ts.net & .local only."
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

    var saveBtn = el("button", "lan-btn lan-btn-primary", editingNode ? "Save Changes" : "Add Compute Node");
    saveBtn.id = "lanNodeSaveBtn";
    saveBtn.type = "submit";
    saveBtn.disabled = state.demoMode || state.busy;
    btns.appendChild(saveBtn);

    foot.appendChild(btns);
    form.appendChild(foot);

    // wp-pi2.1: wire up preset dropdown to pre-fill form fields.
    presetSelect.addEventListener("change", function () {
      var presetId = presetSelect.value;
      if (!presetId) return;
      var preset = null;
      for (var i = 0; i < hwPresets.length; i++) {
        if (hwPresets[i].id === presetId) { preset = hwPresets[i]; break; }
      }
      if (!preset) return;
      // Pre-fill engine
      if (preset.engine) {
        for (var j = 0; j < engineSel.options.length; j++) {
          if (engineSel.options[j].value === preset.engine) {
            engineSel.options[j].selected = true;
            break;
          }
        }
      }
      // Pre-fill slots
      if (preset.max_slots) {
        slotsInput.value = String(preset.max_slots);
      }
      // Pre-fill context length
      if (preset.context_length) {
        ctxCustomInput.value = String(preset.context_length);
        // Try to select the matching context preset
        for (var k = 0; k < ctxPresetSel.options.length; k++) {
          if (ctxPresetSel.options[k].value === String(preset.context_length)) {
            ctxPresetSel.options[k].selected = true;
            ctxCustomInput.style.display = "none";
            break;
          }
        }
        // If no matching preset, switch to custom
        if (ctxPresetSel.value !== String(preset.context_length)) {
          ctxPresetSel.value = "custom";
          ctxCustomInput.style.display = "";
        }
      }
      // Pre-fill memory_gb
      if (preset.memory_gb) {
        memoryInput.value = String(preset.memory_gb);
      } else {
        memoryInput.value = "";
      }
      // Pre-fill label if empty or default
      if (!labelInput.value || labelInput.value === vals.label) {
        labelInput.value = preset.label || preset.hardware_profile || "";
      }
      // Update UI
      updateCtxUI();
      updateMemoryAdvisory();
    });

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
        // wp-pi2.1: store hardware presets from API for starter preset dropdown
        state.hardwarePresets = Array.isArray(res.data.hardware_presets) ? res.data.hardware_presets : [];
        state.rentedSpendLocked = res.data.rented_gpu_spend_locked !== false;
        state.demoMode = Boolean(res.data.demo_mode);
        // wp-pi2.3: unified pool topology. An older server that does not report
        // these leaves computeMode empty and poolMode() derives it from nodes.
        state.computeMode = typeof res.data.compute_mode === "string" ? res.data.compute_mode : "";
        state.localRuntimeAvailable = res.data.local_runtime_available == null
          ? null
          : Boolean(res.data.local_runtime_available);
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
    // wp-pi2.3: current pool topology for other WolfeDen panels (the Fleet KPI
    // zero-GPU copy reads this instead of guessing from a red GPU alarm).
    poolSummary: function () {
      var counts = poolCounts();
      return {
        compute_mode: poolMode(),
        local_nodes: counts.local,
        lan_nodes: counts.lan,
        local_runtime_available: state.localRuntimeAvailable,
        cloud_only: isCloudOnlyPool(),
      };
    },
  };
})(typeof window !== "undefined" ? window : globalThis);
