/* Halo Hue Schedule Phase 2 — Lights & Signals Sub-View (wp-06a.49)
 *
 * Mounts inside #schedulesView via a segmented "Schedules | Lights & Signals"
 * toggle with ZERO DOM loss on existing schedule controls and ZERO top-nav
 * bloat. Supports #command/cron/lights deep-link hash. Uses ONLY textContent
 * and createElement for dynamic data (zero HTML injection sinks).
 */
(function () {
  "use strict";

  const ALLOWED_SIGNALS = ["incident", "attention", "celebrate", "calm"];
  const MIN_CYCLES = 1;
  const MAX_CYCLES = 6;

  const FALLBACK_ROOMS = [
    {
      id: "office-desk",
      name: "Office / Desk",
      targets: ["Desk 1", "Desk 2"],
      default_scene: "Focus",
      scenes: ["Focus", "Warm", "Calm", "Off"],
    },
    {
      id: "living-room",
      name: "Living Room",
      targets: ["Floor Lamp", "Shelf"],
      default_scene: "Evening",
      scenes: ["Evening", "Bright", "Calm", "Off"],
    },
    {
      id: "studio",
      name: "Studio",
      targets: ["Key Bar", "Bias LED"],
      default_scene: "Off",
      scenes: ["Focus", "Studio", "Calm", "Off"],
    },
  ];

  const FALLBACK_BINDINGS = [
    {
      id: "incident-watch",
      event: "Incident Watch (P0)",
      signal: "incident",
      cap: "--cycles 4 (max 6)",
      cycles: 4,
      duration_sec: null,
      if_on: false,
      if_on_label: "Override (desk in quiet hrs)",
      target: "Desk 1,Desk 2",
      target_label: "All / Desk",
      cooldown: "1 / incident ID",
    },
    {
      id: "pulse-warning",
      event: "Pulse Restart Warning (2m)",
      signal: "attention",
      cap: "--duration 10 (max 60s)",
      cycles: null,
      duration_sec: 10,
      if_on: true,
      if_on_label: "--if-on enforced",
      target: "Desk 1,Desk 2",
      target_label: "Desk 1, Desk 2",
      cooldown: "1 / lock window",
    },
    {
      id: "big-ship",
      event: "Big Ship / Release",
      signal: "celebrate",
      cap: "--cycles 2 (max 4)",
      cycles: 2,
      duration_sec: null,
      if_on: true,
      if_on_label: "--if-on enforced",
      target: "",
      target_label: "House",
      cooldown: "Muted in quiet hrs",
    },
    {
      id: "tier3-approval",
      event: "Tier-3 Approval Needed",
      signal: "attention",
      cap: "--cycles 3 (max 6)",
      cycles: 3,
      duration_sec: null,
      if_on: true,
      if_on_label: "--if-on enforced",
      target: "Desk 1,Desk 2",
      target_label: "Desk 1, Desk 2",
      cooldown: "30s min gap",
    },
  ];

  const FALLBACK_PRESETS = [
    {
      id: "incident_watch",
      name: "Incident Watch",
      description: "P0 incident alert with Quiet Hours desk-only downshift.",
      signal: "incident",
      cycles: 4,
      duration_sec: null,
      if_on: false,
      targets: ["Desk 1", "Desk 2"],
      quiet_hours_policy: "desk_only_downshift",
      quiet_hours_label: "Quiet Hours: Desk-only downshift (Desk 1, Desk 2)",
      dedupe_scope: "incident_id",
      enabled: false,
    },
    {
      id: "pulse_warning_2m",
      name: "Pulse Warning (2m)",
      description: "Two-minute heads-up before Pulse lock window.",
      signal: "attention",
      cycles: 2,
      duration_sec: null,
      if_on: true,
      targets: ["Desk 1", "Desk 2"],
      quiet_hours_policy: "muted",
      quiet_hours_label: "Muted during Quiet Hours 22:00–07:00",
      dedupe_scope: "lock_window",
      enabled: false,
    },
    {
      id: "big_ship",
      name: "Big Ship / Release",
      description: "Brief celebration pulse when a release ships.",
      signal: "celebrate",
      cycles: 3,
      duration_sec: null,
      if_on: true,
      targets: [],
      quiet_hours_policy: "muted",
      quiet_hours_label: "Muted during Quiet Hours 22:00–07:00",
      dedupe_scope: "release_tag",
      enabled: false,
    },
    {
      id: "tier3_approval",
      name: "Tier-3 Approval Needed",
      description: "Gentle cue when a Tier-3 approval is waiting for you.",
      signal: "attention",
      cycles: 2,
      duration_sec: null,
      if_on: true,
      targets: ["Desk 1", "Desk 2"],
      quiet_hours_policy: "muted",
      quiet_hours_label: "Muted during Quiet Hours 22:00–07:00",
      dedupe_scope: "approval_id",
      enabled: false,
    },
  ];

  const state = {
    subview: "schedules",
    loaded: false,
    loading: false,
    status: "standby_degraded",
    remediation: "Run `hue pair` or install `hue-cli`",
    detail: "",
    quietHours: { start_hour: 22, end_hour: 7, active: false },
    minGapSec: 30,
    rooms: FALLBACK_ROOMS.slice(),
    bindings: FALLBACK_BINDINGS.slice(),
    presets: FALLBACK_PRESETS.map(function (p) { return Object.assign({}, p, { enabled: false }); }),
    presetBusy: {},
    selectedScenes: {},
    testSignal: "attention",
    testCycles: 2,
    previewText: "Click Dry-Run Preview on any room or signal binding to inspect the safe argv.",
    previewStatus: "idle",
    previewMeta: "",
    busy: false,
  };

  let refs = null;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function clampCycles(val) {
    const n = parseInt(String(val), 10);
    if (!Number.isFinite(n)) return 2;
    return Math.min(MAX_CYCLES, Math.max(MIN_CYCLES, n));
  }

  function formatHour(h) {
    const num = Number.isFinite(Number(h)) ? Math.max(0, Math.min(23, Math.floor(Number(h)))) : 0;
    return (num < 10 ? "0" : "") + String(num) + ":00";
  }

  function signalPillClass(signal) {
    if (signal === "incident") return "hue-pill danger";
    if (signal === "attention") return "hue-pill warn";
    if (signal === "celebrate") return "hue-pill ok";
    return "hue-pill accent";
  }

  function isLightsHash(hashStr) {
    const raw = String(hashStr || "").trim().replace(/^#/, "").toLowerCase();
    return (
      raw === "command/cron/lights" ||
      raw === "command/schedule/lights" ||
      raw === "command/schedules/lights" ||
      raw === "cron/lights" ||
      raw === "schedule/lights" ||
      raw === "schedules/lights"
    );
  }

  function isCronRootHash(hashStr) {
    const raw = String(hashStr || "").trim().replace(/^#/, "").toLowerCase();
    return (
      raw === "command/cron" ||
      raw === "command/schedule" ||
      raw === "command/schedules" ||
      raw === "cron" ||
      raw === "schedule" ||
      raw === "schedules"
    );
  }

  function updateStatusDot() {
    if (!refs || !refs.dot) return;
    refs.dot.className = "hue-status-dot";
    if (state.status === "ok") {
      refs.dot.classList.add("ok");
    } else if (state.status === "disabled_demo_mode") {
      refs.dot.classList.add("info");
    } else {
      refs.dot.classList.add("warn");
    }
  }

  function buildAuthHeaders(extra) {
    const headers = Object.assign({ Accept: "application/json" }, extra || {});
    try {
      if (typeof window.__wolfedenHumanToken === "string" && window.__wolfedenHumanToken) {
        headers["X-WolfeDen-Human-Token"] = window.__wolfedenHumanToken;
      }
    } catch (_) {}
    return headers;
  }

  async function fetchStatus(fresh) {
    if (state.loading) return;
    state.loading = true;
    renderPanel();
    const url = fresh ? "/api/hue/status?fresh=1" : "/api/hue/status";
    try {
      const resp = await fetch(url, {
        method: "GET",
        credentials: "same-origin",
        headers: buildAuthHeaders(),
      });
      const data = await resp.json().catch(function () { return null; });
      if (!resp.ok || !data) {
        state.status = "standby_degraded";
        state.remediation = "Run `hue pair` or install `hue-cli`";
        state.detail = data && data.error ? String(data.error) : ("HTTP " + resp.status);
      } else {
        const health = data.health && typeof data.health === "object" ? data.health : {};
        state.status = String(health.status || data.status || "standby_degraded");
        state.remediation = String(health.remediation || "Run `hue pair` or install `hue-cli`");
        state.detail = String(health.detail || "");
        const qh = (data.quiet_hours && typeof data.quiet_hours === "object")
          ? data.quiet_hours
          : (data.policy && data.policy.quiet_hours);
        if (qh && typeof qh === "object") {
          state.quietHours = {
            start_hour: Number.isFinite(Number(qh.start_hour)) ? Number(qh.start_hour) : 22,
            end_hour: Number.isFinite(Number(qh.end_hour)) ? Number(qh.end_hour) : 7,
            active: Boolean(qh.active),
          };
        }
        if (data.policy && Number.isFinite(Number(data.policy.min_gap_sec))) {
          state.minGapSec = Number(data.policy.min_gap_sec);
        }
        if (Array.isArray(data.rooms) && data.rooms.length) {
          state.rooms = data.rooms.slice();
        }
        if (Array.isArray(data.bindings) && data.bindings.length) {
          state.bindings = data.bindings.slice();
        }
        if (data.presets && Array.isArray(data.presets.items) && data.presets.items.length) {
          state.presets = data.presets.items.slice();
        } else if (Array.isArray(data.presets) && data.presets.length) {
          state.presets = data.presets.slice();
        }
        state.loaded = true;
      }
    } catch (err) {
      state.status = "standby_degraded";
      state.remediation = "Run `hue pair` or install `hue-cli`";
      state.detail = err && err.message ? String(err.message) : "Unable to reach /api/hue/status";
    } finally {
      state.loading = false;
      updateStatusDot();
      renderPanel();
    }
  }

  async function triggerHue(opts) {
    const signal = ALLOWED_SIGNALS.indexOf(opts.signal) >= 0 ? opts.signal : "attention";
    const dryRun = Boolean(opts.dry_run);
    const body = {
      signal: signal,
      dry_run: dryRun,
      if_on: signal !== "incident",
    };
    if (opts.targets && opts.targets.length) {
      body.targets = opts.targets.slice();
    }
    if (opts.duration_sec) {
      body.duration_sec = Math.min(60, Math.max(1, parseInt(String(opts.duration_sec), 10) || 10));
    } else {
      body.cycles = clampCycles(opts.cycles !== undefined && opts.cycles !== null ? opts.cycles : state.testCycles);
    }

    state.busy = true;
    state.previewStatus = "loading";
    state.previewText = (dryRun ? "Previewing " : "Sending ") + signal + "...";
    state.previewMeta = "";
    renderPanel();

    try {
      const resp = await fetch("/api/hue/trigger", {
        method: "POST",
        credentials: "same-origin",
        headers: buildAuthHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(body),
      });
      const data = await resp.json().catch(function () { return null; });
      if (!data) {
        state.previewStatus = "warn";
        state.previewText = "No JSON response (HTTP " + resp.status + ")";
        state.previewMeta = "";
      } else if (Array.isArray(data.argv) && data.argv.length) {
        state.previewStatus = String(data.status || (resp.ok ? "ok" : "warn"));
        state.previewText = data.argv.join(" ");
        const flags = [];
        if (data.dry_run) flags.push("dry_run");
        if (data.downshifted) flags.push("quiet_hours_downshift");
        if (data.if_on) flags.push("--if-on");
        if (data.remediation) flags.push(String(data.remediation));
        state.previewMeta = flags.join(" · ");
      } else {
        state.previewStatus = String(data.status || data.code || (resp.ok ? "ok" : "warn"));
        state.previewText = String(data.reason || data.error || data.detail || data.status || "No action executed");
        state.previewMeta = data.remediation ? String(data.remediation) : "";
      }
    } catch (err) {
      state.previewStatus = "standby_degraded";
      state.previewText = err && err.message ? String(err.message) : "Request failed";
      state.previewMeta = "Run `hue pair` or install `hue-cli`";
    } finally {
      state.busy = false;
      renderPanel();
    }
  }

  async function fetchPresets() {
    try {
      const resp = await fetch("/api/hue/presets", {
        method: "GET",
        credentials: "same-origin",
        headers: buildAuthHeaders(),
      });
      const data = await resp.json().catch(function () { return null; });
      if (resp.ok && data && Array.isArray(data.presets) && data.presets.length) {
        state.presets = data.presets.slice();
        renderPanel();
      }
      return data;
    } catch (_) {
      return null;
    }
  }

  async function togglePreset(presetId, nextEnabled) {
    if (!presetId || state.status === "disabled_demo_mode") return null;
    state.presetBusy[presetId] = true;
    renderPanel();
    try {
      const resp = await fetch("/api/hue/presets/" + encodeURIComponent(presetId) + "/toggle", {
        method: "POST",
        credentials: "same-origin",
        headers: buildAuthHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ enabled: Boolean(nextEnabled) }),
      });
      const data = await resp.json().catch(function () { return null; });
      if (resp.ok && data && Array.isArray(data.presets)) {
        state.presets = data.presets.slice();
      } else if (resp.ok && data && data.preset) {
        state.presets = state.presets.map(function (item) {
          return item.id === presetId ? data.preset : item;
        });
      } else {
        state.previewStatus = String((data && data.code) || "warn");
        state.previewText = String((data && (data.error || data.detail)) || ("HTTP " + resp.status));
        state.previewMeta = "";
      }
      return data;
    } catch (err) {
      state.previewStatus = "standby_degraded";
      state.previewText = err && err.message ? String(err.message) : "Preset toggle failed";
      state.previewMeta = "";
      return null;
    } finally {
      delete state.presetBusy[presetId];
      renderPanel();
    }
  }

  function renderBanner() {
    const banner = el("div", "hue-banner");
    const copy = el("div", "hue-banner-copy");
    const pill = el("span", "hue-pill");

    if (state.status === "ok") {
      pill.className = "hue-pill ok";
      pill.textContent = "ok · Bridge online";
      copy.appendChild(el("div", "hue-banner-title", "Halo Hue Bridge connected (local.hue-alerts)"));
      copy.appendChild(
        el(
          "div",
          "hue-banner-sub",
          "Bounded auto-restore signals active. Credentials stay isolated in the OS Vault and are never exposed to the UI or Pups."
        )
      );
    } else if (state.status === "disabled_demo_mode") {
      banner.classList.add("is-demo");
      pill.className = "hue-pill accent";
      pill.textContent = "disabled_demo_mode";
      copy.appendChild(el("div", "hue-banner-title", "Hue hardware disabled in demo mode"));
      copy.appendChild(
        el(
          "div",
          "hue-banner-sub",
          "Safe synthetic view active. Schedules and triggers stay disabled while DEMO_MODE is enabled."
        )
      );
    } else {
      banner.classList.add("is-degraded");
      pill.className = "hue-pill warn";
      pill.textContent = "standby_degraded";
      const rawDetail = String(state.detail || "").trim();
      const wave1 = (typeof window !== "undefined" && window.WolfeDenUiPolishWave1) || null;
      const humanized = (wave1 && typeof wave1.humanizeTechnicalError === "function")
        ? wave1.humanizeTechnicalError(rawDetail)
        : (/hue binary not found|\[WinError 2\]/i.test(rawDetail)
          ? { isHumanized: true, summary: "Hue lights are unavailable because the local Hue CLI tool isn't installed on this machine.", details: rawDetail }
          : { isHumanized: false, summary: rawDetail, details: "" });
      copy.appendChild(el("div", "hue-banner-title", "Hue Bridge unavailable (standby_degraded)"));
      const subParts = ["0 circuit-breaker trips", "Schedules unaffected", state.remediation];
      if (humanized.isHumanized && humanized.summary) {
        subParts.push(humanized.summary);
      }
      copy.appendChild(el("div", "hue-banner-sub", subParts.filter(Boolean).join(" · ")));
      if (rawDetail) {
        const det = el("details", "wd-error-disclosure");
        det.appendChild(el("summary", "", "Details"));
        det.appendChild(el("pre", "wd-error-disclosure-pre", rawDetail));
        copy.appendChild(det);
      }
    }

    const actions = el("div", "hue-banner-actions");
    actions.appendChild(pill);
    const refreshBtn = el("button", "hue-btn", state.loading ? "Refreshing..." : "Refresh Status");
    refreshBtn.type = "button";
    refreshBtn.id = "hueRefreshStatusBtn";
    refreshBtn.disabled = state.loading;
    refreshBtn.addEventListener("click", function () {
      fetchStatus(true);
    });
    actions.appendChild(refreshBtn);

    banner.appendChild(copy);
    banner.appendChild(actions);
    return banner;
  }

  function renderPolicyStrip() {
    const strip = el("div", "hue-policy-strip");
    const chips = el("div", "hue-policy-chips");

    const qhRange = formatHour(state.quietHours.start_hour) + "–" + formatHour(state.quietHours.end_hour);
    const qhPill = el(
      "span",
      state.quietHours.active ? "hue-pill warn" : "hue-pill ok",
      "Quiet Hours " + qhRange + (state.quietHours.active ? " · ACTIVE" : " · Standby")
    );
    chips.appendChild(qhPill);
    chips.appendChild(el("span", "hue-pill accent", "--if-on default lock"));
    chips.appendChild(el("span", "hue-pill muted", state.minGapSec + "s min gap · 1 / incident"));

    strip.appendChild(chips);
    strip.appendChild(el("span", "hue-section-meta", "P0 incident downshifts to Desk 1, Desk 2 during Quiet Hours"));
    return strip;
  }

  function renderRoomCards() {
    const frag = document.createDocumentFragment();
    const head = el("div", "hue-section-head");
    head.appendChild(el("h3", "", "Room Scene Cards"));
    head.appendChild(el("span", "hue-section-meta", "Auto-restore ON · zero shell injection"));
    frag.appendChild(head);

    const grid = el("div", "hue-room-grid");
    const degraded = state.status !== "ok";
    state.rooms.forEach(function (room) {
      const roomId = String(room.id || room.name || "room");
      const targets = Array.isArray(room.targets) ? room.targets.map(String) : [];
      const scenes = Array.isArray(room.scenes) ? room.scenes.map(String) : ["Focus", "Calm", "Off"];
      const activeScene = state.selectedScenes[roomId] || String(room.default_scene || scenes[0] || "Focus");

      const card = el("article", degraded ? "hue-room-card is-degraded" : "hue-room-card");
      const top = el("div", "hue-room-top");
      const titleWrap = el("div");
      titleWrap.appendChild(el("div", "hue-room-name", String(room.name || roomId)));
      titleWrap.appendChild(el("div", "hue-room-targets", targets.join(", ") || "Default targets"));
      top.appendChild(titleWrap);
      top.appendChild(el("span", degraded ? "hue-pill muted" : "hue-pill ok", degraded ? "cached" : "ready"));
      card.appendChild(top);

      const sceneRow = el("div", "hue-scene-row");
      scenes.forEach(function (sc) {
        const chip = el("button", sc === activeScene ? "hue-scene-chip active" : "hue-scene-chip", sc);
        chip.type = "button";
        chip.addEventListener("click", function () {
          state.selectedScenes[roomId] = sc;
          triggerHue({ signal: "calm", targets: targets, cycles: 2, dry_run: true });
        });
        sceneRow.appendChild(chip);
      });
      card.appendChild(sceneRow);

      const actions = el("div", "hue-room-actions");
      const dryBtn = el("button", "hue-btn", "Dry-Run Preview");
      dryBtn.type = "button";
      dryBtn.disabled = state.busy;
      dryBtn.addEventListener("click", function () {
        triggerHue({ signal: state.testSignal, targets: targets, cycles: state.testCycles, dry_run: true });
      });
      const testBtn = el("button", "hue-btn hue-btn-primary", "Test Signal");
      testBtn.type = "button";
      testBtn.disabled = state.busy || state.status === "disabled_demo_mode";
      testBtn.addEventListener("click", function () {
        triggerHue({ signal: state.testSignal, targets: targets, cycles: state.testCycles, dry_run: false });
      });
      actions.appendChild(dryBtn);
      actions.appendChild(testBtn);
      card.appendChild(actions);

      grid.appendChild(card);
    });
    frag.appendChild(grid);
    return frag;
  }

  function renderTestBar() {
    const bar = el("div", "hue-test-bar");
    bar.appendChild(el("span", "hue-test-label", "Test Signal:"));

    const sel = el("select", "hue-select");
    sel.id = "hueTestSignalSelect";
    sel.setAttribute("aria-label", "Allowlisted Hue test signal");
    ALLOWED_SIGNALS.forEach(function (sig) {
      const opt = el("option", "", sig);
      opt.value = sig;
      if (sig === state.testSignal) opt.selected = true;
      sel.appendChild(opt);
    });
    sel.addEventListener("change", function () {
      state.testSignal = ALLOWED_SIGNALS.indexOf(sel.value) >= 0 ? sel.value : "attention";
    });
    bar.appendChild(sel);

    bar.appendChild(el("span", "hue-test-label", "Cycles (1–6):"));
    const num = el("input", "hue-input-num");
    num.type = "number";
    num.id = "hueTestCyclesInput";
    num.min = String(MIN_CYCLES);
    num.max = String(MAX_CYCLES);
    num.step = "1";
    num.value = String(state.testCycles);
    num.setAttribute("aria-label", "Pulse cycles between 1 and 6");
    num.addEventListener("change", function () {
      state.testCycles = clampCycles(num.value);
      num.value = String(state.testCycles);
    });
    bar.appendChild(num);

    const dryBtn = el("button", "hue-btn", "Dry-Run Selected");
    dryBtn.type = "button";
    dryBtn.id = "hueDryRunBtn";
    dryBtn.disabled = state.busy;
    dryBtn.addEventListener("click", function () {
      triggerHue({ signal: state.testSignal, cycles: state.testCycles, dry_run: true });
    });
    bar.appendChild(dryBtn);

    return bar;
  }

  function renderBindings() {
    const frag = document.createDocumentFragment();
    const head = el("div", "hue-section-head");
    head.appendChild(el("h3", "", "Event-to-Signal Bindings (Tier-2 Allowlist)"));
    head.appendChild(el("span", "hue-section-meta", "4 bounded signals · cooldown per incident ID"));
    frag.appendChild(head);

    const wrap = el("div", "hue-table-wrap");
    const table = el("table", "hue-signal-table");
    const thead = el("thead");
    const hr = el("tr");
    ["Event", "Signal", "Bound Cap", "Quiet Hours / --if-on", "Cooldown", "Preview"].forEach(function (label) {
      hr.appendChild(el("th", "", label));
    });
    thead.appendChild(hr);
    table.appendChild(thead);

    const tbody = el("tbody");
    const mobileCards = el("div", "hue-signal-cards");

    state.bindings.forEach(function (b) {
      const targets = b.target ? String(b.target).split(",").map(function (s) { return s.trim(); }).filter(Boolean) : [];
      const row = el("tr");
      const eventTd = el("td");
      eventTd.appendChild(el("strong", "", String(b.event || b.signal)));
      row.appendChild(eventTd);

      const sigTd = el("td");
      sigTd.appendChild(el("span", signalPillClass(b.signal), String(b.signal)));
      row.appendChild(sigTd);

      row.appendChild(el("td", "hue-mono", String(b.cap || "")));
      row.appendChild(el("td", "", String(b.if_on_label || (b.if_on ? "--if-on enforced" : "Override (desk in quiet hrs)"))));
      row.appendChild(el("td", "", String(b.cooldown || "30s min gap")));

      const actTd = el("td");
      const btn = el("button", "hue-btn", "Dry-Run");
      btn.type = "button";
      btn.disabled = state.busy;
      btn.addEventListener("click", function () {
        triggerHue({
          signal: b.signal,
          targets: targets,
          cycles: b.cycles,
          duration_sec: b.duration_sec,
          dry_run: true,
        });
      });
      actTd.appendChild(btn);
      row.appendChild(actTd);
      tbody.appendChild(row);

      const mCard = el("div", "hue-signal-card");
      const mTop = el("div", "hue-signal-card-top");
      mTop.appendChild(el("strong", "", String(b.event || b.signal)));
      mTop.appendChild(el("span", signalPillClass(b.signal), String(b.signal)));
      mCard.appendChild(mTop);
      mCard.appendChild(el("div", "hue-signal-card-meta hue-mono", String(b.cap || "")));
      mCard.appendChild(el("div", "hue-signal-card-meta", String(b.if_on_label || "") + " · " + String(b.cooldown || "")));
      const mBtn = el("button", "hue-btn", "Dry-Run Preview");
      mBtn.type = "button";
      mBtn.disabled = state.busy;
      mBtn.addEventListener("click", function () {
        triggerHue({
          signal: b.signal,
          targets: targets,
          cycles: b.cycles,
          duration_sec: b.duration_sec,
          dry_run: true,
        });
      });
      mCard.appendChild(mBtn);
      mobileCards.appendChild(mCard);
    });

    table.appendChild(tbody);
    wrap.appendChild(table);
    frag.appendChild(wrap);
    frag.appendChild(mobileCards);
    return frag;
  }

  function renderPreviewBox() {
    const box = el("div", "hue-preview-box");
    box.id = "hueDryRunPreviewBox";
    const head = el("div", "hue-preview-head");
    head.appendChild(el("span", "hue-preview-title", "Dry-Run Preview (safe argv output)"));

    let pillCls = "hue-pill muted";
    if (state.previewStatus === "dry_run" || state.previewStatus === "ok") pillCls = "hue-pill ok";
    else if (state.previewStatus === "standby_degraded" || state.previewStatus === "warn") pillCls = "hue-pill warn";
    else if (state.previewStatus === "skipped_quiet_hours" || state.previewStatus === "loading") pillCls = "hue-pill accent";

    head.appendChild(el("span", pillCls, state.previewStatus));
    box.appendChild(head);

    const pre = el("pre", "hue-preview-argv", state.previewText);
    pre.id = "hueDryRunPreviewArgv";
    box.appendChild(pre);

    if (state.previewMeta) {
      box.appendChild(el("div", "hue-section-meta", state.previewMeta));
    }
    return box;
  }

  function renderGuardNote() {
    const note = el("div", "hue-guard-note");
    note.appendChild(el("span", "", "Tier-1: hue list / dry-run preview"));
    note.appendChild(el("span", "", "Tier-2: bounded incident | attention | celebrate | calm (cycles 1–6)"));
    note.appendChild(el("span", "", "Tier-3: hue pair & Bridge credentials (Human CEO only)"));
    return note;
  }

  function renderPresetsSection() {
    const frag = document.createDocumentFragment();
    const head = el("div", "hue-section-head");
    head.appendChild(el("h3", "", "Opt-In Alert Presets"));
    head.appendChild(el("span", "hue-section-meta", "All OFF by default · Tier-2 Human/Alpha toggle"));
    frag.appendChild(head);

    const grid = el("div", "hue-preset-grid");
    const isDemo = state.status === "disabled_demo_mode";

    state.presets.forEach(function (preset) {
      const presetId = String(preset.id || "");
      const enabled = Boolean(preset.enabled);
      const isBusy = Boolean(state.presetBusy[presetId]);
      const targets = Array.isArray(preset.targets) ? preset.targets.map(String) : [];

      const card = el("article", enabled ? "hue-preset-card is-enabled" : "hue-preset-card");
      card.setAttribute("data-preset-id", presetId);

      const top = el("div", "hue-preset-top");
      const titleWrap = el("div");
      titleWrap.appendChild(el("div", "hue-preset-name", String(preset.name || presetId)));
      if (preset.description) {
        titleWrap.appendChild(el("div", "hue-preset-meta", String(preset.description)));
      }
      top.appendChild(titleWrap);
      top.appendChild(el("span", signalPillClass(preset.signal), String(preset.signal || "attention")));
      card.appendChild(top);

      const details = el("div", "hue-preset-details");
      const boundText = preset.duration_sec
        ? ("duration " + String(preset.duration_sec) + "s")
        : ("cycles " + String(preset.cycles || 2));
      details.appendChild(el("span", "hue-pill muted hue-mono", boundText));
      details.appendChild(el("span", "hue-pill muted", "dedupe: " + String(preset.dedupe_scope || "event")));
      card.appendChild(details);

      if (preset.quiet_hours_label) {
        card.appendChild(el("div", "hue-preset-meta", String(preset.quiet_hours_label)));
      }

      const actions = el("div", "hue-preset-actions");
      const toggleBtn = el(
        "button",
        enabled ? "hue-btn hue-btn-primary hue-preset-toggle" : "hue-btn hue-preset-toggle",
        isBusy ? "Saving..." : (enabled ? "Enabled" : "Off (Opt-In)")
      );
      toggleBtn.type = "button";
      toggleBtn.setAttribute("aria-pressed", enabled ? "true" : "false");
      toggleBtn.setAttribute("data-preset-toggle", presetId);
      toggleBtn.disabled = isDemo || isBusy || state.busy;
      toggleBtn.addEventListener("click", function () {
        togglePreset(presetId, !enabled);
      });

      const dryBtn = el("button", "hue-btn", "Dry-Run Preview");
      dryBtn.type = "button";
      dryBtn.disabled = state.busy;
      dryBtn.addEventListener("click", function () {
        triggerHue({
          signal: preset.signal,
          targets: targets,
          cycles: preset.cycles,
          duration_sec: preset.duration_sec,
          dry_run: true,
        });
      });

      actions.appendChild(toggleBtn);
      actions.appendChild(dryBtn);
      card.appendChild(actions);
      grid.appendChild(card);
    });

    frag.appendChild(grid);
    return frag;
  }

  function renderPanel() {
    if (!refs || !refs.panel) return;
    clearNode(refs.panel);
    refs.panel.appendChild(renderBanner());
    refs.panel.appendChild(renderPolicyStrip());
    refs.panel.appendChild(renderPresetsSection());
    refs.panel.appendChild(renderRoomCards());
    refs.panel.appendChild(renderTestBar());
    refs.panel.appendChild(renderBindings());
    refs.panel.appendChild(renderPreviewBox());
    refs.panel.appendChild(renderGuardNote());
  }

  function setSubview(mode, updateHash) {
    if (!refs) return;
    const target = mode === "lights" ? "lights" : "schedules";
    state.subview = target;
    refs.view.setAttribute("data-hue-subview", target);

    const isLights = target === "lights";
    refs.tabSchedules.classList.toggle("active", !isLights);
    refs.tabSchedules.setAttribute("aria-selected", isLights ? "false" : "true");
    refs.tabLights.classList.toggle("active", isLights);
    refs.tabLights.setAttribute("aria-selected", isLights ? "true" : "false");
    refs.panel.hidden = !isLights;

    if (updateHash) {
      const nextHash = isLights ? "#command/cron/lights" : "#command/cron";
      if (window.location.hash !== nextHash) {
        try {
          window.history.replaceState(null, "", nextHash);
        } catch (_) {
          window.location.hash = nextHash;
        }
      }
    }

    if (isLights && !state.loaded && !state.loading) {
      fetchStatus(false);
    }
  }

  function syncFromHash() {
    const h = window.location.hash || "";
    if (isLightsHash(h)) {
      if (refs && refs.view && !refs.view.classList.contains("open")) {
        refs.view.classList.add("open");
      }
      setSubview("lights", false);
    } else if (isCronRootHash(h)) {
      setSubview("schedules", false);
    }
  }

  function mount() {
    const view = document.getElementById("schedulesView");
    if (!view || document.getElementById("hueSubviewBar")) return;
    const inner = view.querySelector(".settings-inner") || view;
    const head = inner.querySelector(".settings-head");

    const bar = el("div", "hue-subview-bar");
    bar.id = "hueSubviewBar";
    const tabs = el("div", "hue-subview-tabs");
    tabs.setAttribute("role", "tablist");
    tabs.setAttribute("aria-label", "Schedule sub-views");

    const tabSchedules = el("button", "hue-subview-tab active", "Schedules");
    tabSchedules.type = "button";
    tabSchedules.id = "hueSubTabSchedules";
    tabSchedules.setAttribute("role", "tab");
    tabSchedules.setAttribute("aria-selected", "true");

    const tabLights = el("button", "hue-subview-tab");
    tabLights.type = "button";
    tabLights.id = "hueSubTabLights";
    tabLights.setAttribute("role", "tab");
    tabLights.setAttribute("aria-selected", "false");
    tabLights.appendChild(document.createTextNode("Lights & Signals "));
    const dot = el("span", "hue-status-dot warn");
    dot.id = "hueSubTabDot";
    dot.setAttribute("aria-hidden", "true");
    tabLights.appendChild(dot);

    tabs.appendChild(tabSchedules);
    tabs.appendChild(tabLights);
    bar.appendChild(tabs);

    const panel = el("div", "hue-lights-panel");
    panel.id = "hueLightsPanel";
    panel.hidden = true;
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-label", "Lights & Signals");

    if (head && head.nextSibling) {
      inner.insertBefore(bar, head.nextSibling);
      inner.insertBefore(panel, bar.nextSibling);
    } else if (head) {
      inner.appendChild(bar);
      inner.appendChild(panel);
    } else {
      inner.insertBefore(panel, inner.firstChild);
      inner.insertBefore(bar, inner.firstChild);
    }

    refs = {
      view: view,
      bar: bar,
      tabSchedules: tabSchedules,
      tabLights: tabLights,
      dot: dot,
      panel: panel,
    };

    tabSchedules.addEventListener("click", function () {
      setSubview("schedules", true);
    });
    tabLights.addEventListener("click", function () {
      setSubview("lights", true);
    });

    view.setAttribute("data-hue-subview", "schedules");
    renderPanel();
    syncFromHash();

    window.addEventListener("hashchange", syncFromHash);
  }

  window.__hueLightsPanel = {
    setSubview: setSubview,
    refresh: function () { return fetchStatus(true); },
    fetchPresets: fetchPresets,
    togglePreset: togglePreset,
    getState: function () { return Object.assign({}, state); },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount);
  } else {
    mount();
  }
})();
