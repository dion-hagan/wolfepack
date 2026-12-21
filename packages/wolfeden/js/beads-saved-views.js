/* WolfeDen Tasks Page Saved Views UI & state module (wp-e3l.30)
 * UMD module exporting pure helpers for Node.js unit tests (module.exports)
 * and the interactive browser controller (window.WolfeDenSavedViews).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenSavedViews = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const ACTIVE_LS_PREFIX = "wolfeden.beadsActiveView.";
  const ALL_PROJECTS_SENTINEL = "__all__";
  const MAX_NAME_LEN = 80;
  const VALID_VIEW_MODES = ["timeline", "board", "agents", "dag"];
  const VIEW_MODE_ALIASES = { kanban: "board", table: "dag", list: "dag", by_agent: "agents", "by-agent": "agents" };
  const VALID_SORT_BY = ["priority", "updated", "newest", "blocked", "initiative"];
  const DESC_DEFAULT_SORT_KEYS = { updated: true, newest: true, blocked: true };
  const VALID_PRIORITIES = { "": true, "0": true, "1": true, "2": true, "3": true, "4": true };
  const VALID_STATUSES = {
    "": true, open: true, ready: true, in_progress: true,
    in_review: true, blocked: true, closed: true, done: true,
  };
  const VALID_TYPES = { "": true, task: true, bug: true, feature: true, epic: true, chore: true };

  const DEFAULT_VIEW_STATE = Object.freeze({
    view_mode: "timeline",
    status: "",
    priority: "",
    type: "",
    label: "",
    initiative: "all",
    pack: "",
    agent: "",
    search: "",
    sort_by: "priority",
    sort_dir: "asc",
    group_by: "none",
  });

  function escHtml(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function defaultSortDirFor(sortBy) {
    return DESC_DEFAULT_SORT_KEYS[sortBy] ? "desc" : "asc";
  }

  function normalizePriority(raw) {
    if (raw === null || raw === undefined || raw === "") return "";
    let s = String(raw).trim().toLowerCase();
    if (s.length === 2 && s[0] === "p" && s[1] >= "0" && s[1] <= "4") s = s[1];
    return VALID_PRIORITIES[s] ? s : "";
  }

  function normalizeViewState(raw) {
    const src = raw && typeof raw === "object" ? raw : {};
    let vm = String(src.view_mode != null ? src.view_mode : (src.layout != null ? src.layout : "timeline"))
      .trim().toLowerCase();
    if (VIEW_MODE_ALIASES[vm]) vm = VIEW_MODE_ALIASES[vm];
    if (VALID_VIEW_MODES.indexOf(vm) < 0) vm = "timeline";

    const st = String(src.status || "").trim().toLowerCase();
    const status = VALID_STATUSES[st] ? st : "";

    const priority = normalizePriority(
      src.priority !== undefined ? src.priority : src.priorityFilter
    );

    const tp = String(src.type != null ? src.type : (src.issue_type || "")).trim().toLowerCase();
    const type = VALID_TYPES[tp] ? tp : "";

    const label = String(src.label || "").trim().slice(0, 80);

    const rawInit = src.initiative != null
      ? src.initiative
      : (src.epic_filter != null ? src.epic_filter : src.epicFilter);
    const initiative = String(rawInit || "all").trim().slice(0, 80) || "all";

    const rawPack = src.pack != null
      ? src.pack
      : (src.pack_filter != null ? src.pack_filter : src.packFilter);
    const pack = String(rawPack || "").trim().slice(0, 128);

    const rawAgent = src.agent != null
      ? src.agent
      : (src.agent_filter != null ? src.agent_filter : src.agentFilter);
    const agent = String(rawAgent || "").trim().slice(0, 128);

    const search = String(src.search || "").trim().slice(0, 200);

    const rawSortBy = src.sort_by != null
      ? src.sort_by
      : (src.sort_key != null ? src.sort_key : (src.sort && src.sort.key));
    let sortBy = String(rawSortBy || "priority").trim().toLowerCase();
    if (VALID_SORT_BY.indexOf(sortBy) < 0) sortBy = "priority";

    const rawSortDir = src.sort_dir != null
      ? src.sort_dir
      : (src.sort && src.sort.dir);
    let sortDir = String(rawSortDir || "").trim().toLowerCase();
    if (sortDir !== "asc" && sortDir !== "desc") sortDir = defaultSortDirFor(sortBy);

    let groupBy = "none";
    if (src.group_by !== undefined && src.group_by !== null) {
      if (src.group_by === true) groupBy = "initiative";
      else {
        const gb = String(src.group_by).trim().toLowerCase();
        groupBy = gb === "initiative" ? "initiative" : "none";
      }
    } else if (src.group_by_initiative !== undefined) {
      groupBy = src.group_by_initiative ? "initiative" : "none";
    } else if (src.groupByInitiative !== undefined) {
      groupBy = src.groupByInitiative ? "initiative" : "none";
    }

    return {
      view_mode: vm,
      status: status,
      priority: priority,
      type: type,
      label: label,
      initiative: initiative,
      pack: pack,
      agent: agent,
      search: search,
      sort_by: sortBy,
      sort_dir: sortDir,
      group_by: groupBy,
    };
  }

  function statesEqual(a, b) {
    const na = normalizeViewState(a);
    const nb = normalizeViewState(b);
    return (
      na.view_mode === nb.view_mode &&
      na.status === nb.status &&
      na.priority === nb.priority &&
      na.type === nb.type &&
      na.label === nb.label &&
      na.initiative === nb.initiative &&
      na.pack === nb.pack &&
      na.agent === nb.agent &&
      na.search === nb.search &&
      na.sort_by === nb.sort_by &&
      na.sort_dir === nb.sort_dir &&
      na.group_by === nb.group_by
    );
  }

  function summarizeViewState(rawState, labels) {
    const st = normalizeViewState(rawState);
    const lab = labels && typeof labels === "object" ? labels : {};
    const modeNames = { timeline: "Timeline", board: "Board", agents: "By Agent", dag: "DAG / List" };
    const sortNames = {
      priority: "Priority",
      updated: "Updated",
      newest: "Newest",
      blocked: "Blocked",
      initiative: "Initiative",
    };
    const parts = [modeNames[st.view_mode] || st.view_mode];
    if (st.priority !== "") parts.push("P" + st.priority);
    if (st.group_by === "initiative") parts.push("Group by Initiative");
    if (st.initiative && st.initiative !== "all") {
      parts.push(
        st.initiative === "standalone"
          ? "Standalone"
          : ("Init: " + (lab.initiative || st.initiative))
      );
    }
    if (st.pack) parts.push("Pack: " + (lab.pack || st.pack));
    if (st.agent) {
      parts.push("Agent: " + (st.agent === "__unassigned__" ? "Unassigned" : (lab.agent || st.agent)));
    }
    if (st.status) parts.push("Status: " + st.status);
    if (st.type) parts.push("Type: " + st.type);
    if (st.label) parts.push("Label: " + st.label);
    if (st.search) parts.push('"' + st.search.slice(0, 24) + (st.search.length > 24 ? "..." : "") + '"');
    parts.push("Sort: " + (sortNames[st.sort_by] || st.sort_by) + " " + (st.sort_dir === "desc" ? "↓" : "↑"));
    return parts.join(" · ");
  }

  function activeStorageKey(projectId) {
    const pid = String(projectId || "").trim() || ALL_PROJECTS_SENTINEL;
    return ACTIVE_LS_PREFIX + pid;
  }

  function readActiveViewId(projectId, storage) {
    try {
      const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
      if (!store) return "";
      const raw = store.getItem(activeStorageKey(projectId));
      return raw ? String(raw).trim() : "";
    } catch (_) {
      return "";
    }
  }

  function writeActiveViewId(projectId, viewId, storage) {
    try {
      const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
      if (!store) return false;
      const key = activeStorageKey(projectId);
      const val = String(viewId || "").trim();
      if (val) store.setItem(key, val);
      else store.removeItem(key);
      return true;
    } catch (_) {
      return false;
    }
  }

  function createController(deps) {
    const cfg = deps && typeof deps === "object" ? deps : {};
    const barEl = typeof document !== "undefined" ? document.getElementById("beadsSavedViewsBar") : null;
    if (!barEl) {
      return {
        loadViews: function () { return Promise.resolve([]); },
        notifyStateChanged: function () {},
        closePopovers: function () { return false; },
        handleSseUpdate: function () {},
        getActiveView: function () { return null; },
      };
    }

    const listEl = document.getElementById("beadsSavedViewsList");
    const modBadgeEl = document.getElementById("beadsSavedViewModifiedBadge");
    const updateBtnEl = document.getElementById("beadsUpdateSavedViewBtn");
    const saveWrapEl = document.getElementById("beadsSaveViewWrap");
    const saveBtnEl = document.getElementById("beadsSaveViewBtn");
    const savePopEl = document.getElementById("beadsSaveViewPopover");
    const saveNameInput = document.getElementById("beadsSaveViewNameInput");
    const saveScopeProjBtn = document.getElementById("beadsSaveScopeProject");
    const saveScopeGlobBtn = document.getElementById("beadsSaveScopeGlobal");
    const saveScopeHintEl = document.getElementById("beadsSaveScopeHint");
    const savePreviewEl = document.getElementById("beadsSaveViewPreview");
    const saveErrorEl = document.getElementById("beadsSaveViewError");
    const saveCancelBtn = document.getElementById("beadsSaveViewCancelBtn");
    const saveSubmitBtn = document.getElementById("beadsSaveViewSubmitBtn");
    const confirmEl = document.getElementById("beadsSavedViewDeleteConfirm");
    const toastEl = document.getElementById("beadsSavedViewsToast");

    let views = [];
    let activeViewId = "";
    let renamingViewId = "";
    let shouldAutoSelectRename = false;
    let confirmDeleteId = "";
    let saveScope = "project";
    let fetchSeq = 0;
    let busy = false;
    let toastTimer = null;
    let loadedProjectKey = null;

    function getProjectId() {
      return typeof cfg.getProjectId === "function"
        ? (String(cfg.getProjectId() || "").trim() || ALL_PROJECTS_SENTINEL)
        : ALL_PROJECTS_SENTINEL;
    }

    function getProjectName(pid) {
      if (typeof cfg.getProjectName === "function") return String(cfg.getProjectName(pid) || pid);
      return pid;
    }

    function getCurrentState() {
      const raw = typeof cfg.getCurrentState === "function" ? cfg.getCurrentState() : {};
      return normalizeViewState(raw);
    }

    function getFilterLabels() {
      return typeof cfg.getFilterLabels === "function" ? cfg.getFilterLabels() : {};
    }

    function applyStateToBoard(viewState) {
      if (typeof cfg.applyState === "function") {
        cfg.applyState(normalizeViewState(viewState));
      }
    }

    function findView(id) {
      const target = String(id || "");
      for (let i = 0; i < views.length; i++) {
        if (views[i] && views[i].id === target) return views[i];
      }
      return null;
    }

    function showToast(msg, kind) {
      if (!toastEl) return;
      if (toastTimer) {
        clearTimeout(toastTimer);
        toastTimer = null;
      }
      if (!msg) {
        toastEl.hidden = true;
        toastEl.textContent = "";
        toastEl.className = "beads-sv-toast";
        return;
      }
      toastEl.textContent = String(msg);
      toastEl.className = "beads-sv-toast" + (kind === "error" ? " is-error" : " is-ok");
      toastEl.hidden = false;
      toastTimer = setTimeout(function () {
        toastEl.hidden = true;
        toastEl.textContent = "";
      }, 3400);
    }

    function setSaveError(msg) {
      if (!saveErrorEl) return;
      if (!msg) {
        saveErrorEl.hidden = true;
        saveErrorEl.textContent = "";
        return;
      }
      saveErrorEl.textContent = String(msg);
      saveErrorEl.hidden = false;
    }

    function syncScopeToggleUi() {
      const pid = getProjectId();
      const hasProject = Boolean(pid && pid !== ALL_PROJECTS_SENTINEL);
      if (!hasProject && saveScope === "project") saveScope = "global";
      if (saveScopeProjBtn) {
        saveScopeProjBtn.disabled = !hasProject;
        saveScopeProjBtn.classList.toggle("active", saveScope === "project");
        saveScopeProjBtn.setAttribute("aria-pressed", saveScope === "project" ? "true" : "false");
      }
      if (saveScopeGlobBtn) {
        saveScopeGlobBtn.classList.toggle("active", saveScope === "global");
        saveScopeGlobBtn.setAttribute("aria-pressed", saveScope === "global" ? "true" : "false");
      }
      if (saveScopeHintEl) {
        if (saveScope === "project" && hasProject) {
          saveScopeHintEl.textContent = "Visible on " + getProjectName(pid);
        } else if (!hasProject) {
          saveScopeHintEl.textContent = "Available across all projects (select a project for project-only scope)";
        } else {
          saveScopeHintEl.textContent = "Available across all projects";
        }
      }
    }

    function setSavePopoverOpen(open) {
      if (!savePopEl) return;
      savePopEl.hidden = !open;
      if (saveBtnEl) saveBtnEl.setAttribute("aria-expanded", open ? "true" : "false");
      if (open) {
        confirmDeleteId = "";
        renderDeleteConfirm();
        setSaveError("");
        const pid = getProjectId();
        saveScope = (pid && pid !== ALL_PROJECTS_SENTINEL) ? "project" : "global";
        syncScopeToggleUi();
        if (savePreviewEl) {
          savePreviewEl.textContent = summarizeViewState(getCurrentState(), getFilterLabels());
        }
        if (saveNameInput) {
          saveNameInput.value = "";
          setTimeout(function () {
            try { saveNameInput.focus(); } catch (_) {}
          }, 0);
        }
      }
    }

    function isActiveModified() {
      const active = findView(activeViewId);
      if (!active) return false;
      return !statesEqual(active.state, getCurrentState());
    }

    function renderModifiedControls() {
      const dirty = isActiveModified();
      if (modBadgeEl) modBadgeEl.hidden = !dirty;
      if (updateBtnEl) {
        updateBtnEl.hidden = !dirty;
        updateBtnEl.disabled = busy;
      }
    }

    function renderDeleteConfirm() {
      if (!confirmEl) return;
      const target = confirmDeleteId ? findView(confirmDeleteId) : null;
      if (!target) {
        confirmEl.hidden = true;
        confirmEl.innerHTML = "";
        return;
      }
      confirmEl.innerHTML =
        '<span class="beads-sv-confirm-text">Delete &ldquo;' + escHtml(target.name) + '&rdquo;?</span>' +
        '<button type="button" class="beads-sv-confirm-del" id="beadsConfirmDeleteViewBtn" data-sv-action="delete-confirm" data-view-id="' + escHtml(target.id) + '">Delete</button>' +
        '<button type="button" class="beads-sv-confirm-cancel" id="beadsCancelDeleteViewBtn" data-sv-action="delete-cancel">Cancel</button>';
      confirmEl.hidden = false;
    }

    function renderPills() {
      if (!listEl) return;
      let savedFocus = null;
      const activeEl = typeof document !== "undefined" ? document.activeElement : null;
      if (activeEl && typeof listEl.contains === "function" && listEl.contains(activeEl)) {
        if (activeEl.id === "beadsInlineRenameInput") {
          savedFocus = {
            kind: "rename-input",
            value: activeEl.value,
            selStart: activeEl.selectionStart,
            selEnd: activeEl.selectionEnd,
          };
        } else if (typeof activeEl.getAttribute === "function" && activeEl.getAttribute("data-sv-action")) {
          savedFocus = {
            kind: "action",
            action: activeEl.getAttribute("data-sv-action"),
            viewId: activeEl.getAttribute("data-view-id") || "",
          };
        }
      }

      const activeValid = Boolean(activeViewId && findView(activeViewId));
      let html =
        '<button type="button" class="beads-sv-pill beads-sv-default-pill' + (!activeValid ? " active" : "") + '"' +
        ' role="tab" aria-selected="' + (!activeValid ? "true" : "false") + '"' +
        ' data-saved-view-id="__default__" title="Default unfiltered Tasks view">' +
        '<span class="beads-sv-dot" aria-hidden="true"></span>' +
        '<span class="beads-sv-name">All Tasks</span>' +
        "</button>";

      for (let i = 0; i < views.length; i++) {
        const v = views[i];
        if (!v || !v.id) continue;
        const isActive = v.id === activeViewId;
        const isRenaming = v.id === renamingViewId;
        const summary = summarizeViewState(v.state);

        if (isRenaming) {
          html +=
            '<div class="beads-sv-pill beads-sv-pill-editing active" data-saved-view-id="' + escHtml(v.id) + '">' +
            '<input type="text" class="beads-sv-rename-input" id="beadsInlineRenameInput"' +
            ' maxlength="' + MAX_NAME_LEN + '" value="' + escHtml(v.name) + '"' +
            ' aria-label="Rename saved view" autocomplete="off">' +
            '<button type="button" class="beads-sv-icon-btn ok" id="beadsInlineRenameSaveBtn" data-sv-action="rename-confirm" data-view-id="' + escHtml(v.id) + '" aria-label="Save name" title="Save name">&#10003;</button>' +
            '<button type="button" class="beads-sv-icon-btn" id="beadsInlineRenameCancelBtn" data-sv-action="rename-cancel" aria-label="Cancel rename" title="Cancel">&#10005;</button>' +
            "</div>";
          continue;
        }

        const scopeBadge = v.scope === "global"
          ? '<span class="beads-sv-scope" title="Global saved view (all projects)">Global</span>'
          : "";
        html +=
          '<div class="beads-sv-pill' + (isActive ? " active" : "") + '" data-saved-view-id="' + escHtml(v.id) + '">' +
          '<button type="button" class="beads-sv-select-btn" role="tab" aria-selected="' + (isActive ? "true" : "false") + '"' +
          ' data-sv-action="select" data-view-id="' + escHtml(v.id) + '" title="' + escHtml(v.name + " — " + summary) + '">' +
          '<span class="beads-sv-dot" aria-hidden="true"></span>' +
          '<span class="beads-sv-name">' + escHtml(v.name) + "</span>" +
          scopeBadge +
          "</button>" +
          '<span class="beads-sv-pill-tools">' +
          '<button type="button" class="beads-sv-icon-btn" data-sv-action="rename" data-view-id="' + escHtml(v.id) + '" aria-label="Rename view ' + escHtml(v.name) + '" title="Rename view">&#9998;</button>' +
          '<button type="button" class="beads-sv-icon-btn danger" data-sv-action="delete" data-view-id="' + escHtml(v.id) + '" aria-label="Delete view ' + escHtml(v.name) + '" title="Delete view">&times;</button>' +
          "</span>" +
          "</div>";
      }

      listEl.innerHTML = html;
      renderModifiedControls();
      renderDeleteConfirm();

      if (renamingViewId) {
        const inp = document.getElementById("beadsInlineRenameInput");
        if (inp) {
          if (savedFocus && savedFocus.kind === "rename-input" && !shouldAutoSelectRename) {
            try {
              inp.value = savedFocus.value;
              inp.focus();
              if (typeof savedFocus.selStart === "number" && typeof savedFocus.selEnd === "number") {
                inp.setSelectionRange(savedFocus.selStart, savedFocus.selEnd);
              }
            } catch (_) {}
          } else if (shouldAutoSelectRename) {
            shouldAutoSelectRename = false;
            try {
              inp.focus();
              inp.select();
            } catch (_) {}
          }
        }
      } else {
        shouldAutoSelectRename = false;
        if (savedFocus && savedFocus.kind === "action" && typeof listEl.querySelectorAll === "function") {
          const match = Array.from(listEl.querySelectorAll("[data-sv-action]")).find(function (el) {
            return (
              el.getAttribute("data-sv-action") === savedFocus.action &&
              (el.getAttribute("data-view-id") || "") === savedFocus.viewId
            );
          });
          if (match && typeof match.focus === "function") {
            try { match.focus(); } catch (_) {}
          }
        }
      }
    }

    function selectDefaultView() {
      activeViewId = "";
      renamingViewId = "";
      confirmDeleteId = "";
      writeActiveViewId(getProjectId(), "");
      applyStateToBoard(DEFAULT_VIEW_STATE);
      renderPills();
    }

    function selectSavedView(viewId) {
      const target = findView(viewId);
      if (!target) return;
      activeViewId = target.id;
      renamingViewId = "";
      confirmDeleteId = "";
      writeActiveViewId(getProjectId(), target.id);
      applyStateToBoard(target.state);
      renderPills();
    }

    async function apiJson(url, opts) {
      const res = await fetch(url, Object.assign({ cache: "no-store" }, opts || {}));
      const data = await res.json().catch(function () { return {}; });
      return { ok: res.ok, status: res.status, data: data };
    }

    async function submitCreateView() {
      if (busy) return;
      const rawName = saveNameInput ? String(saveNameInput.value || "").trim() : "";
      if (!rawName) {
        setSaveError("Please enter a name for this view.");
        if (saveNameInput) saveNameInput.focus();
        return;
      }
      if (rawName.length > MAX_NAME_LEN) {
        setSaveError("View name must be " + MAX_NAME_LEN + " characters or fewer.");
        return;
      }
      const pid = getProjectId();
      const effScope = (saveScope === "project" && pid && pid !== ALL_PROJECTS_SENTINEL) ? "project" : "global";
      const body = {
        name: rawName,
        scope: effScope,
        project_id: effScope === "project" ? pid : "",
        state: getCurrentState(),
      };
      busy = true;
      if (saveSubmitBtn) saveSubmitBtn.disabled = true;
      setSaveError("");
      try {
        const resp = await apiJson("/api/beads/views", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!resp.ok || !resp.data || resp.data.ok !== true || !resp.data.view) {
          setSaveError((resp.data && resp.data.error) || ("Save failed (HTTP " + resp.status + ")"));
          return;
        }
        const created = resp.data.view;
        views.push(created);
        activeViewId = created.id;
        writeActiveViewId(pid, created.id);
        setSavePopoverOpen(false);
        renderPills();
        showToast('Saved view "' + created.name + '"', "ok");
      } catch (err) {
        setSaveError(err && err.message ? err.message : "Could not save view.");
      } finally {
        busy = false;
        if (saveSubmitBtn) saveSubmitBtn.disabled = false;
        renderModifiedControls();
      }
    }

    async function submitUpdateActiveView() {
      if (busy) return;
      const active = findView(activeViewId);
      if (!active) return;
      busy = true;
      renderModifiedControls();
      try {
        const resp = await apiJson("/api/beads/views/" + encodeURIComponent(active.id), {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ state: getCurrentState() }),
        });
        if (!resp.ok || !resp.data || resp.data.ok !== true || !resp.data.view) {
          showToast((resp.data && resp.data.error) || "Could not update view.", "error");
          return;
        }
        const updated = resp.data.view;
        for (let i = 0; i < views.length; i++) {
          if (views[i] && views[i].id === updated.id) {
            views[i] = updated;
            break;
          }
        }
        renderPills();
        showToast('Updated view "' + updated.name + '"', "ok");
      } catch (err) {
        showToast(err && err.message ? err.message : "Could not update view.", "error");
      } finally {
        busy = false;
        renderModifiedControls();
      }
    }

    async function submitInlineRename(viewId) {
      if (busy) return;
      const target = findView(viewId);
      const inp = document.getElementById("beadsInlineRenameInput");
      if (!target || !inp) return;
      const nextName = String(inp.value || "").trim();
      if (!nextName) {
        showToast("View name cannot be empty.", "error");
        inp.focus();
        return;
      }
      if (nextName === target.name) {
        renamingViewId = "";
        renderPills();
        return;
      }
      busy = true;
      try {
        const resp = await apiJson("/api/beads/views/" + encodeURIComponent(target.id), {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: nextName }),
        });
        if (!resp.ok || !resp.data || resp.data.ok !== true || !resp.data.view) {
          showToast((resp.data && resp.data.error) || "Could not rename view.", "error");
          inp.focus();
          return;
        }
        const updated = resp.data.view;
        for (let i = 0; i < views.length; i++) {
          if (views[i] && views[i].id === updated.id) {
            views[i] = updated;
            break;
          }
        }
        renamingViewId = "";
        renderPills();
        showToast('Renamed view to "' + updated.name + '"', "ok");
      } catch (err) {
        showToast(err && err.message ? err.message : "Could not rename view.", "error");
      } finally {
        busy = false;
      }
    }

    async function submitDeleteView(viewId) {
      if (busy) return;
      const target = findView(viewId);
      if (!target) {
        confirmDeleteId = "";
        renderDeleteConfirm();
        return;
      }
      busy = true;
      try {
        const resp = await apiJson("/api/beads/views/" + encodeURIComponent(target.id), {
          method: "DELETE",
        });
        if (!resp.ok || !resp.data || resp.data.ok !== true) {
          showToast((resp.data && resp.data.error) || "Could not delete view.", "error");
          return;
        }
        views = views.filter(function (v) { return v && v.id !== target.id; });
        confirmDeleteId = "";
        if (renamingViewId === target.id) renamingViewId = "";
        if (activeViewId === target.id) {
          activeViewId = "";
          writeActiveViewId(getProjectId(), "");
        }
        renderPills();
        showToast('Deleted view "' + target.name + '"', "ok");
      } catch (err) {
        showToast(err && err.message ? err.message : "Could not delete view.", "error");
      } finally {
        busy = false;
      }
    }

    async function loadViews(opts) {
      const options = opts && typeof opts === "object" ? opts : {};
      const pid = getProjectId();
      const seq = ++fetchSeq;
      const qs = (pid && pid !== ALL_PROJECTS_SENTINEL)
        ? ("?project_id=" + encodeURIComponent(pid))
        : "";
      try {
        const resp = await apiJson("/api/beads/views" + qs);
        if (seq !== fetchSeq) return views;
        if (!resp.ok || !resp.data || resp.data.ok !== true) return views;
        views = Array.isArray(resp.data.views) ? resp.data.views : [];

        const projectChanged = loadedProjectKey !== pid;
        loadedProjectKey = pid;
        const shouldRestore = Boolean(options.applyPersisted || projectChanged);

        if (shouldRestore) {
          const persistedId = readActiveViewId(pid);
          const persistedView = persistedId ? findView(persistedId) : null;
          if (persistedView) {
            activeViewId = persistedView.id;
            if (!options.skipApplyState) applyStateToBoard(persistedView.state);
          } else {
            if (persistedId) writeActiveViewId(pid, "");
            if (activeViewId && !findView(activeViewId)) activeViewId = "";
          }
        } else if (activeViewId && !findView(activeViewId)) {
          activeViewId = "";
          writeActiveViewId(pid, "");
        }
        renderPills();
        return views;
      } catch (_) {
        return views;
      }
    }

    function closePopovers() {
      let closed = false;
      if (savePopEl && !savePopEl.hidden) {
        setSavePopoverOpen(false);
        closed = true;
      }
      if (renamingViewId) {
        renamingViewId = "";
        renderPills();
        closed = true;
      }
      if (confirmDeleteId) {
        confirmDeleteId = "";
        renderDeleteConfirm();
        closed = true;
      }
      return closed;
    }

    // --- Event wiring ---
    if (listEl) {
      listEl.addEventListener("click", function (ev) {
        const target = ev.target && typeof ev.target.closest === "function" ? ev.target : null;
        if (!target) return;
        const defBtn = target.closest('[data-saved-view-id="__default__"]');
        if (defBtn) {
          selectDefaultView();
          return;
        }
        const actBtn = target.closest("[data-sv-action]");
        if (!actBtn) return;
        const action = actBtn.getAttribute("data-sv-action");
        const vid = actBtn.getAttribute("data-view-id") || "";
        if (action === "select") {
          selectSavedView(vid);
        } else if (action === "rename") {
          ev.stopPropagation();
          setSavePopoverOpen(false);
          confirmDeleteId = "";
          renamingViewId = vid;
          shouldAutoSelectRename = true;
          renderPills();
        } else if (action === "rename-confirm") {
          ev.stopPropagation();
          submitInlineRename(vid);
        } else if (action === "rename-cancel") {
          ev.stopPropagation();
          renamingViewId = "";
          renderPills();
        } else if (action === "delete") {
          ev.stopPropagation();
          setSavePopoverOpen(false);
          renamingViewId = "";
          confirmDeleteId = vid;
          renderDeleteConfirm();
        }
      });

      listEl.addEventListener("keydown", function (ev) {
        const inp = ev.target && ev.target.id === "beadsInlineRenameInput" ? ev.target : null;
        if (!inp) return;
        if (ev.key === "Enter") {
          ev.preventDefault();
          ev.stopPropagation();
          submitInlineRename(renamingViewId);
        } else if (ev.key === "Escape" || ev.key === "Esc") {
          ev.preventDefault();
          ev.stopPropagation();
          renamingViewId = "";
          renderPills();
        }
      });
    }

    if (confirmEl) {
      confirmEl.addEventListener("click", function (ev) {
        const btn = ev.target && typeof ev.target.closest === "function" ? ev.target.closest("[data-sv-action]") : null;
        if (!btn) return;
        const act = btn.getAttribute("data-sv-action");
        if (act === "delete-confirm") {
          submitDeleteView(btn.getAttribute("data-view-id") || confirmDeleteId);
        } else if (act === "delete-cancel") {
          confirmDeleteId = "";
          renderDeleteConfirm();
        }
      });
    }

    if (updateBtnEl) {
      updateBtnEl.addEventListener("click", function () {
        submitUpdateActiveView();
      });
    }

    if (saveBtnEl) {
      saveBtnEl.addEventListener("click", function (ev) {
        ev.stopPropagation();
        setSavePopoverOpen(Boolean(savePopEl && savePopEl.hidden));
      });
    }

    if (saveScopeProjBtn) {
      saveScopeProjBtn.addEventListener("click", function () {
        if (saveScopeProjBtn.disabled) return;
        saveScope = "project";
        syncScopeToggleUi();
      });
    }
    if (saveScopeGlobBtn) {
      saveScopeGlobBtn.addEventListener("click", function () {
        saveScope = "global";
        syncScopeToggleUi();
      });
    }
    if (saveCancelBtn) {
      saveCancelBtn.addEventListener("click", function () { setSavePopoverOpen(false); });
    }
    if (saveSubmitBtn) {
      saveSubmitBtn.addEventListener("click", function () { submitCreateView(); });
    }
    if (saveNameInput) {
      saveNameInput.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") {
          ev.preventDefault();
          submitCreateView();
        } else if (ev.key === "Escape" || ev.key === "Esc") {
          ev.preventDefault();
          ev.stopPropagation();
          setSavePopoverOpen(false);
        }
      });
    }

    document.addEventListener("click", function (ev) {
      const t = ev.target;
      if (!t || typeof t.closest !== "function") return;
      if (savePopEl && !savePopEl.hidden && saveWrapEl && !t.closest("#beadsSaveViewWrap")) {
        setSavePopoverOpen(false);
      }
    });

    // Cross-tab sync: refresh views if another tab changed active view or server emitted SSE update
    if (typeof window !== "undefined") {
      window.addEventListener("storage", function (ev) {
        if (!ev || !ev.key || ev.key.indexOf(ACTIVE_LS_PREFIX) !== 0) return;
        const pid = getProjectId();
        if (ev.key !== activeStorageKey(pid)) return;
        const nextId = String(ev.newValue || "").trim();
        if (nextId === activeViewId) return;
        if (!nextId) {
          activeViewId = "";
          renderPills();
        } else {
          const found = findView(nextId);
          if (found) {
            activeViewId = found.id;
            applyStateToBoard(found.state);
            renderPills();
          } else {
            loadViews({ applyPersisted: true });
          }
        }
      });
    }

    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", function () {
        if (document.visibilityState === "visible" && loadedProjectKey !== null) {
          loadViews({ applyPersisted: false });
        }
      });
    }

    renderPills();

    return {
      loadViews: loadViews,
      notifyStateChanged: function () {
        renderModifiedControls();
        if (savePopEl && !savePopEl.hidden && savePreviewEl) {
          savePreviewEl.textContent = summarizeViewState(getCurrentState(), getFilterLabels());
        }
      },
      closePopovers: closePopovers,
      handleSseUpdate: function () {
        loadViews({ applyPersisted: false });
      },
      getActiveView: function () {
        return findView(activeViewId);
      },
      getViews: function () {
        return views.slice();
      },
    };
  }

  return {
    ACTIVE_LS_PREFIX: ACTIVE_LS_PREFIX,
    DEFAULT_VIEW_STATE: DEFAULT_VIEW_STATE,
    normalizeViewState: normalizeViewState,
    statesEqual: statesEqual,
    summarizeViewState: summarizeViewState,
    readActiveViewId: readActiveViewId,
    writeActiveViewId: writeActiveViewId,
    createController: createController,
  };
});
