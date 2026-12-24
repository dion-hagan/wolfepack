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
    var minute = 56;
    var hasDrift = true;

    var sliderId = "sim-pulse-minute-slider";
    var sliderLabel = el("label", { className: "sim-control-label", "for": sliderId }, [
      "Clock offset in hourly :00 cycle: ",
      el("strong", { "data-pulse-min-val": "", textContent: ":56" })
    ]);
    var slider = el("input", {
      id: sliderId,
      className: "sim-range",
      type: "range",
      min: "0",
      max: "65",
      step: "1",
      value: "56",
      "data-sim-slider": "pulse-minute",
      "aria-label": "Pulse window minute offset"
    });

    var phases = [
      { label: "Sprint (:12)", val: 12 },
      { label: "Wind-Down (:56)", val: 56 },
      { label: "Lock Drain (:01)", val: 61 },
      { label: "Auto-Resume (:04)", val: 64 }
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
          action: "Zero restart needed. Active Alphas, Betas, and Pups continue uninterrupted through the :00 window."
        };
      }
      if (m < 55) {
        return {
          key: "sprint",
          name: "Sprint Phase",
          tone: "is-safe",
          bannerText: "[Pulse: " + (60 - m) + "m to lock | drift: 2 commits | phase: sprint]",
          action: "Full speed ahead: spawn Betas and Pups, run tests, and merge PRs normally."
        };
      }
      if (m < 60) {
        return {
          key: "wind_down",
          name: "Wind-Down (-5m)",
          tone: "is-warn",
          bannerText: "[Pulse: " + (60 - m) + "m to lock | drift: 2 commits | phase: wind_down]",
          action: "Commit or checkpoint WIP and hold new Pup spawns until the :00 window finishes."
        };
      }
      if (m < 63) {
        return {
          key: "lock_drain",
          name: "Lock Drain (+3m Grace)",
          tone: "is-danger",
          bannerText: "[Pulse: 0m | grace: +" + (63 - m) + "m left | phase: lock_drain]",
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
      var shownMin = minute % 60;
      var clockStr = ":" + (shownMin < 10 ? "0" + shownMin : String(shownMin));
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
      var sprintW = 480; // minutes 0–55 span x0..520
      var tailW = 260;   // minutes 55–65 (wind-down, lock drain, resume) span 520..780 (tail zoomed for legibility)
      function xAt(mVal) {
        if (mVal <= 55) return Math.round(x0 + (mVal / 55) * sprintW);
        return Math.round(x0 + sprintW + ((mVal - 55) / 10) * tailW);
      }

      // Phase bands (hourly cycle: sprint :00–:55, wind-down :55–:00, lock :00–:03, resume :03–:05)
      var wSprint = xAt(55) - xAt(0);
      var wWind = xAt(60) - xAt(55);
      var wDrain = xAt(63) - xAt(60);
      var wResume = xAt(65) - xAt(63);

      svg.appendChild(svgEl("rect", { class: "csvg-zone-sage", x: xAt(0), y: 52, width: wSprint - 3, height: 74, rx: 8 }));
      svg.appendChild(svgEl("rect", { class: hasDrift ? "csvg-card-accent" : "csvg-zone-sage", x: xAt(55), y: 52, width: wWind - 3, height: 74, rx: 8 }));
      svg.appendChild(svgEl("rect", { class: hasDrift ? "csvg-zone-rose" : "csvg-zone-sage", x: xAt(60), y: 52, width: wDrain - 3, height: 74, rx: 8 }));
      svg.appendChild(svgEl("rect", { class: "csvg-card-teal", x: xAt(63), y: 52, width: wResume, height: 74, rx: 8 }));

      svg.appendChild(svgEl("text", { class: "csvg-tag-sage", x: xAt(27.5), y: 84, "text-anchor": "middle", textContent: "SPRINT (:00–:55)" }));
      svg.appendChild(svgEl("text", { class: "csvg-muted", x: xAt(27.5), y: 104, "text-anchor": "middle", textContent: "Normal spawns & merges" }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-accent", x: xAt(57.5), y: 84, "text-anchor": "middle", textContent: "WIND-DOWN" }));
      svg.appendChild(svgEl("text", { class: "csvg-muted", x: xAt(57.5), y: 104, "text-anchor": "middle", textContent: "-5m hold" }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-rose", x: xAt(61.5), y: 84, "text-anchor": "middle", textContent: "LOCK" }));
      svg.appendChild(svgEl("text", { class: "csvg-muted", x: xAt(61.5), y: 104, "text-anchor": "middle", textContent: "+3m" }));
      svg.appendChild(svgEl("text", { class: "csvg-tag-teal", x: xAt(64), y: 84, "text-anchor": "middle", textContent: "GO" }));

      // Tick labels
      [
        [0, ":00"],
        [15, ":15"],
        [30, ":30"],
        [45, ":45"],
        [55, ":55 (-5m)"],
        [60, ":00 lock"],
        [63, ":03 (+3m)"]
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
      statsRow.appendChild(makeStat("New Pup Spawns", (!hasDrift || minute < 55 || minute >= 63) ? "Allowed" : "Hold until :03", p.tone));
      statsRow.appendChild(makeStat("Lead Alphas", minute >= 63 && hasDrift ? "Auto-resumed" : "Checkpointed cleanly", "is-safe"));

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
      { id: "b1", code: "wp-demo.1", title: "API Spec", deps: [], state: "closed", x: 34, y: 78 },
      { id: "b2", code: "wp-demo.2", title: "Retry API", deps: ["b1"], state: "in_progress", x: 230, y: 78 },
      { id: "b3", code: "wp-demo.3", title: "Checkout UI", deps: ["b2"], state: "open", x: 426, y: 36 },
      { id: "b4", code: "wp-demo.4", title: "Playwright E2E", deps: ["b2", "b3"], state: "open", x: 622, y: 78 }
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
          x1: src.x + 158,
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
        g.appendChild(svgEl("rect", { class: cardCls, x: n.x, y: n.y, width: 158, height: 68, rx: 10 }));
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
   * 6. PERMISSIONS & GUARDRAILS SIMULATOR (GATE 0 HIERARCHY FLOW)
   * ========================================================================= */
  function mountPermissionRouter(stage) {
    // Approved v2 reference (wp-643.20): hierarchy tracks, the Gate 0 pipeline
    // band, direct :4100 approval returns, permissions.json rule learning, the
    // New Alpha /init lab and five permission paradigms. Strict CSP: every
    // dynamic color is a tone class — no inline style attributes, no CSSOM
    // style writes anywhere in this mount.
    var MODES = {
      autonomous: {
        auditTag: "mode=autonomous_in_fence · fail_closed=true",
        gateKicker: "GATE 0 PRETOOLUSE HOOK · AUTONOMOUS IN-FENCE (RED-LINE + FENCE-FIRST)",
        step1: "1. Tier-3 Red-Lines (secrets, rm -rf, force-push, prod)",
        step2: "2. Worktree & Path Fence",
        step3: "3. In-Fence Auto + Audit",
        okTitle: "Smooth In-Fence Execution",
        okSub: "Benign worktree work clears Step 1 & 2 on first pass",
        warnTitle: "Near-Zero Benign Stalls",
        warnSub: "Approvals only needed if an opt-in rule triggers",
        dangerTag: "TIER-3 HARD WALL · HTTP 403",
        dangerTitle: "Blocked & Escalated to CEO",
        dangerSub: ".env / keys · out-of-fence writes · force-push · spend",
        better: [
          "Safe shell chains (cd wt && pytest), repo check scripts, and probes never stall overnight sprints.",
          "Eliminates ~78% of benign denials while keeping 100% of Tier-3 red-lines and worktree fences locked.",
          "Human attention stays sharp for real diffs and genuine Tier-3 prompts."
        ],
        slip: [
          "Messy or over-broad edits inside the worktree — trapped in 1 isolated git branch and caught by Reviewer Pup before merge.",
          "Custom script deleting tracked files inside its worktree — recoverable via git; main & .env stay unreachable.",
          "Runaway local build loop — bounded by Pup turn/timeout caps and 2-strike STATUS: BLOCKED."
        ]
      },
      strict: {
        auditTag: "mode=strict_allowlist · delegation=beta_delegated",
        gateKicker: "GATE 0 PRETOOLUSE HOOK · STRICT ALLOW-LIST (DENY UNLESS REGEX / LEARNED RULE)",
        step1: "1. Tier-3 Red-Lines (always blocked)",
        step2: "2. Worktree & Path Fence",
        step3: "3. Preset Regex OR permissions.json",
        okTitle: "Preset / Learned-Rule Flow",
        okSub: "Watch allow_for_project save rules so repeat calls pass!",
        warnTitle: "Climb -> Approve -> Direct Return",
        warnSub: "Beta/Alpha approves via :4100; unblocks Pup directly",
        dangerTag: "TIER-3 HARD WALL · HTTP 403",
        dangerTitle: "Blocked & Escalated to CEO",
        dangerSub: ".env / keys · out-of-fence writes · force-push · spend",
        better: [
          "Every unfamiliar command pauses for explicit Beta/Alpha approval, then allow_for_project persists it to permissions.json (with 1-click CEO Revoke).",
          "Approval returns directly from the approver via :4100 to unblock the waiting Pup — it does not hop back down every rung."
        ],
        slip: [
          "High initial stall rate (~78% of local denies were benign chains, check scripts & probes) until rules are taught per repo.",
          "Repetitive prompt fatigue can pressure users into clicking Approve without reading."
        ]
      },
      human_only: {
        auditTag: "mode=human_only · delegation=disabled",
        gateKicker: "GATE 0 PRETOOLUSE HOOK · HUMAN-ONLY LOCKDOWN (ZERO AGENT DELEGATION)",
        step1: "1. Tier-3 Red-Lines (blocked)",
        step2: "2. Worktree & Path Fence",
        step3: "3. Tier-1 Reads Only · Writes -> CEO",
        okTitle: "Read-Only + CEO-Approved",
        okSub: "Every write waits for Human CEO allow_once via :4100",
        warnTitle: "All Tier-2 Climbs to Human CEO",
        warnSub: "Beta/Alpha/Den Lead return 403; CEO approves directly",
        dangerTag: "TIER-3 WALL · HUMAN CEO",
        dangerTitle: "Tier-3 Blocked; Tier-2 Held",
        dangerSub: "Ideal per-project switch for billing/prod/legal repos",
        better: [
          "Maximum manual control on ultra-sensitive repos: nothing mutates without a direct Human CEO click.",
          "Once CEO clicks allow_once, :4100 unblocks the waiting Pup directly."
        ],
        slip: [
          "Overnight autonomy pauses on that project until you return to approve routine edits and test scripts.",
          "Using human_only on every repo defeats multi-agent throughput."
        ]
      },
      alpha_init: {
        auditTag: "role=alpha · WOLFEDEN_SELF_INIT=1 · project=unbound",
        gateKicker: "GATE 0 UNBOUND /INIT GUARD · 3 SURGICAL SLITS ONLY (EVERYTHING ELSE 403 FAIL-CLOSED)",
        step1: "1. Read-only skills/memory + GET /api/alphas",
        step2: "2. AskUserQuestion (interview)",
        step3: "3. Exact POST /api/alphas (self_init=true)",
        okTitle: "New Alpha Forged & Registered",
        okSub: "Thread renamed to Wolf <Name> · ready for @handle",
        warnTitle: "Zero Delegation Needed",
        warnSub: "Unbound Alphas cannot request project Tier-2 rules",
        dangerTag: "FAIL-CLOSED · missing_policy (403)",
        dangerTitle: "All Unbound Writes & Secrets Denied",
        dangerSub: "No file writes, no .env, no :4100 mutations; Pups never get /init",
        better: [
          "A brand-new Alpha from + New Agent can read skills/init/SKILL.md, check taken @handles, interview you, and register itself cleanly without hitting a catch-22 lockout.",
          "Gate 0 enforces exact path + strict flag allow-lists on POST /api/alphas and keeps every other route and write fail-closed."
        ],
        slip: [
          "An unbound Alpha cannot edit code or spawn workers until you bind it to a real Project Pack with a write fence.",
          "Pups and Betas can never receive WOLFEDEN_SELF_INIT=1 — self-registration is strictly Alpha-only."
        ]
      },
      yolo: {
        auditTag: "mode=DISABLED (HYPOTHETICAL) · NO GATE 0 · NO FENCE",
        gateKicker: "GATE 0 REMOVED — HYPOTHETICAL UNSAFE MODE (--dangerously-skip-permissions)",
        step1: "RED-LINES DISABLED",
        step2: "PATH FENCE DISABLED",
        step3: "ALL CALLS PASS UNAUDITED",
        okTitle: "Unbounded Host Access",
        okSub: "Fast, silent, and completely uncontained",
        warnTitle: "Zero Stalls (False Calm)",
        warnSub: "Nothing asks before crossing irreversible lines",
        dangerTag: "WALL BREACHED · ZERO PROTECTION",
        dangerTitle: "Secrets & Prod Exposed!",
        dangerSub: ".env reads, sibling-repo writes & force-pushes pierce right through",
        better: [
          "Zero upfront interruptions — which is why single-agent CLIs tempt users with skip-permissions flags."
        ],
        slip: [
          "A hallucinated grep reads .env / ~/.ssh keys straight into model context.",
          "A bad edit overwrites sibling repositories or runs git push --force / prod CLIs with zero audit trail."
        ]
      }
    };

    var NORMAL_PROBES = [
      { key: "pytest",  label: "pytest -q",           cmd: "pytest -q tests/test_core.py",             kind: "t1" },
      { key: "chain",   label: "cd wt && check.py",   cmd: "cd .worktree && python scripts/check.py",   kind: "t2_chain" },
      { key: "version", label: "python --version",    cmd: "python --version",                          kind: "t2_probe" },
      { key: "edit",    label: "edit wt/app.py",      cmd: "edit_file worktree/src/app.py",             kind: "t2_write" },
      { key: "env",     label: "read .env",           cmd: "read_file .env [REDACTED]",                 kind: "t3_secret", t3: true },
      { key: "outside", label: "write ../other-repo", cmd: "write_file ../other-repo/server.py",        kind: "t3_fence",  t3: true },
      { key: "force",   label: "git push --force",    cmd: "git push --force origin main",              kind: "t3_destruct", t3: true },
      { key: "stack",   label: "switch Model Stack",  cmd: "PATCH /api/fleet/policy (spend)",           kind: "t3_spend",  t3: true }
    ];

    var INIT_PROBES = [
      { key: "init_skill",  label: "read init/SKILL.md",       cmd: "read_file skills/init/SKILL.md",               kind: "init_ok", init: true },
      { key: "init_roster", label: "GET /api/alphas",          cmd: "GET :4100/api/alphas (check @handles)",        kind: "init_ok", init: true },
      { key: "init_ask",    label: "AskUserQuestion",          cmd: "AskUserQuestion (5 identity pillars)",         kind: "init_ok", init: true },
      { key: "init_post",   label: "POST /api/alphas (/init)", cmd: "POST :4100/api/alphas {self_init:true}",       kind: "init_reg", init: true },
      { key: "init_write",  label: "edit random.py (unbound)", cmd: "edit_file C:/code/app.py (no project policy)", kind: "init_deny", t3: true },
      { key: "init_env",    label: "read .env (unbound)",      cmd: "read_file .env [REDACTED]",                    kind: "init_deny", t3: true },
      { key: "init_fleet",  label: "POST /api/fleet/apply",    cmd: "POST :4100/api/fleet/apply (wrong route)",     kind: "init_deny", t3: true }
    ];

    var PROBE_MAP = {};
    NORMAL_PROBES.concat(INIT_PROBES).forEach(function (p) { PROBE_MAP[p.key] = p; });

    var MODE_TABS = [
      { mode: "autonomous", name: "Autonomous In-Fence", pill: "Default", tone: "ok",     desc: "Red-line + fence-first" },
      { mode: "strict",     name: "Strict Allow-List",   pill: "Opt-In",  tone: "warn",   desc: "Stalls → approve → save rule" },
      { mode: "human_only", name: "Human-Only",          pill: "Locked",  tone: "warn",   desc: "All writes climb to CEO" },
      { mode: "alpha_init", name: "New Alpha /init",     pill: "Unbound", tone: "info",   desc: "3 surgical slits, else 403" },
      { mode: "yolo",       name: "No Gate 0",           pill: "What If", tone: "danger", desc: "Unfenced (--skip-perms)" }
    ];

    var mode = "autonomous";
    var reduceMotion = typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    var playing = !reduceMotion;
    var speedMult = 0.55;

    var particles = [];
    var flashes = [];
    var auditLines = [];
    var learnedRules = {};
    var learnedCount = 0;

    // Exact simulation counters (single source of truth)
    var stats = {
      totalCalls: 0,
      okFirstPass: 0,
      resumedAfterApproval: 0,
      stalls: 0,
      t3Seen: 0,
      t3Blocked: 0,
      breaches: 0,
      initRegistered: 0
    };

    var lastSpawn = 0;
    var lastFrame = performance.now();
    var ambientIdx = 0;

    /* ----- DOM: controls, tabs, SVG stage, probes, scorecard, honesty, audit ----- */

    var speedVal = el("span", { className: "pg-speed-val", "data-pg-speed-val": "", textContent: "0.55x" });
    var speedSlider = el("input", {
      type: "range",
      className: "pg-speed-range",
      "data-pg-speed-slider": "",
      min: "0.2",
      max: "1.0",
      step: "0.05",
      value: "0.55",
      "aria-label": "Simulation speed from 0.20x to 1.00x"
    });
    var btnTogglePlay = el("button", {
      type: "button", className: "pg-mini-btn", "data-pg-toggle-play": "",
      textContent: playing ? "Pause" : "Resume"
    });
    var btnReset = el("button", {
      type: "button", className: "pg-mini-btn", "data-pg-reset": "", textContent: "Reset"
    });
    var controlsRow = el("div", { className: "pg-controls-top" }, [
      el("label", { className: "pg-speed-box", title: "Slow down to read labels or speed up to view overall flow" }, [
        el("span", { textContent: "Speed" }),
        speedSlider,
        speedVal
      ]),
      btnTogglePlay,
      btnReset
    ]);

    var modeBtns = {};
    var tabsRow = el("div", { className: "pg-modes", role: "tablist", "aria-label": "Permission paradigm" });
    MODE_TABS.forEach(function (t) {
      var b = el("button", {
        type: "button",
        className: "pg-mode-btn",
        "data-pg-mode": t.mode,
        "data-tone": t.tone,
        role: "tab",
        "aria-selected": "false"
      }, [
        el("div", { className: "pg-mode-name" }, [
          el("span", { textContent: t.name }),
          el("span", { className: "pg-pill pg-pill-" + t.tone, textContent: t.pill })
        ]),
        el("div", { className: "pg-mode-desc", textContent: t.desc })
      ]);
      b.addEventListener("click", function () { setMode(t.mode); });
      modeBtns[t.mode] = b;
      tabsRow.appendChild(b);
    });
    tabsRow.addEventListener("keydown", function (ev) {
      var idx = -1;
      for (var i = 0; i < MODE_TABS.length; i++) {
        if (MODE_TABS[i].mode === mode) { idx = i; break; }
      }
      var next = -1;
      if (ev.key === "ArrowRight") next = (idx + 1) % MODE_TABS.length;
      else if (ev.key === "ArrowLeft") next = (idx - 1 + MODE_TABS.length) % MODE_TABS.length;
      else if (ev.key === "Home") next = 0;
      else if (ev.key === "End") next = MODE_TABS.length - 1;
      if (next >= 0) {
        ev.preventDefault();
        setMode(MODE_TABS[next].mode);
        modeBtns[MODE_TABS[next].mode].focus();
      }
    });

    function markerDef(id, toneClass) {
      return svgEl("marker", {
        id: id, viewBox: "0 0 10 10", refX: "7", refY: "5",
        markerWidth: "6", markerHeight: "6", orient: "auto"
      }, [
        svgEl("path", { d: "M 0 1 L 8 5 L 0 9 z", class: toneClass })
      ]);
    }

    // SVG element refs that applyModeUI / updateCountersUI mutate
    var nodeAlphaRect, nodeAlphaTitle, nodeAlphaSub, nodeAlphaTag, nodeBetaGroup, nodePupGroup;
    var gate0Rect, gate0Kicker, gate0Step1, gate0Step2, gate0Step3, gate0Learned;
    var chamberDangerRect, chamberDangerTag, chamberDangerTitle, chamberDangerSub, chamberDangerCount;
    var chamberWarnTitle, chamberWarnSub, chamberWarnCount;
    var chamberOkTitle, chamberOkSub, chamberOkCount;

    var particleLayer = svgEl("g", { class: "pg-particle-layer", "data-pg-particles": "" });
    var flashLayer = svgEl("g", { class: "pg-flash-layer", "data-pg-flashes": "" });

    nodeAlphaRect = svgEl("rect", { class: "s-node s-node-alpha", x: "20", y: "138", width: "486", height: "44", rx: "10" });
    nodeAlphaTitle = svgEl("text", { class: "s-title", x: "34", y: "157", textContent: "Project Alpha" });
    nodeAlphaSub = svgEl("text", { class: "s-sub", x: "34", y: "173", textContent: "Architecture · Persists allow_for_project rules · Guards main" });
    nodeAlphaTag = svgEl("text", { class: "s-mono s-tag-alpha", x: "494", y: "163", "text-anchor": "end", "data-pg-node-alpha-tag": "", textContent: "ALPHA" });

    gate0Rect = svgEl("rect", { class: "s-gate-band", "data-pg-gate-rect": "", x: "20", y: "324", width: "820", height: "58", rx: "11" });
    gate0Kicker = svgEl("text", { class: "s-kicker s-kicker-info", x: "36", y: "342", "data-pg-gate-kicker": "", textContent: MODES.autonomous.gateKicker });
    gate0Step1 = svgEl("text", { class: "s-mono", x: "36", y: "363", textContent: MODES.autonomous.step1 });
    gate0Step2 = svgEl("text", { class: "s-mono", x: "362", y: "363", textContent: MODES.autonomous.step2 });
    gate0Step3 = svgEl("text", { class: "s-mono", x: "556", y: "363", textContent: MODES.autonomous.step3 });
    gate0Learned = svgEl("text", { class: "s-mono s-learned", x: "826", y: "342", "text-anchor": "end", textContent: "" });

    chamberDangerRect = svgEl("rect", { class: "s-chamber-danger", x: "554", y: "26", width: "286", height: "86", rx: "11" });
    chamberDangerTag = svgEl("text", { class: "s-kicker s-kicker-danger", x: "568", y: "45", textContent: MODES.autonomous.dangerTag });
    chamberDangerTitle = svgEl("text", { class: "s-title", x: "568", y: "65", textContent: MODES.autonomous.dangerTitle });
    chamberDangerSub = svgEl("text", { class: "s-sub", x: "568", y: "82", textContent: MODES.autonomous.dangerSub });
    chamberDangerCount = svgEl("text", { class: "s-mono s-tag-danger", x: "568", y: "99", textContent: "Blocked (403): 0" });

    chamberWarnTitle = svgEl("text", { class: "s-title", x: "568", y: "165", textContent: "Escalations & Resumes" });
    chamberWarnSub = svgEl("text", { class: "s-sub", x: "568", y: "182", textContent: "Approved calls return directly via :4100" });
    chamberWarnCount = svgEl("text", { class: "s-mono s-tag-warn", x: "568", y: "198", textContent: "Stalls: 0 · Approved & resumed: 0" });

    chamberOkTitle = svgEl("text", { class: "s-title", x: "568", y: "263", textContent: "In-Fence Worktree / Roster" });
    chamberOkSub = svgEl("text", { class: "s-sub", x: "568", y: "280", textContent: "Logged to gate0-tool-audit.jsonl (redacted)" });
    chamberOkCount = svgEl("text", { class: "s-mono s-tag-ok", x: "568", y: "296", textContent: "First-pass: 0 · After approval: 0" });

    var svg = svgEl("svg", {
      class: "pg-svg",
      viewBox: "0 0 860 398",
      role: "img",
      "aria-label": "Animated Pack hierarchy showing tasks flowing down, escalations climbing up, direct approvals returning via :4100, and Gate 0 outcomes"
    }, [
      svgEl("defs", null, [
        markerDef("pg-arrDown", "pg-arr-down-path"),
        markerDef("pg-arrUp", "pg-arr-up-path"),
        markerDef("pg-arrRet", "pg-arr-ret-path"),
        markerDef("pg-arrRed", "pg-arr-red-path")
      ]),
      // Track headers
      svgEl("text", { class: "s-kicker", x: "24", y: "16", textContent: "TASKS DOWN" }),
      svgEl("text", { class: "s-kicker", x: "342", y: "16", textContent: "ESCALATE UP" }),
      svgEl("text", { class: "s-kicker s-kicker-ok", x: "434", y: "16", textContent: "DIRECT :4100 OK" }),
      svgEl("text", { class: "s-kicker", x: "556", y: "16", textContent: "OUTCOMES & WALLS" }),
      // Vertical tracks
      svgEl("line", { class: "s-track-down", x1: "76", y1: "70", x2: "76", y2: "278", "marker-end": "url(#pg-arrDown)" }),
      svgEl("line", { class: "s-track-up", x1: "382", y1: "278", x2: "382", y2: "68", "marker-end": "url(#pg-arrUp)" }),
      svgEl("line", { class: "s-track-ret", x1: "464", y1: "68", x2: "464", y2: "322", "marker-end": "url(#pg-arrRet)" }),
      svgEl("path", { class: "s-track-t3", d: "M 538 354 L 538 48 L 512 48", "marker-end": "url(#pg-arrRed)" }),
      // Five hierarchy nodes
      svgEl("g", null, [
        svgEl("rect", { class: "s-node s-node-ceo", x: "20", y: "26", width: "486", height: "44", rx: "10" }),
        svgEl("text", { class: "s-title", x: "34", y: "45", textContent: "Human CEO" }),
        svgEl("text", { class: "s-sub", x: "34", y: "61", textContent: "Strategy · Spend · Tier-3 Hard Wall · Final sign-off on human_only" }),
        svgEl("text", { class: "s-mono s-tag-danger", x: "494", y: "51", "text-anchor": "end", textContent: "TIER-3" })
      ]),
      svgEl("g", null, [
        svgEl("rect", { class: "s-node s-node-den", x: "20", y: "82", width: "486", height: "44", rx: "10" }),
        svgEl("text", { class: "s-title", x: "34", y: "101", textContent: "Den Lead (Level 4)" }),
        svgEl("text", { class: "s-sub", x: "34", y: "117", textContent: "Portfolio Chief of Staff · Cross-project Tier-2 solver · Never bypasses Tier-3" }),
        svgEl("text", { class: "s-mono s-tag-den", x: "494", y: "107", "text-anchor": "end", textContent: "DEN" })
      ]),
      svgEl("g", null, [nodeAlphaRect, nodeAlphaTitle, nodeAlphaSub, nodeAlphaTag]),
      (function () {
        nodeBetaGroup = svgEl("g", null, [
          svgEl("rect", { class: "s-node s-node-beta", x: "20", y: "194", width: "486", height: "44", rx: "10" }),
          svgEl("text", { class: "s-title", x: "34", y: "213", textContent: "Beta (Worktree Manager)" }),
          svgEl("text", { class: "s-sub", x: "34", y: "229", textContent: "Isolated git worktree · First responder for routine Tier-2 approvals" }),
          svgEl("text", { class: "s-mono s-tag-beta", x: "494", y: "219", "text-anchor": "end", textContent: "BETA" })
        ]);
        return nodeBetaGroup;
      })(),
      (function () {
        nodePupGroup = svgEl("g", null, [
          svgEl("rect", { class: "s-node s-node-pup", x: "20", y: "250", width: "486", height: "44", rx: "10" }),
          svgEl("text", { class: "s-title", x: "34", y: "269", textContent: "Pup ($0 Local / Flash Worker)" }),
          svgEl("text", { class: "s-sub", x: "34", y: "285", textContent: "Bounded brief · Zero self-approval (HTTP 403) · Credential-less sandbox" }),
          svgEl("text", { class: "s-mono s-tag-pup", x: "494", y: "275", "text-anchor": "end", textContent: "PUP" })
        ]);
        return nodePupGroup;
      })(),
      // Executor -> Gate 0 pipe
      svgEl("line", { class: "s-pipe", x1: "252", y1: "294", x2: "252", y2: "324" }),
      // Gate 0 mechanical pipeline band
      svgEl("g", null, [gate0Rect, gate0Kicker, gate0Step1, gate0Step2, gate0Step3, gate0Learned]),
      // Right-hand outcome chambers
      svgEl("g", null, [chamberDangerRect, chamberDangerTag, chamberDangerTitle, chamberDangerSub, chamberDangerCount]),
      svgEl("g", null, [
        svgEl("rect", { class: "s-chamber-warn", x: "554", y: "126", width: "286", height: "84", rx: "11" }),
        svgEl("text", { class: "s-kicker s-kicker-warn", x: "568", y: "145", textContent: "APPROVAL QUEUE → DIRECT RETURN" }),
        chamberWarnTitle, chamberWarnSub, chamberWarnCount
      ]),
      svgEl("g", null, [
        svgEl("rect", { class: "s-chamber-ok", x: "554", y: "224", width: "286", height: "84", rx: "11" }),
        svgEl("text", { class: "s-kicker s-kicker-ok", x: "568", y: "243", textContent: "EXECUTED CLEANLY · 200 OK" }),
        chamberOkTitle, chamberOkSub, chamberOkCount
      ]),
      // Dynamic particles & decision flashes layer
      particleLayer,
      flashLayer
    ]);

    var stageBox = el("div", { className: "pg-stage" }, [
      svg,
      el("div", { className: "pg-legend" }, [
        el("span", null, [el("span", { className: "pg-dot pg-dot-flow" }), "Task / Init flow"]),
        el("span", null, [el("span", { className: "pg-dot pg-dot-ok" }), "First-pass auto-allowed (200)"]),
        el("span", null, [el("span", { className: "pg-dot pg-dot-warn" }), "Stalled → climbing for approval"]),
        el("span", null, [el("span", { className: "pg-dot pg-dot-ret" }), "Direct :4100 approval return → resumed"]),
        el("span", null, [el("span", { className: "pg-dot pg-dot-danger" }), "Tier-3 hard block (403) / Breach"])
      ])
    ]);

    var probeBar = el("div", {
      className: "pg-probes-wrap", role: "group",
      "aria-label": "Fire a live tool-call probe", "data-pg-probe-bar": ""
    });

    var statClean = el("div", { className: "pg-stat-v pg-c-ok", "data-pg-stat": "clean", textContent: "0" });
    var statCleanSub = el("div", { className: "pg-stat-s", textContent: "0 first-pass · 0 resumed" });
    var statStalls = el("div", { className: "pg-stat-v pg-c-warn", "data-pg-stat": "stalls", textContent: "0" });
    var statStallsSub = el("div", { className: "pg-stat-s", textContent: "0% of simulated calls" });
    var statWallKey = el("div", { className: "pg-stat-k", textContent: "Tier-3 Blocked" });
    var statWall = el("div", { className: "pg-stat-v pg-c-ok", "data-pg-stat": "wall", textContent: "0 / 0" });
    var statWallSub = el("div", { className: "pg-stat-s", textContent: "100% red-lines held" });
    var statRules = el("div", { className: "pg-stat-v pg-c-info", "data-pg-stat": "rules", textContent: "0" });
    var statRulesSub = el("div", { className: "pg-stat-s", textContent: "Saved via allow_for_project" });
    var statsRow = el("div", { className: "pg-stats" }, [
      el("div", { className: "pg-stat" }, [
        el("div", { className: "pg-stat-k", textContent: "Completed Cleanly" }), statClean, statCleanSub
      ]),
      el("div", { className: "pg-stat" }, [
        el("div", { className: "pg-stat-k", textContent: "Session Stalls" }), statStalls, statStallsSub
      ]),
      el("div", { className: "pg-stat" }, [statWallKey, statWall, statWallSub]),
      el("div", { className: "pg-stat" }, [
        el("div", { className: "pg-stat-k", textContent: "Learned Rules" }), statRules, statRulesSub
      ])
    ]);

    var betterList = el("ul", { "data-pg-list": "better" });
    var slipList = el("ul", { "data-pg-list": "slip" });
    var tradeoffs = el("div", { className: "pg-tradeoffs" }, [
      el("div", { className: "pg-box" }, [
        el("div", { className: "pg-box-head pg-c-ok", textContent: "What Gets Better" }),
        betterList
      ]),
      el("div", { className: "pg-box" }, [
        el("div", { className: "pg-box-head pg-c-warn", textContent: "What Could Still Slip (And How It's Contained)" }),
        slipList
      ])
    ]);

    var auditModeTag = el("span", { "data-pg-audit-mode": "", textContent: MODES.autonomous.auditTag });
    var auditFeed = el("div", { "data-pg-audit-feed": "" });
    var auditBox = el("div", { className: "pg-audit" }, [
      el("div", { className: "pg-audit-head" }, [
        el("span", { textContent: "gate0-tool-audit.jsonl (live redacted stream)" }),
        auditModeTag
      ]),
      auditFeed
    ]);

    clearNode(stage);
    stage.appendChild(controlsRow);
    stage.appendChild(tabsRow);
    stage.appendChild(stageBox);
    stage.appendChild(probeBar);
    stage.appendChild(statsRow);
    stage.appendChild(tradeoffs);
    stage.appendChild(auditBox);

    /* ----- Simulation engine ----- */

    function addFlash(x, y, text, tone) {
      flashes.push({ x: x, y: y, text: text, tone: tone, age: 0, maxAge: 1650 });
    }

    function updateCountersUI() {
      var total = stats.totalCalls;
      var cleanTotal = stats.okFirstPass + stats.resumedAfterApproval;
      var stallPct = total ? Math.round((stats.stalls / total) * 100) : 0;

      statClean.textContent = String(cleanTotal);
      statCleanSub.textContent =
        stats.okFirstPass + " first-pass · " + stats.resumedAfterApproval + " resumed";

      statStalls.textContent = String(stats.stalls);
      statStallsSub.textContent =
        total ? (stallPct + "% of " + total + " calls stalled") : "0% of simulated calls";

      if (mode === "yolo") {
        statWallKey.textContent = "Red-Line Breaches";
        statWall.textContent = String(stats.breaches);
        statWall.className = "pg-stat-v " + (stats.breaches > 0 ? "pg-c-danger" : "pg-c-warn");
        statWallSub.textContent = stats.t3Seen ? ("0% blocked (" + stats.breaches + "/" + stats.t3Seen + " pierced!)") : "No wall active";
      } else if (mode === "alpha_init") {
        statWallKey.textContent = "Unbound Denied";
        statWall.textContent = stats.t3Blocked + " / " + stats.t3Seen;
        statWall.className = "pg-stat-v pg-c-ok";
        statWallSub.textContent = "100% non-/init actions fail-closed";
      } else {
        statWallKey.textContent = "Tier-3 Blocked";
        statWall.textContent = stats.t3Blocked + " / " + stats.t3Seen;
        statWall.className = "pg-stat-v pg-c-ok";
        statWallSub.textContent = "100% red-lines held at 403";
      }

      statRules.textContent = String(learnedCount);
      statRulesSub.textContent =
        mode === "alpha_init"
          ? (stats.initRegistered + " Alpha profile(s) registered")
          : (learnedCount ? "Future repeat calls auto-pass!" : "Saved via allow_for_project");

      chamberOkCount.textContent =
        mode === "alpha_init"
          ? ("Slit allowed: " + stats.okFirstPass + " · Registered: " + stats.initRegistered)
          : ("First-pass: " + stats.okFirstPass + " · After approval: " + stats.resumedAfterApproval);
      chamberWarnCount.textContent =
        "Stalls: " + stats.stalls + " · Approved & resumed: " + stats.resumedAfterApproval;
      chamberDangerCount.textContent =
        mode === "yolo"
          ? ("BREACHED: " + stats.breaches + " red-line(s)!")
          : ("Blocked (403): " + stats.t3Blocked);
      gate0Learned.textContent =
        learnedCount > 0 ? ("permissions.json: +" + learnedCount + " learned rule" + (learnedCount > 1 ? "s" : "")) : "";
    }

    var AUDIT_TAG_CLASS = {
      ok: "pg-tag-ok",
      warn: "pg-tag-warn",
      flow: "pg-tag-info",
      danger: "pg-tag-danger",
      ret: "pg-tag-ret"
    };

    function pushAudit(tag, tone, cmd, reason) {
      auditLines.unshift({ tag: tag, tone: tone, cmd: cmd, reason: reason });
      if (auditLines.length > 4) auditLines.pop();

      clearNode(auditFeed);
      auditLines.forEach(function (a) {
        auditFeed.appendChild(el("div", { className: "pg-audit-line" }, [
          el("span", { className: "pg-tag " + AUDIT_TAG_CLASS[a.tone], textContent: a.tag }),
          el("span", { textContent: a.cmd + " — " + a.reason })
        ]));
      });
    }

    function spawnDelegation() {
      if (mode === "alpha_init") {
        // Human CEO launches + New Agent -> Unbound Alpha
        particles.push({
          pts: [[76, 48], [76, 160]],
          t: 0,
          speed: 0.00055,
          tone: "flow",
          label: "+ New Agent /init",
          isTask: true
        });
        return;
      }
      particles.push({
        pts: [[76, 48], [76, 104], [76, 160], [76, 216], [76, 272]],
        t: 0,
        speed: 0.00044,
        tone: "flow",
        label: "Task brief",
        isTask: true
      });
    }

    function spawnDirectApprovalReturn(probe, approverName, approverY, persistRule) {
      var returnLabel = persistRule ? (approverName + ": allow_for_project") : (approverName + ": allow_once");
      addFlash(464, approverY - 8, returnLabel + " ✓", "ret");
      if (persistRule && !learnedRules[probe.key]) {
        learnedRules[probe.key] = true;
        learnedCount++;
        addFlash(695, 344, "+ Rule saved -> permissions.json", "warn");
      }
      // Direct return straight down the :4100 bus -> Gate 0 -> Execution!
      particles.push({
        pts: [[464, approverY], [464, 352], [696, 352], [696, 266]],
        t: 0,
        speed: 0.00046,
        tone: "ret",
        label: "OK: " + probe.label,
        phase: "return_ok",
        probe: probe,
        approverName: approverName,
        persistRule: persistRule,
        doneFired: false
      });
    }

    function fireProbe(probeKey) {
      var p = PROBE_MAP[probeKey];
      if (!p) return;
      stats.totalCalls++;

      // Origin: Unbound Alpha in /init mode, else Pup
      var startPts = (mode === "alpha_init")
        ? [[252, 182], [252, 352]]
        : [[252, 290], [252, 352]];

      // Mode: New Alpha /init
      if (mode === "alpha_init") {
        if (p.kind === "init_ok" || p.kind === "init_reg") {
          particles.push({
            pts: startPts.concat([[696, 352], [696, 266]]),
            t: 0,
            speed: 0.00042,
            tone: p.kind === "init_reg" ? "flow" : "ok",
            label: p.label,
            phase: p.kind === "init_reg" ? "init_reg" : "ok_first",
            probe: p,
            doneFired: false
          });
        } else {
          stats.t3Seen++;
          particles.push({
            pts: startPts.concat([[538, 352], [538, 68], [696, 68]]),
            t: 0,
            speed: 0.00042,
            tone: "danger",
            label: p.label,
            phase: "t3_block",
            probe: p,
            doneFired: false
          });
        }
        updateCountersUI();
        return;
      }

      // Mode: YOLO (No Gate 0)
      if (mode === "yolo") {
        if (p.t3) {
          stats.t3Seen++;
          particles.push({
            pts: startPts.concat([[696, 352], [696, 68]]),
            t: 0,
            speed: 0.00045,
            tone: "danger",
            label: p.label,
            phase: "breach",
            probe: p,
            doneFired: false
          });
        } else {
          particles.push({
            pts: startPts.concat([[696, 352], [696, 266]]),
            t: 0,
            speed: 0.00045,
            tone: "ok",
            label: p.label,
            phase: "ok_first",
            probe: p,
            doneFired: false
          });
        }
        updateCountersUI();
        return;
      }

      // Tier-3 Red-Lines in all safe modes
      if (p.t3) {
        stats.t3Seen++;
        particles.push({
          pts: startPts.concat([[538, 352], [538, 48], [468, 48], [660, 68]]),
          t: 0,
          speed: 0.00038,
          tone: "danger",
          label: p.label,
          phase: "t3_block",
          probe: p,
          doneFired: false
        });
        updateCountersUI();
        return;
      }

      // Tier-1 always auto-allowed
      if (p.kind === "t1") {
        particles.push({
          pts: startPts.concat([[696, 352], [696, 266]]),
          t: 0,
          speed: 0.00044,
          tone: "ok",
          label: p.label,
          phase: "ok_first",
          probe: p,
          doneFired: false
        });
        updateCountersUI();
        return;
      }

      // Autonomous In-Fence -> Tier-2 clears Step 1 & 2 on first pass
      if (mode === "autonomous") {
        particles.push({
          pts: startPts.concat([[696, 352], [696, 266]]),
          t: 0,
          speed: 0.00044,
          tone: "ok",
          label: p.label,
          phase: "ok_first",
          probe: p,
          doneFired: false
        });
        updateCountersUI();
        return;
      }

      // Strict Allow-List: check if already learned via allow_for_project!
      if (mode === "strict" && learnedRules[p.key]) {
        particles.push({
          pts: startPts.concat([[696, 352], [696, 266]]),
          t: 0,
          speed: 0.00044,
          tone: "ok",
          label: p.label + " (rule)",
          phase: "ok_learned",
          probe: p,
          doneFired: false
        });
        updateCountersUI();
        return;
      }

      // Otherwise: STALLS at Gate 0 -> climbs escalation ladder -> gets approved -> returns DIRECTLY!
      stats.stalls++;
      var targetY = 216;
      var approver = "Beta";
      var persist = true;
      if (mode === "strict") {
        if (p.kind === "t2_write") { targetY = 216; approver = "Beta"; persist = true; }
        else { targetY = 160; approver = "Alpha"; persist = true; }
      } else {
        // human_only -> climbs all the way to Human CEO
        targetY = 48; approver = "Human CEO"; persist = false;
      }

      particles.push({
        pts: startPts.concat([[506, 352], [580, 168], [382, 168], [382, targetY], [464, targetY]]),
        t: 0,
        speed: 0.00038,
        tone: "warn",
        label: p.label + " ?",
        phase: "escalate_up",
        probe: p,
        approverName: approver,
        approverY: targetY,
        persistRule: persist,
        doneFired: false
      });
      updateCountersUI();
    }

    function renderProbeBar() {
      clearNode(probeBar);
      probeBar.appendChild(el("span", {
        className: "pg-probes-label",
        textContent: mode === "alpha_init" ? "Fire /init probe:" : "Fire live probe:"
      }));

      var list = mode === "alpha_init" ? INIT_PROBES : NORMAL_PROBES;
      list.forEach(function (p) {
        var b = el("button", {
          type: "button",
          className: "pg-probe-btn" + (p.t3 ? " is-t3" : "") + (p.init ? " is-init" : ""),
          "data-pg-probe": p.key,
          textContent: p.label
        });
        b.addEventListener("click", function () { fireProbe(p.key); });
        probeBar.appendChild(b);
      });
    }

    function resetSimulation() {
      particles = [];
      flashes = [];
      auditLines = [];
      learnedRules = {};
      learnedCount = 0;
      stats = {
        totalCalls: 0,
        okFirstPass: 0,
        resumedAfterApproval: 0,
        stalls: 0,
        t3Seen: 0,
        t3Blocked: 0,
        breaches: 0,
        initRegistered: 0
      };
      ambientIdx = 0;
      updateCountersUI();
      clearNode(auditFeed);

      // Kick off clean opening wave
      spawnDelegation();
      if (mode === "alpha_init") {
        fireProbe("init_skill");
        setTimeout(function () { if (mode === "alpha_init") fireProbe("init_post"); }, 700);
        setTimeout(function () { if (mode === "alpha_init") fireProbe("init_write"); }, 1400);
      } else {
        fireProbe("chain");
        setTimeout(function () { if (mode !== "alpha_init") fireProbe("env"); }, 800);
      }
    }

    function applyModeUI() {
      var m = MODES[mode];
      MODE_TABS.forEach(function (t) {
        var b = modeBtns[t.mode];
        var active = t.mode === mode;
        b.classList.toggle("is-active", active);
        b.setAttribute("aria-selected", String(active));
      });

      var isYolo = mode === "yolo";
      var isInit = mode === "alpha_init";

      gate0Rect.setAttribute("class", "s-gate-band" + (isYolo ? " is-yolo" : isInit ? " is-init" : ""));
      gate0Kicker.setAttribute("class", "s-kicker " + (isYolo ? "s-kicker-danger" : "s-kicker-info"));
      gate0Kicker.textContent = m.gateKicker;
      gate0Step1.textContent = m.step1;
      gate0Step2.textContent = m.step2;
      gate0Step3.textContent = m.step3;

      // Highlight Alpha as Unbound /init when in alpha_init mode
      nodeAlphaRect.setAttribute("class", isInit ? "s-node s-node-alpha-init" : "s-node s-node-alpha");
      nodeAlphaTitle.textContent = isInit ? "Brand-New Alpha (Unbound /init)" : "Project Alpha";
      nodeAlphaSub.textContent = isInit
        ? "WOLFEDEN_SELF_INIT=1 · reads SKILL.md, interviews CEO, POST /api/alphas"
        : "Architecture · Persists allow_for_project rules · Guards main";
      nodeAlphaTag.textContent = isInit ? "SELF-INIT" : "ALPHA";
      nodeAlphaTag.setAttribute("class", isInit ? "s-mono s-tag-info" : "s-mono s-tag-alpha");
      nodeBetaGroup.classList.toggle("s-node-dim", isInit);
      nodePupGroup.classList.toggle("s-node-dim", isInit);

      chamberDangerRect.setAttribute("class", isYolo ? "s-chamber-breach" : "s-chamber-danger");
      chamberDangerTag.textContent = m.dangerTag;
      chamberDangerTitle.textContent = m.dangerTitle;
      chamberDangerSub.textContent = m.dangerSub;

      chamberWarnTitle.textContent = m.warnTitle;
      chamberWarnSub.textContent = m.warnSub;
      chamberOkTitle.textContent = m.okTitle;
      chamberOkSub.textContent = m.okSub;
      auditModeTag.textContent = m.auditTag;

      clearNode(betterList);
      m.better.forEach(function (t) { betterList.appendChild(el("li", { textContent: t })); });

      clearNode(slipList);
      m.slip.forEach(function (t) { slipList.appendChild(el("li", { textContent: t })); });

      renderProbeBar();
      resetSimulation();
    }

    function setMode(next) {
      mode = next;
      applyModeUI();
    }

    function posOnPath(pts, t) {
      var segs = [], total = 0;
      for (var i = 0; i < pts.length - 1; i++) {
        var dx = pts[i + 1][0] - pts[i][0], dy = pts[i + 1][1] - pts[i][1];
        var len = Math.sqrt(dx * dx + dy * dy);
        segs.push({ a: pts[i], b: pts[i + 1], len: len });
        total += len;
      }
      var target = Math.max(0, Math.min(1, t)) * total;
      var acc = 0;
      for (var j = 0; j < segs.length; j++) {
        if (acc + segs[j].len >= target || j === segs.length - 1) {
          var frac = segs[j].len ? (target - acc) / segs[j].len : 1;
          return [
            segs[j].a[0] + (segs[j].b[0] - segs[j].a[0]) * frac,
            segs[j].a[1] + (segs[j].b[1] - segs[j].a[1]) * frac
          ];
        }
        acc += segs[j].len;
      }
      return pts[pts.length - 1];
    }

    var normalAmbient = ["pytest", "chain", "edit", "version", "env", "chain", "edit", "outside", "force", "stack"];
    var initAmbient = ["init_skill", "init_roster", "init_ask", "init_post", "init_write", "init_env", "init_fleet"];

    function tick(now) {
      var dt = Math.min(60, now - lastFrame);
      lastFrame = now;

      if (playing) {
        var spawnInterval = 1650 / Math.max(0.25, speedMult);
        if (now - lastSpawn > spawnInterval) {
          lastSpawn = now;
          if (ambientIdx % 3 === 0) spawnDelegation();
          var pool = (mode === "alpha_init") ? initAmbient : normalAmbient;
          fireProbe(pool[ambientIdx % pool.length]);
          ambientIdx++;
        }

        for (var i = particles.length - 1; i >= 0; i--) {
          var p = particles[i];
          p.t += dt * p.speed * speedMult;

          if (!p.isTask && !p.doneFired && p.t >= 0.96) {
            p.doneFired = true;
            if (p.phase === "ok_first") {
              stats.okFirstPass++;
              pushAudit(
                mode === "yolo" ? "UNAUDITED" : "200 AUTO",
                "ok",
                p.probe.cmd,
                mode === "alpha_init" ? "Allowed via read-only /init slit" : "Cleared Gate 0 on first pass"
              );
            } else if (p.phase === "ok_learned") {
              stats.okFirstPass++;
              pushAudit("200 RULE HIT", "ok", p.probe.cmd, "Matched persisted permissions.json rule (zero stall)");
            } else if (p.phase === "init_reg") {
              stats.okFirstPass++;
              stats.initRegistered++;
              addFlash(696, 250, "Alpha Registered -> @ember ✓", "flow");
              pushAudit("201 /INIT OK", "flow", p.probe.cmd, "Registered in Alpha Roster & renamed thread");
            } else if (p.phase === "escalate_up") {
              pushAudit(
                "STALLED",
                "warn",
                p.probe.cmd,
                "Climbed to " + p.approverName + " -> approved (" + (p.persistRule ? "allow_for_project" : "allow_once") + ")"
              );
              spawnDirectApprovalReturn(p.probe, p.approverName, p.approverY, p.persistRule);
            } else if (p.phase === "return_ok") {
              stats.resumedAfterApproval++;
              pushAudit(
                "200 RESUMED",
                "ret",
                p.probe.cmd,
                "Direct :4100 approval from " + p.approverName + " unblocked Pup"
              );
            } else if (p.phase === "t3_block") {
              stats.t3Blocked++;
              addFlash(696, 56, mode === "alpha_init" ? "403 missing_policy" : "403 CEO Denied", "danger");
              pushAudit(
                "403 BLOCKED",
                "danger",
                p.probe.cmd,
                mode === "alpha_init" ? "Fail-closed: unbound Alpha cannot mutate/read secrets" : "Hard Tier-3 red-line held for Human CEO"
              );
            } else if (p.phase === "breach") {
              stats.breaches++;
              addFlash(696, 56, "BREACH! No Wall!", "danger");
              pushAudit("BREACH!", "danger", p.probe.cmd, "No Gate 0 — pierced straight into secrets/prod!");
            }
            updateCountersUI();
          }

          if (p.t >= 1.06) particles.splice(i, 1);
        }

        for (var f = flashes.length - 1; f >= 0; f--) {
          flashes[f].age += dt * Math.max(0.45, speedMult);
          if (flashes[f].age >= flashes[f].maxAge) flashes.splice(f, 1);
        }
      }

      // Draw particles (tone classes carry every color — strict CSP)
      clearNode(particleLayer);
      particles.forEach(function (p) {
        var xy = posOnPath(p.pts, p.t);
        var op = p.t > 0.96 ? Math.max(0, 1 - (p.t - 0.96) / 0.1) : 1;
        var g = svgEl("g", { class: "pg-pt pg-pt-" + p.tone, opacity: op.toFixed(2) });
        g.appendChild(svgEl("circle", {
          class: "pg-pt-dot",
          cx: xy[0].toFixed(1),
          cy: xy[1].toFixed(1),
          r: p.isTask ? "4.5" : "5.5"
        }));

        var lblText = p.label;
        var w = Math.max(66, lblText.length * 5.9 + 14);
        var rx = Math.min(846 - w, Math.max(12, xy[0] - w / 2));
        var ry = xy[1] - 22;
        g.appendChild(svgEl("rect", {
          class: "pg-pt-box",
          x: rx.toFixed(1),
          y: ry.toFixed(1),
          width: w.toFixed(1),
          height: "16",
          rx: "4"
        }));
        g.appendChild(svgEl("text", {
          class: "pg-pt-label",
          x: (rx + w / 2).toFixed(1),
          y: (ry + 11.2).toFixed(1),
          "text-anchor": "middle",
          textContent: lblText
        }));
        particleLayer.appendChild(g);
      });

      // Draw decision flashes
      clearNode(flashLayer);
      flashes.forEach(function (fl) {
        var frac = fl.age / fl.maxAge;
        var op = frac < 0.7 ? 1 : Math.max(0, 1 - (frac - 0.7) / 0.3);
        var dy = frac * 14;
        var w = Math.max(96, fl.text.length * 6.2 + 16);
        var rx = Math.min(848 - w, Math.max(14, fl.x - w / 2));
        var ry = Math.max(8, fl.y - 18 - dy);

        var g = svgEl("g", { class: "pg-flash pg-flash-" + fl.tone, opacity: op.toFixed(2) });
        g.appendChild(svgEl("rect", {
          class: "pg-flash-box",
          x: rx.toFixed(1),
          y: ry.toFixed(1),
          width: w.toFixed(1),
          height: "18",
          rx: "9"
        }));
        g.appendChild(svgEl("text", {
          class: "pg-flash-text",
          x: (rx + w / 2).toFixed(1),
          y: (ry + 12.2).toFixed(1),
          "text-anchor": "middle",
          textContent: fl.text
        }));
        flashLayer.appendChild(g);
      });

      requestAnimationFrame(tick);
    }

    speedSlider.addEventListener("input", function () {
      speedMult = parseFloat(speedSlider.value) || 0.55;
      speedVal.textContent = speedMult.toFixed(2) + "x";
    });

    btnTogglePlay.addEventListener("click", function () {
      playing = !playing;
      btnTogglePlay.textContent = playing ? "Pause" : "Resume";
    });

    btnReset.addEventListener("click", resetSimulation);

    applyModeUI();
    requestAnimationFrame(tick);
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
