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

    async function loadRecallStatus() {
      try {
        const res = await fetch("/api/recall/status");
        if (!res.ok) return;
        const st = await res.json();
        if (recallMeta) {
          recallMeta.textContent = (st.total_sessions || 0) + " sessions · " + (st.total_messages || 0) + " msgs";
        }
      } catch (_) {}
    }

    async function runRecallSearch() {
      if (!recallInput || !recallList) return;
      const q = recallInput.value.trim();
      if (!q) {
        recallList.innerHTML = '<div style="font-size:12.5px;color:var(--muted);padding:12px">Type keywords, error messages, file names, or decisions to search across all Claude, Antigravity, Codex, and Pup threads.</div>';
        return;
      }
      recallList.innerHTML = '<div style="font-size:12.5px;color:var(--muted);padding:12px">Searching transcripts...</div>';
      try {
        const params = new URLSearchParams({ q: q, limit: "30" });
        if (recallProv && recallProv.value) params.set("provider", recallProv.value);
        const res = await fetch("/api/recall/search?" + params.toString());
        const data = await res.json();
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
        recallList.innerHTML = '<div style="color:#f07b6e;font-size:12.5px;padding:10px">Recall failed: ' + esc(String(err)) + '</div>';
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
    if (recallInput) recallInput.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        runRecallSearch();
      }
    });
    if (recallProv) recallProv.addEventListener("change", runRecallSearch);
    const recallReindexBtn = document.getElementById("recallReindexBtn");
    if (recallReindexBtn) {
      recallReindexBtn.addEventListener("click", async function () {
        recallReindexBtn.disabled = true;
        recallReindexBtn.textContent = "Indexing...";
        try {
          await fetch("/api/recall/reindex", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ force: false }),
          });
          await loadRecallStatus();
          if (recallInput && recallInput.value.trim()) await runRecallSearch();
        } finally {
          recallReindexBtn.disabled = false;
          recallReindexBtn.textContent = "Reindex";
        }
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
