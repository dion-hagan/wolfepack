/* WolfeDen Beads Blocker Partitioning (wp-06a.100)
 * UMD module exporting pure helpers for Node.js unit tests (module.exports)
 * and the browser (window.WolfeDenBeadBlockers). Splits a bead's blocking
 * dependencies into active vs completed (closed) so task cards, timeline
 * chips and the bead dossier never present finished work as an active
 * blocker. Loaded from index.html right before js/beads-timeline.js.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenBeadBlockers = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const CLOSED_STATUSES = Object.freeze(["closed", "done", "completed", "resolved"]);
  const DEP_ID_KEYS = Object.freeze(["depends_on_id", "issue_id", "bead_id", "id", "target"]);
  const DEP_KIND_KEYS = Object.freeze(["type", "dependency_type", "dep_type"]);
  const PARENT_KEYS = Object.freeze(["parent", "parent_id", "epic_id"]);

  function isClosedStatus(status) {
    const s = String(status == null ? "" : status).trim().toLowerCase();
    if (!s) return false;
    for (let i = 0; i < CLOSED_STATUSES.length; i += 1) {
      if (CLOSED_STATUSES[i] === s) return true;
    }
    return false;
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function shortUuidOf(id) {
    const s = String(id == null ? "" : id).trim();
    const idx = s.indexOf("-");
    return idx >= 0 ? s.slice(idx + 1) : s;
  }

  function rawStatusOf(obj) {
    if (!obj || typeof obj !== "object") return "";
    const own = obj.status != null && String(obj.status).trim() !== "" ? obj.status : obj.state;
    return String(own == null ? "" : own).trim().toLowerCase();
  }

  function lookupBead(allBeadsById, id) {
    if (!id || !allBeadsById || typeof allBeadsById !== "object") return null;
    let hit = null;
    if (typeof allBeadsById.get === "function") {
      hit = allBeadsById.get(id);
    } else if (Object.prototype.hasOwnProperty.call(allBeadsById, id)) {
      hit = allBeadsById[id];
    }
    return hit && typeof hit === "object" ? hit : null;
  }

  // Every dep-carrying field a bead row may use, in collection order: the
  // raw dependency lists first, then the ETA engine's computed blocker ids
  // (top-level `eta` or the nested `wolfeden.eta` shape).
  function collectDepSources(bead) {
    const b = bead && typeof bead === "object" ? bead : {};
    const sources = [];
    if (Array.isArray(b.dependencies)) sources.push(b.dependencies);
    if (Array.isArray(b.deps)) sources.push(b.deps);
    if (Array.isArray(b.blocked_by)) sources.push(b.blocked_by);
    const etaTop = b.eta && typeof b.eta === "object" ? b.eta : null;
    const wf = b.wolfeden && typeof b.wolfeden === "object" ? b.wolfeden : null;
    const etaNested = wf && wf.eta && typeof wf.eta === "object" ? wf.eta : null;
    if (etaTop && Array.isArray(etaTop.blocked_by_ids)) sources.push(etaTop.blocked_by_ids);
    if (etaNested && Array.isArray(etaNested.blocked_by_ids)) sources.push(etaNested.blocked_by_ids);
    return sources;
  }

  // (id, ownStatus) refs for every blocking dependency, mirroring the
  // existing dep-id extraction: parent-child links are hierarchy, and a
  // bead's own parent/epic ids are never blockers.
  function collectDepRefs(bead) {
    const b = bead && typeof bead === "object" ? bead : {};
    const parentIds = {};
    for (const key of PARENT_KEYS) {
      const val = String(b[key] == null ? "" : b[key]).trim();
      if (val) parentIds[val] = true;
    }
    const refs = [];
    for (const list of collectDepSources(b)) {
      for (let i = 0; i < list.length; i += 1) {
        const item = list[i];
        let depId = "";
        let depStatus = "";
        if (typeof item === "string") {
          depId = item.trim();
        } else if (item && typeof item === "object") {
          let kind = "";
          for (const key of DEP_KIND_KEYS) {
            const val = String(item[key] == null ? "" : item[key]).trim().toLowerCase();
            if (val) { kind = val; break; }
          }
          if (kind === "parent-child") continue;
          for (const key of DEP_ID_KEYS) {
            const val = String(item[key] == null ? "" : item[key]).trim();
            if (val) { depId = val; break; }
          }
          depStatus = rawStatusOf(item);
        }
        if (!depId || parentIds[depId]) continue;
        refs.push({ id: depId, status: depStatus });
      }
    }
    return refs;
  }

  function partitionBlockers(bead, allBeadsById) {
    const refs = collectDepRefs(bead);
    const active = [];
    const completed = [];
    const seen = {};
    for (const ref of refs) {
      if (seen[ref.id]) continue;
      seen[ref.id] = true;
      // Own status first, then the loaded-bead index; unknown stays active
      // (conservative: never hide a blocker we cannot prove is finished).
      let status = ref.status;
      if (!status) {
        const target = lookupBead(allBeadsById, ref.id);
        if (target) status = rawStatusOf(target);
      }
      if (isClosedStatus(status)) completed.push(ref.id);
      else active.push(ref.id);
    }
    return { active: active, completed: completed };
  }

  function getActiveBlockerIds(bead, allBeadsById) {
    return partitionBlockers(bead, allBeadsById).active;
  }

  // The muted "Completed deps" row for the bead dossier: already-partitioned
  // completed ids (or {id, shortUuid, displayName} objects) rendered as
  // struck-through, clickable chips. Returns "" when there is nothing to show.
  function formatCompletedDepsHtml(items, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const attr = String(o.attr == null ? "" : o.attr).trim() || "data-show-dep-bead";
    const labelRaw = o.label == null ? "" : String(o.label).trim();
    const label = labelRaw || "Completed deps";
    const list = Array.isArray(items) ? items : [];
    const seen = {};
    const chips = [];
    for (const item of list) {
      let id = "";
      let displayName = "";
      let shortUuid = "";
      if (typeof item === "string") {
        id = item.trim();
      } else if (item && typeof item === "object") {
        id = String(item.id == null ? "" : item.id).trim();
        displayName = String(item.displayName == null ? "" : item.displayName).trim();
        shortUuid = String(item.shortUuid == null ? "" : item.shortUuid).trim();
      }
      if (!id || seen[id]) continue;
      seen[id] = true;
      const text = shortUuid || shortUuidOf(id) || id;
      const tip = (displayName || id) + " (closed)";
      chips.push('<button type="button" class="bead-show-dag-chip bead-show-dag-completed-chip"'
        + " " + attr + '="' + escapeHtml(id) + '"'
        + ' title="' + escapeHtml(tip) + '">&#10003; ' + escapeHtml(text) + "</button>");
    }
    if (!chips.length) return "";
    return '<div class="bead-show-dag-row bead-show-dag-completed">'
      + '<span class="bead-show-dag-label">' + escapeHtml(label) + "</span>"
      + chips.join("")
      + "</div>";
  }

  return {
    CLOSED_STATUSES: CLOSED_STATUSES,
    isClosedStatus: isClosedStatus,
    escapeHtml: escapeHtml,
    shortUuidOf: shortUuidOf,
    partitionBlockers: partitionBlockers,
    getActiveBlockerIds: getActiveBlockerIds,
    formatCompletedDepsHtml: formatCompletedDepsHtml,
  };
});