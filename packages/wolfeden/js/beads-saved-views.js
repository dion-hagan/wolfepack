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

  const PLUGIN_SAVED_VIEWS_ROUTE = "/api/plugins/saved-views";
  const PLUGIN_SAVED_VIEWS_SCHEMA = "wolfeden-plugin-saved-views.v1";
  const RESERVED_PLUGIN_VIEW_IDS = Object.freeze({
    all: true,
    open: true,
    ready: true,
    "in-progress": true,
    blocked: true,
    closed: true,
    "my-work": true,
    default: true,
  });
  const PLUGIN_FILTER_KEYS = Object.freeze({
    status: true,
    priority: true,
    labels: true,
    issueTypes: true,
    search: true,
    hasParent: true,
  });
  const PLUGIN_VIEW_LAYOUTS = Object.freeze({
    lanes: true,
    list: true,
    timeline: true,
    kanban: true,
  });
  const PLUGIN_VIEW_GROUP_BY = Object.freeze({
    status: true,
    priority: true,
    epic: true,
    assignee: true,
    label: true,
    none: true,
  });
  const PLUGIN_VIEW_SORT_BY = Object.freeze({
    priority: true,
    updated: true,
    created: true,
    title: true,
  });
  const PLUGIN_VIEW_STATUSES = Object.freeze({
    open: true,
    in_progress: true,
    blocked: true,
    closed: true,
  });
  const PLUGIN_VIEW_ISSUE_TYPES = Object.freeze({
    task: true,
    bug: true,
    feature: true,
    epic: true,
  });
  const PLUGIN_SHORT_ID_RE = /^[a-z0-9][a-z0-9-]{1,47}$/;
  const PLUGIN_ID_RE = /^(?:(?:core|local)\.[a-z0-9]+(?:-[a-z0-9]+)*|community\.[a-z0-9]+(?:-[a-z0-9]+)*\.[a-z0-9]+(?:-[a-z0-9]+)*)$/;
  const PLUGIN_LABEL_RE = /^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,63}$/;
  const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;

  let pluginSavedViews = [];
  const pluginViewListeners = [];

  function hasOwn(obj, key) {
    return Object.prototype.hasOwnProperty.call(obj, key);
  }

  function isSafeBoundedText(value, maxLen, allowEmpty) {
    if (typeof value !== "string") return false;
    if (value.length > maxLen) return false;
    if (!allowEmpty && value.trim().length === 0) return false;
    if (value.indexOf("<") >= 0 || value.indexOf(">") >= 0) return false;
    if (CONTROL_CHAR_RE.test(value)) return false;
    return true;
  }

  function isPluginView(view) {
    return Boolean(view && (view.isPlugin === true || view.readOnly === true));
  }

  function pluginViewToState(view) {
    const layoutMap = { lanes: "board", kanban: "board", list: "dag", timeline: "timeline" };
    const sortMap = { priority: "priority", updated: "updated", created: "newest", title: "priority" };
    const filters = view && view.filters && typeof view.filters === "object" ? view.filters : {};
    const raw = {
      layout: (view && view.layout && layoutMap[view.layout]) || "timeline",
      sort_by: (view && view.sortBy && sortMap[view.sortBy]) || "priority",
      group_by: view && view.groupBy === "epic" ? "initiative" : "none",
      status: Array.isArray(filters.status) && filters.status.length ? filters.status[0] : "",
      priority: Array.isArray(filters.priority) && filters.priority.length ? String(filters.priority[0]) : "",
      label: Array.isArray(filters.labels) && filters.labels.length ? filters.labels[0] : "",
      type: Array.isArray(filters.issueTypes) && filters.issueTypes.length ? filters.issueTypes[0] : "",
      search: typeof filters.search === "string" ? filters.search : "",
    };
    return Object.freeze(normalizeViewState(raw));
  }

  function sanitizePluginSavedView(raw) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;

    const rawId = raw.id;
    if (typeof rawId !== "string" || !rawId || rawId === "__default__") return null;

    let id = rawId;
    let shortId = "";
    let pluginId = "";

    if (rawId.indexOf("plugin:") === 0) {
      const segments = rawId.split(":");
      if (segments.length !== 3) return null;
      pluginId = segments[1];
      shortId = segments[2];
      if (!PLUGIN_ID_RE.test(pluginId)) return null;
      if (!PLUGIN_SHORT_ID_RE.test(shortId) || hasOwn(RESERVED_PLUGIN_VIEW_IDS, shortId)) return null;
      if (raw.pluginId !== undefined && raw.pluginId !== pluginId) return null;
      if (raw.shortId !== undefined && raw.shortId !== shortId) return null;
    } else {
      if (!PLUGIN_SHORT_ID_RE.test(rawId) || hasOwn(RESERVED_PLUGIN_VIEW_IDS, rawId)) return null;
      shortId = rawId;
      if (raw.shortId !== undefined && raw.shortId !== shortId) return null;
      if (raw.pluginId !== undefined) {
        if (typeof raw.pluginId !== "string" || !PLUGIN_ID_RE.test(raw.pluginId)) return null;
        pluginId = raw.pluginId;
      }
    }

    if (!isSafeBoundedText(raw.label, 64, false)) return null;
    const label = raw.label.trim();

    let description = "";
    if (raw.description !== undefined) {
      if (!isSafeBoundedText(raw.description, 160, true)) return null;
      description = raw.description;
    }

    let layout = "";
    if (raw.layout !== undefined) {
      if (typeof raw.layout !== "string" || !hasOwn(PLUGIN_VIEW_LAYOUTS, raw.layout)) return null;
      layout = raw.layout;
    }

    let groupBy = "";
    if (raw.groupBy !== undefined) {
      if (typeof raw.groupBy !== "string" || !hasOwn(PLUGIN_VIEW_GROUP_BY, raw.groupBy)) return null;
      groupBy = raw.groupBy;
    }

    let sortBy = "";
    if (raw.sortBy !== undefined) {
      if (typeof raw.sortBy !== "string" || !hasOwn(PLUGIN_VIEW_SORT_BY, raw.sortBy)) return null;
      sortBy = raw.sortBy;
    }

    const rawFilters = raw.filters;
    if (!rawFilters || typeof rawFilters !== "object" || Array.isArray(rawFilters)) return null;
    const cleanFilters = {};
    const filterKeys = Object.keys(rawFilters);
    for (let i = 0; i < filterKeys.length; i++) {
      const fkey = filterKeys[i];
      if (!hasOwn(PLUGIN_FILTER_KEYS, fkey)) return null;
      const fval = rawFilters[fkey];
      if (fkey === "status") {
        if (!Array.isArray(fval)) return null;
        for (let j = 0; j < fval.length; j++) {
          if (typeof fval[j] !== "string" || !hasOwn(PLUGIN_VIEW_STATUSES, fval[j])) return null;
        }
        cleanFilters.status = Object.freeze(fval.slice());
      } else if (fkey === "priority") {
        if (!Array.isArray(fval)) return null;
        for (let j = 0; j < fval.length; j++) {
          if (typeof fval[j] !== "number" || !Number.isInteger(fval[j]) || fval[j] < 0 || fval[j] > 4) {
            return null;
          }
        }
        cleanFilters.priority = Object.freeze(fval.slice());
      } else if (fkey === "labels") {
        if (!Array.isArray(fval)) return null;
        for (let j = 0; j < fval.length; j++) {
          if (typeof fval[j] !== "string" || !PLUGIN_LABEL_RE.test(fval[j])) return null;
        }
        cleanFilters.labels = Object.freeze(fval.slice());
      } else if (fkey === "issueTypes") {
        if (!Array.isArray(fval)) return null;
        for (let j = 0; j < fval.length; j++) {
          if (typeof fval[j] !== "string" || !hasOwn(PLUGIN_VIEW_ISSUE_TYPES, fval[j])) return null;
        }
        cleanFilters.issueTypes = Object.freeze(fval.slice());
      } else if (fkey === "search") {
        if (!isSafeBoundedText(fval, 120, true)) return null;
        cleanFilters.search = fval;
      } else if (fkey === "hasParent") {
        if (typeof fval !== "boolean") return null;
        cleanFilters.hasParent = fval;
      }
    }
    Object.freeze(cleanFilters);

    const pluginName = (typeof raw.pluginName === "string" && isSafeBoundedText(raw.pluginName, 120, true))
      ? raw.pluginName
      : "";
    const pluginVersion = (typeof raw.pluginVersion === "string" && isSafeBoundedText(raw.pluginVersion, 64, true))
      ? raw.pluginVersion
      : "";
    const source = raw.source === "bundled" || raw.source === "user" ? raw.source : "";

    const record = {
      id: id,
      shortId: shortId,
      pluginId: pluginId,
      pluginName: pluginName,
      pluginVersion: pluginVersion,
      source: source,
      label: label,
      name: label,
      scope: "plugin",
      description: description,
      filters: cleanFilters,
      isPlugin: true,
      readOnly: true,
    };
    if (layout) record.layout = layout;
    if (groupBy) record.groupBy = groupBy;
    if (sortBy) record.sortBy = sortBy;
    record.state = pluginViewToState(record);
    return Object.freeze(record);
  }

  function notifyPluginViewListeners() {
    for (let i = 0; i < pluginViewListeners.length; i++) {
      try {
        pluginViewListeners[i]();
      } catch (_) {}
    }
  }

  function registerPluginSavedViews(entries, options) {
    const merge = Boolean(options && options.merge === true);
    const list = Array.isArray(entries) ? entries : [];
    const byId = Object.create(null);
    const order = [];

    if (merge) {
      for (let i = 0; i < pluginSavedViews.length; i++) {
        const existing = pluginSavedViews[i];
        if (!existing || !existing.id) continue;
        byId[existing.id] = existing;
        order.push(existing.id);
      }
    }

    for (let i = 0; i < list.length; i++) {
      const clean = sanitizePluginSavedView(list[i]);
      if (!clean) continue;
      if (!hasOwn(byId, clean.id)) order.push(clean.id);
      byId[clean.id] = clean;
    }

    pluginSavedViews = order.map(function (id) { return byId[id]; });
    notifyPluginViewListeners();
    return pluginSavedViews.slice();
  }

  function getPluginSavedViews() {
    return pluginSavedViews.slice();
  }

  async function loadPluginSavedViews(opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const fetchFn = typeof options.fetchImpl === "function"
      ? options.fetchImpl
      : (typeof fetch === "function" ? fetch : null);
    if (!fetchFn) return getPluginSavedViews();
    const url = typeof options.url === "string" && options.url ? options.url : PLUGIN_SAVED_VIEWS_ROUTE;
    try {
      const res = await fetchFn(url, { cache: "no-store" });
      if (!res || !res.ok) return getPluginSavedViews();
      const data = await res.json().catch(function () { return null; });
      if (!data || data.ok !== true || data.schema !== PLUGIN_SAVED_VIEWS_SCHEMA || !Array.isArray(data.views)) {
        return getPluginSavedViews();
      }
      return registerPluginSavedViews(data.views, { merge: false });
    } catch (_) {
      return getPluginSavedViews();
    }
  }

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

    function applyStateToBoard(viewState, sourceView) {
      if (typeof cfg.applyState === "function") {
        cfg.applyState(normalizeViewState(viewState), sourceView);
      }
    }

    function findView(id) {
      const target = String(id || "");
      for (let i = 0; i < views.length; i++) {
        if (views[i] && views[i].id === target) return views[i];
      }
      for (let i = 0; i < pluginSavedViews.length; i++) {
        if (pluginSavedViews[i] && pluginSavedViews[i].id === target) return pluginSavedViews[i];
      }
      return null;
    }

    function buildPluginViewPillEl(v, isActive) {
      const pill = document.createElement("div");
      pill.className = "beads-sv-pill beads-sv-plugin-pill" + (isActive ? " active" : "");
      pill.setAttribute("data-saved-view-id", v.id);
      pill.setAttribute("data-plugin-view", "true");
      if (v.pluginId) pill.setAttribute("data-plugin-id", v.pluginId);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "beads-sv-select-btn";
      btn.setAttribute("role", "tab");
      btn.setAttribute("aria-selected", isActive ? "true" : "false");
      btn.setAttribute("data-sv-action", "select");
      btn.setAttribute("data-view-id", v.id);
      const tipParts = [v.name];
      if (v.description) tipParts.push(v.description);
      tipParts.push(summarizeViewState(v.state));
      if (v.pluginName || v.pluginId) tipParts.push("Plugin: " + (v.pluginName || v.pluginId));
      btn.setAttribute("title", tipParts.join(" — "));

      const dot = document.createElement("span");
      dot.className = "beads-sv-dot";
      dot.setAttribute("aria-hidden", "true");

      const nameEl = document.createElement("span");
      nameEl.className = "beads-sv-name";
      nameEl.textContent = v.name;

      const badge = document.createElement("span");
      badge.className = "beads-sv-scope beads-sv-plugin-badge";
      badge.textContent = "Plugin";
      badge.setAttribute(
        "title",
        "Read-only preset from " + (v.pluginName || v.pluginId || "plugin")
      );

      btn.appendChild(dot);
      btn.appendChild(nameEl);
      btn.appendChild(badge);
      pill.appendChild(btn);
      return pill;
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
      if (!active || isPluginView(active)) return false;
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
      if (!target || isPluginView(target)) {
        confirmDeleteId = "";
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
      if (
        pluginSavedViews.length > 0 &&
        typeof document !== "undefined" &&
        typeof document.createElement === "function" &&
        typeof listEl.appendChild === "function"
      ) {
        for (let i = 0; i < pluginSavedViews.length; i++) {
          const pv = pluginSavedViews[i];
          if (!pv || !pv.id) continue;
          listEl.appendChild(buildPluginViewPillEl(pv, pv.id === activeViewId));
        }
      }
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
      applyStateToBoard(target.state, target);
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
      if (!active || isPluginView(active)) return;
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
      if (isPluginView(target)) {
        renamingViewId = "";
        showToast("Plugin saved views are read-only.", "error");
        renderPills();
        return;
      }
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
      if (isPluginView(target)) {
        confirmDeleteId = "";
        renderDeleteConfirm();
        showToast("Plugin saved views are read-only.", "error");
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
            if (!options.skipApplyState) applyStateToBoard(persistedView.state, persistedView);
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
          const target = findView(vid);
          if (!target || isPluginView(target)) return;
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
          const target = findView(vid);
          if (!target || isPluginView(target)) return;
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

    const onPluginViewsUpdated = function () {
      renderPills();
    };
    pluginViewListeners.push(onPluginViewsUpdated);

    renderPills();

    if (typeof fetch === "function" && cfg.autoLoadPluginViews !== false) {
      loadPluginSavedViews().catch(function () {});
    }

    return {
      loadViews: loadViews,
      loadPluginViews: loadPluginSavedViews,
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
        return views.concat(pluginSavedViews);
      },
      deleteView: submitDeleteView,
      renameView: submitInlineRename,
    };
  }

  return {
    ACTIVE_LS_PREFIX: ACTIVE_LS_PREFIX,
    PLUGIN_SAVED_VIEWS_ROUTE: PLUGIN_SAVED_VIEWS_ROUTE,
    PLUGIN_SAVED_VIEWS_SCHEMA: PLUGIN_SAVED_VIEWS_SCHEMA,
    DEFAULT_VIEW_STATE: DEFAULT_VIEW_STATE,
    normalizeViewState: normalizeViewState,
    statesEqual: statesEqual,
    summarizeViewState: summarizeViewState,
    readActiveViewId: readActiveViewId,
    writeActiveViewId: writeActiveViewId,
    sanitizePluginSavedView: sanitizePluginSavedView,
    registerPluginSavedViews: registerPluginSavedViews,
    loadPluginSavedViews: loadPluginSavedViews,
    getPluginSavedViews: getPluginSavedViews,
    createController: createController,
  };
});
