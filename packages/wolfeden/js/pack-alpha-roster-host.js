/* Pack domain-Alpha roster — host adapter (wp-bl9.3).
 *
 * Thin glue between the Project Drawer's "Packs" pane and the extracted
 * ``window.WolfePackAlphaRoster`` module (js/pack-alpha-roster.js). All
 * roster rendering lives in that module; this file only:
 *
 *   - resolves the selected project + Pack from the inline host bridge
 *     (``window._wolfedenPackRosterHost``, index.html): the selected Pack is
 *     ``state.activePackId`` when it belongs to the project, else the
 *     project's primary (first) Pack, so "All Packs" still shows a roster;
 *   - computes ``canEdit`` fail-closed from the only trusted browser auth
 *     state: the server-injected human-session-token meta. routes_static
 *     ``_serve_html_with_human_token`` injects it ONLY for authenticated,
 *     non-demo, real-browser navigations, so demo mode, agent-identity and
 *     unauthenticated viewers never see it and stay read-only. There is no
 *     browser-side Den Lead pairing state, so that path also fails closed;
 *     the PATCH endpoint re-checks Human/CEO vs Den Lead server-side anyway.
 *     Seat/registry/session roles are never consulted.
 *   - owns the save request: PATCH /api/projects/{project_id}/packs/{pack_id}
 *     with the module's atomic {domain_alphas, default_alpha} body verbatim
 *     (never model_stack_id — the module's body builder omits it). On
 *     success the full authoritative response updates host state through
 *     the bridge (applyProjectsPayload + refreshSessions) and is returned so
 *     the module re-renders from the returned ``pack``; on failure the
 *     server message is thrown so the module preserves the draft and
 *     focuses the error.
 *   - destroys the previous roster instance on Pack/context replacement and
 *     on drawer close; a same-context sync keeps the live instance so
 *     in-progress edits survive drawer tab switches.
 *
 * index.html carries only thin delegating hooks: the drawer "Packs" tab +
 * pane, ``loadActiveProjDrawerPane`` -> sync(), ``closeProjectDrawer`` ->
 * destroy(), ``window._onActiveProjectChanged`` -> onSelectionChanged(),
 * and the ``window._wolfedenPackRosterHost`` bridge. The asset includes
 * (css/pack-alpha-roster.css, js/pack-alpha-roster.js) and this file are
 * plain <link>/<script> tags; the roster module itself injects nothing.
 */
(function (global) {
  "use strict";

  var current = null;    // { key, pane, handle, projectId, packId }
  var lastOpts = null;   // { paneId, projectId } — the last sync context

  function rosterModule() {
    var m = global.WolfePackAlphaRoster;
    return (m && typeof m.mount === "function") ? m : null;
  }

  function hostBridge() {
    var b = global._wolfedenPackRosterHost;
    return (b && typeof b.getState === "function") ? b : null;
  }

  // Fail-closed trust gate — see the header comment. The meta carries the
  // per-process human session token; its presence proves an authenticated,
  // non-demo browser page, and the <head> fetch wrapper attaches the token
  // to same-origin /api/ requests, so auth rides the existing mechanism.
  function canEditNow() {
    try {
      var doc = global.document;
      if (!doc || typeof doc.querySelector !== "function") return false;
      var m = doc.querySelector('meta[name="wolfeden-human-token"]');
      return Boolean(m && String(m.getAttribute("content") || "").trim());
    } catch (_) {
      return false;
    }
  }

  function findProject(projects, projectId) {
    var pid = String(projectId == null ? "" : projectId).trim();
    if (!pid) return null;
    var list = Array.isArray(projects) ? projects : [];
    for (var i = 0; i < list.length; i++) {
      if (list[i] && String(list[i].id || "") === pid) return list[i];
    }
    return null;
  }

  function resolvePack(project, selectedPackId) {
    var packs = (project && Array.isArray(project.packs)) ? project.packs : [];
    var want = String(selectedPackId == null ? "" : selectedPackId).trim();
    if (want) {
      for (var i = 0; i < packs.length; i++) {
        if (packs[i] && String(packs[i].id || "") === want) return packs[i];
      }
    }
    return (packs.length && packs[0]) ? packs[0] : null;
  }

  function destroyCurrent() {
    if (!current) return;
    var prev = current;
    current = null;
    try {
      if (prev.handle && typeof prev.handle.destroy === "function") prev.handle.destroy();
    } catch (_) {}
    try {
      if (prev.pane) prev.pane.textContent = "";
    } catch (_) {}
  }

  function drawerOpen() {
    try {
      if (typeof global._isProjectDrawerOpen === "function") {
        return Boolean(global._isProjectDrawerOpen());
      }
    } catch (_) {}
    return true;
  }

  function note(pane, text) {
    try { pane.textContent = text; } catch (_) {}
  }

  // --- save ------------------------------------------------------------------

  function requestSave(url, body) {
    var f = global.fetch;
    if (typeof f !== "function") {
      return Promise.reject(new Error("Save failed: fetch is unavailable."));
    }
    var p;
    try {
      p = f(url, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (e) {
      return Promise.reject(new Error("Save failed: " + ((e && e.message) || e)));
    }
    return Promise.resolve(p).then(function (res) {
      var jsonp = (res && typeof res.json === "function") ? res.json() : Promise.resolve({});
      return Promise.resolve(jsonp).catch(function () { return {}; }).then(function (data) {
        if (!res || res.ok !== true) {
          var msg = (data && typeof data.error === "string" && data.error.trim())
            ? data.error.trim()
            : "Save failed (HTTP " + ((res && res.status) || "?") + ").";
          throw new Error(msg);
        }
        return data;
      });
    });
  }

  function onSave(body) {
    if (!current) throw new Error("Save failed: the roster is not mounted.");
    var bridge = hostBridge();
    if (!bridge) throw new Error("Save failed: the host bridge is unavailable.");
    var url = "/api/projects/" + encodeURIComponent(current.projectId)
            + "/packs/" + encodeURIComponent(current.packId);
    return requestSave(url, body).then(function (data) {
      if (!data || data.ok !== true || !data.pack || typeof data.pack !== "object") {
        throw new Error("Save failed: the response carried no authoritative pack.");
      }
      // The authoritative response updates the existing project/pack state...
      try {
        if (typeof bridge.applyProjectsPayload === "function") bridge.applyProjectsPayload(data);
      } catch (_) {}
      // ...and fresh session state, so the roster's thread statuses are current.
      try {
        if (typeof bridge.refreshSessions === "function") bridge.refreshSessions();
      } catch (_) {}
      return data;   // the module re-renders ONLY from data.pack
    });
  }

  function onOpenThread(tid) {
    var t = String(tid == null ? "" : tid).trim();
    if (!t) return;
    try {
      if (typeof global._closeProjectDrawer === "function") global._closeProjectDrawer();
    } catch (_) {}
    var bridge = hostBridge();
    if (bridge && typeof bridge.jumpToThread === "function") bridge.jumpToThread(t);
  }

  // --- mount / lifecycle ------------------------------------------------------

  function sync(opts) {
    opts = (opts && typeof opts === "object") ? opts : {};
    var paneId = String(opts.paneId || "projDrawerPanePacks");
    var doc = global.document;
    var pane = (doc && typeof doc.getElementById === "function") ? doc.getElementById(paneId) : null;
    if (!pane || typeof pane.appendChild !== "function") { destroyCurrent(); return null; }
    var mod = rosterModule();
    var bridge = hostBridge();
    if (!mod || !bridge) { destroyCurrent(); return null; }

    lastOpts = { paneId: paneId, projectId: (opts.projectId == null ? null : opts.projectId) };
    var st = null;
    try { st = bridge.getState() || {}; } catch (_) { st = {}; }
    var projectId = (lastOpts.projectId != null) ? lastOpts.projectId : (st.activeProjectId || null);
    var project = findProject(st.projects, projectId);
    var selected = (opts.selectedPackId != null) ? opts.selectedPackId : (st.activePackId || null);
    var pack = project ? resolvePack(project, selected) : null;
    if (!project || !pack) {
      destroyCurrent();
      note(pane, project
        ? "No packs are registered for this project."
        : "Select a project to manage its Pack domain Alphas.");
      return null;
    }

    var key = String(project.id || "") + "|" + String(pack.id || "");
    if (current && current.key === key && current.pane === pane) return current.handle;

    destroyCurrent();
    var sessions = Array.isArray(st.sessions) ? st.sessions : [];
    var handle = null;
    try {
      note(pane, "");
      handle = mod.mount(pane, {
        project: project,
        pack: pack,
        sessions: sessions,
        canEdit: canEditNow() === true,
        onSave: onSave,
        onOpenThread: onOpenThread,
      });
    } catch (_) {
      handle = null;
    }
    if (!handle || typeof handle.destroy !== "function") {
      destroyCurrent();
      note(pane, "The Pack domain-Alpha roster could not be mounted.");
      return null;
    }
    current = {
      key: key, pane: pane, handle: handle,
      projectId: String(project.id || ""), packId: String(pack.id || ""),
    };
    return handle;
  }

  // Re-sync after the user picked another project/Pack while an instance is
  // live (window._onActiveProjectChanged fires on both). Drawer closed =>
  // the close hook already destroyed it; nothing is resurrected.
  function onSelectionChanged() {
    if (!current || !lastOpts) return;
    if (!drawerOpen()) { destroyCurrent(); return; }
    var bridge = hostBridge();
    if (!bridge) { destroyCurrent(); return; }
    var sel = null;
    try {
      var st = bridge.getState() || {};
      sel = st.activePackId || null;
    } catch (_) {}
    sync({ paneId: lastOpts.paneId, projectId: lastOpts.projectId, selectedPackId: sel });
  }

  global.WolfePackAlphaRosterHost = {
    sync: sync,
    destroy: destroyCurrent,
    onSelectionChanged: onSelectionChanged,
    canEditNow: canEditNow,
  };
})(typeof window !== "undefined" ? window : globalThis);