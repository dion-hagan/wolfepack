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
      denLeadName: "",
      projectMode: "existing",
      selectedProjectId: "",
      newProjectName: "",
      newProjectFolder: "",
      starterIntent: STARTER_PROMPTS[0]
    },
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
          el("span", { className: "ob-brand-mark", "aria-hidden": "true" }, "W"),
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

    container.appendChild(el("div", { className: "ob-card-grid" }, [
      el("div", { className: "ob-role-card" }, [
        el("div", { className: "ob-role-kicker" }, "Calm overview"),
        el("div", { className: "ob-role-name" }, "One home base"),
        el("div", { className: "ob-role-desc" }, "See your active conversations, projects, and tasks side by side.")
      ]),
      el("div", { className: "ob-role-card" }, [
        el("div", { className: "ob-role-kicker" }, "Safe boundaries"),
        el("div", { className: "ob-role-name" }, "You stay in control"),
        el("div", { className: "ob-role-desc" }, "Agents only touch files inside the project folders you connect.")
      ]),
      el("div", { className: "ob-role-card" }, [
        el("div", { className: "ob-role-kicker" }, "Zero lock-in"),
        el("div", { className: "ob-role-name" }, "Local or cloud"),
        el("div", { className: "ob-role-desc" }, "Mix free local models with your favorite cloud assistants anytime.")
      ])
    ]));

    var alphaOptions = [
      el("option", { value: "" }, "Keep default Den Lead")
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

    var nameInput = el("input", {
      id: "obDenLeadName",
      type: "text",
      className: "ob-input",
      placeholder: "Optional — e.g. Sara, Atlas, or leave blank",
      value: runtime.draft.denLeadName || "",
      onInput: function (ev) {
        runtime.draft.denLeadName = ev.target.value;
      }
    });

    container.appendChild(el("div", { className: "ob-card" }, [
      el("h3", { className: "ob-card-title" }, "Meet your Den Lead"),
      el("p", { className: "ob-card-copy" },
        "Your Den Lead is your calm, coordinating partner across every project. Confirm a persona or keep the default and move right ahead."
      ),
      runtime.alphasData.length > 0
        ? el("div", { className: "ob-field" }, [
            el("label", { className: "ob-label", for: "obDenLeadHandle" }, "Den Lead persona (optional)"),
            handleSelect
          ])
        : null,
      el("div", { className: "ob-field" }, [
        el("label", { className: "ob-label", for: "obDenLeadName" }, "Preferred nickname or voice note (optional)"),
        nameInput,
        el("span", { className: "ob-help" }, "You can refine your Den Lead's voice, avatar, and model stack anytime in Settings.")
      ])
    ]));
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
    runtime.busy = true;
    runtime.errorMsg = "";
    runtime.infoMsg = "";
    renderFooter();

    var handle = String(runtime.draft.denLeadHandle || "").trim();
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
            alpha_handle: handle
          });
        });

      if (handle && (!runtime.denLeadData || runtime.denLeadData.alpha_handle !== handle)) {
        p = p.then(function () {
          return fetchJson("/api/den-lead", {
            method: "PATCH",
            body: { alpha_handle: handle }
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
            alpha_handle: handle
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
    close({ preserveDismissed: true });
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
      makeClientKey: makeClientKey,
      deriveProjectSlug: deriveProjectSlug,
      shouldAutoOpen: shouldAutoOpen,
      shouldShowResumePill: shouldShowResumePill,
      summarizeProviders: summarizeProviders
    }
  };
});
