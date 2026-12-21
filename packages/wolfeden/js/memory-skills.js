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
      if (memSyncBar && st.sync && Array.isArray(st.sync.providers)) {
        memSyncBar.innerHTML = '<span style="font-size:12px;color:var(--muted)">Provider sync:</span>'
          + st.sync.providers.map(function (p) {
            const cls = !p.active ? "" : (p.in_sync ? "ok" : "warn");
            return '<span class="hermes-pill ' + cls + '">' + esc(p.provider) + ': ' + esc(p.status) + '</span>';
          }).join("")
          + (st.last_synced_at ? '<span style="font-size:11.5px;color:var(--muted)">Last synced ' + esc(new Date(st.last_synced_at).toLocaleString()) + '</span>' : '');
      }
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
      fetchMemoryAndSkills: fetchMemoryAndSkills,
    };
  }

  global.WolfeDenMemorySkills = {
    approxTokensClient: approxTokensClient,
    init: initMemorySkills,
  };
})(typeof window !== "undefined" ? window : globalThis);
