/* Bounded Memory (USER.md + MEMORY.md) & Skill Curator UI controller (extracted in wp-0my.1).
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfeDenMemorySkills`` so ``index.html`` can initialize the view
 * while preserving ``window._fetchMemoryAndSkills`` and all DOM hooks.
 */
(function (global) {
  "use strict";

  function defaultEsc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function approxTokensClient(txt) {
    const s = String(txt || "").trim();
    if (!s) return 0;
    const chars = s.length / 4.0;
    const words = (s.match(/[A-Za-z0-9_]+|[^\sA-Za-z0-9_]/g) || []).length * 1.15;
    return Math.max(1, Math.ceil((chars + words) / 2.0));
  }

  /* --- Shared async-UX adapter (wp-fat.7) ------------------------------
   * Prefers window.WolfeDenAsyncUX (/js/async-ux.js) when it is loaded and
   * degrades to plain fetch with the same structured result contract when it
   * is not, so this view keeps working standalone. None of these helpers
   * throw: every failure resolves to a structured result.
   * ------------------------------------------------------------------- */
  function asyncUX() {
    const g = (typeof window !== "undefined" && window) ? window : (typeof globalThis !== "undefined" ? globalThis : null);
    return (g && g.WolfeDenAsyncUX) || null;
  }

  function fetchJson(url, opts, timeoutMs) {
    const ux = asyncUX();
    if (ux && typeof ux.apiFetchJson === "function") return ux.apiFetchJson(url, opts, timeoutMs);
    const init = opts && typeof opts === "object" ? opts : {};
    if (typeof fetch !== "function") {
      return Promise.resolve({ ok: false, status: 0, data: null, error: "Network error — unable to reach WolfeDen server.", errorKind: "network", timedOut: false, aborted: false });
    }
    return Promise.resolve().then(function () { return fetch(url, init); }).then(function (res) {
      if (res.status === 204) return { ok: true, status: res.status, data: {}, error: "", errorKind: "", timedOut: false, aborted: false };
      return res.text().then(function (text) {
        let parsed = null;
        const trimmed = String(text || "").trim();
        if (trimmed) { try { parsed = JSON.parse(trimmed); } catch (_) { parsed = null; } }
        if (res.ok) {
          if (!trimmed) return { ok: true, status: res.status, data: {}, error: "", errorKind: "", timedOut: false, aborted: false };
          if (parsed === null) return { ok: false, status: res.status, data: null, error: "Invalid JSON response from server.", errorKind: "parse", timedOut: false, aborted: false };
          return { ok: true, status: res.status, data: parsed, error: "", errorKind: "", timedOut: false, aborted: false };
        }
        return {
          ok: false,
          status: res.status,
          data: parsed,
          error: (parsed && (parsed.error || parsed.message)) || ("HTTP " + res.status),
          errorKind: res.status === 404 ? "not_found" : "http",
          code: (parsed && parsed.code) || "",
          timedOut: false,
          aborted: false,
        };
      }, function () {
        return { ok: false, status: 0, data: null, error: "Network error — unable to reach WolfeDen server.", errorKind: "network", timedOut: false, aborted: false };
      });
    }).catch(function (err) {
      if (init.signal && init.signal.aborted) return { ok: false, status: 0, data: null, error: "Request cancelled", errorKind: "aborted", timedOut: false, aborted: true };
      return { ok: false, status: 0, data: null, error: (err && err.message) || "Network error — unable to reach WolfeDen server.", errorKind: "network", timedOut: false, aborted: false };
    });
  }

  function buttonBusy(el, fn, opts) {
    const ux = asyncUX();
    if (ux && typeof ux.withButtonBusy === "function") return ux.withButtonBusy(el, fn, opts);
    if (!el || typeof fn !== "function") return Promise.resolve({ ok: false, skipped: true });
    if (typeof el.getAttribute === "function" && el.getAttribute("aria-busy") === "true") return Promise.resolve({ ok: false, skipped: true });
    const prevDisabled = Boolean(el.disabled);
    el.disabled = true;
    if (typeof el.setAttribute === "function") el.setAttribute("aria-busy", "true");
    return Promise.resolve().then(function () { return fn(undefined); }).then(function (res) {
      el.disabled = prevDisabled;
      if (typeof el.removeAttribute === "function") el.removeAttribute("aria-busy");
      return res;
    }, function (err) {
      el.disabled = prevDisabled;
      if (typeof el.removeAttribute === "function") el.removeAttribute("aria-busy");
      return { ok: false, error: String((err && err.message) || err || "Action failed"), errorKind: "throw", thrown: true, skipped: false };
    });
  }

  function makeLoader(name) {
    const ux = asyncUX();
    if (ux && typeof ux.createMonotonicLoader === "function") return ux.createMonotonicLoader(name);
    let seq = 0;
    let activeAc = null;
    function safeAbort() {
      if (activeAc) { try { activeAc.abort(); } catch (_) {} }
      activeAc = null;
    }
    return {
      name: String(name == null ? "loader" : name),
      next: function () {
        safeAbort();
        seq += 1;
        const mySeq = seq;
        const ac = (typeof AbortController === "function") ? new AbortController() : null;
        const myAc = ac;
        activeAc = ac;
        return {
          seq: mySeq,
          signal: ac ? ac.signal : undefined,
          isCurrent: function () { return mySeq === seq; },
          finish: function () { if (mySeq === seq && activeAc === myAc) activeAc = null; },
        };
      },
      abort: function () { safeAbort(); seq += 1; },
      isCurrent: function (s) { return s === seq; },
      inFlight: function () { return activeAc !== null; },
      currentSeq: function () { return seq; },
    };
  }

  function showErrToast(msg) {
    const text = String(msg == null ? "" : msg);
    if (!text) return;
    const ux = asyncUX();
    if (ux && typeof ux.showAsyncToast === "function") { ux.showAsyncToast(text, { kind: "error" }); return; }
    if (typeof alert === "function") { try { alert(text); } catch (_) {} return; }
    if (typeof console !== "undefined" && typeof console.warn === "function") console.warn("[wolfeden] " + text);
  }

  function showStatusToast(msg, kind) {
    const text = String(msg == null ? "" : msg);
    if (!text) return;
    const ux = asyncUX();
    if (ux && typeof ux.showAsyncToast === "function") {
      ux.showAsyncToast(text, { kind: kind === "ok" || kind === "warn" ? kind : "error" });
    }
  }

  /* --- Repo-default preview & reset confirmation helpers (wp-36c.6) ----- */
  const RESET_KINDS = ["rules", "user", "memory"];
  const VALID_RESET_MODES = ["default", "clear"];
  const DOC_META = {
    rules: { kind: "rules", filename: "RULES.md", label: "RULES.md" },
    user: { kind: "user", filename: "USER.md", label: "USER.md" },
    memory: { kind: "memory", filename: "MEMORY.md", label: "MEMORY.md" },
  };
  const PREVIEW_MAX_LINES = 8;
  const PREVIEW_MAX_CHARS = 480;
  const ALL_PREVIEW_PER_DOC_CHARS = 160;

  function truncatePreview(text, maxLines, maxChars) {
    const lineCap = Math.max(1, Number(maxLines) || PREVIEW_MAX_LINES);
    const charCap = Math.max(20, Number(maxChars) || PREVIEW_MAX_CHARS);
    const normalized = String(text == null ? "" : text).replace(/\r\n/g, "\n").trim();
    if (!normalized) return "(empty)";
    const lines = normalized.split("\n");
    let clipped = false;
    let out = lines.slice(0, lineCap).join("\n");
    if (lines.length > lineCap) clipped = true;
    if (out.length > charCap) {
      out = out.slice(0, charCap).trimEnd();
      clipped = true;
    }
    return clipped ? (out + "\n… (truncated)") : out;
  }

  function extractDefaultsMap(defaultsData) {
    if (!defaultsData || typeof defaultsData !== "object") return null;
    if (defaultsData.defaults && typeof defaultsData.defaults === "object") return defaultsData.defaults;
    return defaultsData;
  }

  function buildResetConfirmSpec(kind, mode, defaultsData) {
    const k = String(kind || "").trim().toLowerCase();
    const m = String(mode || "default").trim().toLowerCase();
    const isAll = k === "all";
    const meta = isAll ? null : (DOC_META[k] || null);
    if (!isAll && !meta) {
      throw new Error("Unknown memory document kind: " + k);
    }
    if (VALID_RESET_MODES.indexOf(m) < 0) {
      throw new Error("Unknown memory reset mode: " + m);
    }
    const targetKinds = isAll ? RESET_KINDS : [k];
    const targetLabel = isAll ? "RULES.md, USER.md, MEMORY.md" : meta.filename;

    if (m === "clear") {
      return {
        title: isAll ? "Clear all memory documents" : ("Clear " + meta.filename),
        target: targetLabel,
        severity: "high",
        confirmLabel: isAll ? "Clear All" : ("Clear " + meta.filename),
        cancelLabel: "Cancel",
        detail: isAll
          ? "This clears RULES.md, USER.md, and MEMORY.md to minimal cleared stubs. A timestamped backup is saved first in backups/ for every non-empty document."
          : ("This clears " + meta.filename + " to its minimal cleared stub. A timestamped backup is saved first in backups/ before replacing it."),
        impacts: [
          isAll
            ? "Replaces RULES.md, USER.md, and MEMORY.md with minimal cleared header stubs."
            : ("Replaces " + meta.filename + " content with a minimal cleared header stub."),
          "Saves a timestamped backup under backups/ for every non-empty document before clearing.",
          "Syncs the cleared state to active providers (Claude, Antigravity, Codex) immediately (sync: true).",
          "Human-only action: requires confirmation before any file is modified.",
        ],
      };
    }

    const defaultsMap = extractDefaultsMap(defaultsData) || {};
    const impacts = [];
    const previewParts = [];

    for (let i = 0; i < targetKinds.length; i += 1) {
      const dk = targetKinds[i];
      const dm = DOC_META[dk];
      const entry = (defaultsMap[dk] && typeof defaultsMap[dk] === "object") ? defaultsMap[dk] : null;
      const curTok = entry && typeof entry.current_tokens === "number" ? entry.current_tokens : null;
      const defTok = entry && typeof entry.default_tokens === "number" ? entry.default_tokens : null;
      const matches = Boolean(entry && entry.matches_default);
      if (matches) {
        impacts.push(dm.filename + " already matches the repo default" + (defTok != null ? (" (" + defTok + " tok).") : "."));
      } else if (curTok != null && defTok != null) {
        impacts.push("Replaces current " + dm.filename + " (" + curTok + " tok) with repo default (" + defTok + " tok).");
      } else {
        impacts.push("Replaces " + dm.filename + " with the repo default template.");
      }
      const rawDef = entry && typeof entry.default_content === "string" ? entry.default_content : "";
      if (isAll) {
        previewParts.push(dm.filename + (defTok != null ? (" (" + defTok + " tok)") : "") + ": " + truncatePreview(rawDef, 3, ALL_PREVIEW_PER_DOC_CHARS));
      } else {
        previewParts.push(truncatePreview(rawDef, PREVIEW_MAX_LINES, PREVIEW_MAX_CHARS));
      }
    }

    impacts.push("Saves a timestamped backup under backups/ for every non-empty document before resetting.");
    impacts.push("Syncs updated memory across active providers (Claude, Antigravity, Codex) immediately (sync: true).");

    return {
      title: isAll ? "Reset all memory documents to repo defaults" : ("Reset " + meta.filename + " to repo default"),
      target: targetLabel,
      severity: isAll ? "high" : "moderate",
      confirmLabel: isAll ? "Reset All" : ("Reset " + meta.filename),
      cancelLabel: "Cancel",
      detail: isAll
        ? ("Repo default previews:\n" + previewParts.join("\n"))
        : ("Repo default preview (" + meta.filename + "):\n" + previewParts[0]),
      impacts: impacts,
    };
  }

  function formatResetError(res, fallback) {
    const r = res && typeof res === "object" ? res : {};
    const status = Number(r.status || 0);
    const serverMsg = String(r.error || "").trim();
    if (status === 403) {
      return serverMsg || "Forbidden (403) — Human/CEO approval is required to reset or clear memory documents.";
    }
    if (status === 401) {
      return serverMsg || "Authentication required (401) — sign in as Human/CEO to reset or clear memory documents.";
    }
    if (status === 400) {
      return serverMsg || "Request rejected (400) — check token budget and reset parameters.";
    }
    if (r.errorKind === "network" || status === 0) {
      return serverMsg || "Network error — unable to reach WolfeDen server.";
    }
    return serverMsg || fallback || "Memory reset failed.";
  }

  function collectBackupEntries(backups) {
    const out = [];
    if (!backups || typeof backups !== "object") return out;
    const keys = Object.keys(backups);
    for (let i = 0; i < keys.length; i += 1) {
      const k = keys[i];
      const p = backups[k];
      if (p) out.push({ kind: k, path: String(p) });
    }
    return out;
  }

  function renderResetStatusHtml(summaryText, backups, escFn) {
    const e = typeof escFn === "function" ? escFn : defaultEsc;
    const entries = collectBackupEntries(backups);
    let html = "<span>" + e(summaryText) + "</span>";
    if (entries.length) {
      html += '<ul class="mem-reset-backups">'
        + entries.map(function (b) {
          const label = DOC_META[b.kind] ? DOC_META[b.kind].filename : b.kind.toUpperCase();
          return "<li><strong>" + e(label) + "</strong> backup: <code>" + e(b.path) + "</code></li>";
        }).join("")
        + "</ul>";
    }
    return html;
  }

  function findAncestorByClass(el, className) {
    let cur = el ? el.parentNode : null;
    while (cur) {
      if (cur.classList && typeof cur.classList.contains === "function" && cur.classList.contains(className)) {
        return cur;
      }
      if (typeof cur.className === "string" && (" " + cur.className + " ").indexOf(" " + className + " ") >= 0) {
        return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  }

  function initMemorySkills(deps) {
    const opts = deps || {};
    const esc = typeof opts.esc === "function" ? opts.esc : defaultEsc;

    const userMemEd = document.getElementById("userMemEditor");
    const packMemEd = document.getElementById("packMemEditor");
    const userBudgetIn = document.getElementById("userBudgetInput");
    const packBudgetIn = document.getElementById("packBudgetInput");
    const userPill = document.getElementById("userMemPill");
    const packPill = document.getElementById("packMemPill");
    const userMeter = document.getElementById("userMemMeter");
    const packMeter = document.getElementById("packMemMeter");
    const memSyncBar = document.getElementById("memorySyncBar");
    const memErr = document.getElementById("memoryError");
    const proposalsList = document.getElementById("skillProposalsList");
    const proposalsBadge = document.getElementById("proposalsCountBadge");
    const memTabPill = document.getElementById("memoryProposalsPill");
    const auditContainer = document.getElementById("skillAuditContainer");
    const skillSyncPill = document.getElementById("skillSyncStatusPill");

    // Monotonic loader: a rapid refresh/tab switch supersedes (and aborts) the
    // in-flight load so a slow stale response can never clobber newer data.
    const memLoader = makeLoader("memorySkills");

    function updateLiveMeter(editorEl, budgetEl, pillEl, meterEl) {
      if (!editorEl || !budgetEl || !pillEl || !meterEl) return;
      const cap = Math.max(100, Number(budgetEl.value) || 500);
      const tok = approxTokensClient(editorEl.value);
      const pct = Math.min(100, Math.round((tok / cap) * 100));
      const cls = tok > cap ? "over" : (pct >= 85 ? "warn" : "ok");
      pillEl.textContent = tok + " / " + cap + " tok";
      pillEl.className = "hermes-pill " + cls;
      meterEl.style.width = pct + "%";
      meterEl.className = "token-meter-fill " + (cls === "ok" ? "" : cls);
    }

    function updateRulesMeter(rulesState) {
      if (!rulesState || !rulesPill || !rulesMeter) return;
      const cap = Math.max(100, Number(rulesState.budget) || 400);
      const tok = typeof rulesState.tokens === "number" ? rulesState.tokens : approxTokensClient(rulesState.content || "");
      const pct = Math.min(100, Math.round((tok / cap) * 100));
      const cls = tok > cap ? "over" : (pct >= 85 ? "warn" : "ok");
      rulesPill.textContent = tok + " / " + cap + " tok";
      rulesPill.className = "hermes-pill " + cls;
      rulesMeter.style.width = pct + "%";
      rulesMeter.className = "token-meter-fill " + (cls === "ok" ? "" : cls);
      if (rulesEntriesPill) {
        const count = Array.isArray(rulesState.entries) ? rulesState.entries.length : 0;
        rulesEntriesPill.textContent = count + (count === 1 ? " rule" : " rules");
      }
    }

    function setResetStatus(htmlOrText, tone, isHtml) {
      if (!resetStatusEl) return;
      resetStatusEl.className = "mem-reset-status show" + (tone ? (" is-" + tone) : "");
      if (isHtml) {
        resetStatusEl.innerHTML = htmlOrText;
      } else {
        resetStatusEl.textContent = String(htmlOrText == null ? "" : htmlOrText);
      }
    }

    function impactAsk(spec) {
      const g = (typeof window !== "undefined" && window) ? window : (typeof globalThis !== "undefined" ? globalThis : null);
      if (typeof opts.askImpact === "function") {
        return Promise.resolve(opts.askImpact(spec)).then(Boolean);
      }
      if (g && g.WolfeDenImpactConfirm && typeof g.WolfeDenImpactConfirm.ask === "function") {
        return Promise.resolve(g.WolfeDenImpactConfirm.ask(spec)).then(Boolean);
      }
      // Fail closed: NEVER fall back to window.confirm for destructive memory actions.
      const label = (spec && spec.title) || "this action";
      const msg = "WolfeDen could not load its confirmation module, so " + label + " was blocked for safety. Reload the page and try again.";
      if (typeof console !== "undefined" && typeof console.error === "function") {
        console.error("[memory-skills] WolfeDenImpactConfirm unavailable — action blocked (fail closed):", label);
      }
      setResetStatus(msg, "error", false);
      showErrToast(msg);
      return Promise.resolve(false);
    }

    function makeActionButton(id, label, kind, mode, variantCls) {
      const existing = document.getElementById(id);
      if (existing) return existing;
      const btn = document.createElement("button");
      btn.id = id;
      btn.type = "button";
      btn.className = "mem-action-btn " + variantCls;
      btn.textContent = label;
      btn.setAttribute("data-mem-reset", kind);
      btn.setAttribute("data-mem-mode", mode);
      return btn;
    }

    function wireResetButton(btn, kind, mode) {
      if (!btn || btn._wdResetWired) return;
      btn._wdResetWired = true;
      btn.addEventListener("click", function () {
        buttonBusy(btn, function () { return resetMemoryDoc(kind, mode); }, {
          busyLabel: mode === "clear" ? "Clearing..." : "Resetting...",
        });
      });
    }

    function ensureDocActionsRow(cardEl, kind, resetId, clearId) {
      if (!cardEl) return null;
      const existingReset = document.getElementById(resetId);
      const existingClear = document.getElementById(clearId);
      if (existingReset && existingClear) {
        wireResetButton(existingReset, kind, "default");
        wireResetButton(existingClear, kind, "clear");
        return { resetBtn: existingReset, clearBtn: existingClear };
      }
      const row = document.createElement("div");
      row.className = "mem-doc-actions";
      row.setAttribute("data-mem-actions-for", kind);
      const note = document.createElement("span");
      note.className = "mem-doc-actions-note";
      note.textContent = "Backup saved first · Human-only";
      const resetBtn = makeActionButton(resetId, "Reset to Defaults", kind, "default", "mem-action-btn-default");
      const clearBtn = makeActionButton(clearId, "Clear", kind, "clear", "mem-action-btn-clear");
      row.appendChild(note);
      row.appendChild(resetBtn);
      row.appendChild(clearBtn);
      cardEl.appendChild(row);
      wireResetButton(resetBtn, kind, "default");
      wireResetButton(clearBtn, kind, "clear");
      return { resetBtn: resetBtn, clearBtn: clearBtn };
    }

    function ensureRulesCard(gridEl) {
      if (!gridEl) return {};
      let card = document.getElementById("rulesMemCard");
      if (!card) {
        card = document.createElement("div");
        card.id = "rulesMemCard";
        card.className = "hermes-card";
        card.setAttribute("data-mem-card", "rules");

        const head = document.createElement("div");
        head.className = "hermes-card-head";
        const title = document.createElement("div");
        title.className = "hermes-card-title";
        title.textContent = "RULES.md ";
        const pill = document.createElement("span");
        pill.id = "rulesMemPill";
        pill.className = "hermes-pill";
        pill.textContent = "0 / 400 tok";
        title.appendChild(pill);
        const entriesPill = document.createElement("span");
        entriesPill.id = "rulesEntriesPill";
        entriesPill.className = "hermes-pill";
        entriesPill.textContent = "0 rules";
        head.appendChild(title);
        head.appendChild(entriesPill);

        const meter = document.createElement("div");
        meter.className = "token-meter";
        const meterFill = document.createElement("div");
        meterFill.id = "rulesMemMeter";
        meterFill.className = "token-meter-fill";
        meterFill.style.width = "0%";
        meter.appendChild(meterFill);

        const ed = document.createElement("textarea");
        ed.id = "rulesMemEditor";
        ed.className = "mem-editor";
        ed.readOnly = true;
        ed.setAttribute("readonly", "readonly");
        ed.setAttribute("spellcheck", "false");
        ed.setAttribute("aria-label", "RULES.md standing rules ledger preview");
        ed.placeholder = "# Standing Rules Ledger...";

        card.appendChild(head);
        card.appendChild(meter);
        card.appendChild(ed);
        gridEl.appendChild(card);
      }
      ensureDocActionsRow(card, "rules", "resetRulesMemBtn", "clearRulesMemBtn");
      return {
        rulesMemEd: document.getElementById("rulesMemEditor"),
        rulesPill: document.getElementById("rulesMemPill"),
        rulesEntriesPill: document.getElementById("rulesEntriesPill"),
        rulesMeter: document.getElementById("rulesMemMeter"),
      };
    }

    function ensureResetControls() {
      let statusEl = document.getElementById("memoryResetStatus");
      let allBar = document.getElementById("memoryResetAllBar");
      const anchor = memErr || memSyncBar;
      const parent = anchor ? anchor.parentNode : null;
      if (!allBar && parent) {
        allBar = document.createElement("div");
        allBar.id = "memoryResetAllBar";
        allBar.className = "mem-reset-all-bar";
        const meta = document.createElement("div");
        meta.className = "mem-reset-all-meta";
        const label = document.createElement("span");
        label.className = "mem-reset-all-label";
        label.textContent = "Bulk Memory Maintenance";
        const hint = document.createElement("span");
        hint.className = "mem-reset-all-hint";
        hint.textContent = "Reset or clear RULES.md, USER.md, and MEMORY.md with automatic backups and provider sync.";
        meta.appendChild(label);
        meta.appendChild(hint);
        const actions = document.createElement("div");
        actions.className = "mem-reset-all-actions";
        const resetAllBtn = makeActionButton("resetAllMemBtn", "Reset All to Defaults", "all", "default", "mem-action-btn-default");
        const clearAllBtn = makeActionButton("clearAllMemBtn", "Clear All", "all", "clear", "mem-action-btn-clear");
        actions.appendChild(resetAllBtn);
        actions.appendChild(clearAllBtn);
        allBar.appendChild(meta);
        allBar.appendChild(actions);
        parent.insertBefore(allBar, anchor.nextSibling || null);
      }
      const resetAllBtnEl = document.getElementById("resetAllMemBtn");
      const clearAllBtnEl = document.getElementById("clearAllMemBtn");
      wireResetButton(resetAllBtnEl, "all", "default");
      wireResetButton(clearAllBtnEl, "all", "clear");

      if (!statusEl && parent) {
        statusEl = document.createElement("div");
        statusEl.id = "memoryResetStatus";
        statusEl.className = "mem-reset-status";
        statusEl.setAttribute("role", "status");
        statusEl.setAttribute("aria-live", "polite");
        const afterEl = allBar || anchor;
        parent.insertBefore(statusEl, afterEl.nextSibling || null);
      }

      const userCard = findAncestorByClass(userMemEd, "hermes-card");
      const packCard = findAncestorByClass(packMemEd, "hermes-card");
      ensureDocActionsRow(userCard, "user", "resetUserMemBtn", "clearUserMemBtn");
      ensureDocActionsRow(packCard, "memory", "resetPackMemBtn", "clearPackMemBtn");

      const gridEl = findAncestorByClass(userCard, "hermes-grid") || findAncestorByClass(packCard, "hermes-grid");
      const rulesRefs = ensureRulesCard(gridEl);
      return {
        statusEl: statusEl,
        rulesMemEd: rulesRefs.rulesMemEd || null,
        rulesPill: rulesRefs.rulesPill || null,
        rulesEntriesPill: rulesRefs.rulesEntriesPill || null,
        rulesMeter: rulesRefs.rulesMeter || null,
      };
    }

    const resetRefs = ensureResetControls();
    const resetStatusEl = resetRefs.statusEl;
    const rulesMemEd = resetRefs.rulesMemEd;
    const rulesPill = resetRefs.rulesPill;
    const rulesEntriesPill = resetRefs.rulesEntriesPill;
    const rulesMeter = resetRefs.rulesMeter;

    if (userMemEd) userMemEd.addEventListener("input", function () { updateLiveMeter(userMemEd, userBudgetIn, userPill, userMeter); });
    if (userBudgetIn) userBudgetIn.addEventListener("input", function () { updateLiveMeter(userMemEd, userBudgetIn, userPill, userMeter); });
    if (packMemEd) packMemEd.addEventListener("input", function () { updateLiveMeter(packMemEd, packBudgetIn, packPill, packMeter); });
    if (packBudgetIn) packBudgetIn.addEventListener("input", function () { updateLiveMeter(packMemEd, packBudgetIn, packPill, packMeter); });

    function renderMemoryState(st) {
      if (!st || !st.user || !st.memory) return;
      if (userMemEd) userMemEd.value = st.user.content || "";
      if (packMemEd) packMemEd.value = st.memory.content || "";
      if (userBudgetIn) userBudgetIn.value = st.user.budget || 500;
      if (packBudgetIn) packBudgetIn.value = st.memory.budget || 800;
      updateLiveMeter(userMemEd, userBudgetIn, userPill, userMeter);
      updateLiveMeter(packMemEd, packBudgetIn, packPill, packMeter);
      if (st.rules && typeof st.rules === "object") {
        if (rulesMemEd) rulesMemEd.value = st.rules.content || "";
        updateRulesMeter(st.rules);
      }
      if (memSyncBar && st.sync && Array.isArray(st.sync.providers)) {
        memSyncBar.innerHTML = '<span style="font-size:12px;color:var(--muted)">Provider sync:</span>'
          + st.sync.providers.map(function (p) {
            const cls = !p.active ? "" : (p.in_sync ? "ok" : "warn");
            return '<span class="hermes-pill ' + cls + '">' + esc(p.provider) + ': ' + esc(p.status) + '</span>';
          }).join("")
          + (st.last_synced_at ? '<span style="font-size:11.5px;color:var(--muted)">Last synced ' + esc(new Date(st.last_synced_at).toLocaleString()) + '</span>' : '');
      }
    }

    async function resetMemoryDoc(kind, mode) {
      const k = String(kind || "").trim().toLowerCase();
      const m = String(mode || "default").trim().toLowerCase();
      if (k !== "all" && !DOC_META[k]) {
        const badKindMsg = "Unknown memory document kind: " + k;
        setResetStatus(badKindMsg, "error", false);
        showErrToast(badKindMsg);
        return { ok: false, error: badKindMsg, code: "invalid_kind" };
      }
      if (VALID_RESET_MODES.indexOf(m) < 0) {
        const badModeMsg = "Unknown memory reset mode: " + m;
        setResetStatus(badModeMsg, "error", false);
        showErrToast(badModeMsg);
        return { ok: false, error: badModeMsg, code: "invalid_mode" };
      }
      if (memErr) { memErr.classList.remove("show"); memErr.textContent = ""; }

      let defaultsData = null;
      if (m === "default") {
        const defRes = await fetchJson("/api/memory/defaults");
        if (!defRes.ok || !defRes.data || typeof defRes.data !== "object" || !extractDefaultsMap(defRes.data)) {
          const msg = formatResetError(defRes, "Could not load repo default templates for preview.");
          if (memErr) { memErr.textContent = msg; memErr.classList.add("show"); }
          setResetStatus(msg, "error", false);
          showErrToast(msg);
          return { ok: false, status: defRes.status || 0, error: msg, code: defRes.code || "defaults_load_failed" };
        }
        defaultsData = defRes.data;
      }

      const spec = buildResetConfirmSpec(k, m, defaultsData);
      const confirmed = await impactAsk(spec);
      if (confirmed !== true) {
        return { ok: false, cancelled: true };
      }

      const res = await fetchJson("/api/memory/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind: k, mode: m, confirm: true, sync: true }),
      });
      const data = res.data && typeof res.data === "object" ? res.data : {};
      if (!res.ok) {
        const errMsg = formatResetError(res, "Memory reset failed.");
        if (memErr) { memErr.textContent = errMsg; memErr.classList.add("show"); }
        setResetStatus(errMsg, "error", false);
        showErrToast(errMsg);
        return { ok: false, status: res.status || 0, error: errMsg, code: res.code || data.code || "" };
      }

      const targetText = k === "all" ? "all memory documents (RULES.md, USER.md, MEMORY.md)" : DOC_META[k].filename;
      const actionVerb = m === "clear" ? "Cleared" : "Reset";
      const backups = (data.backups && typeof data.backups === "object") ? data.backups : {};
      const backupEntries = collectBackupEntries(backups);
      const summary = backupEntries.length
        ? (actionVerb + " " + targetText + " and synced providers. Previous content backed up:")
        : (actionVerb + " " + targetText + " and synced providers (no prior non-empty content required backup).");

      setResetStatus(renderResetStatusHtml(summary, backups, esc), "success", true);
      const toastText = backupEntries.length
        ? (actionVerb + " " + targetText + " (backup saved).")
        : (actionVerb + " " + targetText + ".");
      showStatusToast(toastText, "ok");

      if (data.state && typeof data.state === "object") {
        renderMemoryState(data.state);
      }
      await fetchMemoryAndSkills();
      return { ok: true, data: data, backups: backups };
    }

    async function saveMemDoc(kind, force) {
      if (memErr) { memErr.classList.remove("show"); memErr.textContent = ""; }
      const content = kind === "user" ? userMemEd.value : packMemEd.value;
      const budget = Number(kind === "user" ? userBudgetIn.value : packBudgetIn.value) || (kind === "user" ? 500 : 800);
      // apiFetchJson never rejects: timeouts/HTTP errors arrive as structured
      // results, so a hung save surfaces a message instead of a silent stall.
      const res = await fetchJson("/api/memory", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ kind: kind, content: content, budget: budget, force: Boolean(force), auto_sync: true }),
      });
      const data = res.data && typeof res.data === "object" ? res.data : {};
      if (!res.ok) {
        if (res.status === 422 && data.code === "BUDGET_EXCEEDED") {
          if (confirm(data.error + "\n\nSave over budget anyway?")) {
            return saveMemDoc(kind, true);
          }
        }
        if (memErr) { memErr.textContent = res.error || "Save failed"; memErr.classList.add("show"); }
        return;
      }
      renderMemoryState(data);
    }

    async function fetchMemoryAndSkills() {
      const ticket = memLoader.next();
      try {
        const [mRes, pRes, aRes] = await Promise.all([
          fetchJson("/api/memory"),
          fetchJson("/api/skills/proposals?status=pending"),
          fetchJson("/api/skills/audit"),
        ]);
        ticket.finish();
        // A newer refresh superseded this one: never paint stale data.
        if (!ticket.isCurrent()) return;
        let firstError = "";
        if (mRes.ok) {
          renderMemoryState(mRes.data);
        } else if (!mRes.aborted) {
          if (memErr) { memErr.textContent = mRes.error || "Could not load memory"; memErr.classList.add("show"); }
          firstError = mRes.error || "Could not load memory";
        }
        if (pRes.ok) {
          const pData = pRes.data && typeof pRes.data === "object" ? pRes.data : {};
          const props = Array.isArray(pData.proposals) ? pData.proposals : [];
          if (proposalsBadge) {
            proposalsBadge.textContent = props.length + " pending";
            proposalsBadge.className = "hermes-pill " + (props.length > 0 ? "warn" : "ok");
          }
          if (memTabPill) {
            memTabPill.textContent = String(props.length);
            memTabPill.style.display = props.length > 0 ? "inline-flex" : "none";
          }
          if (proposalsList) {
            if (!props.length) {
              proposalsList.innerHTML = '<div style="font-size:12.5px;color:var(--muted)">No pending skill proposals. Agents can propose reusable skills via <code>scripts/propose-skill.py</code> or click <strong>+ Propose Skill</strong>.</div>';
            } else {
              proposalsList.innerHTML = props.map(function (p) {
                return '<div class="hermes-card" data-prop-id="' + esc(p.id) + '" style="background:var(--bg)">'
                  + '<div class="hermes-card-head">'
                  + '<div class="hermes-card-title"><code>' + esc(p.name) + '</code>'
                  + '<span class="hermes-pill ' + (p.is_update ? "warn" : "ok") + '">' + (p.is_update ? "UPDATE" : "NEW") + '</span>'
                  + '<span class="hermes-pill">by ' + esc(p.proposed_by || "agent") + '</span>'
                  + '</div>'
                  + '<div style="display:flex;gap:6px">'
                  + '<button class="btn-send prop-approve-btn" type="button" style="font-size:11.5px;padding:3px 10px">Approve &amp; Sync</button>'
                  + '<button class="btn-ghost prop-reject-btn" type="button" style="font-size:11.5px;padding:3px 9px;color:#f07b6e">Reject</button>'
                  + '</div></div>'
                  + (p.reason ? '<div style="font-size:12px;color:var(--muted)">Reason: ' + esc(p.reason) + '</div>' : '')
                  + '<textarea class="mem-editor prop-content-ed" style="min-height:140px">' + esc(p.content || "") + '</textarea>'
                  + '</div>';
              }).join("");
              proposalsList.querySelectorAll(".hermes-card[data-prop-id]").forEach(function (card) {
                const pid = card.dataset.propId;
                const ed = card.querySelector(".prop-content-ed");
                card.querySelector(".prop-approve-btn").addEventListener("click", function (ev) {
                  const btn = ev.currentTarget;
                  // withButtonBusy: rapid double-clicks cannot double-POST, and
                  // the busy label/disabled state restore themselves in finally.
                  buttonBusy(btn, async function () {
                    const res = await fetchJson("/api/skills/proposals/" + encodeURIComponent(pid) + "/approve", {
                      method: "POST",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({ content: ed.value, sync: true }),
                    });
                    if (!res.ok) {
                      if (!res.aborted) showErrToast(res.error || "Approval failed");
                      return;
                    }
                    await fetchMemoryAndSkills();
                  }, { busyLabel: "Syncing..." });
                });
                card.querySelector(".prop-reject-btn").addEventListener("click", function (ev) {
                  const btn = ev.currentTarget;
                  buttonBusy(btn, async function () {
                    const res = await fetchJson("/api/skills/proposals/" + encodeURIComponent(pid) + "/reject", {
                      method: "POST",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({ reason: "Rejected in WolfeDen" }),
                    });
                    if (!res.ok) {
                      if (!res.aborted) showErrToast(res.error || "Rejection failed");
                      return;
                    }
                    await fetchMemoryAndSkills();
                  }, { busyLabel: "Rejecting..." });
                });
              });
            }
          }
        } else if (!pRes.aborted) {
          if (!firstError) firstError = pRes.error || "Could not load skill proposals";
        }
        if (aRes.ok && auditContainer) {
          const a = aRes.data && typeof aRes.data === "object" ? aRes.data : {};
          if (skillSyncPill) {
            skillSyncPill.textContent = a.in_sync ? "All Providers In Sync" : "Sync Drift Detected";
            skillSyncPill.className = "hermes-pill " + (a.in_sync ? "ok" : "warn");
          }
          const rows = (a.skills || []).map(function (s) {
            const cls = s.health === "healthy" ? "ok" : (s.health === "error" ? "err" : "warn");
            return '<tr>'
              + '<td><code>' + esc(s.name) + '</code></td>'
              + '<td><span class="hermes-pill ' + cls + '">' + esc(s.health) + '</span></td>'
              + '<td>' + esc(String(s.mentions || 0)) + ' (' + esc(String(s.sessions || 0)) + ' threads)</td>'
              + '<td>' + esc(String(s.age_days || 0)) + 'd</td>'
              + '<td style="color:var(--muted);max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + esc((s.errors && s.errors.length ? s.errors.join("; ") : s.description) || "") + '</td>'
              + '</tr>';
          }).join("");
          auditContainer.innerHTML = '<table class="skill-audit-table"><thead><tr><th>Skill</th><th>Health</th><th>Transcript Mentions</th><th>Age</th><th>Notes</th></tr></thead><tbody>' + rows + '</tbody></table>';
        } else if (!aRes.ok && !aRes.aborted && !firstError) {
          firstError = aRes.error || "Could not load skill audit";
        }
        if (firstError) showErrToast(firstError);
      } catch (err) {
        // Render-level failure: surface it — the old silent `catch (_) {}`
        // hid every error from the operator (removed in wp-fat.7).
        showErrToast((err && err.message) || "Could not refresh memory & skills");
      }
    }

    const saveUserBtn = document.getElementById("saveUserMemBtn");
    const savePackBtn = document.getElementById("savePackMemBtn");
    const syncMemBtn = document.getElementById("syncMemoryBtn");
    const refreshMemBtn = document.getElementById("refreshMemoryBtn");
    const refreshAuditBtn = document.getElementById("refreshSkillAuditBtn");
    if (saveUserBtn) saveUserBtn.addEventListener("click", function () {
      buttonBusy(saveUserBtn, function () { return saveMemDoc("user", false); }, { busyLabel: "Saving..." });
    });
    if (savePackBtn) savePackBtn.addEventListener("click", function () {
      buttonBusy(savePackBtn, function () { return saveMemDoc("memory", false); }, { busyLabel: "Saving..." });
    });
    if (syncMemBtn) syncMemBtn.addEventListener("click", function () {
      buttonBusy(syncMemBtn, async function () {
        const res = await fetchJson("/api/memory/sync", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
        if (!res.ok) {
          if (!res.aborted) showErrToast(res.error || "Memory sync failed");
          return;
        }
        await fetchMemoryAndSkills();
      }, { busyLabel: "Syncing..." });
    });
    if (refreshMemBtn) refreshMemBtn.addEventListener("click", fetchMemoryAndSkills);
    if (refreshAuditBtn) refreshAuditBtn.addEventListener("click", fetchMemoryAndSkills);

    const propForm = document.getElementById("proposeSkillForm");
    const togglePropBtn = document.getElementById("toggleProposeSkillBtn");
    const cancelPropBtn = document.getElementById("cancelProposeSkillBtn");
    const submitPropBtn = document.getElementById("submitProposeSkillBtn");
    if (togglePropBtn && propForm) togglePropBtn.addEventListener("click", function () {
      propForm.style.display = propForm.style.display === "none" ? "flex" : "none";
    });
    if (cancelPropBtn && propForm) cancelPropBtn.addEventListener("click", function () {
      propForm.style.display = "none";
    });
    if (submitPropBtn) {
      submitPropBtn.addEventListener("click", function () {
        buttonBusy(submitPropBtn, async function () {
          const res = await fetchJson("/api/skills/proposals", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              name: document.getElementById("propSkillName").value.trim(),
              description: document.getElementById("propSkillDesc").value.trim(),
              reason: document.getElementById("propSkillReason").value.trim(),
              content: document.getElementById("propSkillBody").value,
              proposed_by: "user",
            }),
          });
          if (!res.ok) {
            if (!res.aborted) showErrToast(res.error || "Could not create proposal");
            return;
          }
          if (propForm) propForm.style.display = "none";
          document.getElementById("propSkillName").value = "";
          document.getElementById("propSkillDesc").value = "";
          document.getElementById("propSkillReason").value = "";
          document.getElementById("propSkillBody").value = "";
          await fetchMemoryAndSkills();
        }, { busyLabel: "Proposing..." });
      });
    }

    global._fetchMemoryAndSkills = fetchMemoryAndSkills;

    return {
      updateLiveMeter: updateLiveMeter,
      renderMemoryState: renderMemoryState,
      saveMemDoc: saveMemDoc,
      resetMemoryDoc: resetMemoryDoc,
      fetchMemoryAndSkills: fetchMemoryAndSkills,
    };
  }

  global.WolfeDenMemorySkills = {
    approxTokensClient: approxTokensClient,
    DOC_META: DOC_META,
    truncatePreview: truncatePreview,
    buildResetConfirmSpec: buildResetConfirmSpec,
    formatResetError: formatResetError,
    renderResetStatusHtml: renderResetStatusHtml,
    init: initMemorySkills,
  };
})(typeof window !== "undefined" ? window : globalThis);
