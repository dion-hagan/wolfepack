/* Cross-Session Transcript Recall (FTS5) modal controller (extracted in wp-0my.1).
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfeDenRecall`` so ``index.html`` can wire the modal while keeping
 * ``window._openRecallModal`` and all DOM hooks backwards-compatible.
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

  function formatSnippetSafe(raw, escFn) {
    const safe = (escFn || defaultEsc)(raw || "");
    return safe.replace(/\[\[([\s\S]*?)\]\]/g, "<mark>$1</mark>");
  }

  /* --- Shared async-UX adapter (wp-fat.7) ------------------------------
   * Prefers window.WolfeDenAsyncUX (/js/async-ux.js) when it is loaded and
   * degrades to plain fetch with the same structured result contract when it
   * is not, so this module keeps working standalone. None of these helpers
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

  function initRecallModal(deps) {
    const opts = deps || {};
    const esc = typeof opts.esc === "function" ? opts.esc : defaultEsc;
    const switchView = typeof opts.switchView === "function" ? opts.switchView : function () {};
    const selectSession = typeof opts.selectSession === "function" ? opts.selectSession : function () {};
    const openRecallBtn = opts.openRecallBtn || document.getElementById("openRecallBtn");

    const recallModal = document.getElementById("recallModal");
    const recallInput = document.getElementById("recallQueryInput");
    const recallProv = document.getElementById("recallProviderFilter");
    const recallList = document.getElementById("recallResultsList");
    const recallMeta = document.getElementById("recallIndexMeta");

    // Monotonic loader: each keystroke-triggered search supersedes (and aborts)
    // the previous in-flight one, so rapid typing can never render results
    // out of order or paint a stale response over a fresh one.
    const recallLoader = makeLoader("recallSearch");
    const RECALL_DEBOUNCE_MS = 300;
    let recallDebounceTimer = null;

    async function loadRecallStatus() {
      // apiFetchJson never rejects; a failed status check leaves any existing
      // meta text intact instead of throwing or blanking the modal.
      const res = await fetchJson("/api/recall/status");
      if (!res.ok) {
        if (!res.aborted && recallMeta && !String(recallMeta.textContent || "").trim()) {
          recallMeta.textContent = "Index status unavailable";
        }
        return;
      }
      const st = res.data && typeof res.data === "object" ? res.data : {};
      if (recallMeta) {
        recallMeta.textContent = (st.total_sessions || 0) + " sessions · " + (st.total_messages || 0) + " msgs";
      }
    }

    async function runRecallSearch() {
      if (!recallInput || !recallList) return;
      const q = recallInput.value.trim();
      if (!q) {
        recallList.innerHTML = '<div style="font-size:12.5px;color:var(--muted);padding:12px">Type keywords, error messages, file names, or decisions to search across all Claude, Antigravity, Codex, and Pup threads.</div>';
        return;
      }
      const ticket = recallLoader.next();
      recallList.innerHTML = '<div style="font-size:12.5px;color:var(--muted);padding:12px">Searching transcripts...</div>';
      try {
        const params = new URLSearchParams({ q: q, limit: "30" });
        if (recallProv && recallProv.value) params.set("provider", recallProv.value);
        const res = await fetchJson("/api/recall/search?" + params.toString(), { signal: ticket.signal });
        ticket.finish();
        // A newer search superseded this one: never paint stale results.
        if (!ticket.isCurrent()) return;
        if (!res.ok) {
          if (res.aborted) return;
          recallList.innerHTML = '<div style="color:#f07b6e;font-size:12.5px;padding:10px">Recall failed: ' + esc(res.error || ("HTTP " + res.status)) + '</div>';
          return;
        }
        const data = res.data && typeof res.data === "object" ? res.data : {};
        if (data.status && recallMeta) {
          recallMeta.textContent = (data.status.total_sessions || 0) + " sessions · " + (data.status.total_messages || 0) + " msgs";
        }
        const hits = Array.isArray(data.results) ? data.results : [];
        if (!hits.length) {
          recallList.innerHTML = '<div style="font-size:12.5px;color:var(--muted);padding:12px">No matches found for <code>' + esc(q) + '</code>. Try clicking Reindex if this is a brand-new thread.</div>';
          return;
        }
        recallList.innerHTML = hits.map(function (h) {
          const when = h.ts ? new Date(h.ts).toLocaleString() : "";
          return '<div class="recall-hit" data-sid="' + esc(h.session_id) + '">'
            + '<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">'
            + '<strong style="font-size:13px;color:var(--text)">' + esc(h.title || h.session_id) + '</strong>'
            + '<div style="display:flex;gap:6px;align-items:center">'
            + '<span class="hermes-pill">' + esc(h.provider_id || h.source || "thread") + '</span>'
            + '<span class="hermes-pill">' + esc(h.role || "msg") + '</span>'
            + (h.project ? '<span class="hermes-pill">' + esc(h.project) + '</span>' : '')
            + '<span style="font-size:11px;color:var(--muted)">' + esc(when) + '</span>'
            + '</div></div>'
            + '<div class="recall-snippet">' + formatSnippetSafe(h.snippet, esc) + '</div>'
            + '</div>';
        }).join("");
        recallList.querySelectorAll(".recall-hit").forEach(function (card) {
          card.addEventListener("click", function () {
            const sid = card.dataset.sid;
            if (recallModal) recallModal.classList.remove("open");
            if (sid) {
              switchView("threads");
              selectSession(sid);
            }
          });
        });
      } catch (err) {
        ticket.finish();
        if (!ticket.isCurrent()) return;
        recallList.innerHTML = '<div style="color:#f07b6e;font-size:12.5px;padding:10px">Recall failed: ' + esc(String((err && err.message) || err)) + '</div>';
      }
    }

    function openRecallModal() {
      if (!recallModal) return;
      recallModal.classList.add("open");
      loadRecallStatus();
      if (recallInput) {
        recallInput.focus();
        recallInput.select();
      }
      if (recallList && !recallList.innerHTML.trim()) runRecallSearch();
    }

    global._openRecallModal = openRecallModal;

    if (openRecallBtn) openRecallBtn.addEventListener("click", openRecallModal);
    const closeRecallBtn = document.getElementById("closeRecallModal");
    if (closeRecallBtn) closeRecallBtn.addEventListener("click", function () {
      if (recallModal) recallModal.classList.remove("open");
    });
    if (recallModal) recallModal.addEventListener("click", function (ev) {
      if (ev.target === recallModal) recallModal.classList.remove("open");
    });
    const recallSearchBtn = document.getElementById("recallSearchBtn");
    if (recallSearchBtn) recallSearchBtn.addEventListener("click", runRecallSearch);
    if (recallInput) recallInput.addEventListener("input", function () {
      // Debounced search-as-you-type: the monotonic loader aborts the previous
      // in-flight request, so only the newest query's response is ever
      // rendered — rapid typing cannot produce out-of-order results.
      if (recallDebounceTimer) clearTimeout(recallDebounceTimer);
      recallDebounceTimer = setTimeout(function () {
        recallDebounceTimer = null;
        runRecallSearch();
      }, RECALL_DEBOUNCE_MS);
    });
    if (recallInput) recallInput.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        if (recallDebounceTimer) { clearTimeout(recallDebounceTimer); recallDebounceTimer = null; }
        runRecallSearch();
      }
    });
    if (recallProv) recallProv.addEventListener("change", runRecallSearch);
    const recallReindexBtn = document.getElementById("recallReindexBtn");
    if (recallReindexBtn) {
      recallReindexBtn.addEventListener("click", function () {
        // withButtonBusy: a double-click cannot double-POST a reindex, and a
        // failure now surfaces a toast instead of being silently ignored.
        buttonBusy(recallReindexBtn, async function () {
          const res = await fetchJson("/api/recall/reindex", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ force: false }),
          });
          if (!res.ok) {
            if (!res.aborted) showErrToast(res.error || "Reindex failed");
            return;
          }
          await loadRecallStatus();
          if (recallInput && recallInput.value.trim()) await runRecallSearch();
        }, { busyLabel: "Indexing..." });
      });
    }
    global.addEventListener("keydown", function (ev) {
      if (ev.defaultPrevented) return;
      if (ev.key === "Escape" && recallModal && recallModal.classList.contains("open")) {
        ev.preventDefault();
        recallModal.classList.remove("open");
        return;
      }
      if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && ev.key.toLowerCase() === "f") {
        ev.preventDefault();
        openRecallModal();
      }
    });

    return {
      openRecallModal: openRecallModal,
      loadRecallStatus: loadRecallStatus,
      runRecallSearch: runRecallSearch,
    };
  }

  global.WolfeDenRecall = {
    formatSnippetSafe: formatSnippetSafe,
    init: initRecallModal,
  };
})(typeof window !== "undefined" ? window : globalThis);
