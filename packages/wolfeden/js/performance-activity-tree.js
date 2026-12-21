/* Live Agent Activity Tree helpers for WolfeDen's Performance page (wp-e3l.10).
 *
 * Self-contained browser module with zero external dependencies, served via
 * routes_static.py at /js/performance-activity-tree.js. Pure, DOM-free helpers
 * shared by the browser runtime (window.WolfeDenActivityTree) and Node.js
 * unit tests (module.exports).
 *
 * Builds the lineage hierarchy shown at the top of #performanceView:
 * Den Lead -> Project -> Lead Alpha -> Betas -> Pups / Reviewers, with
 * running / active / idle / blocked classification, deterministic sorting,
 * status filtering (with ancestor context nodes) and XSS-safe HTML rendering
 * (summary hero banner, filter pills, accessible tree rows). Theme-safe: the
 * renderer emits only markup + class hooks; styling lives in the page CSS.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenActivityTree = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const ACTIVITY_STATUSES = Object.freeze(["running", "active", "idle", "blocked"]);
  const DEFAULT_ACTIVE_WINDOW_MS = 30 * 60 * 1000;

  const DEN_GROUP_ID = "group:den";
  const WORKSPACE_GROUP_ID = "group:workspace";

  const STATUS_RANK = { running: 0, blocked: 1, active: 2, idle: 3 };
  const ROLE_SORT_RANK = { den_lead: 0, alpha: 1, beta: 2, reviewer: 3, pup: 4 };
  const ROLE_LABELS = {
    den_lead: "Den Lead",
    alpha: "Alpha",
    beta: "Beta",
    reviewer: "Reviewer",
    pup: "Pup",
  };
  const STATUS_PILL_LABELS = { running: "Running", active: "Active", idle: "Idle", blocked: "Blocked" };

  // ------------------------------------------------------------------
  // Small shared helpers
  // ------------------------------------------------------------------

  function escHtml(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function finiteNum(val) {
    if (val == null || val === "" || typeof val === "boolean") return null;
    const n = Number(val);
    return Number.isFinite(n) ? n : null;
  }

  // String/number -> trimmed string; anything else -> "" (never "[object Object]").
  function strTrim(val) {
    if (val == null) return "";
    if (typeof val === "string") return val.trim();
    if (typeof val === "number" && Number.isFinite(val)) return String(val);
    return "";
  }

  function emptyCounts() {
    return { all: 0, running: 0, active: 0, idle: 0, blocked: 0 };
  }

  function cloneCounts(c) {
    const src = c && typeof c === "object" ? c : {};
    return {
      all: Math.max(0, Math.floor(finiteNum(src.all) || 0)),
      running: Math.max(0, Math.floor(finiteNum(src.running) || 0)),
      active: Math.max(0, Math.floor(finiteNum(src.active) || 0)),
      idle: Math.max(0, Math.floor(finiteNum(src.idle) || 0)),
      blocked: Math.max(0, Math.floor(finiteNum(src.blocked) || 0)),
    };
  }

  // Unix seconds or milliseconds, ISO strings, or Date -> epoch ms (or null).
  function parseTimestampMs(val) {
    if (val == null || val === "") return null;
    if (val instanceof Date) {
      const t = val.getTime();
      return Number.isFinite(t) ? t : null;
    }
    let n = null;
    if (typeof val === "number") {
      n = Number.isFinite(val) ? val : null;
    } else if (typeof val === "string") {
      const s = val.trim();
      if (!s) return null;
      if (/^-?\d+(\.\d+)?$/.test(s)) {
        n = Number(s);
      } else {
        const t = Date.parse(s);
        return Number.isFinite(t) ? t : null;
      }
    }
    if (n === null) return null;
    if (n <= 0) return null;
    // Heuristic: values >= 1e11 are already milliseconds; smaller are seconds.
    return n >= 1e11 ? n : n * 1000;
  }

  function sessionTimestampMs(session) {
    if (!session || typeof session !== "object") return null;
    const fields = ["updated_at", "last_activity_at", "created_at"];
    for (let i = 0; i < fields.length; i += 1) {
      const t = parseTimestampMs(session[fields[i]]);
      if (t !== null) return t;
    }
    return null;
  }

  function pickUpdated(s) {
    const fields = ["updated_at", "last_activity_at", "created_at"];
    for (let i = 0; i < fields.length; i += 1) {
      const v = s[fields[i]];
      if (v == null || v === "") continue;
      const t = parseTimestampMs(v);
      if (t !== null) return { raw: v, ms: t };
    }
    for (let i = 0; i < fields.length; i += 1) {
      const v = s[fields[i]];
      if (v != null && v !== "") return { raw: v, ms: null };
    }
    return { raw: "", ms: null };
  }

  function safeCallStr(fn, session) {
    if (typeof fn !== "function") return "";
    try {
      return strTrim(fn(session));
    } catch (_) {
      return "";
    }
  }

  function truncateText(text, max) {
    const s = String(text == null ? "" : text);
    if (s.length <= max) return s;
    return s.slice(0, Math.max(0, max - 1)) + "…";
  }
  // ------------------------------------------------------------------
  // Status classification & role normalization
  // ------------------------------------------------------------------

  function classifyActivityStatus(session, opts) {
    const s = session && typeof session === "object" ? session : {};
    const options = opts && typeof opts === "object" ? opts : {};
    const nowNum = finiteNum(options.nowMs);
    const nowMs = nowNum !== null ? nowNum : Date.now();
    let windowMs = finiteNum(options.activeWindowMs);
    if (windowMs === null || windowMs < 0) windowMs = DEFAULT_ACTIVE_WINDOW_MS;

    const status = strTrim(s.status).toLowerCase();
    const previewKind = strTrim(s.status_preview_kind).toLowerCase();

    // 1. blocked (highest priority): explicit states, preview kinds, pending
    // approvals, or a blocker note on a thread that is not finished.
    const pendingCount = Number(s.pending_approval_count || 0);
    const blocker = strTrim(s.blocker_summary);
    if (
      status === "blocked" ||
      status === "error" ||
      previewKind === "blocked" ||
      previewKind === "action" ||
      s.has_pending_approval === true ||
      (Number.isFinite(pendingCount) && pendingCount > 0) ||
      (blocker !== "" && status !== "done" && status !== "completed")
    ) {
      return "blocked";
    }

    // 2. running
    if (
      status === "running" ||
      s.is_running === true ||
      s.in_flight === true ||
      previewKind === "working"
    ) {
      return "running";
    }

    // 3. active: explicit live-ish states, or updated inside the window.
    if (
      status === "active" ||
      status === "queued" ||
      status === "waiting" ||
      s.is_live_seat === true
    ) {
      return "active";
    }
    const tsMs = sessionTimestampMs(s);
    if (tsMs !== null && nowMs - tsMs <= windowMs) {
      return "active";
    }

    // 4. idle: everything else.
    return "idle";
  }

  function normalizeActivityRole(role, session) {
    const raw = strTrim(role).toLowerCase();
    const s = session && typeof session === "object" ? session : null;
    if (raw === "den_lead") return "den_lead";
    if (s && (Boolean(s.is_den_lead) || strTrim(s.scope).toLowerCase() === "den")) {
      return "den_lead";
    }
    if (raw === "alpha" || raw === "wolfe" || raw === "orchestrator" || raw === "lead") {
      return "alpha";
    }
    if (raw === "beta" || raw === "manager") return "beta";
    if (raw === "reviewer") return "reviewer";
    return "pup";
  }

  // ------------------------------------------------------------------
  // Time formatting (locale-aware via Intl, never hardcoded PT/UTC)
  // ------------------------------------------------------------------

  function formatLocalTimestamp(isoOrEpoch) {
    const t = parseTimestampMs(isoOrEpoch);
    if (t === null) return "";
    const dt = new Date(t);
    if (Number.isNaN(dt.getTime())) return "";
    try {
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        timeZoneName: "short",
      }).format(dt);
    } catch (_) {
      try {
        return dt.toLocaleString();
      } catch (_2) {
        return "";
      }
    }
  }

  function formatRelativeAge(isoOrEpoch, nowMs) {
    const t = parseTimestampMs(isoOrEpoch);
    if (t === null) return "";
    const nowNum = finiteNum(nowMs);
    const now = nowNum !== null ? nowNum : Date.now();
    let diff = now - t;
    if (!Number.isFinite(diff) || diff < 0) diff = 0;
    const minutes = Math.floor(diff / 60000);
    if (minutes < 1) return "just now";
    if (minutes < 60) return minutes + "m ago";
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + "h ago";
    const days = Math.floor(hours / 24);
    return days + "d ago";
  }

  function defaultDisplayTitle(s) {
    if (!s || typeof s !== "object") return "";
    return (
      strTrim(s.display_title) ||
      strTrim(s.title) ||
      strTrim(s.label) ||
      strTrim(s.run_id) ||
      strTrim(s.session_id) ||
      strTrim(s.id) ||
      ""
    );
  }

  function defaultModelLabel(s) {
    if (!s || typeof s !== "object") return "";
    return strTrim(s.resolved_model) || strTrim(s.model) || strTrim(s.actual_model) || "";
  }

  function defaultIsArchived(s) {
    return Boolean(s && typeof s === "object" && s.archived);
  }
  // ------------------------------------------------------------------
  // Tree building
  // ------------------------------------------------------------------

  function buildActivityTree(sessions, projects, denLead, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const nowNum = finiteNum(options.nowMs);
    const nowMs = nowNum !== null ? nowNum : Date.now();
    let activeWindowMs = finiteNum(options.activeWindowMs);
    if (activeWindowMs === null || activeWindowMs < 0) activeWindowMs = DEFAULT_ACTIVE_WINDOW_MS;

    const isArchivedFn = typeof options.isArchivedFn === "function" ? options.isArchivedFn : defaultIsArchived;
    const displayTitleFn = typeof options.displayTitleFn === "function" ? options.displayTitleFn : null;
    const modelLabelFn = typeof options.modelLabelFn === "function" ? options.modelLabelFn : null;
    const projectIdForFn = typeof options.projectIdForFn === "function" ? options.projectIdForFn : null;

    const list = Array.isArray(sessions) ? sessions : [];
    const projList = Array.isArray(projects) ? projects : [];
    const dl = denLead && typeof denLead === "object" ? denLead : null;

    // 1. Filter archived sessions, dedupe by id (first wins), build the
    // alias_ids lookup used for parent resolution.
    const byId = new Map();
    const ordered = [];
    const canonicalIds = new Set();
    for (let i = 0; i < list.length; i += 1) {
      const s = list[i];
      if (!s || typeof s !== "object") continue;
      let archived = false;
      try {
        archived = Boolean(isArchivedFn(s));
      } catch (_) {
        archived = Boolean(s.archived);
      }
      if (archived) continue;
      const id = strTrim(s.id);
      if (!id) continue;
      if (byId.has(id)) continue; // duplicate id: first occurrence wins
      byId.set(id, s);
      ordered.push(s);
      canonicalIds.add(id);
    }

    const aliasToId = new Map();
    for (let i = 0; i < ordered.length; i += 1) {
      const s = ordered[i];
      const id = strTrim(s.id);
      const rawAliases = [];
      if (Array.isArray(s.alias_ids)) rawAliases.push.apply(rawAliases, s.alias_ids);
      if (Array.isArray(s.prior_session_ids)) rawAliases.push.apply(rawAliases, s.prior_session_ids);
      if (s.session_id) rawAliases.push(s.session_id);
      if (s.run_id) rawAliases.push(s.run_id);
      if (s.agy_conversation_id) rawAliases.push(s.agy_conversation_id);
      for (let j = 0; j < rawAliases.length; j += 1) {
        const key = strTrim(rawAliases[j]);
        if (!key || canonicalIds.has(key) || aliasToId.has(key)) continue;
        aliasToId.set(key, id);
      }
    }

    function resolveSessionId(rawId) {
      const key = strTrim(rawId);
      if (!key) return "";
      if (byId.has(key)) return key;
      const mapped = aliasToId.get(key);
      return mapped && byId.has(mapped) ? mapped : "";
    }

    // 2. Den Lead detection + project lookup helpers.
    const denLeadThreadId = dl ? strTrim(dl.thread_id) : "";
    const resolvedDenLeadId = denLeadThreadId ? resolveSessionId(denLeadThreadId) : "";
    const denIds = new Set();
    for (let i = 0; i < ordered.length; i += 1) {
      const s = ordered[i];
      const id = strTrim(s.id);
      if (
        normalizeActivityRole(s.role, s) === "den_lead" ||
        (denLeadThreadId !== "" && (id === denLeadThreadId || id === resolvedDenLeadId))
      ) {
        denIds.add(id);
      }
    }

    // Any session whose resolved parent chain reaches a Den Lead seat stays
    // in the Den Lead lineage group (even if it carries a project_id), matching
    // WolfeDen's sidebar Den Lead subtree semantics.
    const denSubtreeIds = new Set();
    if (denIds.size > 0) {
      for (let i = 0; i < ordered.length; i += 1) {
        const startId = strTrim(ordered[i].id);
        if (denIds.has(startId)) continue;
        const seen = new Set([startId]);
        let cur = ordered[i];
        while (cur) {
          const pid = resolveSessionId(strTrim(cur.parent_id) || strTrim(cur.parent_session_id));
          if (!pid || seen.has(pid)) break;
          if (denIds.has(pid) || denSubtreeIds.has(pid)) {
            denSubtreeIds.add(startId);
            break;
          }
          seen.add(pid);
          cur = byId.get(pid) || null;
        }
      }
    }

    function findProject(projectId) {
      const key = strTrim(projectId);
      if (!key) return null;
      for (let i = 0; i < projList.length; i += 1) {
        const p = projList[i];
        if (!p || typeof p !== "object") continue;
        if (strTrim(p.id) === key || strTrim(p.slug) === key) return p;
      }
      return null;
    }

    function projectIdFor(s) {
      if (projectIdForFn) {
        const v = safeCallStr(projectIdForFn, s);
        if (v) return v;
      }
      return strTrim(s.project_id) || strTrim(s.projectId) || strTrim(s.project);
    }

    // 3. Create groups + agent nodes; count every included session once.
    const groupByKey = new Map();
    const allGroups = [];
    const nodeById = new Map();
    const metaById = new Map();
    const membersByGroup = new Map();
    const globalCounts = emptyCounts();

    function createGroup(fields) {
      const g = {
        kind: "group",
        groupType: fields.groupType,
        id: fields.id,
      };
      if (fields.groupType === "project") g.projectId = fields.projectId || "";
      g.label = fields.label || "";
      g.slug = fields.slug || "";
      g.color = fields.color || "";
      g.counts = emptyCounts();
      g.children = [];
      groupByKey.set(g.id, g);
      allGroups.push(g);
      return g;
    }

    function denGroup() {
      const existing = groupByKey.get(DEN_GROUP_ID);
      if (existing) return existing;
      return createGroup({
        groupType: "den_lead",
        id: DEN_GROUP_ID,
        label: (dl && strTrim(dl.name)) || "Den Lead",
        slug: "den",
        color: "",
      });
    }

    function projectGroup(project) {
      const pid = strTrim(project.id);
      const key = "group:" + pid;
      const existing = groupByKey.get(key);
      if (existing) return existing;
      return createGroup({
        groupType: "project",
        id: key,
        projectId: pid,
        label: strTrim(project.name) || pid,
        slug: strTrim(project.slug) || "",
        color: strTrim(project.color) || "",
      });
    }

    function workspaceGroup() {
      const existing = groupByKey.get(WORKSPACE_GROUP_ID);
      if (existing) return existing;
      return createGroup({
        groupType: "project",
        id: WORKSPACE_GROUP_ID,
        projectId: "",
        label: "Workspace",
        slug: "",
        color: "",
      });
    }
    for (let i = 0; i < ordered.length; i += 1) {
      const s = ordered[i];
      const id = strTrim(s.id);
      const status = classifyActivityStatus(s, { nowMs: nowMs, activeWindowMs: activeWindowMs });
      const role = normalizeActivityRole(s.role, s);
      const upd = pickUpdated(s);

      let group;
      let nodeProjectId = "";
      if (denIds.has(id) || denSubtreeIds.has(id)) {
        group = denGroup();
      } else {
        const project = findProject(projectIdFor(s));
        if (project) {
          group = projectGroup(project);
          nodeProjectId = strTrim(project.id);
        } else {
          group = workspaceGroup();
        }
      }

      let title = displayTitleFn ? safeCallStr(displayTitleFn, s) : "";
      if (!title) title = defaultDisplayTitle(s);
      let model = modelLabelFn ? safeCallStr(modelLabelFn, s) : "";
      if (!model) model = defaultModelLabel(s);

      const node = {
        kind: "agent",
        id: id,
        parentId: "",
        role: role,
        roleLabel: ROLE_LABELS[role] || "Pup",
        status: status,
        title: title,
        model: model,
        preview: strTrim(s.status_preview) || strTrim(s.preview) || "",
        blockerSummary: strTrim(s.blocker_summary) || "",
        updatedAt: upd.raw,
        localTime: formatLocalTimestamp(upd.raw),
        relativeAge: formatRelativeAge(upd.raw, nowMs),
        projectId: nodeProjectId,
        packId: strTrim(s.pack_id) || strTrim(s.packId) || strTrim(s.pack),
        children: [],
        counts: emptyCounts(),
      };

      metaById.set(id, { tsMs: upd.ms, groupKey: group.id });
      nodeById.set(id, node);
      if (!membersByGroup.has(group.id)) membersByGroup.set(group.id, []);
      membersByGroup.get(group.id).push(node);
      globalCounts.all += 1;
      globalCounts[status] += 1;
    }

    // 4a. Static same-group parent edges (alias-resolved, never self).
    const parentEdgeById = new Map();
    for (let i = 0; i < ordered.length; i += 1) {
      const s = ordered[i];
      const childId = strTrim(s.id);
      const childMeta = metaById.get(childId);
      if (!childMeta) continue;
      const pid = resolveSessionId(strTrim(s.parent_id) || strTrim(s.parent_session_id));
      if (!pid || pid === childId) continue;
      const parentMeta = metaById.get(pid);
      if (!parentMeta || parentMeta.groupKey !== childMeta.groupKey) continue;
      parentEdgeById.set(childId, pid);
    }

    // True when walking parent edges from startId reaches targetId (cycle guard).
    function leadsTo(startId, targetId) {
      const seen = new Set();
      let cur = startId;
      while (cur && !seen.has(cur)) {
        if (cur === targetId) return true;
        seen.add(cur);
        cur = parentEdgeById.get(cur) || "";
      }
      return false;
    }

    // 4b. Cycle-safe explicit attachment under the parent session.
    parentEdgeById.forEach(function (pid, childId) {
      if (leadsTo(pid, childId)) return;
      const childNode = nodeById.get(childId);
      const parentNode = nodeById.get(pid);
      if (!childNode || !parentNode) return;
      childNode.parentId = pid;
      parentNode.children.push(childNode);
    });

    // 4c. Project-group Beta fallback: a Beta with no explicit parent nests
    // under the single Lead Alpha of that project (or the one matching its
    // pack_id), so the hierarchy reads Project -> Lead Alpha -> Betas -> ...
    for (let gi = 0; gi < allGroups.length; gi += 1) {
      const g = allGroups[gi];
      if (g.groupType !== "project") continue;
      const members = membersByGroup.get(g.id) || [];
      const alphas = members.filter(function (n) { return n.role === "alpha"; });
      if (!alphas.length) continue;
      const betas = members.filter(function (n) { return n.role === "beta" && !n.parentId; });
      for (let bi = 0; bi < betas.length; bi += 1) {
        const beta = betas[bi];
        let candidates = alphas;
        if (candidates.length !== 1 && beta.packId) {
          candidates = alphas.filter(function (a) { return a.packId === beta.packId; });
        }
        if (candidates.length !== 1) continue;
        const alpha = candidates[0];
        if (leadsTo(alpha.id, beta.id)) continue;
        beta.parentId = alpha.id;
        alpha.children.push(beta);
      }
    }
    // 5. Finalize: top-level members, recursive counts, deterministic sort.
    function metaTs(id) {
      const m = metaById.get(id);
      return m && m.tsMs !== null && m.tsMs !== undefined ? m.tsMs : -Infinity;
    }

    function compareNodes(a, b) {
      const sa = STATUS_RANK[a.status] !== undefined ? STATUS_RANK[a.status] : 9;
      const sb = STATUS_RANK[b.status] !== undefined ? STATUS_RANK[b.status] : 9;
      if (sa !== sb) return sa - sb;
      const ra = ROLE_SORT_RANK[a.role] !== undefined ? ROLE_SORT_RANK[a.role] : 9;
      const rb = ROLE_SORT_RANK[b.role] !== undefined ? ROLE_SORT_RANK[b.role] : 9;
      if (ra !== rb) return ra - rb;
      const ta = metaTs(a.id);
      const tb = metaTs(b.id);
      if (ta !== tb) return tb - ta; // most recently updated first
      const la = String(a.title || "");
      const lb = String(b.title || "");
      if (la !== lb) return la < lb ? -1 : 1;
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    }

    function sumCounts(nodes) {
      const c = emptyCounts();
      for (let i = 0; i < nodes.length; i += 1) {
        const cc = nodes[i].counts;
        c.all += cc.all;
        c.running += cc.running;
        c.active += cc.active;
        c.idle += cc.idle;
        c.blocked += cc.blocked;
      }
      return c;
    }

    function finalizeChildren(nodes) {
      nodes.sort(compareNodes);
      for (let i = 0; i < nodes.length; i += 1) {
        const n = nodes[i];
        finalizeChildren(n.children);
        const c = emptyCounts();
        c.all = 1;
        c[n.status] += 1;
        for (let j = 0; j < n.children.length; j += 1) {
          const cc = n.children[j].counts;
          c.all += cc.all;
          c.running += cc.running;
          c.active += cc.active;
          c.idle += cc.idle;
          c.blocked += cc.blocked;
        }
        n.counts = c;
      }
    }

    function finalizeGroup(g, members) {
      const topLevel = [];
      for (let i = 0; i < members.length; i += 1) {
        const n = members[i];
        if (!n.parentId) topLevel.push(n);
      }
      finalizeChildren(topLevel);
      g.children = topLevel;
      g.counts = sumCounts(topLevel);
    }

    for (let i = 0; i < allGroups.length; i += 1) {
      const g = allGroups[i];
      finalizeGroup(g, membersByGroup.get(g.id) || []);
    }

    // 6. Sort groups: Den Lead always first; then groups with running/blocked
    // agents, then active count descending, then label ascending.
    const denGroupObj = groupByKey.get(DEN_GROUP_ID) || null;
    const projectGroups = allGroups.filter(function (g) { return g !== denGroupObj; });
    projectGroups.sort(function (a, b) {
      const hotA = a.counts.running + a.counts.blocked > 0 ? 0 : 1;
      const hotB = b.counts.running + b.counts.blocked > 0 ? 0 : 1;
      if (hotA !== hotB) return hotA - hotB;
      if (a.counts.active !== b.counts.active) return b.counts.active - a.counts.active;
      const la = String(a.label || "");
      const lb = String(b.label || "");
      if (la !== lb) return la < lb ? -1 : 1;
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });

    const roots = [];
    if (denGroupObj && denGroupObj.children.length) roots.push(denGroupObj);
    for (let i = 0; i < projectGroups.length; i += 1) {
      if (projectGroups[i].children.length) roots.push(projectGroups[i]);
    }

    return { counts: globalCounts, roots: roots, totalAgents: globalCounts.all };
  }

  // ------------------------------------------------------------------
  // Filtering (keeps matching agents + their ancestor context chains)
  // ------------------------------------------------------------------

  function normalizeActivityFilter(filterStatus) {
    const raw = strTrim(filterStatus).toLowerCase();
    if (raw === "all") return "all";
    for (let i = 0; i < ACTIVITY_STATUSES.length; i += 1) {
      if (ACTIVITY_STATUSES[i] === raw) return raw;
    }
    return "all";
  }

  function filterActivityTree(tree, filterStatus) {
    const t = tree && typeof tree === "object" ? tree : {};
    const counts = t.counts && typeof t.counts === "object" ? t.counts : emptyCounts();
    const filter = normalizeActivityFilter(filterStatus);
    const roots = Array.isArray(t.roots) ? t.roots : [];
    const totalNum = finiteNum(t.totalAgents);
    const totalAgents = totalNum !== null ? totalNum : cloneCounts(counts).all;

    if (filter === "all") {
      return { counts: counts, filter: "all", roots: roots, matchedAgents: totalAgents };
    }

    function cloneAgentNode(n) {
      return {
        kind: "agent",
        id: n.id,
        parentId: n.parentId || "",
        role: n.role,
        roleLabel: n.roleLabel,
        status: n.status,
        title: n.title,
        model: n.model,
        preview: n.preview,
        blockerSummary: n.blockerSummary,
        updatedAt: n.updatedAt,
        localTime: n.localTime,
        relativeAge: n.relativeAge,
        projectId: n.projectId,
        packId: n.packId,
        children: [],
        counts: cloneCounts(n.counts),
      };
    }

    function cloneGroupNode(g) {
      const cg = { kind: "group", groupType: g.groupType, id: g.id };
      if (g.groupType === "project" || Object.prototype.hasOwnProperty.call(g, "projectId")) {
        cg.projectId = g.projectId || "";
      }
      cg.label = g.label;
      cg.slug = g.slug;
      cg.color = g.color;
      cg.counts = cloneCounts(g.counts);
      cg.children = [];
      return cg;
    }

    function filterAgent(n) {
      const selfMatch = n.status === filter;
      const kids = Array.isArray(n.children) ? n.children : [];
      const keptKids = [];
      let descMatches = 0;
      for (let i = 0; i < kids.length; i += 1) {
        const child = kids[i];
        if (!child || child.kind !== "agent") continue;
        const res = filterAgent(child);
        if (res) {
          keptKids.push(res.node);
          descMatches += res.matchCount;
        }
      }
      if (!selfMatch && descMatches === 0) return null;
      const cloned = cloneAgentNode(n);
      cloned.children = keptKids;
      if (!selfMatch) cloned.contextOnly = true;
      return { node: cloned, matchCount: (selfMatch ? 1 : 0) + descMatches };
    }

    function filterGroup(g) {
      const kids = Array.isArray(g.children) ? g.children : [];
      const keptKids = [];
      let matchCount = 0;
      for (let i = 0; i < kids.length; i += 1) {
        const child = kids[i];
        if (!child) continue;
        let res = null;
        if (child.kind === "agent") res = filterAgent(child);
        else if (child.kind === "group") res = filterGroup(child);
        if (res) {
          keptKids.push(res.node);
          matchCount += res.matchCount;
        }
      }
      if (matchCount === 0) return null;
      const cg = cloneGroupNode(g);
      cg.children = keptKids;
      return { node: cg, matchCount: matchCount };
    }

    const keptRoots = [];
    let matchedAgents = 0;
    for (let i = 0; i < roots.length; i += 1) {
      const g = roots[i];
      if (!g || g.kind !== "group") continue;
      const res = filterGroup(g);
      if (res) {
        keptRoots.push(res.node);
        matchedAgents += res.matchCount;
      }
    }

    return { counts: counts, filter: filter, roots: keptRoots, matchedAgents: matchedAgents };
  }
  // ------------------------------------------------------------------
  // HTML rendering (string-only; all dynamic text is escaped)
  // ------------------------------------------------------------------

  // Only characters that cannot break out of a double-quoted style value.
  function safeInlineColor(color) {
    const raw = strTrim(color);
    if (!raw) return "";
    if (!/^[#a-zA-Z0-9(),.%\s-]+$/.test(raw)) return "";
    return raw;
  }

  function renderActivityTreeHtml(tree, opts) {
    const options = opts && typeof opts === "object" ? opts : {};
    const esc = typeof options.esc === "function" ? options.esc : escHtml;
    const t = tree && typeof tree === "object" ? tree : {};
    const counts = cloneCounts(t.counts);
    const filter = normalizeActivityFilter(options.filter);

    let collapsed;
    if (options.collapsedIds instanceof Set) {
      collapsed = options.collapsedIds;
    } else if (Array.isArray(options.collapsedIds)) {
      collapsed = new Set(options.collapsedIds.map(function (v) { return String(v); }));
    } else {
      collapsed = new Set();
    }

    let roots = Array.isArray(t.roots) ? t.roots : [];
    let matchedAgents = finiteNum(t.totalAgents);
    if (matchedAgents === null) matchedAgents = counts.all;
    if (filter !== "all") {
      const filtered = filterActivityTree(t, filter);
      roots = filtered.roots;
      matchedAgents = filtered.matchedAgents;
    }

    const cAll = counts.all;
    const cRun = counts.running;
    const cAct = counts.active;
    const cIdle = counts.idle;
    const cBlk = counts.blocked;
    const quiet = cRun === 0 && cBlk === 0;
    const heroState = cBlk > 0 ? "blocked" : cRun > 0 ? "live" : "quiet";

    let headline;
    if (quiet) {
      headline = "All quiet — 0 agents running";
    } else if (cRun > 0) {
      headline = cRun + (cRun === 1 ? " agent running" : " agents running");
      if (cBlk > 0) headline += " · " + cBlk + " blocked";
    } else {
      headline = cBlk + (cBlk === 1 ? " agent blocked — needs attention" : " agents blocked — needs attention");
    }

    let subtext;
    if (quiet) {
      subtext = cAll > 0
        ? "All packs resting · " + cAct + " active · " + cIdle + " idle threads ready"
        : "No live agent threads yet — launch an Alpha, Beta, or Pup from Threads or Tasks.";
    } else {
      subtext = cRun + " running · " + cAct + " active · " + cIdle + " idle · " + cBlk + " blocked";
    }

    const parts = [];
    parts.push(
      '<div class="pat-hero ' + (quiet ? "is-quiet" : "is-live") + '" id="perfActivityHero" data-activity-state="' + heroState + '">'
    );
    parts.push('<div class="pat-hero-text">');
    parts.push('<div class="pat-hero-headline">' + esc(headline) + "</div>");
    parts.push('<div class="pat-hero-subtext">' + esc(subtext) + "</div>");
    parts.push("</div>");

    // Filter pills (always rendered, even when all quiet).
    parts.push('<div class="pat-filters" role="group" aria-label="Filter agent activity">');
    const pillDefs = [
      { key: "all", label: "All", count: cAll },
      { key: "running", label: "Running", count: cRun },
      { key: "active", label: "Active", count: cAct },
      { key: "idle", label: "Idle", count: cIdle },
      { key: "blocked", label: "Blocked", count: cBlk },
    ];
    for (let i = 0; i < pillDefs.length; i += 1) {
      const pill = pillDefs[i];
      const pillActive = pill.key === filter;
      const statusAttr = pill.key !== "all" ? ' data-activity-status="' + pill.key + '"' : "";
      parts.push(
        '<button type="button" class="pat-filter-pill' + (pillActive ? " is-active" : "") + '"' +
          ' data-activity-filter="' + pill.key + '"' + statusAttr +
          ' aria-pressed="' + (pillActive ? "true" : "false") + '">' +
          esc(pill.label) + ' <span class="pat-pill-count">' + pill.count + "</span></button>"
      );
    }
    parts.push("</div>");
    parts.push("</div>");

    // Tree body.
    parts.push('<div class="pat-tree" id="perfActivityTreeList" role="tree">');
    if (matchedAgents === 0 || !roots.length) {
      let emptyMsg;
      if (filter === "all") {
        emptyMsg = "No live agent threads right now. Start a conversation in Threads or dispatch work from Tasks.";
      } else if (filter === "running" && cRun === 0) {
        emptyMsg = "All quiet — 0 agents running. Switch to All, Active, or Idle to inspect resting threads.";
      } else {
        emptyMsg = "No " + filter + " agents right now.";
      }
      parts.push('<div class="pat-empty" data-activity-empty="1">');
      parts.push('<div class="pat-empty-msg">' + esc(emptyMsg) + "</div>");
      if (filter !== "all") {
        parts.push('<button type="button" class="pat-reset-filter-btn" data-activity-filter="all">Show All</button>');
      }
      parts.push("</div>");
    } else {
      const ctx = { esc: esc, collapsed: collapsed };
      for (let i = 0; i < roots.length; i += 1) {
        if (roots[i] && roots[i].kind === "group") parts.push(renderGroupHtml(roots[i], ctx));
      }
    }
    parts.push("</div>");

    return parts.join("");
  }
  function renderGroupHtml(group, ctx) {
    const esc = ctx.esc;
    const g = group && typeof group === "object" ? group : {};
    const gid = strTrim(g.id);
    const label = strTrim(g.label) || "Untitled group";
    const isDen = g.groupType === "den_lead";
    const gc = g.counts && typeof g.counts === "object" ? g.counts : emptyCounts();

    const bits = [];
    bits.push('<div class="pat-group" data-group-id="' + esc(gid) + '">');

    // Group header: crown for the Den Lead, colored dot for projects, mini counts.
    bits.push('<div class="pat-group-header">');
    if (isDen) {
      bits.push('<span class="pat-group-crown" aria-hidden="true">👑</span>');
    } else {
      const color = safeInlineColor(g.color);
      bits.push(
        '<span class="pat-group-dot' + (color ? " pat-group-dot-colored" : "") + '"' +
          (color ? ' style="background:' + color + '"' : "") + ' aria-hidden="true"></span>'
      );
    }
    bits.push('<span class="pat-group-label">' + esc(label) + "</span>");
    const countBits = [];
    if (gc.running > 0) countBits.push(gc.running + " running");
    if (gc.blocked > 0) countBits.push(gc.blocked + " blocked");
    if (gc.active > 0) countBits.push(gc.active + " active");
    if (gc.idle > 0) countBits.push(gc.idle + " idle");
    if (countBits.length) {
      bits.push('<span class="pat-group-counts">' + esc(countBits.join(" · ")) + "</span>");
    }
    bits.push("</div>");

    bits.push('<ul class="pat-branch" role="group">');
    const children = Array.isArray(g.children) ? g.children : [];
    for (let i = 0; i < children.length; i += 1) {
      const child = children[i];
      if (!child) continue;
      if (child.kind === "agent") {
        bits.push(renderAgentNodeHtml(child, ctx));
      } else if (child.kind === "group") {
        bits.push(renderGroupHtml(child, ctx));
      }
    }
    bits.push("</ul>");
    bits.push("</div>");
    return bits.join("");
  }

  function renderAgentNodeHtml(node, ctx) {
    const esc = ctx.esc;
    const n = node && typeof node === "object" ? node : {};
    const id = strTrim(n.id);
    const status = ACTIVITY_STATUSES.indexOf(n.status) !== -1 ? n.status : "idle";
    const rawRole = strTrim(n.role);
    const role = ROLE_SORT_RANK[rawRole] !== undefined ? rawRole : "pup";
    const title = strTrim(n.title) || "(untitled)";
    const localTime = strTrim(n.localTime);
    const age = strTrim(n.relativeAge);
    const model = strTrim(n.model);
    const previewText = truncateText(strTrim(n.blockerSummary) || strTrim(n.preview), 160);

    const rowTitle = "Jump to thread: " + title + (localTime ? " (" + localTime + ")" : "");
    const children = Array.isArray(n.children) ? n.children : [];
    const hasChildren = children.length > 0;
    const isCollapsed = hasChildren && ctx.collapsed.has(id);

    const bits = [];
    bits.push(
      '<li class="pat-node' + (isCollapsed ? " is-collapsed" : "") + '" role="treeitem"' +
        (hasChildren ? (' aria-expanded="' + (isCollapsed ? "false" : "true") + '"') : "") +
        (isCollapsed ? ' data-collapsed="1"' : "") + ">"
    );

    bits.push(
      '<button type="button" class="pat-agent-row status-' + status + (n.contextOnly ? " is-context-only" : "") + '"' +
        ' data-activity-thread-id="' + esc(id) + '"' +
        ' data-activity-role="' + esc(role) + '"' +
        ' data-activity-status="' + esc(status) + '"' +
        ' title="' + esc(rowTitle) + '">'
    );
    bits.push('<span class="pat-status-dot status-' + status + '" aria-hidden="true"></span>');
    bits.push('<span class="pat-role-badge role-' + esc(role) + '">' + esc(ROLE_LABELS[role] || "Pup") + "</span>");
    bits.push('<span class="pat-agent-title">' + esc(title) + "</span>");
    if (model) bits.push('<span class="pat-agent-model">' + esc(model) + "</span>");
    if (previewText) bits.push('<span class="pat-agent-preview">' + esc(previewText) + "</span>");
    bits.push('<span class="pat-row-right">');
    bits.push('<span class="pat-status-pill status-' + status + '">' + esc(STATUS_PILL_LABELS[status] || status) + "</span>");
    if (age || localTime) {
      bits.push('<span class="pat-agent-age" title="' + esc(localTime) + '">' + esc(age) + "</span>");
    }
    bits.push('<span class="pat-open-cue" aria-hidden="true">Open →</span>');
    bits.push("</span>");
    bits.push("</button>");

    if (children.length) {
      bits.push('<div class="pat-children">');
      bits.push('<ul class="pat-branch" role="group">');
      for (let i = 0; i < children.length; i += 1) {
        const child = children[i];
        if (child && child.kind === "agent") {
          bits.push(renderAgentNodeHtml(child, ctx));
        }
      }
      bits.push("</ul>");
      bits.push("</div>");
    }

    bits.push("</li>");
    return bits.join("");
  }

  return {
    ACTIVITY_STATUSES: ACTIVITY_STATUSES,
    DEFAULT_ACTIVE_WINDOW_MS: DEFAULT_ACTIVE_WINDOW_MS,
    escHtml: escHtml,
    classifyActivityStatus: classifyActivityStatus,
    normalizeActivityRole: normalizeActivityRole,
    formatLocalTimestamp: formatLocalTimestamp,
    formatRelativeAge: formatRelativeAge,
    buildActivityTree: buildActivityTree,
    normalizeActivityFilter: normalizeActivityFilter,
    filterActivityTree: filterActivityTree,
    renderActivityTreeHtml: renderActivityTreeHtml,
  };
});
