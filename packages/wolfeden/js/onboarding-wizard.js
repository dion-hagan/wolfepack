/* ==========================================================================
 * onboarding-wizard.js — Guided First-Run Onboarding UI (wp-06a.35 Phase 2B)
 * ==========================================================================
 * Zero external dependencies. Loaded via a single <script defer> hook in
 * packages/wolfeden/index.html (Monolith Freeze: strictly +2 lines total).
 *
 * Public API:
 *   window.WolfeDenOnboarding = { open, close, refresh, getState }
 *
 * Security / XSS contract:
 *   - ZERO innerHTML / outerHTML / insertAdjacentHTML / document.write.
 *   - All dynamic text is rendered exclusively via textContent / createElement.
 *
 * Backend contract (packages/wolfeden/onboarding.py):
 *   - GET   /api/onboarding
 *   - PATCH /api/onboarding  (Human/CEO only; demo mode returns 403)
 *   - Transitions enforced:
 *       not_started -> welcome -> den_lead_setup -> first_project_pack
 *                   -> first_task_launch -> celebration_complete
 *     D-1: celebration_complete requires first_task_launch.status === "done".
 *          Skipping first_task_launch persists status:"skipped" + dismissed:true
 *          and shows the calm Resume Setup pill instead of completing.
 * ========================================================================== */
(function (root, factory) {
  "use strict";
  var api = factory(root);
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.WolfeDenOnboarding = api;
  }
})(typeof window !== "undefined" ? window : globalThis, function (global) {
  "use strict";

  var MODAL_ID = "onboardingWizardModal";
  var RESUME_PILL_ID = "onboardingResumePill";
  var TITLE_ID = "obStepTitle";
  var DESC_ID = "obStepDesc";

  var TERMINAL_STATES = {
    celebration_complete: true,
    migrated_complete: true
  };

  var STEP_META = [
    {
      id: "welcome",
      shortLabel: "Welcome",
      eyebrow: "Step 1 of 4 · Getting Started",
      title: "Welcome to WolfeDen",
      desc: "A calm, guided home base for your AI team. Let's check your workspace and introduce your Den Lead."
    },
    {
      id: "project",
      shortLabel: "Project",
      eyebrow: "Step 2 of 4 · Workspace",
      title: "Pick or create your first project",
      desc: "A project keeps one codebase, its goals, and its team together inside a clear folder boundary."
    },
    {
      id: "task",
      shortLabel: "First Task",
      eyebrow: "Step 3 of 4 · Your Pack",
      title: "Shape your first goal",
      desc: "Here is how your team works together — then pick a starter prompt or skip straight to your Den."
    },
    {
      id: "celebration",
      shortLabel: "Ready",
      eyebrow: "Step 4 of 4 · Complete",
      title: "Your Den is ready",
      desc: "Everything you chose is saved. Enter WolfeDen whenever you are ready to start working."
    }
  ];

  var WOLFE_GREETING = "Hi, welcome to WolfeDen! My name is Wolfe, the founding agent in WolfePack! I will help you get set up with your Den Lead agent!";
  var DEFAULT_DEN_LEAD_NAME = "Wolfe";
  var DEFAULT_EMOJI = "🐺";
  var SHIFT_1_REDIRECT = "den_lead_shift_1";
  var SHIFT_1_HASH = "#den-lead-shift-1";
  var FORGE_PROFILE_STORAGE_KEY = "wolfeden_onboarding_forge_profile";
  var PFP_JOB_STORAGE_KEY = "wolfeden_onboarding_pfp_job";
  var PFP_BANNER_SRC = "/js/onboarding-pfp-banner.js";
  var MIN_TRAITS = 3;
  var MAX_TRAITS = 5;
  var MAX_TRAIT_LENGTH = 40;
  var MAX_NAME_LENGTH = 48;

  var PRONOUN_EMOJI_MAP = {
    "he/him": "🐺",
    "she/her": "🦊",
    "they/them": "🦝",
    "any": "🦝"
  };

  var PRONOUN_OPTIONS = [
    { value: "he/him", label: "he/him", emoji: "🐺" },
    { value: "she/her", label: "she/her", emoji: "🦊" },
    { value: "they/them", label: "they/them", emoji: "🦝" },
    { value: "any", label: "any", emoji: "🦝" }
  ];

  var STARTER_PERSONAS = [
    {
      id: "wolfe",
      name: "Wolfe",
      pronouns: "he/him",
      emoji: "🐺",
      traits: ["calm-under-fire", "high-agency", "systems-minded", "plain-spoken"],
      blurb: "Steady pack founder who breaks down big goals into crisp, shippable moves."
    },
    {
      id: "vega",
      name: "Vega",
      pronouns: "she/her",
      emoji: "🦊",
      traits: ["razor-sharp", "curious", "detail-oriented", "fast-moving"],
      blurb: "Spots hidden edge cases early and keeps every thread crisp and verified."
    },
    {
      id: "rook",
      name: "Rook",
      pronouns: "they/them",
      emoji: "🦝",
      traits: ["strategic", "pragmatic", "zero-drama", "thorough"],
      blurb: "Plans two moves ahead and clears blockers before they slow down your pack."
    },
    {
      id: "kestrel",
      name: "Kestrel",
      pronouns: "she/her",
      emoji: "🦊",
      traits: ["sharp-eyed", "relentless", "builder-first", "clear-headed"],
      blurb: "Locks onto the highest-leverage task and drives it cleanly to completion."
    },
    {
      id: "orion",
      name: "Orion",
      pronouns: "any",
      emoji: "🦝",
      traits: ["big-picture", "resourceful", "steady-handed", "candid"],
      blurb: "Balances speed with craft and gives honest, practical calls when trade-offs hit."
    },
    {
      id: "flint",
      name: "Flint",
      pronouns: "he/him",
      emoji: "🐺",
      traits: ["scrappy", "action-biased", "no-fluff", "ship-ready"],
      blurb: "Turns rough ideas into working prototypes fast and trims every unnecessary step."
    },
    {
      id: "juniper",
      name: "Juniper",
      pronouns: "they/them",
      emoji: "🦝",
      traits: ["methodical", "warm", "root-cause-driven", "organized"],
      blurb: "Keeps your Den calm, finds the real root cause, and writes notes anyone can follow."
    },
    {
      id: "ember",
      name: "Ember",
      pronouns: "she/her",
      emoji: "🦊",
      traits: ["bold", "inventive", "high-energy", "safety-first"],
      blurb: "Brings fresh ideas to stuck problems while guarding tests and clean boundaries."
    }
  ];

  var STARTER_PROMPTS = [
    "Explore this codebase and give me a calm 5-line overview",
    "Run the existing tests and summarize any issues you find",
    "Draft a clear getting-started README for this project"
  ];

  var PACK_ROLES = [
    {
      kicker: "Big picture",
      name: "Den Lead",
      desc: "Coordinates across every project, tracks priorities, and keeps your workspace organized."
    },
    {
      kicker: "Project owner",
      name: "Project Alpha",
      desc: "Leads one project's backlog, delegates focused slices, and reviews finished changes."
    },
    {
      kicker: "Focused builders",
      name: "Beta & Pup",
      desc: "Carry out scoped tasks, write tests, and verify updates before handing work back."
    }
  ];

  var runtime = {
    state: null,
    stepIndex: 0,
    isOpen: false,
    previewMode: false,
    sessionPillDismissed: false,
    busy: false,
    errorMsg: "",
    infoMsg: "",
    providersData: null,
    denLeadData: null,
    alphasData: [],
    projectsData: [],
    draft: {
      denLeadHandle: "",
      denLeadName: STARTER_PERSONAS[0].name,
      denLeadPronouns: STARTER_PERSONAS[0].pronouns,
      denLeadEmoji: STARTER_PERSONAS[0].emoji,
      denLeadTraits: STARTER_PERSONAS[0].traits.slice(),
      denLeadPersonaId: STARTER_PERSONAS[0].id,
      denLeadBlurb: STARTER_PERSONAS[0].blurb,
      traitInput: "",
      projectMode: "existing",
      selectedProjectId: "",
      newProjectName: "",
      newProjectFolder: "",
      starterIntent: STARTER_PROMPTS[0]
    },
    lastForgeProfile: null,
    pendingRedirect: null,
    redirectHandler: null,
    lastFocusEl: null,
    initPromise: null,
    modalEl: null,
    resumePillEl: null,
    liveEl: null,
    bodyEl: null,
    footerEl: null,
    eyebrowEl: null,
    titleEl: null,
    descEl: null,
    progressTextEl: null,
    stepperEl: null,
    initialized: false
  };

  /* ------------------------------------------------------------------------
   * Pure helpers
   * ------------------------------------------------------------------------ */
  function makeClientKey() {
    try {
      if (global && global.crypto && typeof global.crypto.randomUUID === "function") {
        return String(global.crypto.randomUUID()).replace(/-/g, "");
      }
    } catch (_) {}
    var ts = Date.now().toString(16);
    var rnd = Math.floor(Math.random() * 0xffffffff).toString(16);
    var rnd2 = Math.floor(Math.random() * 0xffffffff).toString(16);
    return (ts + rnd + rnd2).slice(0, 32);
  }

  function hasOnboardingQueryParam() {
    try {
      if (!global || !global.location) return false;
      var params = new URLSearchParams(String(global.location.search || ""));
      return params.get("onboarding") === "1";
    } catch (_) {
      return false;
    }
  }

  function hasOnboardingHash() {
    try {
      return Boolean(global && global.location && String(global.location.hash || "") === "#onboarding");
    } catch (_) {
      return false;
    }
  }

  function clearOnboardingUrlFlags() {
    try {
      if (!global || !global.location || !global.history || typeof global.history.replaceState !== "function") {
        return;
      }
      var url = new URL(global.location.href);
      var changed = false;
      if (url.searchParams.has("onboarding")) {
        url.searchParams.delete("onboarding");
        changed = true;
      }
      if (url.hash === "#onboarding") {
        url.hash = "";
        changed = true;
      }
      if (changed) {
        var next = url.pathname + url.search + url.hash;
        global.history.replaceState(global.history.state, "", next || "/");
      }
    } catch (_) {}
  }

  function isTerminalState(st) {
    if (!st || typeof st !== "object") return false;
    return Boolean(TERMINAL_STATES[String(st.state || "")]);
  }

  function shouldAutoOpen(st, forcePreview) {
    if (forcePreview) return true;
    if (!st || typeof st !== "object") return false;
    var stateName = String(st.state || "");
    var profile = String(st.install_profile || "");
    if (profile === "migrated" || profile === "existing_complete") return false;
    if (TERMINAL_STATES[stateName]) return false;
    if (profile === "fresh" && !st.dismissed) return true;
    return false;
  }

  function shouldShowResumePill(st, forcePreview) {
    if (forcePreview || runtime.isOpen || runtime.sessionPillDismissed) return false;
    if (!st || typeof st !== "object") return false;
    var stateName = String(st.state || "");
    var profile = String(st.install_profile || "");
    if (TERMINAL_STATES[stateName]) return false;
    if (profile === "migrated" || profile === "existing_complete") return false;
    if (st.dismissed) return true;
    if (stateName === "recovery_missing_den_lead") return true;
    return false;
  }

  function stepIndexFromBackend(st) {
    if (!st || typeof st !== "object") return 0;
    var s = String(st.state || "not_started");
    if (s === "celebration_complete") return 3;
    if (s === "first_task_launch") return 2;
    if (s === "first_project_pack") return 1;
    return 0;
  }

  function shouldPersistMutations() {
    if (!runtime.state) return false;
    if (runtime.state.demo) return false;
    if (isTerminalState(runtime.state)) return false;
    return true;
  }

  function summarizeProviders(raw) {
    var map = raw && raw.providers && typeof raw.providers === "object" ? raw.providers : null;
    if (!map) {
      return {
        availableCount: 0,
        localGpuReady: false,
        labels: [],
        tone: "warn",
        summary: "Ready to start — you can connect AI providers anytime in Settings."
      };
    }
    var labels = [];
    var availableCount = 0;
    var localGpuReady = false;
    var keys = Object.keys(map);
    for (var i = 0; i < keys.length; i += 1) {
      var entry = map[keys[i]];
      if (!entry || typeof entry !== "object") continue;
      if (entry.available) {
        availableCount += 1;
        labels.push(String(entry.name || entry.id || keys[i]));
        if (keys[i] === "local-basalt" || keys[i] === "local-vllm") {
          localGpuReady = true;
        }
      }
    }
    if (availableCount === 0) {
      return {
        availableCount: 0,
        localGpuReady: false,
        labels: [],
        tone: "warn",
        summary: "No AI providers detected yet — ready to explore and connect one anytime."
      };
    }
    var text = availableCount + " provider" + (availableCount === 1 ? "" : "s") + " ready";
    if (localGpuReady) {
      text += " · Local GPU online";
    }
    return {
      availableCount: availableCount,
      localGpuReady: localGpuReady,
      labels: labels,
      tone: "ok",
      summary: text
    };
  }

  function deriveProjectSlug(clientKey) {
    var clean = String(clientKey || "").trim().toLowerCase().replace(/[^a-z0-9]/g, "");
    if (!clean) clean = makeClientKey().slice(0, 8);
    return "first-project-" + clean.slice(0, 8);
  }

  /* ------------------------------------------------------------------------
   * Welcome Forge pure helpers (wp-gwn.3)
   * ------------------------------------------------------------------------ */
  function collapseWs(value) {
    return String(value === undefined || value === null ? "" : value)
      .replace(/\s+/g, " ")
      .trim();
  }

  function hasControlOrHtmlChars(value) {
    return /[\x00-\x1f\x7f<>]/.test(String(value));
  }

  function normalizePronouns(pronouns) {
    if (typeof pronouns !== "string") return "";
    var raw = collapseWs(pronouns).toLowerCase();
    if (raw === "he/him" || raw === "he" || raw === "him") return "he/him";
    if (raw === "she/her" || raw === "she" || raw === "her") return "she/her";
    if (raw === "they/them" || raw === "they" || raw === "them") return "they/them";
    if (raw === "any" || raw === "any/all" || raw === "any pronouns") return "any";
    return raw;
  }

  function pronounToEmoji(pronouns) {
    var norm = normalizePronouns(pronouns);
    return Object.prototype.hasOwnProperty.call(PRONOUN_EMOJI_MAP, norm)
      ? PRONOUN_EMOJI_MAP[norm]
      : DEFAULT_EMOJI;
  }

  function pronounsToGender(pronouns) {
    var norm = normalizePronouns(pronouns);
    if (norm === "he/him") return "male";
    if (norm === "she/her") return "female";
    return "neutral";
  }

  function deriveAlphaHandle(name) {
    var slug = collapseWs(name)
      .toLowerCase()
      .replace(/[^a-z0-9_-]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 24)
      .replace(/-+$/g, "");
    if (!slug || !/^[a-z0-9]/.test(slug)) {
      return "wolfe";
    }
    return slug;
  }

  function validateTraits(traits) {
    var rawItems;
    if (typeof traits === "string") {
      rawItems = traits.split(",").filter(function (part) {
        return part.trim().length > 0;
      });
    } else if (Array.isArray(traits)) {
      rawItems = traits.slice();
    } else {
      return { ok: false, traits: [], error: "Traits must be a list of 3 to 5 trait strings." };
    }

    var cleaned = [];
    var seen = {};
    for (var i = 0; i < rawItems.length; i += 1) {
      var item = rawItems[i];
      if (typeof item !== "string") {
        return { ok: false, traits: [], error: "Each trait must be a text label." };
      }
      if (hasControlOrHtmlChars(item)) {
        return { ok: false, traits: [], error: "Traits must not contain HTML tags or control characters." };
      }
      var text = collapseWs(item);
      if (!text) {
        return { ok: false, traits: [], error: "Traits must not contain empty entries." };
      }
      if (text.length > MAX_TRAIT_LENGTH) {
        return { ok: false, traits: [], error: "Each trait must be at most " + MAX_TRAIT_LENGTH + " characters." };
      }
      var lowered = text.toLowerCase();
      if (Object.prototype.hasOwnProperty.call(seen, lowered)) {
        return { ok: false, traits: [], error: "Duplicate trait: " + text };
      }
      seen[lowered] = true;
      cleaned.push(text);
    }

    if (cleaned.length < MIN_TRAITS || cleaned.length > MAX_TRAITS) {
      return {
        ok: false,
        traits: cleaned,
        error: "Please provide between " + MIN_TRAITS + " and " + MAX_TRAITS + " personality traits."
      };
    }
    return { ok: true, traits: cleaned, error: "" };
  }

  function clonePersona(persona) {
    return {
      id: String(persona.id),
      name: String(persona.name),
      pronouns: String(persona.pronouns),
      emoji: String(persona.emoji),
      traits: persona.traits.slice(),
      blurb: String(persona.blurb)
    };
  }

  function seededOrder(seed) {
    var order = STARTER_PERSONAS.slice();
    if (seed === undefined || seed === null) return order;
    var state = 0;
    var seedStr = String(seed);
    for (var i = 0; i < seedStr.length; i += 1) {
      state = ((state * 31) + seedStr.charCodeAt(i)) >>> 0;
    }
    if (state === 0) state = 0x9e3779b9;
    function nextRand() {
      state = (state + 0x6d2b79f5) >>> 0;
      var t = Math.imul(state ^ (state >>> 15), 1 | state);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    }
    for (var j = order.length - 1; j > 0; j -= 1) {
      var k = Math.floor(nextRand() * (j + 1));
      var tmp = order[j];
      order[j] = order[k];
      order[k] = tmp;
    }
    return order;
  }

  function cycleStarterPersona(currentId, opts) {
    var seed = opts && typeof opts === "object" ? opts.seed : undefined;
    var order = seededOrder(seed);
    var target = currentId === undefined || currentId === null
      ? ""
      : String(currentId).trim().toLowerCase();
    if (!target) return clonePersona(order[0]);
    for (var i = 0; i < order.length; i += 1) {
      if (String(order[i].id).toLowerCase() === target) {
        return clonePersona(order[(i + 1) % order.length]);
      }
    }
    return clonePersona(order[0]);
  }

  function validateForgeSubmission(payload) {
    if (!payload || typeof payload !== "object") {
      return { ok: false, error: "Submission payload must be an object.", profile: null };
    }
    if (typeof payload.name !== "string" || hasControlOrHtmlChars(payload.name)) {
      return { ok: false, error: "Please enter a valid Den Lead name (no HTML or control characters).", profile: null };
    }
    var name = collapseWs(payload.name);
    if (!name) {
      return { ok: false, error: "Den Lead name is required.", profile: null };
    }
    if (name.length > MAX_NAME_LENGTH) {
      return { ok: false, error: "Den Lead name must be at most " + MAX_NAME_LENGTH + " characters.", profile: null };
    }

    if (typeof payload.pronouns !== "string" || !payload.pronouns.trim() || hasControlOrHtmlChars(payload.pronouns)) {
      return { ok: false, error: "Please choose pronouns for your Den Lead.", profile: null };
    }
    var pronouns = normalizePronouns(payload.pronouns);
    if (!Object.prototype.hasOwnProperty.call(PRONOUN_EMOJI_MAP, pronouns)) {
      return { ok: false, error: "Please choose one of: he/him, she/her, they/them, any.", profile: null };
    }

    var traitCheck = validateTraits(payload.traits);
    if (!traitCheck.ok) {
      return { ok: false, error: traitCheck.error, profile: null };
    }

    var emoji = "";
    if (payload.emoji === undefined || payload.emoji === null || String(payload.emoji).trim() === "") {
      emoji = pronounToEmoji(pronouns);
    } else if (typeof payload.emoji === "string" && !hasControlOrHtmlChars(payload.emoji)) {
      emoji = String(payload.emoji).trim();
    } else {
      return { ok: false, error: "Invalid emoji value.", profile: null };
    }

    var personaId = "";
    if (typeof payload.persona_id === "string" && payload.persona_id.trim()) {
      if (hasControlOrHtmlChars(payload.persona_id)) {
        return { ok: false, error: "Invalid persona id.", profile: null };
      }
      personaId = payload.persona_id.trim().toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "");
    }

    return {
      ok: true,
      error: "",
      profile: {
        name: name,
        pronouns: pronouns,
        emoji: emoji,
        traits: traitCheck.traits,
        persona_id: personaId,
        redirect_to: SHIFT_1_REDIRECT
      }
    };
  }

  function persistForgeProfile(profile) {
    try {
      if (global && global.localStorage && typeof global.localStorage.setItem === "function") {
        global.localStorage.setItem(FORGE_PROFILE_STORAGE_KEY, JSON.stringify(profile));
      }
    } catch (_) {}
  }

  function triggerDenLeadShift1Redirect(profile, opts) {
    var options = opts && typeof opts === "object" ? opts : {};
    var detail = profile
      ? Object.assign({}, profile, { redirect_to: SHIFT_1_REDIRECT, hash: SHIFT_1_HASH })
      : { redirect_to: SHIFT_1_REDIRECT, hash: SHIFT_1_HASH };
    runtime.pendingRedirect = detail;

    if (typeof runtime.redirectHandler === "function") {
      try {
        runtime.redirectHandler(detail);
      } catch (_) {}
    }

    if (options.navigate) {
      try {
        if (global && global.location) {
          if (global.history && typeof global.history.replaceState === "function") {
            var url = new URL(global.location.href);
            url.searchParams.delete("onboarding");
            url.hash = SHIFT_1_HASH;
            global.history.replaceState(global.history.state, "", url.pathname + url.search + url.hash);
          } else {
            global.location.hash = SHIFT_1_HASH;
          }
        }
      } catch (_) {}
      try {
        if (global && typeof global.dispatchEvent === "function" && typeof global.CustomEvent === "function") {
          global.dispatchEvent(new global.CustomEvent("wolfeden:den-lead-shift-1", { detail: detail }));
        }
      } catch (_) {}
    }
    return detail;
  }

  /* ------------------------------------------------------------------------
   * Async Den Lead portrait job (wp-gwn.1): mirror the pending pfp job in
   * sessionStorage so it survives the Shift 1 redirect, then hand it to the
   * lazy-loaded banner module. Every step is best-effort and wrapped in
   * try/catch — onboarding never waits on, or fails because of, the job.
   * ------------------------------------------------------------------------ */
  function persistPfpJob(pfpJob) {
    try {
      if (typeof sessionStorage !== "undefined" && sessionStorage && typeof sessionStorage.setItem === "function") {
        sessionStorage.setItem(PFP_JOB_STORAGE_KEY, JSON.stringify(pfpJob));
      }
    } catch (_) {}
  }

  function readPendingPfpJob() {
    try {
      if (typeof sessionStorage !== "undefined" && sessionStorage && typeof sessionStorage.getItem === "function") {
        var raw = sessionStorage.getItem(PFP_JOB_STORAGE_KEY);
        if (!raw) return null;
        var parsed = JSON.parse(raw);
        return parsed && typeof parsed === "object" ? parsed : null;
      }
    } catch (_) {}
    return null;
  }

  function clearPfpJob() {
    try {
      if (typeof sessionStorage !== "undefined" && sessionStorage && typeof sessionStorage.removeItem === "function") {
        sessionStorage.removeItem(PFP_JOB_STORAGE_KEY);
      }
    } catch (_) {}
  }

  function watchPfpJob(pfpJob) {
    var banner = global && global.WolfeDenOnboardingPfpBanner;
    if (banner && typeof banner.watch === "function") {
      banner.watch(pfpJob);
      return true;
    }
    return false;
  }

  var pfpBannerLoading = false;
  var pfpBannerWaiters = [];

  function flushPfpBannerWaiters() {
    var waiters = pfpBannerWaiters.slice();
    pfpBannerWaiters = [];
    pfpBannerLoading = false;
    for (var i = 0; i < waiters.length; i += 1) {
      try {
        waiters[i]();
      } catch (_) {}
    }
  }

  function injectPfpBannerScript(onReady) {
    if (typeof document === "undefined" || !document || typeof document.createElement !== "function") return;
    if (global && global.WolfeDenOnboardingPfpBanner) {
      if (typeof onReady === "function") onReady();
      return;
    }
    var existing = null;
    try {
      if (typeof document.querySelector === "function") {
        existing = document.querySelector("script[data-wp-pfp-banner]");
      }
    } catch (_) {
      existing = null;
    }
    if (pfpBannerLoading || existing) {
      if (typeof onReady === "function") pfpBannerWaiters.push(onReady);
      if (existing && !pfpBannerLoading && typeof existing.addEventListener === "function") {
        pfpBannerLoading = true;
        existing.addEventListener("load", flushPfpBannerWaiters);
        existing.addEventListener("error", function () {
          pfpBannerWaiters = [];
          pfpBannerLoading = false;
        });
      }
      return;
    }
    if (typeof onReady === "function") pfpBannerWaiters.push(onReady);
    pfpBannerLoading = true;
    var script = document.createElement("script");
    script.src = PFP_BANNER_SRC;
    script.async = true;
    if (typeof script.setAttribute === "function") {
      script.setAttribute("data-wp-pfp-banner", "1");
    }
    script.addEventListener("load", flushPfpBannerWaiters);
    script.addEventListener("error", function () {
      pfpBannerWaiters = [];
      pfpBannerLoading = false;
      /* Lazy load failed — the pronoun-emoji PFP fallback simply stays. */
    });
    var host = document.head || document.body;
    if (host && typeof host.appendChild === "function") {
      host.appendChild(script);
    } else {
      pfpBannerWaiters = [];
      pfpBannerLoading = false;
    }
  }

  function startPfpBanner(pfpJob) {
    if (!pfpJob || typeof pfpJob !== "object") return;
    var status = String(pfpJob.status || "").trim().toLowerCase();
    if (status !== "queued" && status !== "pending" && status !== "running") return;
    try {
      persistPfpJob(pfpJob);
    } catch (_) {}
    try {
      if (watchPfpJob(pfpJob)) return;
    } catch (_) {}
    try {
      injectPfpBannerScript(function () {
        try {
          watchPfpJob(pfpJob);
        } catch (_) {}
      });
    } catch (_) {}
  }

  function resumePfpBanner() {
    var pending = null;
    try {
      pending = readPendingPfpJob();
    } catch (_) {}
    if (!pending) return;
    try {
      var banner = global && global.WolfeDenOnboardingPfpBanner;
      if (banner && typeof banner.resumePending === "function") {
        banner.resumePending();
        return;
      }
    } catch (_) {}
    try {
      injectPfpBannerScript(function () {
        try {
          var late = global && global.WolfeDenOnboardingPfpBanner;
          if (late && typeof late.resumePending === "function") late.resumePending();
        } catch (_) {}
      });
    } catch (_) {}
  }

  /* ------------------------------------------------------------------------
   * XSS-safe DOM helper (zero innerHTML)
   * ------------------------------------------------------------------------ */
  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs && typeof attrs === "object") {
      var attrKeys = Object.keys(attrs);
      for (var i = 0; i < attrKeys.length; i += 1) {
        var k = attrKeys[i];
        var v = attrs[k];
        if (v === undefined || v === null || v === false) continue;
        if (k === "className") {
          node.className = String(v);
        } else if (k === "textContent") {
          node.textContent = String(v);
        } else if (k === "checked" || k === "disabled") {
          node[k] = Boolean(v);
        } else if (k.indexOf("on") === 0 && typeof v === "function") {
          node.addEventListener(k.slice(2).toLowerCase(), v);
        } else if (v === true) {
          node.setAttribute(k, "");
        } else {
          node.setAttribute(k, String(v));
        }
      }
    }
    if (children !== undefined && children !== null) {
      var list = Array.isArray(children) ? children : [children];
      for (var j = 0; j < list.length; j += 1) {
        var child = list[j];
        if (child === undefined || child === null || child === false) continue;
        if (typeof child === "string" || typeof child === "number") {
          node.appendChild(document.createTextNode(String(child)));
        } else {
          node.appendChild(child);
        }
      }
    }
    return node;
  }

  function clearNode(node) {
    if (!node) return;
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  /* ------------------------------------------------------------------------
   * Network helpers
   * ------------------------------------------------------------------------ */
  function fetchJson(url, options) {
    var opts = options ? Object.assign({}, options) : {};
    if (!opts.headers) opts.headers = {};
    if (opts.body !== undefined && typeof opts.body !== "string") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    return global.fetch(url, opts).then(function (resp) {
      return resp.text().then(function (txt) {
        var data = null;
        try {
          data = txt ? JSON.parse(txt) : {};
        } catch (_) {
          data = { ok: false, error: txt || ("HTTP " + resp.status) };
        }
        if (!resp.ok) {
          var err = new Error((data && data.error) || ("Request failed (" + resp.status + ")"));
          err.status = resp.status;
          err.code = data && data.code ? String(data.code) : "";
          err.data = data;
          throw err;
        }
        return data;
      });
    });
  }

  function patchOnboarding(payload) {
    if (!shouldPersistMutations()) {
      return Promise.resolve(runtime.state);
    }
    return fetchJson("/api/onboarding", {
      method: "PATCH",
      body: payload
    }).then(function (data) {
      if (data && typeof data === "object") {
        runtime.state = data;
        if (data.pfp_job) {
          startPfpBanner(data.pfp_job);
        }
      }
      return runtime.state;
    });
  }

  function loadContextData() {
    var tasks = [
      fetchJson("/api/providers").then(function (d) {
        runtime.providersData = d;
      }).catch(function () {
        runtime.providersData = null;
      }),
      fetchJson("/api/den-lead").then(function (d) {
        runtime.denLeadData = d && d.den_lead ? d.den_lead : null;
        if (runtime.denLeadData && !runtime.draft.denLeadHandle) {
          runtime.draft.denLeadHandle = String(runtime.denLeadData.alpha_handle || "");
        }
      }).catch(function () {
        runtime.denLeadData = null;
      }),
      fetchJson("/api/alphas").then(function (d) {
        runtime.alphasData = d && Array.isArray(d.alphas) ? d.alphas : [];
      }).catch(function () {
        runtime.alphasData = [];
      }),
      fetchJson("/api/projects").then(function (d) {
        runtime.projectsData = d && Array.isArray(d.projects) ? d.projects : [];
        if (runtime.projectsData.length > 0 && !runtime.draft.selectedProjectId) {
          runtime.draft.selectedProjectId = String(runtime.projectsData[0].id || "");
          runtime.draft.projectMode = "existing";
        } else if (runtime.projectsData.length === 0) {
          runtime.draft.projectMode = "create";
        }
      }).catch(function () {
        runtime.projectsData = [];
        runtime.draft.projectMode = "create";
      })
    ];
    return Promise.all(tasks);
  }

  /* ------------------------------------------------------------------------
   * Backend state-machine progression helpers
   * ------------------------------------------------------------------------ */
  function ensureAtLeastState(targetState, stepId, extraFields) {
    if (!shouldPersistMutations()) {
      return Promise.resolve(runtime.state);
    }
    var order = [
      "not_started",
      "welcome",
      "den_lead_setup",
      "first_project_pack",
      "first_task_launch",
      "celebration_complete"
    ];
    var current = String((runtime.state && runtime.state.state) || "not_started");
    if (current === "recovery_missing_den_lead") {
      if (targetState === "first_project_pack" || targetState === "first_task_launch" || targetState === "celebration_complete") {
        return patchOnboarding({ state: "first_project_pack", step: "first_project_pack", status: "in_progress" }).then(function () {
          return ensureAtLeastState(targetState, stepId, extraFields);
        });
      }
      return Promise.resolve(runtime.state);
    }
    var curIdx = order.indexOf(current);
    var tgtIdx = order.indexOf(targetState);
    if (curIdx === -1 || tgtIdx === -1 || curIdx >= tgtIdx) {
      if (stepId && extraFields) {
        var mergeBody = Object.assign({ step: stepId }, extraFields);
        return patchOnboarding(mergeBody);
      }
      return Promise.resolve(runtime.state);
    }
    var chain = Promise.resolve();
    for (var i = curIdx + 1; i <= tgtIdx; i += 1) {
      (function (nextState, isFinalTarget) {
        chain = chain.then(function () {
          var body = { state: nextState };
          if (isFinalTarget && stepId) {
            body.step = stepId;
            if (extraFields) {
              Object.assign(body, extraFields);
            }
          }
          return patchOnboarding(body);
        });
      })(order[i], i === tgtIdx);
    }
    return chain;
  }

  /* ------------------------------------------------------------------------
   * Modal & Resume Pill DOM creation
   * ------------------------------------------------------------------------ */
  function ensureDom() {
    if (typeof document === "undefined" || !document.body) return false;
    if (!runtime.modalEl) {
      runtime.liveEl = el("div", {
        className: "ob-sr-only",
        "aria-live": "polite",
        "aria-atomic": "true"
      });
      runtime.progressTextEl = el("div", { className: "ob-stepper-progress-text" });
      runtime.stepperEl = el("ol", {
        className: "ob-stepper",
        "aria-label": "Setup progress"
      });
      runtime.eyebrowEl = el("div", { className: "ob-eyebrow" });
      runtime.titleEl = el("h2", {
        id: TITLE_ID,
        className: "ob-title",
        tabindex: "-1"
      });
      runtime.descEl = el("p", {
        id: DESC_ID,
        className: "ob-desc"
      });
      runtime.bodyEl = el("div", { className: "ob-body" });
      runtime.footerEl = el("footer", { className: "ob-footer" });

      var closeBtn = el("button", {
        type: "button",
        className: "ob-close-btn",
        "aria-label": "Close setup guide",
        title: "Close setup guide",
        onClick: function () {
          handleDismiss();
        }
      }, "×");

      var rail = el("aside", { className: "ob-rail" }, [
        el("div", { className: "ob-brand" }, [
          el("span", { className: "ob-brand-mark", "aria-hidden": "true" }, [
            el("img", { className: "ob-brand-logo", src: "/assets/wolf-favicon.svg", alt: "", width: 28, height: 28, "aria-hidden": "true" })
          ]),
          el("div", { className: "ob-brand-copy" }, [
            el("div", { className: "ob-brand-title" }, "WolfeDen Setup"),
            el("div", { className: "ob-brand-sub" }, "Guided first run")
          ])
        ]),
        runtime.progressTextEl,
        runtime.stepperEl,
        el("div", { className: "ob-rail-footer" },
          "You can pause anytime and resume from the quiet pill in the corner."
        )
      ]);

      var main = el("section", { className: "ob-main" }, [
        el("header", { className: "ob-header" }, [
          el("div", { className: "ob-header-text" }, [
            runtime.eyebrowEl,
            runtime.titleEl,
            runtime.descEl
          ]),
          closeBtn
        ]),
        runtime.bodyEl,
        runtime.footerEl
      ]);

      var dialog = el("div", {
        id: MODAL_ID,
        className: "ob-dialog",
        role: "dialog",
        "aria-modal": "true",
        "aria-labelledby": TITLE_ID,
        "aria-describedby": DESC_ID
      }, [rail, main, runtime.liveEl]);

      runtime.modalEl = el("div", {
        id: "onboardingWizardBackdrop",
        className: "ob-backdrop",
        "aria-hidden": "true"
      }, dialog);

      document.body.appendChild(runtime.modalEl);
    }

    if (!runtime.resumePillEl) {
      var resumeLabel = el("span", { className: "ob-resume-badge", "aria-hidden": "true" }, "●");
      var resumeBtn = el("button", {
        type: "button",
        className: "ob-resume-action",
        onClick: function () {
          open({ resume: true });
        }
      }, [resumeLabel, "Resume Setup"]);

      var dismissPillBtn = el("button", {
        type: "button",
        className: "ob-resume-dismiss",
        "aria-label": "Hide Resume Setup reminder for this session",
        title: "Hide reminder for this session",
        onClick: function () {
          runtime.sessionPillDismissed = true;
          syncResumePill();
        }
      }, "×");

      runtime.resumePillEl = el("div", {
        id: RESUME_PILL_ID,
        className: "ob-resume-pill is-hidden",
        role: "region",
        "aria-label": "Setup reminder"
      }, [resumeBtn, dismissPillBtn]);

      document.body.appendChild(runtime.resumePillEl);
    }
    return true;
  }

  function syncResumePill() {
    if (!runtime.resumePillEl) return;
    var show = shouldShowResumePill(runtime.state, runtime.previewMode);
    runtime.resumePillEl.classList.toggle("is-hidden", !show);
    runtime.resumePillEl.setAttribute("aria-hidden", show ? "false" : "true");
    var actionBtn = runtime.resumePillEl.querySelector(".ob-resume-action");
    if (actionBtn) {
      var isRecovery = runtime.state && runtime.state.state === "recovery_missing_den_lead";
      var labelNode = actionBtn.lastChild;
      if (labelNode && labelNode.nodeType === 3) {
        labelNode.nodeValue = isRecovery ? "Finish Den Lead Setup" : "Resume Setup";
      }
    }
  }

  /* ------------------------------------------------------------------------
   * Step Renderers
   * ------------------------------------------------------------------------ */
  function renderStepper() {
    if (!runtime.stepperEl) return;
    clearNode(runtime.stepperEl);
    var total = STEP_META.length;
    if (runtime.progressTextEl) {
      runtime.progressTextEl.textContent = "Step " + (runtime.stepIndex + 1) + " of " + total + " · " + STEP_META[runtime.stepIndex].shortLabel;
    }
    for (var i = 0; i < total; i += 1) {
      (function (idx) {
        var meta = STEP_META[idx];
        var isCurrent = idx === runtime.stepIndex;
        var isDone = idx < runtime.stepIndex || (runtime.stepIndex === total - 1 && idx === total - 1);
        var itemClass = "ob-step-item" + (isCurrent ? " is-current" : "") + (isDone && !isCurrent ? " is-done" : "");
        var btn = el("button", {
          type: "button",
          className: "ob-step-btn",
          "aria-current": isCurrent ? "step" : false,
          disabled: idx > runtime.stepIndex && !isTerminalState(runtime.state),
          onClick: function () {
            if (idx <= runtime.stepIndex || isTerminalState(runtime.state)) {
              runtime.stepIndex = idx;
              runtime.errorMsg = "";
              renderCurrentStep(true);
            }
          }
        }, [
          el("span", { className: "ob-step-dot", "aria-hidden": "true" }, isDone && !isCurrent ? "✓" : String(idx + 1)),
          el("span", { className: "ob-step-label" }, meta.shortLabel)
        ]);
        runtime.stepperEl.appendChild(el("li", { className: itemClass }, btn));
      })(i);
    }
  }

  function renderWelcomeBody(container) {
    var provSummary = summarizeProviders(runtime.providersData);
    var pillClass = "ob-pill" + (provSummary.tone === "warn" ? " is-warn" : "");

    var currentTraits = Array.isArray(runtime.draft.denLeadTraits) ? runtime.draft.denLeadTraits : [];
    var currentEmoji = runtime.draft.denLeadEmoji || pronounToEmoji(runtime.draft.denLeadPronouns || "he/him");
    var traitCountValid = currentTraits.length >= MIN_TRAITS && currentTraits.length <= MAX_TRAITS;

    var emojiPreviewEl = el("span", {
      id: "obDenLeadEmojiPreview",
      className: "ob-pill is-crown",
      role: "img",
      "aria-label": "Den Lead avatar preview",
      style: "font-size: 1.5rem; min-width: 44px; min-height: 44px; justify-content: center;"
    }, currentEmoji);

    var blurbEl = el("p", { className: "ob-card-copy", id: "obDenLeadBlurb" },
      runtime.draft.denLeadBlurb || "Shape your Den Lead's name, pronouns, and 3–5 signature traits."
    );

    var cycleBtn = el("button", {
      type: "button",
      className: "ob-btn",
      "data-ob-action": "cycle-persona",
      onClick: function () {
        var nextPersona = cycleStarterPersona(runtime.draft.denLeadPersonaId);
        runtime.draft.denLeadPersonaId = nextPersona.id;
        runtime.draft.denLeadName = nextPersona.name;
        runtime.draft.denLeadPronouns = nextPersona.pronouns;
        runtime.draft.denLeadEmoji = nextPersona.emoji;
        runtime.draft.denLeadTraits = nextPersona.traits.slice();
        runtime.draft.denLeadBlurb = nextPersona.blurb;
        runtime.errorMsg = "";
        runtime.infoMsg = "Loaded starter persona: " + nextPersona.name + " " + nextPersona.emoji;
        renderCurrentStep(false);
      }
    }, "Shuffle / Cycle Persona");

    var nameInput = el("input", {
      id: "obDenLeadName",
      type: "text",
      className: "ob-input",
      placeholder: DEFAULT_DEN_LEAD_NAME,
      required: true,
      maxlength: String(MAX_NAME_LENGTH),
      value: runtime.draft.denLeadName !== undefined ? runtime.draft.denLeadName : DEFAULT_DEN_LEAD_NAME,
      onInput: function (ev) {
        runtime.draft.denLeadName = ev.target.value;
      }
    });

    var pronounOptions = PRONOUN_OPTIONS.map(function (opt) {
      return el("option", { value: opt.value }, opt.label + " " + opt.emoji);
    });
    var pronounSelect = el("select", {
      id: "obDenLeadPronouns",
      className: "ob-select",
      onChange: function (ev) {
        var nextPronouns = ev.target.value;
        var nextEmoji = pronounToEmoji(nextPronouns);
        runtime.draft.denLeadPronouns = nextPronouns;
        runtime.draft.denLeadEmoji = nextEmoji;
        emojiPreviewEl.textContent = nextEmoji;
      }
    }, pronounOptions);
    pronounSelect.value = normalizePronouns(runtime.draft.denLeadPronouns) || "he/him";

    var traitCountEl = el("span", {
      id: "obTraitCountStatus",
      className: "ob-pill" + (traitCountValid ? "" : " is-warn"),
      role: "status"
    }, currentTraits.length + " / " + MAX_TRAITS + " traits" + (traitCountValid ? " · Ready" : " · Pick 3–5 traits"));

    var traitChipRow = el("div", {
      id: "obTraitChipList",
      className: "ob-chip-row",
      role: "list",
      "aria-label": "Selected personality traits"
    }, currentTraits.map(function (trait, idx) {
      return el("button", {
        type: "button",
        className: "ob-chip-btn is-selected",
        role: "listitem",
        "data-ob-trait-index": String(idx),
        "aria-label": "Remove trait " + trait,
        onClick: function () {
          var next = runtime.draft.denLeadTraits.slice();
          next.splice(idx, 1);
          runtime.draft.denLeadTraits = next;
          runtime.errorMsg = "";
          renderCurrentStep(false);
        }
      }, trait + " ×");
    }));

    function addTraitFromDraft() {
      var raw = collapseWs(runtime.draft.traitInput || "");
      if (!raw) return;
      if (hasControlOrHtmlChars(raw)) {
        runtime.errorMsg = "Traits must not contain HTML tags or control characters.";
        renderCurrentStep(false);
        return;
      }
      if (raw.length > MAX_TRAIT_LENGTH) {
        runtime.errorMsg = "Each trait must be at most " + MAX_TRAIT_LENGTH + " characters.";
        renderCurrentStep(false);
        return;
      }
      var list = Array.isArray(runtime.draft.denLeadTraits) ? runtime.draft.denLeadTraits.slice() : [];
      if (list.length >= MAX_TRAITS) {
        runtime.errorMsg = "You can pick up to " + MAX_TRAITS + " traits. Remove one to add another.";
        renderCurrentStep(false);
        return;
      }
      var exists = list.some(function (t) { return t.toLowerCase() === raw.toLowerCase(); });
      if (exists) {
        runtime.errorMsg = "Trait already added: " + raw;
        renderCurrentStep(false);
        return;
      }
      list.push(raw);
      runtime.draft.denLeadTraits = list;
      runtime.draft.traitInput = "";
      runtime.errorMsg = "";
      renderCurrentStep(false);
    }

    var traitInput = el("input", {
      id: "obTraitInput",
      type: "text",
      className: "ob-input",
      placeholder: "Add trait (e.g. calm-under-fire, detail-oriented)",
      maxlength: String(MAX_TRAIT_LENGTH),
      value: runtime.draft.traitInput || "",
      onInput: function (ev) {
        runtime.draft.traitInput = ev.target.value;
      },
      onKeydown: function (ev) {
        if (ev.key === "Enter") {
          ev.preventDefault();
          addTraitFromDraft();
        }
      }
    });

    var addTraitBtn = el("button", {
      type: "button",
      className: "ob-btn",
      "data-ob-action": "add-trait",
      onClick: addTraitFromDraft
    }, "Add trait");

    container.appendChild(el("div", { className: "ob-card" }, [
      el("div", { className: "ob-brand-row", style: "justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap;" }, [
        el("div", { style: "display: flex; align-items: center; gap: 12px;" }, [
          emojiPreviewEl,
          el("div", {}, [
            el("h3", { className: "ob-card-title", style: "margin: 0;" }, "Wolfe's Welcome Forge"),
            el("p", { className: "ob-card-copy", id: "obWolfeGreeting", style: "margin: 4px 0 0;" }, WOLFE_GREETING)
          ])
        ]),
        cycleBtn
      ]),
      blurbEl,
      el("div", { className: "ob-field" }, [
        el("label", { className: "ob-label", for: "obDenLeadName" }, "Den Lead name (required)"),
        nameInput
      ]),
      el("div", { className: "ob-field" }, [
        el("label", { className: "ob-label", for: "obDenLeadPronouns" }, "Pronouns (updates avatar emoji)"),
        pronounSelect
      ]),
      el("div", { className: "ob-field" }, [
        el("div", { style: "display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;" }, [
          el("label", { className: "ob-label", for: "obTraitInput", style: "margin: 0;" }, "Personality traits (3–5, hyphenated OK)"),
          traitCountEl
        ]),
        traitChipRow,
        el("div", { style: "display: flex; gap: 8px; flex-wrap: wrap; align-items: center;" }, [
          traitInput,
          addTraitBtn
        ]),
        el("span", { className: "ob-help" }, "Use short labels like calm-under-fire, detail-oriented, or high-agency.")
      ])
    ]));

    container.appendChild(el("div", { className: "ob-card" }, [
      el("h3", { className: "ob-card-title" }, "Environment check"),
      el("div", { className: pillClass, role: "status" }, provSummary.summary),
      provSummary.labels.length > 0
        ? el("div", { className: "ob-runtime-list" }, provSummary.labels.map(function (name) {
            return el("span", { className: "ob-pill is-crown" }, name);
          }))
        : el("p", { className: "ob-card-copy" },
            "WolfeDen works safely in preview mode right now. You can add local or cloud providers in Settings whenever you like."
          )
    ]));

    if (runtime.alphasData.length > 0) {
      var alphaOptions = [
        el("option", { value: "" }, "Use forged Den Lead persona above")
      ];
      var seenHandles = {};
      for (var i = 0; i < runtime.alphasData.length; i += 1) {
        var a = runtime.alphasData[i];
        if (!a || typeof a !== "object") continue;
        var handle = String(a.handle || a.alpha_handle || "").trim();
        if (!handle || seenHandles[handle]) continue;
        seenHandles[handle] = true;
        var label = String(a.name || handle) + " (" + handle + ")";
        alphaOptions.push(el("option", { value: handle }, label));
      }

      var handleSelect = el("select", {
        id: "obDenLeadHandle",
        className: "ob-select",
        onChange: function (ev) {
          runtime.draft.denLeadHandle = ev.target.value;
        }
      }, alphaOptions);
      handleSelect.value = runtime.draft.denLeadHandle || "";

      container.appendChild(el("div", { className: "ob-card" }, [
        el("h3", { className: "ob-card-title" }, "Optional: bind an existing Alpha seat"),
        el("div", { className: "ob-field" }, [
          el("label", { className: "ob-label", for: "obDenLeadHandle" }, "Existing Alpha persona (optional)"),
          handleSelect,
          el("span", { className: "ob-help" }, "You can refine your Den Lead's voice, avatar, and model stack anytime in Settings.")
        ])
      ]));
    }
  }

  function renderProjectBody(container) {
    var hasExisting = runtime.projectsData.length > 0;

    var modeRow = el("div", { className: "ob-chip-row", role: "group", "aria-label": "Project choice" }, [
      hasExisting
        ? el("button", {
            type: "button",
            className: "ob-chip-btn" + (runtime.draft.projectMode === "existing" ? " is-selected" : ""),
            onClick: function () {
              runtime.draft.projectMode = "existing";
              runtime.errorMsg = "";
              renderCurrentStep(false);
            }
          }, "Pick an existing project")
        : null,
      el("button", {
        type: "button",
        className: "ob-chip-btn" + (runtime.draft.projectMode === "create" ? " is-selected" : ""),
        onClick: function () {
          runtime.draft.projectMode = "create";
          runtime.errorMsg = "";
          renderCurrentStep(false);
        }
      }, hasExisting ? "Create a new project" : "Connect a new project")
    ]);
    container.appendChild(modeRow);

    if (hasExisting && runtime.draft.projectMode === "existing") {
      var list = el("div", { className: "ob-project-list" }, runtime.projectsData.map(function (proj) {
        var pid = String(proj.id || "");
        var isSel = pid === runtime.draft.selectedProjectId;
        var cwd = String(proj.root_cwd || proj.cwd || "Workspace folder not set");
        return el("button", {
          type: "button",
          className: "ob-option-btn" + (isSel ? " is-selected" : ""),
          "aria-pressed": isSel ? "true" : "false",
          onClick: function () {
            runtime.draft.selectedProjectId = pid;
            runtime.errorMsg = "";
            renderCurrentStep(false);
          }
        }, [
          el("span", { className: "ob-option-title" }, String(proj.name || pid)),
          el("span", { className: "ob-option-sub" }, cwd)
        ]);
      }));
      container.appendChild(el("div", { className: "ob-card" }, [
        el("h3", { className: "ob-card-title" }, "Your connected projects"),
        list
      ]));
    } else {
      var nameInput = el("input", {
        id: "obProjectName",
        type: "text",
        className: "ob-input",
        placeholder: "e.g. My App, Personal Notes, or Weekend Prototype",
        value: runtime.draft.newProjectName || "",
        onInput: function (ev) {
          runtime.draft.newProjectName = ev.target.value;
          if (runtime.errorMsg) {
            runtime.errorMsg = "";
          }
        }
      });
      var folderInput = el("input", {
        id: "obProjectFolder",
        type: "text",
        className: "ob-input",
        placeholder: "Optional folder path — e.g. C:\\code\\my-app",
        value: runtime.draft.newProjectFolder || "",
        onInput: function (ev) {
          runtime.draft.newProjectFolder = ev.target.value;
        }
      });
      container.appendChild(el("div", { className: "ob-card" }, [
        el("h3", { className: "ob-card-title" }, "Create your first project"),
        el("div", { className: "ob-field" }, [
          el("label", { className: "ob-label", for: "obProjectName" }, "Project name"),
          nameInput,
          el("span", { className: "ob-help" }, "Leave blank only if you choose Skip for now below.")
        ]),
        el("div", { className: "ob-field" }, [
          el("label", { className: "ob-label", for: "obProjectFolder" }, "Workspace folder (optional)"),
          folderInput,
          el("span", { className: "ob-help" }, "Agents stay strictly inside this folder. Sensitive files (.env, SSH keys) remain protected.")
        ])
      ]));
    }
  }

  function renderTaskBody(container) {
    container.appendChild(el("div", { className: "ob-card-grid" }, PACK_ROLES.map(function (role) {
      return el("div", { className: "ob-role-card" }, [
        el("div", { className: "ob-role-kicker" }, role.kicker),
        el("div", { className: "ob-role-name" }, role.name),
        el("div", { className: "ob-role-desc" }, role.desc)
      ]);
    })));

    var chips = el("div", { className: "ob-chip-row", role: "group", "aria-label": "Starter prompts" },
      STARTER_PROMPTS.map(function (promptText) {
        var isSel = runtime.draft.starterIntent === promptText;
        return el("button", {
          type: "button",
          className: "ob-chip-btn" + (isSel ? " is-selected" : ""),
          onClick: function () {
            runtime.draft.starterIntent = promptText;
            var ta = document.getElementById("obStarterIntent");
            if (ta) ta.value = promptText;
            renderCurrentStep(false);
          }
        }, promptText);
      })
    );

    var intentInput = el("textarea", {
      id: "obStarterIntent",
      className: "ob-textarea",
      placeholder: "Describe a small first goal you would like your team to tackle...",
      value: runtime.draft.starterIntent || "",
      onInput: function (ev) {
        runtime.draft.starterIntent = ev.target.value;
      }
    });

    container.appendChild(el("div", { className: "ob-card" }, [
      el("h3", { className: "ob-card-title" }, "Pick a starter goal (optional)"),
      el("p", { className: "ob-card-copy" },
        "Choose a friendly first prompt to save for your team. Nothing runs until you ask inside your workspace."
      ),
      chips,
      el("div", { className: "ob-field" }, [
        el("label", { className: "ob-label", for: "obStarterIntent" }, "Your first goal"),
        intentInput,
        el("span", { className: "ob-help" }, "Prefer to jump right in? Click Skip straight to my Den to pause onboarding and resume anytime.")
      ])
    ]));
  }

  function renderCelebrationBody(container) {
    var st = runtime.state || {};
    var steps = st.steps && typeof st.steps === "object" ? st.steps : {};
    var dlStep = steps.den_lead_setup || {};
    var projStep = steps.first_project_pack || {};
    var taskStep = steps.first_task_launch || {};
    var provSummary = summarizeProviders(runtime.providersData);

    var dlLabel = String(
      runtime.draft.denLeadName ||
      dlStep.alpha_handle ||
      (runtime.denLeadData && runtime.denLeadData.alpha_handle) ||
      "Default Den Lead"
    );
    var projLabel = String(
      projStep.project_name ||
      runtime.draft.newProjectName ||
      findSelectedProjectName() ||
      "Ready to connect anytime"
    );
    var taskLabel = String(
      taskStep.intent ||
      runtime.draft.starterIntent ||
      "Starter goal saved"
    );

    container.appendChild(el("div", { className: "ob-celebrate-hero", role: "status" }, [
      el("span", { className: "ob-celebrate-badge" }, "✓ Setup complete"),
      el("h3", { className: "ob-celebrate-heading" }, "Welcome home — your Den is ready."),
      el("p", { className: "ob-celebrate-sub" },
        "Your preferences are saved. You can replay this guided tour anytime via Settings or by visiting /?onboarding=1."
      )
    ]));

    container.appendChild(el("div", { className: "ob-summary-grid" }, [
      el("div", { className: "ob-role-card" }, [
        el("div", { className: "ob-role-kicker" }, "Den Lead"),
        el("div", { className: "ob-role-name" }, dlLabel),
        el("div", { className: "ob-role-desc" }, "Coordinates your workspace and team priorities.")
      ]),
      el("div", { className: "ob-role-card" }, [
        el("div", { className: "ob-role-kicker" }, "Environment"),
        el("div", { className: "ob-role-name" }, provSummary.availableCount > 0 ? (provSummary.availableCount + " ready") : "Ready to connect"),
        el("div", { className: "ob-role-desc" }, provSummary.summary)
      ]),
      el("div", { className: "ob-role-card" }, [
        el("div", { className: "ob-role-kicker" }, "First Project"),
        el("div", { className: "ob-role-name" }, projLabel),
        el("div", { className: "ob-role-desc" }, "Keeps your code, tasks, and reviews together.")
      ]),
      el("div", { className: "ob-role-card" }, [
        el("div", { className: "ob-role-kicker" }, "Starter Goal"),
        el("div", { className: "ob-role-name" }, "Saved for launch"),
        el("div", { className: "ob-role-desc" }, taskLabel)
      ])
    ]));
  }

  function findSelectedProjectName() {
    var targetId = runtime.draft.selectedProjectId;
    if (!targetId) return "";
    for (var i = 0; i < runtime.projectsData.length; i += 1) {
      var p = runtime.projectsData[i];
      if (p && String(p.id || "") === targetId) {
        return String(p.name || p.id || "");
      }
    }
    return "";
  }

  function renderFooter() {
    if (!runtime.footerEl) return;
    clearNode(runtime.footerEl);

    var left = el("div", { className: "ob-footer-left" });
    var right = el("div", { className: "ob-footer-right" });

    if (runtime.stepIndex < 3) {
      left.appendChild(el("button", {
        type: "button",
        className: "ob-btn ob-btn-ghost",
        disabled: runtime.busy,
        onClick: function () {
          handleDismiss();
        }
      }, "I'll explore on my own"));
    }

    if (runtime.stepIndex === 0) {
      right.appendChild(el("button", {
        type: "button",
        className: "ob-btn ob-btn-primary",
        "data-ob-action": "next",
        disabled: runtime.busy,
        onClick: function () {
          advanceFromWelcome();
        }
      }, runtime.busy ? "Saving..." : "Continue to Project"));
    } else if (runtime.stepIndex === 1) {
      right.appendChild(el("button", {
        type: "button",
        className: "ob-btn",
        disabled: runtime.busy,
        onClick: function () {
          runtime.stepIndex = 0;
          runtime.errorMsg = "";
          renderCurrentStep(true);
        }
      }, "Back"));
      right.appendChild(el("button", {
        type: "button",
        className: "ob-btn",
        "data-ob-action": "skip-project",
        disabled: runtime.busy,
        onClick: function () {
          advanceFromProject(true);
        }
      }, "Skip for now"));
      right.appendChild(el("button", {
        type: "button",
        className: "ob-btn ob-btn-primary",
        "data-ob-action": "next",
        disabled: runtime.busy,
        onClick: function () {
          advanceFromProject(false);
        }
      }, runtime.busy ? "Saving..." : "Continue to First Task"));
    } else if (runtime.stepIndex === 2) {
      right.appendChild(el("button", {
        type: "button",
        className: "ob-btn",
        disabled: runtime.busy,
        onClick: function () {
          runtime.stepIndex = 1;
          runtime.errorMsg = "";
          renderCurrentStep(true);
        }
      }, "Back"));
      right.appendChild(el("button", {
        type: "button",
        className: "ob-btn",
        "data-ob-action": "skip-to-den",
        disabled: runtime.busy,
        onClick: function () {
          skipFirstTaskToDen();
        }
      }, "Skip straight to my Den"));
      right.appendChild(el("button", {
        type: "button",
        className: "ob-btn ob-btn-primary",
        "data-ob-action": "complete",
        disabled: runtime.busy,
        onClick: function () {
          completeFirstTask();
        }
      }, runtime.busy ? "Finishing..." : "Save & Finish Setup"));
    } else {
      right.appendChild(el("button", {
        type: "button",
        className: "ob-btn ob-btn-primary",
        "data-ob-action": "enter",
        onClick: function () {
          enterWolfeDen();
        }
      }, "Enter WolfeDen"));
    }

    runtime.footerEl.appendChild(left);
    runtime.footerEl.appendChild(right);
  }

  function renderCurrentStep(moveFocus) {
    if (!ensureDom()) return;
    var meta = STEP_META[runtime.stepIndex] || STEP_META[0];
    if (runtime.eyebrowEl) runtime.eyebrowEl.textContent = meta.eyebrow;
    if (runtime.titleEl) runtime.titleEl.textContent = meta.title;
    if (runtime.descEl) runtime.descEl.textContent = meta.desc;
    if (runtime.liveEl) {
      runtime.liveEl.textContent = "Step " + (runtime.stepIndex + 1) + " of " + STEP_META.length + ": " + meta.title;
    }
    renderStepper();

    clearNode(runtime.bodyEl);
    if (runtime.errorMsg) {
      runtime.bodyEl.appendChild(el("div", {
        className: "ob-alert",
        role: "alert"
      }, runtime.errorMsg));
    }
    if (runtime.infoMsg) {
      runtime.bodyEl.appendChild(el("div", {
        className: "ob-alert is-ok",
        role: "status"
      }, runtime.infoMsg));
    }

    if (runtime.stepIndex === 0) {
      renderWelcomeBody(runtime.bodyEl);
    } else if (runtime.stepIndex === 1) {
      renderProjectBody(runtime.bodyEl);
    } else if (runtime.stepIndex === 2) {
      renderTaskBody(runtime.bodyEl);
    } else {
      renderCelebrationBody(runtime.bodyEl);
    }

    renderFooter();
    if (moveFocus && runtime.titleEl && typeof runtime.titleEl.focus === "function") {
      try {
        runtime.titleEl.focus();
      } catch (_) {}
    }
  }

  /* ------------------------------------------------------------------------
   * Step Actions
   * ------------------------------------------------------------------------ */
  function advanceFromWelcome() {
    if (runtime.busy) return;
    runtime.errorMsg = "";
    runtime.infoMsg = "";

    var check = validateForgeSubmission({
      name: runtime.draft.denLeadName,
      pronouns: runtime.draft.denLeadPronouns,
      emoji: runtime.draft.denLeadEmoji,
      traits: runtime.draft.denLeadTraits,
      persona_id: runtime.draft.denLeadPersonaId
    });
    if (!check.ok) {
      runtime.errorMsg = check.error;
      renderCurrentStep(false);
      return;
    }

    var forgeProfile = check.profile;
    var selectedHandle = String(runtime.draft.denLeadHandle || "").trim();
    var handle = selectedHandle || deriveAlphaHandle(forgeProfile.name);
    var enrichedProfile = Object.assign({}, forgeProfile, { alpha_handle: handle });
    runtime.lastForgeProfile = enrichedProfile;
    persistForgeProfile(enrichedProfile);

    runtime.busy = true;
    renderFooter();

    var p = runtime.initPromise ? runtime.initPromise.catch(function () {}) : Promise.resolve();

    if (shouldPersistMutations()) {
      var dlKey = (runtime.state.steps && runtime.state.steps.den_lead_setup && runtime.state.steps.den_lead_setup.client_key) || makeClientKey();
      p = p
        .then(function () {
          return ensureAtLeastState("welcome", "welcome", { status: "done" });
        })
        .then(function () {
          return ensureAtLeastState("den_lead_setup", "den_lead_setup", {
            status: "in_progress",
            client_key: dlKey,
            alpha_handle: selectedHandle || handle
          });
        });

      var alphaExists = runtime.alphasData.some(function (a) {
        return a && String(a.handle || a.alpha_handle || "").trim().toLowerCase() === handle.toLowerCase();
      });
      if (!selectedHandle && !alphaExists) {
        p = p.then(function () {
          return fetchJson("/api/alphas", {
            method: "POST",
            body: {
              handle: handle,
              name: forgeProfile.name,
              gender: pronounsToGender(forgeProfile.pronouns),
              traits: forgeProfile.traits,
              pronouns: forgeProfile.pronouns,
              emoji: forgeProfile.emoji
            }
          }).then(function (resp) {
            if (resp && resp.alpha) {
              runtime.alphasData = runtime.alphasData.concat([resp.alpha]);
            }
          }).catch(function () {
            /* Keep onboarding unblocked if alpha registration is unavailable on a minimal sandbox */
          });
        });
      }

      var patchHandle = selectedHandle || handle;
      if (patchHandle && (!runtime.denLeadData || runtime.denLeadData.alpha_handle !== patchHandle)) {
        p = p.then(function () {
          return fetchJson("/api/den-lead", {
            method: "PATCH",
            body: { alpha_handle: patchHandle }
          }).then(function (resp) {
            if (resp && resp.den_lead) runtime.denLeadData = resp.den_lead;
          }).catch(function () {
            /* Keep onboarding unblocked if persona patch fails on a minimal sandbox */
          });
        });
      }

      p = p
        .then(function () {
          return patchOnboarding({
            step: "den_lead_setup",
            status: "done",
            alpha_handle: patchHandle
          });
        })
        .then(function () {
          var projKey = (runtime.state.steps && runtime.state.steps.first_project_pack && runtime.state.steps.first_project_pack.client_key) || makeClientKey();
          return ensureAtLeastState("first_project_pack", "first_project_pack", {
            status: "in_progress",
            client_key: projKey,
            project_slug: deriveProjectSlug(projKey)
          });
        });
    }

    p.then(function () {
      runtime.busy = false;
      triggerDenLeadShift1Redirect(enrichedProfile, { navigate: false });
      runtime.stepIndex = 1;
      renderCurrentStep(true);
    }).catch(function (err) {
      runtime.busy = false;
      runtime.errorMsg = err && err.message ? err.message : "Could not save this step. Please try again.";
      renderCurrentStep(false);
    });
  }

  function advanceFromProject(skipCreate) {
    if (runtime.busy) return;
    runtime.busy = true;
    runtime.errorMsg = "";
    runtime.infoMsg = "";
    renderFooter();

    var chosenId = "";
    var chosenName = "";
    var chosenSlug = "";
    var chosenFolder = "";

    var createPromise = Promise.resolve();

    if (!skipCreate) {
      if (runtime.draft.projectMode === "existing" && runtime.projectsData.length > 0) {
        if (!runtime.draft.selectedProjectId) {
          runtime.busy = false;
          runtime.errorMsg = "Select a project or switch to Create a new project.";
          renderCurrentStep(false);
          return;
        }
        chosenId = runtime.draft.selectedProjectId;
        chosenName = findSelectedProjectName();
        for (var i = 0; i < runtime.projectsData.length; i += 1) {
          var existing = runtime.projectsData[i];
          if (existing && String(existing.id || "") === chosenId) {
            chosenSlug = String(existing.slug || "");
            chosenFolder = String(existing.root_cwd || existing.cwd || "");
            break;
          }
        }
      } else {
        var newName = String(runtime.draft.newProjectName || "").trim();
        var newFolder = String(runtime.draft.newProjectFolder || "").trim();
        if (!newName) {
          runtime.busy = false;
          runtime.errorMsg = "Enter a project name, or click Skip for now to connect one later.";
          renderCurrentStep(false);
          var inputEl = document.getElementById("obProjectName");
          if (inputEl && typeof inputEl.focus === "function") inputEl.focus();
          return;
        }
        chosenName = newName;
        chosenFolder = newFolder;

        if (shouldPersistMutations()) {
          var projKey = (runtime.state.steps && runtime.state.steps.first_project_pack && runtime.state.steps.first_project_pack.client_key) || makeClientKey();
          var requestedSlug = deriveProjectSlug(projKey);
          var createBody = {
            name: newName,
            slug: requestedSlug
          };
          if (newFolder) {
            createBody.root_cwd = newFolder;
          }
          createPromise = fetchJson("/api/projects", {
            method: "POST",
            body: createBody
          }).then(function (resp) {
            var created = resp && resp.project ? resp.project : {};
            chosenId = String(created.id || "");
            chosenSlug = String(created.slug || requestedSlug);
            chosenFolder = String(created.root_cwd || newFolder || "");
            if (Array.isArray(resp && resp.projects)) {
              runtime.projectsData = resp.projects;
            }
          });
        }
      }
    }

    createPromise.then(function () {
      if (!shouldPersistMutations()) return null;
      return patchOnboarding({
        step: "first_project_pack",
        status: "done",
        project_name: chosenName,
        created_project_id: chosenId,
        created_project_slug: chosenSlug,
        workspace_folder: chosenFolder
      }).then(function () {
        var taskKey = (runtime.state.steps && runtime.state.steps.first_task_launch && runtime.state.steps.first_task_launch.client_key) || makeClientKey();
        return ensureAtLeastState("first_task_launch", "first_task_launch", {
          status: "in_progress",
          client_key: taskKey
        });
      });
    }).then(function () {
      runtime.busy = false;
      runtime.stepIndex = 2;
      renderCurrentStep(true);
    }).catch(function (err) {
      runtime.busy = false;
      runtime.errorMsg = err && err.message ? err.message : "Could not save your project choice. Please try again.";
      renderCurrentStep(false);
    });
  }

  function skipFirstTaskToDen() {
    if (runtime.busy) return;
    runtime.busy = true;
    runtime.errorMsg = "";
    renderFooter();

    var p = shouldPersistMutations()
      ? ensureAtLeastState("first_task_launch", "first_task_launch", {
          status: "skipped",
          intent: String(runtime.draft.starterIntent || "").trim()
        }).then(function () {
          return patchOnboarding({ dismissed: true });
        })
      : Promise.resolve();

    p.then(function () {
      runtime.busy = false;
      runtime.sessionPillDismissed = false;
      close({ preserveDismissed: true });
    }).catch(function (err) {
      runtime.busy = false;
      runtime.errorMsg = err && err.message ? err.message : "Could not pause setup right now.";
      renderCurrentStep(false);
    });
  }

  function completeFirstTask() {
    if (runtime.busy) return;
    runtime.busy = true;
    runtime.errorMsg = "";
    renderFooter();

    var intent = String(runtime.draft.starterIntent || "").trim() || STARTER_PROMPTS[0];
    var p = runtime.initPromise ? runtime.initPromise.catch(function () {}) : Promise.resolve();

    if (shouldPersistMutations()) {
      p = ensureAtLeastState("first_task_launch", "first_task_launch", {
        status: "done",
        intent: intent
      })
        .then(function () {
          return patchOnboarding({
            state: "celebration_complete",
            step: "celebration_complete",
            status: "done",
            dismissed: false
          });
        });
    }

    p.then(function () {
      runtime.busy = false;
      runtime.stepIndex = 3;
      renderCurrentStep(true);
    }).catch(function (err) {
      runtime.busy = false;
      runtime.errorMsg = err && err.message ? err.message : "Could not complete onboarding. Please try again.";
      renderCurrentStep(false);
    });
  }

  function enterWolfeDen() {
    clearOnboardingUrlFlags();
    runtime.previewMode = false;
    var redirectProfile = runtime.lastForgeProfile || (runtime.pendingRedirect ? runtime.pendingRedirect : null);
    close({ preserveDismissed: true });
    if (redirectProfile) {
      triggerDenLeadShift1Redirect(redirectProfile, { navigate: true });
    }
  }

  function handleDismiss() {
    if (runtime.busy) return;
    if (runtime.stepIndex === 3) {
      enterWolfeDen();
      return;
    }
    var p = (runtime.initPromise ? runtime.initPromise.catch(function () {}) : Promise.resolve())
      .then(function () {
        return shouldPersistMutations()
          ? patchOnboarding({ dismissed: true }).catch(function () { return runtime.state; })
          : runtime.state;
      });

    p.then(function () {
      runtime.sessionPillDismissed = false;
      runtime.previewMode = false;
      close({ preserveDismissed: true });
    });
  }

  /* ------------------------------------------------------------------------
   * Keyboard Focus Trap & Escape Handling
   * ------------------------------------------------------------------------ */
  function getFocusableElements() {
    if (!runtime.modalEl) return [];
    var selector = 'button:not([disabled]), a[href], input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])';
    var nodes = runtime.modalEl.querySelectorAll(selector);
    var out = [];
    for (var i = 0; i < nodes.length; i += 1) {
      var n = nodes[i];
      if (n.offsetParent !== null) out.push(n);
    }
    return out;
  }

  function onKeyDown(ev) {
    if (!runtime.isOpen) return;
    if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation();
      handleDismiss();
      return;
    }
    if (ev.key === "Tab") {
      var focusable = getFocusableElements();
      if (focusable.length === 0) return;
      var first = focusable[0];
      var last = focusable[focusable.length - 1];
      var active = document.activeElement;
      if (ev.shiftKey) {
        if (active === first || !runtime.modalEl.contains(active)) {
          ev.preventDefault();
          last.focus();
        }
      } else if (active === last || !runtime.modalEl.contains(active)) {
        ev.preventDefault();
        first.focus();
      }
    }
  }

  /* ------------------------------------------------------------------------
   * Public API
   * ------------------------------------------------------------------------ */
  function open(opts) {
    var options = opts && typeof opts === "object" ? opts : {};
    if (!ensureDom()) return Promise.resolve(runtime.state);

    runtime.lastFocusEl = document.activeElement || null;
    if (typeof options.onDenLeadRedirect === "function") {
      runtime.redirectHandler = options.onDenLeadRedirect;
    }
    runtime.previewMode = Boolean(options.preview || hasOnboardingQueryParam() || hasOnboardingHash());
    runtime.errorMsg = "";
    runtime.infoMsg = "";

    var ensureState = runtime.state ? Promise.resolve(runtime.state) : refresh();
    return ensureState.then(function () {
      if (typeof options.step === "number" && options.step >= 0 && options.step < STEP_META.length) {
        runtime.stepIndex = options.step;
      } else if (runtime.previewMode && isTerminalState(runtime.state)) {
        runtime.stepIndex = 0;
      } else {
        runtime.stepIndex = stepIndexFromBackend(runtime.state);
      }

      var pInit = Promise.resolve();
      if (options.resume && shouldPersistMutations() && runtime.state.dismissed) {
        pInit = pInit.then(function () {
          return patchOnboarding({ dismissed: false }).catch(function () {});
        });
      }
      if (shouldPersistMutations() && runtime.state.state === "not_started") {
        pInit = pInit.then(function () {
          return patchOnboarding({ state: "welcome", step: "welcome", status: "in_progress" }).catch(function () {});
        });
      }

      runtime.initPromise = pInit;
      runtime.isOpen = true;
      runtime.modalEl.classList.add("is-open");
      runtime.modalEl.setAttribute("aria-hidden", "false");
      document.body.classList.add("ob-scroll-locked");
      syncResumePill();
      renderCurrentStep(true);

      loadContextData().then(function () {
        if (!runtime.isOpen) return;
        var active = document.activeElement;
        var restoreId = active && runtime.bodyEl && runtime.bodyEl.contains(active) && active.id ? active.id : "";
        renderCurrentStep(false);
        if (restoreId) {
          var nextEl = document.getElementById(restoreId);
          if (nextEl && typeof nextEl.focus === "function") {
            try { nextEl.focus(); } catch (_) {}
          }
        }
      });

      return runtime.state;
    });
  }

  function close() {
    if (!runtime.modalEl) return;
    runtime.isOpen = false;
    runtime.modalEl.classList.remove("is-open");
    runtime.modalEl.setAttribute("aria-hidden", "true");
    document.body.classList.remove("ob-scroll-locked");
    syncResumePill();
    if (runtime.lastFocusEl && typeof runtime.lastFocusEl.focus === "function") {
      try {
        runtime.lastFocusEl.focus();
      } catch (_) {}
    }
    runtime.lastFocusEl = null;
  }

  function refresh() {
    return fetchJson("/api/onboarding").then(function (data) {
      runtime.state = data;
      syncResumePill();
      return data;
    }).catch(function () {
      return runtime.state;
    });
  }

  function getState() {
    return runtime.state ? Object.assign({}, runtime.state) : null;
  }

  function boot() {
    if (runtime.initialized) return;
    runtime.initialized = true;
    ensureDom();
    resumePfpBanner();
    document.addEventListener("keydown", onKeyDown, true);
    if (global && typeof global.addEventListener === "function") {
      global.addEventListener("hashchange", function () {
        if (hasOnboardingHash()) {
          open({ preview: true, step: 0 });
        }
      });
    }

    var forcePreview = hasOnboardingQueryParam() || hasOnboardingHash();
    refresh().then(function (data) {
      if (!data) return;
      if (shouldAutoOpen(data, forcePreview)) {
        open({ preview: forcePreview, step: forcePreview && isTerminalState(data) ? 0 : undefined });
      } else {
        syncResumePill();
      }
    });
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", boot, { once: true });
    } else {
      boot();
    }
  }

  return {
    open: open,
    close: close,
    refresh: refresh,
    getState: getState,
    _internal: {
      WOLFE_GREETING: WOLFE_GREETING,
      DEFAULT_DEN_LEAD_NAME: DEFAULT_DEN_LEAD_NAME,
      DEFAULT_EMOJI: DEFAULT_EMOJI,
      SHIFT_1_REDIRECT: SHIFT_1_REDIRECT,
      PRONOUN_EMOJI_MAP: PRONOUN_EMOJI_MAP,
      STARTER_PERSONAS: STARTER_PERSONAS,
      makeClientKey: makeClientKey,
      deriveProjectSlug: deriveProjectSlug,
      deriveAlphaHandle: deriveAlphaHandle,
      pronounsToGender: pronounsToGender,
      pronounToEmoji: pronounToEmoji,
      validateTraits: validateTraits,
      cycleStarterPersona: cycleStarterPersona,
      validateForgeSubmission: validateForgeSubmission,
      shouldAutoOpen: shouldAutoOpen,
      shouldShowResumePill: shouldShowResumePill,
      summarizeProviders: summarizeProviders,
      PFP_JOB_STORAGE_KEY: PFP_JOB_STORAGE_KEY,
      PFP_BANNER_SRC: PFP_BANNER_SRC,
      persistPfpJob: persistPfpJob,
      readPendingPfpJob: readPendingPfpJob,
      clearPfpJob: clearPfpJob,
      startPfpBanner: startPfpBanner,
      resumePfpBanner: resumePfpBanner,
      injectPfpBannerScript: injectPfpBannerScript
    }
  };
});
