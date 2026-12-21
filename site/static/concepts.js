/* WolfePack Concepts — 6 Interactive Zero-CDN Visuals & Simulators
 * Strict CSP compliant: zero external CDNs, zero inline styles, zero eval.
 */
(function () {
  "use strict";

  var SVG_NS = "http://www.w3.org/2000/svg";

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        if (k === "className") {
          node.className = attrs[k];
        } else if (k === "textContent") {
          node.textContent = attrs[k];
        } else if (attrs[k] !== null && attrs[k] !== undefined) {
          node.setAttribute(k, String(attrs[k]));
        }
      });
    }
    if (Array.isArray(children)) {
      children.forEach(function (child) {
        if (child !== null && child !== undefined) {
          node.appendChild(
            typeof child === "string" ? document.createTextNode(child) : child
          );
        }
      });
    }
    return node;
  }

  function svgEl(tag, attrs, children) {
    var node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        if (k === "textContent") {
          node.textContent = attrs[k];
        } else if (attrs[k] !== null && attrs[k] !== undefined) {
          node.setAttribute(k, String(attrs[k]));
        }
      });
    }
    if (Array.isArray(children)) {
      children.forEach(function (child) {
        if (child !== null && child !== undefined) {
          node.appendChild(
            typeof child === "string" ? document.createTextNode(child) : child
          );
        }
      });
    }
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function makeStat(label, value, toneClass) {
    var valNode = el("strong", {
      className: "sim-stat-val" + (toneClass ? " " + toneClass : ""),
      textContent: value
    });
    return el("div", { className: "sim-stat" }, [
      el("span", { className: "sim-stat-label", textContent: label }),
      valNode
    ]);
  }

  /* =========================================================================
   * 1. KV THRASH SIMULATOR (Performance)
   * ========================================================================= */
  function mountKvThrash(stage) {
    var DATA = {
      1: { tps: 84, kv: 24, split: "1B / 0R", tone: "is-safe", badge: "Optimal · Abundant Headroom", note: "Single local Pup runs near peak memory bandwidth (~84 tok/s) with 76% VRAM KV headroom spare." },
      2: { tps: 72, kv: 42, split: "2B / 0R", tone: "is-safe", badge: "Optimal · Fast Parallel Builds", note: "Two local Builders cruise at ~72 tok/s each with zero KV cache evictions." },
      3: { tps: 60, kv: 62, split: "2B / 1R", tone: "is-safe", badge: "Safe Lean Split (2B / 1R)", note: "Great for extra-long context tasks: 2 Builders + 1 Reviewer stay snappy at ~60 tok/s each." },
      4: { tps: 48, kv: 78, split: "2B / 2R", tone: "is-safe", badge: "Safe Cap · 2B / 2R Sweet Spot", note: "Max recommended cap on 32 GB RTX 5090: 2 Builders + 2 Reviewers at ~48 tok/s each with zero contention and $0 API cost." },
      5: { tps: 22, kv: 93, split: "5 slots (Over Cap)", tone: "is-warn", badge: "KV Thrash Cliff · Spill #5 to Cloud", note: "Past 4 slots, KV cache pressure triggers prompt re-prefill evictions. Spill Pup #5 to OpenRouter Flash instead." },
      6: { tps: 13, kv: 98, split: "6 slots (Thrashing)", tone: "is-danger", badge: "Severe KV Thrash · Throughput Collapse", note: "Every active Pup drops below 15 tok/s waiting on evicted KV prefixes—total verified output per hour falls below 4 slots." },
      7: { tps: 8, kv: 100, split: "7 slots (Stalled)", tone: "is-danger", badge: "Critical KV Thrash · Eviction Loop", note: "GPU spends most cycles re-reading prompts instead of decoding tokens. Cap local Basalt at 4 immediately." },
      8: { tps: 5, kv: 100, split: "8 slots (OOM Risk)", tone: "is-danger", badge: "OOM / CPU Offload Danger", note: "VRAM exhausted; workers crawl at ~5 tok/s or OOM. Keep local Basalt at 2B/2R and queue or spill excess Pups." }
    };

    var currentSlots = 4;

    var sliderId = "sim-kv-slots-slider";
    var sliderLabel = el("label", { className: "sim-control-label", "for": sliderId }, [
      "Concurrent local Basalt Pups: ",
      el("strong", { "data-kv-slots-val": "", textContent: "4" })
    ]);
    var slider = el("input", {
      id: sliderId,
      className: "sim-range",
      type: "range",
      min: "1",
      max: "8",
      step: "1",
      value: "4",
      "data-sim-slider": "kv-slots",
      "aria-label": "Concurrent local Basalt Pups"
    });

    var presets = [
      { label: "Lean 2B / 1R (3)", val: 3 },
      { label: "Safe Cap 2B / 2R (4)", val: 4 },
      { label: "Overloaded (7)", val: 7 }
    ];
    var presetBtns = presets.map(function (p) {
      var b = el("button", {
        type: "button",
        className: "sim-pill-btn",
        "data-kv-preset": String(p.val),
        textContent: p.label
      });
      b.addEventListener("click", function () {
        currentSlots = p.val;
        slider.value = String(p.val);
        render();
      });
      return b;
    });

    var svgWrap = el("div", { className: "sim-svg-wrap" });
    var statsRow = el("div", { className: "sim-stats-grid", "aria-live": "polite" });
    var banner = el("div", { className: "sim-callout", "aria-live": "polite" });

    clearNode(stage);
    stage.appendChild(
      el("div", { className: "sim-controls-row" }, [
        el("div", { className: "sim-slider-group" }, [sliderLabel, slider]),
        el("div", { className: "sim-presets", role: "group", "aria-label": "Concurrency presets" }, presetBtns)
      ])
    );
    stage.appendChild(svgWrap);
    stage.appendChild(statsRow);
    stage.appendChild(banner);

    function render() {
      var info = DATA[currentSlots] || DATA[4];
      var valSpan = sliderLabel.querySelector("[data-kv-slots-val]");
      if (valSpan) valSpan.textContent = String(currentSlots) + " Pups";

      presetBtns.forEach(function (b) {
        var active = Number(b.getAttribute("data-kv-preset")) === currentSlots;
        b.classList.toggle("is-active", active);
        b.setAttribute("aria-pressed", String(active));
      });

      // Build responsive SVG chart (viewBox 820 x 265)
      clearNode(svgWrap);
      var svg = svgEl("svg", {
        class: "concept-svg sim-svg",
        viewBox: "0 0 820 265",
        role: "img",
        "aria-label": "RTX 5090 throughput and KV cache pressure across 1 to 8 concurrent Pups"
      });

      svg.appendChild(svgEl("rect", { class: "csvg-bg", x: 1, y: 1, width: 818, height: 263, rx: 14 }));
      // Safe zone (1..4) and Cliff zone (5..8)
      svg.appendChild(svgEl("rect", { class: "csvg-zone-sage", x: 46, y: 34, width: 364, height: 162, rx: 10 }));
      svg.appendChild(svgEl("rect", { class: "csvg-zone-rose", x: 422, y: 34, width: 364, height: 162, rx: 10 }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-sage", x: 228, y: 54, "text-anchor": "middle", textContent: "SAFE ZONE · ≤ 4 SLOTS (2B / 2R)" }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-rose", x: 604, y: 54, "text-anchor": "middle", textContent: "KV THRASH CLIFF · SPILL OVERFLOW TO CLOUD" }));

      // Baseline
      svg.appendChild(svgEl("line", { class: "csvg-line-soft", x1: 46, y1: 196, x2: 786, y2: 196 }));

      // Bars for slots 1..8
      for (var s = 1; s <= 8; s++) {
        var d = DATA[s];
        var barH = Math.round((d.tps / 85) * 116);
        var bx = (s <= 4 ? 66 + (s - 1) * 86 : 442 + (s - 5) * 86);
        var by = 196 - barH;
        var isSelected = s === currentSlots;
        var cls = s <= 4 ? "sim-bar-safe" : (s === 5 ? "sim-bar-warn" : "sim-bar-danger");
        if (isSelected) cls += " is-selected";
        svg.appendChild(svgEl("rect", { class: cls, x: bx, y: by, width: 52, height: barH, rx: 6 }));
        svg.appendChild(svgEl("text", {
          class: isSelected ? "csvg-label-accent" : "csvg-mono",
          x: bx + 26,
          y: by - 7,
          "text-anchor": "middle",
          textContent: d.tps + " t/s"
        }));
        svg.appendChild(svgEl("text", {
          class: isSelected ? "csvg-label" : "csvg-muted",
          x: bx + 26,
          y: 214,
          "text-anchor": "middle",
          textContent: s + (s === 1 ? " Pup" : " Pups")
        }));
      }

      // Bottom KV Pressure Gauge inside SVG
      svg.appendChild(svgEl("text", {
        class: "csvg-kicker",
        x: 46,
        y: 244,
        textContent: "KV CACHE PRESSURE (" + info.kv + "%)"
      }));
      svg.appendChild(svgEl("rect", { class: "csvg-strip", x: 246, y: 231, width: 540, height: 18, rx: 6 }));
      var fillW = Math.max(12, Math.round((info.kv / 100) * 536));
      var gaugeCls = info.tone === "is-safe" ? "csvg-fill-sage" : (info.tone === "is-warn" ? "csvg-fill-accent" : "csvg-fill-rose");
      svg.appendChild(svgEl("rect", { class: gaugeCls, x: 248, y: 233, width: fillW, height: 14, rx: 5 }));

      svgWrap.appendChild(svg);

      // Stats & coaching banner
      clearNode(statsRow);
      statsRow.appendChild(makeStat("Slot Split", info.split, info.tone));
      statsRow.appendChild(makeStat("Per-Pup Speed", info.tps + " tok/s", info.tone));
      statsRow.appendChild(makeStat("Combined Fleet Output", (info.tps * currentSlots) + " tok/s", info.tone));
      statsRow.appendChild(makeStat("VRAM KV Pressure", info.kv + "%", info.tone));

      clearNode(banner);
      banner.className = "sim-callout " + info.tone;
      banner.appendChild(el("strong", { textContent: info.badge + " — " }));
      banner.appendChild(document.createTextNode(info.note));
    }

    slider.addEventListener("input", function () {
      currentSlots = Number(slider.value);
      render();
    });

    render();
  }

  /* =========================================================================
   * 2. PULSE WINDOW SCRUBBER (Pulse)
   * ========================================================================= */
  function mountPulseWindow(stage) {
    var minute = 26;
    var hasDrift = true;

    var sliderId = "sim-pulse-minute-slider";
    var sliderLabel = el("label", { className: "sim-control-label", "for": sliderId }, [
      "Clock offset in :00 / :30 cycle: ",
      el("strong", { "data-pulse-min-val": "", textContent: ":26" })
    ]);
    var slider = el("input", {
      id: sliderId,
      className: "sim-range",
      type: "range",
      min: "0",
      max: "35",
      step: "1",
      value: "26",
      "data-sim-slider": "pulse-minute",
      "aria-label": "Pulse window minute offset"
    });

    var phases = [
      { label: "Sprint (:12)", val: 12 },
      { label: "Wind-Down (:26)", val: 26 },
      { label: "Lock Drain (:31)", val: 31 },
      { label: "Auto-Resume (:34)", val: 34 }
    ];
    var phaseBtns = phases.map(function (p) {
      var b = el("button", {
        type: "button",
        className: "sim-pill-btn",
        "data-pulse-preset": String(p.val),
        textContent: p.label
      });
      b.addEventListener("click", function () {
        minute = p.val;
        slider.value = String(p.val);
        render();
      });
      return b;
    });

    var driftBtn = el("button", {
      type: "button",
      className: "sim-pill-btn is-active",
      "data-pulse-drift-toggle": "",
      "aria-pressed": "true",
      textContent: "Drift: 2 commits (Restart armed)"
    });
    driftBtn.addEventListener("click", function () {
      hasDrift = !hasDrift;
      render();
    });

    var svgWrap = el("div", { className: "sim-svg-wrap" });
    var statsRow = el("div", { className: "sim-stats-grid", "aria-live": "polite" });
    var banner = el("div", { className: "sim-callout", "aria-live": "polite" });

    clearNode(stage);
    stage.appendChild(
      el("div", { className: "sim-controls-row" }, [
        el("div", { className: "sim-slider-group" }, [sliderLabel, slider]),
        el("div", { className: "sim-presets", role: "group", "aria-label": "Pulse phase presets" }, phaseBtns.concat([driftBtn]))
      ])
    );
    stage.appendChild(svgWrap);
    stage.appendChild(statsRow);
    stage.appendChild(banner);

    function getPhase(m) {
      if (!hasDrift) {
        return {
          key: "skip",
          name: "Skip-If-Clean (No Drift)",
          tone: "is-safe",
          bannerText: "No banner injected — running server matches git HEAD",
          action: "Zero restart needed. Active Alphas, Betas, and Pups continue uninterrupted through :30."
        };
      }
      if (m < 25) {
        return {
          key: "sprint",
          name: "Sprint Phase",
          tone: "is-safe",
          bannerText: "[Pulse: " + (30 - m) + "m to lock | drift: 2 commits | phase: sprint]",
          action: "Full speed ahead: spawn Betas and Pups, run tests, and merge PRs normally."
        };
      }
      if (m < 30) {
        return {
          key: "wind_down",
          name: "Wind-Down (-5m)",
          tone: "is-warn",
          bannerText: "[Pulse: " + (30 - m) + "m to lock | drift: 2 commits | phase: wind_down]",
          action: "Commit or checkpoint WIP and hold new Pup spawns until the :30 window finishes."
        };
      }
      if (m < 33) {
        return {
          key: "lock_drain",
          name: "Lock Drain (+3m Grace)",
          tone: "is-danger",
          bannerText: "[Pulse: 0m | grace: +" + (33 - m) + "m left | phase: lock_drain]",
          action: "Finish the current turn cleanly. Server checkpoints Lead Alphas and executes a 7.4s zero-force restart."
        };
      }
      return {
        key: "resume",
        name: "Auto-Resume (Fresh HEAD)",
        tone: "is-safe",
        bannerText: "[Pulse: resumed on new HEAD in 7.4s | drift: 0 | phase: sprint]",
        action: "Lead Alphas auto-resume on updated code with Beads and worktrees intact; queued Pups launch."
      };
    }

    function render() {
      var p = getPhase(minute);
      var clockStr = ":" + (minute < 10 ? "0" + minute : String(minute));
      var valSpan = sliderLabel.querySelector("[data-pulse-min-val]");
      if (valSpan) valSpan.textContent = clockStr + " (" + p.name + ")";

      driftBtn.textContent = hasDrift
        ? "Drift: 2 commits (Restart armed)"
        : "Drift: 0 commits (Skip-if-clean)";
      driftBtn.classList.toggle("is-active", hasDrift);
      driftBtn.setAttribute("aria-pressed", String(hasDrift));

      phaseBtns.forEach(function (b) {
        var active = Number(b.getAttribute("data-pulse-preset")) === minute;
        b.classList.toggle("is-active", active);
        b.setAttribute("aria-pressed", String(active));
      });

      clearNode(svgWrap);
      var svg = svgEl("svg", {
        class: "concept-svg sim-svg",
        viewBox: "0 0 820 200",
        role: "img",
        "aria-label": "Pulse window timeline from :00 Sprint through Wind-Down, Lock Drain, and Auto-Resume"
      });
      svg.appendChild(svgEl("rect", { class: "csvg-bg", x: 1, y: 1, width: 818, height: 198, rx: 14 }));

      var x0 = 40;
      var totalW = 740;
      function xAt(mVal) {
        return Math.round(x0 + (mVal / 35) * totalW);
      }

      // Phase bands
      var wSprint = xAt(25) - xAt(0);
      var wWind = xAt(30) - xAt(25);
      var wDrain = xAt(33) - xAt(30);
      var wResume = xAt(35) - xAt(33);

      svg.appendChild(svgEl("rect", { class: "csvg-zone-sage", x: xAt(0), y: 52, width: wSprint - 3, height: 74, rx: 8 }));
      svg.appendChild(svgEl("rect", { class: hasDrift ? "csvg-card-accent" : "csvg-zone-sage", x: xAt(25), y: 52, width: wWind - 3, height: 74, rx: 8 }));
      svg.appendChild(svgEl("rect", { class: hasDrift ? "csvg-zone-rose" : "csvg-zone-sage", x: xAt(30), y: 52, width: wDrain - 3, height: 74, rx: 8 }));
      svg.appendChild(svgEl("rect", { class: "csvg-card-teal", x: xAt(33), y: 52, width: wResume, height: 74, rx: 8 }));

      svg.appendChild(svgEl("text", { class: "csvg-tag-sage", x: xAt(12.5), y: 84, "text-anchor": "middle", textContent: "SPRINT (:00–:25)" }));
      svg.appendChild(svgEl("text", { class: "csvg-muted", x: xAt(12.5), y: 104, "text-anchor": "middle", textContent: "Normal spawns & merges" }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-accent", x: xAt(27.5), y: 84, "text-anchor": "middle", textContent: "WIND-DOWN" }));
      svg.appendChild(svgEl("text", { class: "csvg-muted", x: xAt(27.5), y: 104, "text-anchor": "middle", textContent: "-5m hold" }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-rose", x: xAt(31.5), y: 84, "text-anchor": "middle", textContent: "LOCK" }));
      svg.appendChild(svgEl("text", { class: "csvg-muted", x: xAt(31.5), y: 104, "text-anchor": "middle", textContent: "+3m" }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-teal", x: xAt(34), y: 84, "text-anchor": "middle", textContent: "GO" }));

      // Tick labels
      [
        [0, ":00"],
        [15, ":15"],
        [25, ":25 (-5m)"],
        [30, ":30 Lock"],
        [33, ":33 +3m"]
      ].forEach(function (t) {
        var tx = xAt(t[0]);
        svg.appendChild(svgEl("line", { class: "csvg-line-soft", x1: tx, y1: 128, x2: tx, y2: 140 }));
        svg.appendChild(svgEl("text", { class: "csvg-mono", x: tx, y: 158, "text-anchor": "middle", textContent: t[1] }));
      });

      // Playhead needle
      var px = xAt(minute);
      svg.appendChild(svgEl("line", { class: "csvg-line-accent", x1: px, y1: 28, x2: px, y2: 142 }));
      svg.appendChild(svgEl("circle", { class: "csvg-dot-accent", cx: px, cy: 32, r: 7 }));
      svg.appendChild(svgEl("text", {
        class: "csvg-label-accent",
        x: Math.min(735, Math.max(85, px)),
        y: 22,
        "text-anchor": "middle",
        textContent: "NOW " + clockStr
      }));

      svgWrap.appendChild(svg);

      clearNode(statsRow);
      statsRow.appendChild(makeStat("Current Phase", p.name, p.tone));
      statsRow.appendChild(makeStat("Restart Speed", hasDrift ? "7.4s zero-force" : "0s (skipped)", p.tone));
      statsRow.appendChild(makeStat("New Pup Spawns", (!hasDrift || minute < 25 || minute >= 33) ? "Allowed" : "Hold until :33", p.tone));
      statsRow.appendChild(makeStat("Lead Alphas", minute >= 33 && hasDrift ? "Auto-resumed" : "Checkpointed cleanly", "is-safe"));

      clearNode(banner);
      banner.className = "sim-callout " + p.tone;
      banner.appendChild(el("strong", { textContent: p.bannerText + " — " }));
      banner.appendChild(document.createTextNode(p.action));
    }

    slider.addEventListener("input", function () {
      minute = Number(slider.value);
      render();
    });

    render();
  }

  /* =========================================================================
   * 3. PACK HIERARCHY EXPLORER (Den Lead, Alpha, Beta, Pup)
   * ========================================================================= */
  function mountPackHierarchy(stage, defaultFocus) {
    var TIERS = {
      "den-lead": {
        key: "den-lead",
        title: "Den Lead",
        level: "Level 4 · Portfolio Chief of Staff",
        authority: "Portfolio read visibility, cross-project prioritization, #den escalation, and cross-project Tier-2 approvals on non-restricted repos.",
        budget: "Frontier reasoning model (low token share — strategy & rollups only).",
        fence: "Steers live projects strictly through #bridge memos (403 live_lead_seat_exists blocks bypassing a seated Alpha).",
        handoff: "Human CEO → Den Lead → #project Bridge → Project Alpha.",
        route: "/docs/concepts/den-lead"
      },
      "alpha": {
        key: "alpha",
        title: "Alpha",
        level: "Level 3 · Project Technical VP",
        authority: "Owns one repository's architecture, Beads backlog, non-blocking delegation, diff review, and main-branch gate.",
        budget: "Frontier brain (~10–15% of total project tokens; never grinds multi-file boilerplate).",
        fence: "Write-fenced to one Project Pack (root_cwd + worktrees); Tier-3 actions strictly Human CEO.",
        handoff: "Dispatches Betas/Pups fire-and-forget; woken automatically by [Beta Completed] warm bells.",
        route: "/docs/concepts/alpha"
      },
      "beta": {
        key: "beta",
        title: "Beta",
        level: "Level 2 · Worktree & Feature Manager",
        authority: "Owns an isolated git worktree branch, breaks specs into Pup briefs, answers blocked Pups in place, and runs full verification.",
        budget: "Mid/Frontier manager tier; reused across worktrees via /clear + cwd (0% fresh shift).",
        fence: "Isolated git worktree branch; finishes every PR with an independent read-only Reviewer Pup.",
        handoff: "Alpha → Beta → Pups (howl run) → Reviewer Pup → [Beta Completed] back to Alpha.",
        route: "/docs/concepts/beta"
      },
      "pup": {
        key: "pup",
        title: "Pup",
        level: "Level 1 · Bounded Specialist Contractor",
        authority: "Executes one tight brief: Builder (edit & test), Reviewer (read-only diff audit), or Scout (read-only research).",
        budget: "$0 local GPU (RTX 5090 / Mac Studio, cap 2B/2R) or pennies-per-run OpenRouter Flash.",
        fence: "Strict parent-tracked howl sandbox; 2-Strike Rule stops early with STATUS: BLOCKED instead of spinning.",
        handoff: "Beta → howl run --parent → Pup → Done or STATUS: BLOCKED (resumed in place).",
        route: "/docs/concepts/pup"
      }
    };

    var ORDER = ["den-lead", "alpha", "beta", "pup"];
    var selected = TIERS[defaultFocus] ? defaultFocus : "alpha";

    var btnRow = el("div", { className: "sim-presets", role: "group", "aria-label": "Select Pack Hierarchy tier" });
    var tierButtons = {};
    ORDER.forEach(function (key) {
      var b = el("button", {
        type: "button",
        className: "sim-pill-btn",
        "data-tier-btn": key,
        textContent: TIERS[key].title
      });
      b.addEventListener("click", function () {
        selected = key;
        render();
      });
      tierButtons[key] = b;
      btnRow.appendChild(b);
    });

    var svgWrap = el("div", { className: "sim-svg-wrap" });
    var detailPanel = el("div", { className: "sim-inspector", "aria-live": "polite" });

    clearNode(stage);
    stage.appendChild(el("div", { className: "sim-controls-row" }, [btnRow]));
    stage.appendChild(svgWrap);
    stage.appendChild(detailPanel);

    function render(restoreFocusSelector) {
      var t = TIERS[selected];
      ORDER.forEach(function (key) {
        var active = key === selected;
        tierButtons[key].classList.toggle("is-active", active);
        tierButtons[key].setAttribute("aria-pressed", String(active));
      });

      clearNode(svgWrap);
      var svg = svgEl("svg", {
        class: "concept-svg sim-svg",
        viewBox: "0 0 820 220",
        role: "img",
        "aria-label": "Pack Hierarchy delegation diagram from Human CEO through Den Lead, Alpha, Beta, and Pup"
      });
      svg.appendChild(svgEl("rect", { class: "csvg-bg", x: 1, y: 1, width: 818, height: 218, rx: 14 }));

      // Human CEO anchor bar
      svg.appendChild(svgEl("rect", { class: "csvg-strip", x: 260, y: 16, width: 300, height: 34, rx: 8 }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-accent", x: 410, y: 38, "text-anchor": "middle", textContent: "HUMAN CEO · TIER-3 SOVEREIGNTY" }));
      svg.appendChild(svgEl("line", { class: "csvg-line-soft", x1: 410, y1: 50, x2: 410, y2: 72 }));

      var boxes = [
        { key: "den-lead", x: 30, title: "Den Lead", sub: "Level 4 · #den" },
        { key: "alpha", x: 226, title: "Alpha", sub: "Level 3 · Project VP" },
        { key: "beta", x: 422, title: "Beta", sub: "Level 2 · Worktree" },
        { key: "pup", x: 618, title: "Pup", sub: "Level 1 · $0 Local" }
      ];

      boxes.forEach(function (b, idx) {
        if (idx > 0) {
          svg.appendChild(svgEl("line", {
            class: "csvg-line-accent",
            x1: boxes[idx - 1].x + 172,
            y1: 118,
            x2: b.x,
            y2: 118
          }));
        }
        var isSel = b.key === selected;
        var g = svgEl("g", {
          class: "sim-svg-node" + (isSel ? " is-selected" : ""),
          tabindex: "0",
          role: "button",
          "aria-label": "Inspect " + b.title,
          "aria-pressed": String(isSel),
          "data-svg-tier": b.key
        });
        g.appendChild(svgEl("rect", {
          class: isSel ? "csvg-card-accent" : "csvg-card",
          x: b.x,
          y: 74,
          width: 172,
          height: 88,
          rx: 12
        }));
        g.appendChild(svgEl("text", {
          class: isSel ? "csvg-label-accent" : "csvg-label",
          x: b.x + 86,
          y: 110,
          "text-anchor": "middle",
          textContent: b.title
        }));
        g.appendChild(svgEl("text", {
          class: "csvg-muted",
          x: b.x + 86,
          y: 132,
          "text-anchor": "middle",
          textContent: b.sub
        }));
        g.addEventListener("click", function () {
          selected = b.key;
          render('[data-svg-tier="' + b.key + '"]');
        });
        g.addEventListener("keydown", function (ev) {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            selected = b.key;
            render('[data-svg-tier="' + b.key + '"]');
          }
        });
        svg.appendChild(g);
      });

      svg.appendChild(svgEl("text", {
        class: "csvg-mono",
        x: 410,
        y: 194,
        "text-anchor": "middle",
        textContent: "Selected: " + t.title + " — " + t.handoff
      }));
      svgWrap.appendChild(svg);

      if (restoreFocusSelector) {
        var focusTarget = svgWrap.querySelector(restoreFocusSelector);
        if (focusTarget && typeof focusTarget.focus === "function") {
          focusTarget.focus();
        }
      }

      clearNode(detailPanel);
      var headRow = el("div", { className: "sim-inspector-head" }, [
        el("div", null, [
          el("span", { className: "sim-stat-label", textContent: t.level }),
          el("h4", { className: "sim-inspector-title", textContent: t.title })
        ])
      ]);
      if (t.key !== defaultFocus) {
        headRow.appendChild(
          el("a", {
            className: "btn btn-secondary btn-sm",
            href: t.route,
            textContent: "Open " + t.title + " Guide \u2192"
          })
        );
      }

      var grid = el("div", { className: "sim-stats-grid" }, [
        makeStat("Authority", t.authority, ""),
        makeStat("Model & Budget", t.budget, ""),
        makeStat("Isolation Fence", t.fence, ""),
        makeStat("Handoff Flow", t.handoff, "")
      ]);
      detailPanel.appendChild(headRow);
      detailPanel.appendChild(grid);
    }

    render();
  }

  /* =========================================================================
   * 4. WHAT-IF FLEET RUNWAY SLIDER (Simulations)
   * ========================================================================= */
  function mountFleetRunway(stage) {
    var betas = 2;
    var localPct = 75;

    var betaId = "sim-runway-betas";
    var localId = "sim-runway-local";

    var betaLabel = el("label", { className: "sim-control-label", "for": betaId }, [
      "Active Betas: ",
      el("strong", { "data-runway-betas-val": "", textContent: "2" })
    ]);
    var betaSlider = el("input", {
      id: betaId,
      className: "sim-range",
      type: "range",
      min: "1",
      max: "5",
      step: "1",
      value: "2",
      "data-sim-slider": "runway-betas",
      "aria-label": "Active Betas"
    });

    var localLabel = el("label", { className: "sim-control-label", "for": localId }, [
      "$0 Local GPU Offload Share: ",
      el("strong", { "data-runway-local-val": "", textContent: "75%" })
    ]);
    var localSlider = el("input", {
      id: localId,
      className: "sim-range",
      type: "range",
      min: "0",
      max: "90",
      step: "5",
      value: "75",
      "data-sim-slider": "runway-local",
      "aria-label": "Local GPU offload share percentage"
    });

    var presets = [
      { label: "Pack Stride (2B · 75% Local)", b: 2, l: 75 },
      { label: "All-Cloud Burst (4B · 0% Local)", b: 4, l: 0 },
      { label: "Low-Spend Guard (1B · 85% Local)", b: 1, l: 85 }
    ];
    var presetBtns = presets.map(function (p) {
      var btn = el("button", {
        type: "button",
        className: "sim-pill-btn",
        textContent: p.label
      });
      btn.addEventListener("click", function () {
        betas = p.b;
        localPct = p.l;
        betaSlider.value = String(betas);
        localSlider.value = String(localPct);
        render();
      });
      return { btn: btn, b: p.b, l: p.l };
    });

    var svgWrap = el("div", { className: "sim-svg-wrap" });
    var statsRow = el("div", { className: "sim-stats-grid", "aria-live": "polite" });
    var banner = el("div", { className: "sim-callout", "aria-live": "polite" });

    clearNode(stage);
    stage.appendChild(
      el("div", { className: "sim-controls-row sim-controls-two" }, [
        el("div", { className: "sim-slider-group" }, [betaLabel, betaSlider]),
        el("div", { className: "sim-slider-group" }, [localLabel, localSlider])
      ])
    );
    stage.appendChild(
      el("div", { className: "sim-presets mb-sm", role: "group", "aria-label": "Fleet presets" }, presetBtns.map(function (x) { return x.btn; }))
    );
    stage.appendChild(svgWrap);
    stage.appendChild(statsRow);
    stage.appendChild(banner);

    function render() {
      var bSpan = betaLabel.querySelector("[data-runway-betas-val]");
      var lSpan = localLabel.querySelector("[data-runway-local-val]");
      if (bSpan) bSpan.textContent = String(betas) + (betas === 1 ? " Beta" : " Betas");
      if (lSpan) lSpan.textContent = String(localPct) + "%";

      presetBtns.forEach(function (x) {
        var active = x.b === betas && x.l === localPct;
        x.btn.classList.toggle("is-active", active);
        x.btn.setAttribute("aria-pressed", String(active));
      });

      // Deterministic runway model:
      // Daily frontier plan burn % scales with active Betas and non-local cloud share.
      var cloudShare = (100 - localPct) / 100;
      var dailyPlanPct = (2.6 + betas * 3.1) * (0.38 + cloudShare * 0.92);
      var runwayDays = Math.min(21.0, 100 / Math.max(1, dailyPlanPct));
      var weeklyPlanPct = Math.min(220, Math.round(dailyPlanPct * 7));
      var weeklyApiCash = Math.round(betas * cloudShare * 18.5 * 100) / 100;

      var tone = "is-safe";
      var verdict = "Safe Pace — Resets First";
      var advice = "Days to 100% comfortably exceed the 7-day weekly reset. Keep shipping inside Pack Stride.";
      if (runwayDays < 7.0) {
        tone = "is-danger";
        verdict = "Will Exhaust Early — Enable Failover";
        advice = "Current burn exhausts plan quota before day 7. Raise $0 local GPU offload, trim active Betas, or enable Low-Spend Mode.";
      } else if (runwayDays < 9.5) {
        tone = "is-warn";
        verdict = "Tight Margin — Watch Bursts";
        advice = "Runway clears the 7-day reset with modest buffer. Keep Pack Failover armed at 95% to prevent hard stops.";
      }

      clearNode(svgWrap);
      var svg = svgEl("svg", {
        class: "concept-svg sim-svg",
        viewBox: "0 0 820 190",
        role: "img",
        "aria-label": "What-if fleet runway comparison against the 7-day weekly quota reset"
      });
      svg.appendChild(svgEl("rect", { class: "csvg-bg", x: 1, y: 1, width: 818, height: 188, rx: 14 }));

      // Bar 1: Runway Days (scale 0..14 days)
      svg.appendChild(svgEl("text", { class: "csvg-kicker", x: 36, y: 34, textContent: "PROJECTED PLAN RUNWAY VS. 7-DAY RESET HORIZON" }));
      svg.appendChild(svgEl("rect", { class: "csvg-strip", x: 36, y: 48, width: 748, height: 32, rx: 8 }));
      var cappedDays = Math.min(14, runwayDays);
      var barW = Math.max(24, Math.round((cappedDays / 14) * 744));
      var barCls = tone === "is-safe" ? "csvg-fill-sage" : (tone === "is-warn" ? "csvg-fill-accent" : "csvg-fill-rose");
      svg.appendChild(svgEl("rect", { class: barCls, x: 38, y: 50, width: barW, height: 28, rx: 6 }));
      svg.appendChild(svgEl("text", {
        class: "csvg-bar-ink",
        x: Math.min(720, Math.max(98, 38 + barW / 2)),
        y: 69,
        "text-anchor": "middle",
        textContent: runwayDays.toFixed(1) + " days"
      }));

      // 7-day reset marker line
      var resetX = 36 + Math.round((7 / 14) * 748);
      svg.appendChild(svgEl("line", { class: "csvg-line-accent", x1: resetX, y1: 40, x2: resetX, y2: 96 }));
      svg.appendChild(svgEl("text", { class: "csvg-label-accent", x: resetX, y: 111, "text-anchor": "middle", textContent: "7.0d Weekly Reset" }));

      // Bar 2: Token Mix ($0 Local vs Cloud Spillover)
      svg.appendChild(svgEl("text", { class: "csvg-kicker", x: 36, y: 138, textContent: "WORKER TOKEN MIX ($0 LOCAL GPU VS. CLOUD SPILLOVER)" }));
      svg.appendChild(svgEl("rect", { class: "csvg-strip", x: 36, y: 148, width: 748, height: 24, rx: 6 }));
      var localW = Math.round((localPct / 100) * 744);
      if (localW > 0) {
        svg.appendChild(svgEl("rect", { class: "csvg-fill-sage", x: 38, y: 150, width: localW, height: 20, rx: 5 }));
      }
      if (744 - localW > 0) {
        svg.appendChild(svgEl("rect", { class: "csvg-fill-teal", x: 38 + localW, y: 150, width: 744 - localW, height: 20, rx: 5 }));
      }
      svg.appendChild(svgEl("text", {
        class: "csvg-bar-ink",
        x: 410,
        y: 164,
        "text-anchor": "middle",
        textContent: localPct + "% $0 Local Silicon · " + (100 - localPct) + "% Cloud Spillover"
      }));

      svgWrap.appendChild(svg);

      clearNode(statsRow);
      statsRow.appendChild(makeStat("Days to 100%", runwayDays.toFixed(1) + " days", tone));
      statsRow.appendChild(makeStat("7-Day Plan Share", "~" + weeklyPlanPct + "%", tone));
      statsRow.appendChild(makeStat("API Spillover Cash", "$" + weeklyApiCash.toFixed(2) + " / wk", ""));
      statsRow.appendChild(makeStat("Pace Verdict", verdict, tone));

      clearNode(banner);
      banner.className = "sim-callout " + tone;
      banner.appendChild(el("strong", { textContent: verdict + " — " }));
      banner.appendChild(document.createTextNode(advice));
    }

    betaSlider.addEventListener("input", function () {
      betas = Number(betaSlider.value);
      render();
    });
    localSlider.addEventListener("input", function () {
      localPct = Number(localSlider.value);
      render();
    });

    render();
  }

  /* =========================================================================
   * 5. BEAD DAG STATE FLOW (Tasks / Beads)
   * ========================================================================= */
  function mountBeadDag(stage) {
    var STATE_CYCLE = ["open", "in_progress", "blocked", "closed"];
    var nodes = [
      { id: "b1", code: "wp-demo.1", title: "API Spec", deps: [], state: "closed", x: 46, y: 78 },
      { id: "b2", code: "wp-demo.2", title: "Backend Retry API", deps: ["b1"], state: "in_progress", x: 244, y: 78 },
      { id: "b3", code: "wp-demo.3", title: "Checkout UI", deps: ["b2"], state: "open", x: 442, y: 36 },
      { id: "b4", code: "wp-demo.4", title: "Playwright E2E", deps: ["b2", "b3"], state: "open", x: 636, y: 78 }
    ];
    var lastEvent = "Click any Bead to cycle open \u2192 in_progress \u2192 blocked \u2192 closed and watch dependencies react.";

    var presets = [
      { label: "Fresh Sprint", states: ["closed", "in_progress", "open", "open"], msg: "API Spec closed, unblocking Backend Retry API; Checkout UI and Playwright E2E wait cleanly." },
      { label: "Mid-Sprint Blocker", states: ["closed", "blocked", "open", "open"], msg: "Backend Retry API hit STATUS: BLOCKED; downstream UI and E2E stay out of bd ready automatically." },
      { label: "All Green Rollup", states: ["closed", "closed", "closed", "closed"], msg: "All 4 child Beads closed — parent Initiative: Checkout Polish rolls up to closed automatically." }
    ];

    var presetRow = el("div", { className: "sim-presets", role: "group", "aria-label": "Bead DAG presets" });
    presets.forEach(function (p) {
      var btn = el("button", {
        type: "button",
        className: "sim-pill-btn",
        "data-dag-preset": p.label,
        textContent: p.label
      });
      btn.addEventListener("click", function () {
        nodes.forEach(function (n, i) { n.state = p.states[i]; });
        lastEvent = p.msg;
        render();
      });
      presetRow.appendChild(btn);
    });

    var nodeBtnRow = el("div", { className: "sim-presets", role: "group", "aria-label": "Cycle Bead states" });
    var svgWrap = el("div", { className: "sim-svg-wrap" });
    var statsRow = el("div", { className: "sim-stats-grid", "aria-live": "polite" });
    var banner = el("div", { className: "sim-callout", "aria-live": "polite" });

    clearNode(stage);
    stage.appendChild(el("div", { className: "sim-controls-row" }, [presetRow, nodeBtnRow]));
    stage.appendChild(svgWrap);
    stage.appendChild(statsRow);
    stage.appendChild(banner);

    function byId(id) {
      for (var i = 0; i < nodes.length; i++) {
        if (nodes[i].id === id) return nodes[i];
      }
      return null;
    }

    function depsSatisfied(node) {
      return node.deps.every(function (depId) {
        var d = byId(depId);
        return d && d.state === "closed";
      });
    }

    function cycleNode(node, restoreFocusSelector) {
      var idx = STATE_CYCLE.indexOf(node.state);
      node.state = STATE_CYCLE[(idx + 1) % STATE_CYCLE.length];
      lastEvent = node.code + " (" + node.title + ") moved to " + node.state + ".";
      render(restoreFocusSelector);
    }

    function render(restoreFocusSelector) {
      var closedCount = nodes.filter(function (n) { return n.state === "closed"; }).length;
      var blockedCount = nodes.filter(function (n) { return n.state === "blocked"; }).length;
      var readyNodes = nodes.filter(function (n) { return n.state === "open" && depsSatisfied(n); });
      var activeCount = nodes.filter(function (n) { return n.state === "in_progress"; }).length;

      var initStatus = "open";
      var initTone = "";
      if (closedCount === nodes.length) {
        initStatus = "closed";
        initTone = "is-safe";
      } else if (closedCount > 0 || activeCount > 0 || blockedCount > 0) {
        initStatus = "in_progress";
        initTone = blockedCount > 0 ? "is-warn" : "is-safe";
      }

      // Update cycle buttons
      clearNode(nodeBtnRow);
      nodes.forEach(function (n) {
        var b = el("button", {
          type: "button",
          className: "sim-pill-btn sim-state-btn is-state-" + n.state,
          "data-dag-node-btn": n.id,
          textContent: n.title + ": " + n.state
        });
        b.addEventListener("click", function () {
          cycleNode(n, '[data-dag-node-btn="' + n.id + '"]');
        });
        nodeBtnRow.appendChild(b);
      });

      // SVG DAG
      clearNode(svgWrap);
      var svg = svgEl("svg", {
        class: "concept-svg sim-svg",
        viewBox: "0 0 820 225",
        role: "img",
        "aria-label": "Interactive Bead dependency graph and Initiative rollup"
      });
      svg.appendChild(svgEl("rect", { class: "csvg-bg", x: 1, y: 1, width: 818, height: 223, rx: 14 }));

      // Edges
      var edges = [
        ["b1", "b2"],
        ["b2", "b3"],
        ["b2", "b4"],
        ["b3", "b4"]
      ];
      edges.forEach(function (pair) {
        var src = byId(pair[0]);
        var dst = byId(pair[1]);
        var sat = src.state === "closed";
        svg.appendChild(svgEl("line", {
          class: sat ? "csvg-line-sage" : "csvg-line-soft",
          x1: src.x + 150,
          y1: src.y + 34,
          x2: dst.x,
          y2: dst.y + 34
        }));
      });

      // Nodes
      nodes.forEach(function (n) {
        var waiting = n.state === "open" && !depsSatisfied(n);
        var cardCls = "csvg-card";
        if (n.state === "closed") cardCls = "csvg-card-sage";
        else if (n.state === "in_progress") cardCls = "csvg-card-teal";
        else if (n.state === "blocked") cardCls = "csvg-card-rose";
        else if (!waiting) cardCls = "csvg-card-accent";

        var g = svgEl("g", {
          class: "sim-svg-node",
          tabindex: "0",
          role: "button",
          "data-svg-bead": n.id,
          "aria-label": "Cycle state for " + n.title + ", currently " + n.state
        });
        g.appendChild(svgEl("rect", { class: cardCls, x: n.x, y: n.y, width: 150, height: 68, rx: 10 }));
        g.appendChild(svgEl("text", { class: "csvg-mono", x: n.x + 12, y: n.y + 20, textContent: n.code }));
        g.appendChild(svgEl("text", { class: "csvg-label", x: n.x + 12, y: n.y + 40, textContent: n.title }));
        g.appendChild(svgEl("text", {
          class: "csvg-muted",
          x: n.x + 12,
          y: n.y + 57,
          textContent: waiting ? "waiting on dep" : n.state
        }));
        g.addEventListener("click", function () {
          cycleNode(n, '[data-svg-bead="' + n.id + '"]');
        });
        g.addEventListener("keydown", function (ev) {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            cycleNode(n, '[data-svg-bead="' + n.id + '"]');
          }
        });
        svg.appendChild(g);
      });

      // Initiative Rollup Progress Bar at bottom
      svg.appendChild(svgEl("text", {
        class: "csvg-kicker",
        x: 34,
        y: 184,
        textContent: "INITIATIVE: CHECKOUT POLISH · STATUS: " + initStatus.toUpperCase() + " (" + closedCount + "/4 CLOSED)"
      }));
      svg.appendChild(svgEl("rect", { class: "csvg-strip", x: 34, y: 192, width: 752, height: 18, rx: 6 }));
      if (closedCount > 0) {
        svg.appendChild(svgEl("rect", {
          class: "csvg-fill-sage",
          x: 36,
          y: 194,
          width: Math.round((closedCount / nodes.length) * 748),
          height: 14,
          rx: 5
        }));
      }

      svgWrap.appendChild(svg);

      if (restoreFocusSelector) {
        var focusTarget = stage.querySelector(restoreFocusSelector);
        if (focusTarget && typeof focusTarget.focus === "function") {
          focusTarget.focus();
        }
      }

      clearNode(statsRow);
      statsRow.appendChild(makeStat("Initiative Rollup", initStatus, initTone));
      statsRow.appendChild(makeStat("bd ready Queue", readyNodes.length ? readyNodes.map(function (r) { return r.title; }).join(", ") : "None right now", "is-safe"));
      statsRow.appendChild(makeStat("Blocked Beads", String(blockedCount), blockedCount > 0 ? "is-danger" : "is-safe"));
      statsRow.appendChild(makeStat("Completion", Math.round((closedCount / nodes.length) * 100) + "%", initTone));

      clearNode(banner);
      banner.className = "sim-callout " + (blockedCount > 0 ? "is-warn" : "is-safe");
      banner.textContent = lastEvent;
    }

    render();
  }

  /* =========================================================================
   * 6. 3-TIER PERMISSION ROUTER (Permissions & Guardrails)
   * ========================================================================= */
  function mountPermissionRouter(stage) {
    var SCENARIOS = [
      {
        id: "read-test",
        label: "Read files & run pytest",
        cmd: "pytest -q tests/test_core.py",
        tier: 1,
        tierName: "Tier 1 · Auto-Allowed",
        approver: "Automatic (Zero Prompts)",
        enforcement: "200 Allowed · shell-inspect / hermetic preset",
        tone: "is-safe",
        why: "Safe read-only inspection and hermetic test commands run silently so developers never suffer click fatigue."
      },
      {
        id: "edit-worktree",
        label: "Edit code inside worktree",
        cmd: "edit_file src/retry.py (inside root_cwd)",
        tier: 2,
        tierName: "Tier 2 · Delegated Approval",
        approver: "Beta / Project Alpha / Den Lead",
        enforcement: "allow_once or allow_for_project (audited)",
        tone: "is-warn",
        why: "Edits strictly inside the project's write fence can be approved by a Beta, Project Alpha, or Den Lead without interrupting the Human CEO."
      },
      {
        id: "project-lint",
        label: "Run project linter / build",
        cmd: "deno task check (inside worktree)",
        tier: 2,
        tierName: "Tier 2 · Delegated Approval",
        approver: "Beta / Project Alpha (persisted for project)",
        enforcement: "allow_for_project persisted inside fence",
        tone: "is-warn",
        why: "Once approved for the project, routine build and lint tooling runs smoothly while still refusing out-of-fence paths."
      },
      {
        id: "read-secrets",
        label: "Read .env or ~/.ssh keys",
        cmd: "read_file .env / ~/.ssh/id_ed25519",
        tier: 3,
        tierName: "Tier 3 · Human CEO Hard Wall",
        approver: "Human CEO Only",
        enforcement: "HTTP 403 human_approval_required",
        tone: "is-danger",
        why: "Secrets, credentials, and private keys are mechanically blocked for every agent—including the Den Lead—at the harness boundary."
      },
      {
        id: "force-push",
        label: "Force-push main / prod deploy",
        cmd: "git push --force origin main",
        tier: 3,
        tierName: "Tier 3 · Human CEO Hard Wall",
        approver: "Human CEO Only",
        enforcement: "HTTP 403 human_approval_required",
        tone: "is-danger",
        why: "Destructive git operations, external deploys, and out-of-fence writes always require explicit human sign-off."
      },
      {
        id: "model-stack",
        label: "Switch Model Stack / billing",
        cmd: "PATCH /api/fleet/policy (spend tier change)",
        tier: 3,
        tierName: "Tier 3 · Human CEO Hard Wall",
        approver: "Human CEO Only",
        enforcement: "HTTP 403 human_approval_required",
        tone: "is-danger",
        why: "Alphas may submit a Stack Proposal Action Card with cost rationale, but only the Human CEO can approve spend or policy changes."
      }
    ];

    var activeId = SCENARIOS[0].id;
    var btnRow = el("div", { className: "sim-presets", role: "group", "aria-label": "Choose tool call scenario" });
    var scenarioBtns = {};

    SCENARIOS.forEach(function (sc) {
      var b = el("button", {
        type: "button",
        className: "sim-pill-btn",
        "data-perm-scenario": sc.id,
        textContent: sc.label
      });
      b.addEventListener("click", function () {
        activeId = sc.id;
        render();
      });
      scenarioBtns[sc.id] = b;
      btnRow.appendChild(b);
    });

    var svgWrap = el("div", { className: "sim-svg-wrap" });
    var statsRow = el("div", { className: "sim-stats-grid", "aria-live": "polite" });
    var banner = el("div", { className: "sim-callout", "aria-live": "polite" });

    clearNode(stage);
    stage.appendChild(el("div", { className: "sim-controls-row" }, [btnRow]));
    stage.appendChild(svgWrap);
    stage.appendChild(statsRow);
    stage.appendChild(banner);

    function render() {
      var sc = SCENARIOS[0];
      for (var i = 0; i < SCENARIOS.length; i++) {
        if (SCENARIOS[i].id === activeId) {
          sc = SCENARIOS[i];
          break;
        }
      }

      SCENARIOS.forEach(function (item) {
        var on = item.id === sc.id;
        scenarioBtns[item.id].classList.toggle("is-active", on);
        scenarioBtns[item.id].setAttribute("aria-pressed", String(on));
      });

      clearNode(svgWrap);
      var svg = svgEl("svg", {
        class: "concept-svg sim-svg",
        viewBox: "0 0 820 220",
        role: "img",
        "aria-label": "Three-tier permission router showing Tier 1 auto, Tier 2 delegated, and Tier 3 Human CEO wall"
      });
      svg.appendChild(svgEl("rect", { class: "csvg-bg", x: 1, y: 1, width: 818, height: 218, rx: 14 }));

      // Left: Incoming tool call
      svg.appendChild(svgEl("rect", { class: "csvg-card", x: 26, y: 66, width: 204, height: 88, rx: 12 }));
      svg.appendChild(svgEl("text", { class: "csvg-kicker", x: 42, y: 92, textContent: "AGENT TOOL CALL" }));
      svg.appendChild(svgEl("text", { class: "csvg-label", x: 42, y: 114, textContent: sc.label }));
      svg.appendChild(svgEl("text", { class: "csvg-mono", x: 42, y: 136, textContent: sc.cmd.slice(0, 26) }));

      // Center: Fail-closed classifier
      svg.appendChild(svgEl("line", { class: "csvg-line-accent", x1: 230, y1: 110, x2: 274, y2: 110 }));
      svg.appendChild(svgEl("rect", { class: "csvg-card-teal", x: 274, y: 66, width: 176, height: 88, rx: 12 }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-teal", x: 362, y: 94, "text-anchor": "middle", textContent: "TRUST FENCE" }));
      svg.appendChild(svgEl("text", { class: "csvg-label", x: 362, y: 116, "text-anchor": "middle", textContent: "Fail-Closed Gate" }));
      svg.appendChild(svgEl("text", { class: "csvg-muted", x: 362, y: 136, "text-anchor": "middle", textContent: "Path + command check" }));

      // Right: 3 Tier gates
      var tiers = [
        { t: 1, y: 20, cls: "csvg-card-sage", tag: "TIER 1 · AUTO-ALLOW", sub: "Safe reads & hermetic tests" },
        { t: 2, y: 84, cls: "csvg-card-accent", tag: "TIER 2 · DELEGATED", sub: "Beta / Alpha / Den Lead in fence" },
        { t: 3, y: 148, cls: "csvg-card-rose", tag: "TIER 3 · HUMAN CEO ONLY", sub: "Hard wall · HTTP 403 for agents" }
      ];

      tiers.forEach(function (g) {
        var active = sc.tier === g.t;
        svg.appendChild(svgEl("line", {
          class: active ? "csvg-line-accent" : "csvg-line-soft",
          x1: 450,
          y1: 110,
          x2: 518,
          y2: g.y + 26
        }));
        svg.appendChild(svgEl("rect", {
          class: active ? g.cls : "csvg-card",
          x: 518,
          y: g.y,
          width: 276,
          height: 52,
          rx: 10
        }));
        svg.appendChild(svgEl("text", {
          class: active ? "csvg-label" : "csvg-muted",
          x: 534,
          y: g.y + 22,
          textContent: g.tag
        }));
        svg.appendChild(svgEl("text", {
          class: "csvg-muted",
          x: 534,
          y: g.y + 40,
          textContent: g.sub
        }));
      });

      svgWrap.appendChild(svg);

      clearNode(statsRow);
      statsRow.appendChild(makeStat("Assigned Ring", sc.tierName, sc.tone));
      statsRow.appendChild(makeStat("Approving Authority", sc.approver, sc.tone));
      statsRow.appendChild(makeStat("Enforcement", sc.enforcement, sc.tone));

      clearNode(banner);
      banner.className = "sim-callout " + sc.tone;
      banner.appendChild(el("strong", { textContent: sc.cmd + " — " }));
      banner.appendChild(document.createTextNode(sc.why));
    }

    render();
  }

  /* =========================================================================
   * BOOTSTRAP
   * ========================================================================= */
  function initConceptSimulators() {
    var mounts = document.querySelectorAll("[data-concept-sim]");
    if (!mounts.length) return;

    mounts.forEach(function (mount) {
      var kind = mount.getAttribute("data-concept-sim");
      var focus = mount.getAttribute("data-sim-focus") || "";
      var stage = mount.querySelector("[data-sim-stage]");
      if (!stage) return;

      if (kind === "kv-thrash") {
        mountKvThrash(stage);
      } else if (kind === "pulse-window") {
        mountPulseWindow(stage);
      } else if (kind === "pack-hierarchy") {
        mountPackHierarchy(stage, focus);
      } else if (kind === "fleet-runway") {
        mountFleetRunway(stage);
      } else if (kind === "bead-dag") {
        mountBeadDag(stage);
      } else if (kind === "permission-router") {
        mountPermissionRouter(stage);
      }
      mount.setAttribute("data-sim-ready", "true");
    });
  }

  document.addEventListener("DOMContentLoaded", initConceptSimulators);
})();
