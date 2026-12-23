/* WolfeDen Beads Lanes Filter Bar UI module (wp-06a.17 Phase 2)
 * UMD module exporting pure helpers for Node.js unit tests (module.exports)
 * and the browser controller for the top-level Lane filter bar on /tasks
 * (window.WolfeDenBeadsLanes).
 *
 * The bar shows `All Lanes`, one pill per registered Domain Alpha seat (from
 * GET /api/beads/lanes — packages/wolfeden/lanes.py), and the mandatory
 * `Unassigned / Cross-Lane` bucket. Selecting a Lane narrows both the
 * Initiatives strip and the task list/board/timeline: index.html calls
 * applyLaneFilter(items, projectId) inside renderUnifiedBeadsCockpit(), and
 * this module dispatches `wolfeden:lanes-filter-changed` on selection so the
 * cockpit re-renders. The selection persists per browser (localStorage); a
 * stale selection (its seat no longer registered) falls back to All Lanes.
 *
 * Zero XSS: every dynamic string passes through escapeHtml(); avatar <img>
 * tags only render for URLs matching the /api/alphas/<handle>/avatar shape.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenBeadsLanes = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const LS_KEY = "wolfeden.beadsLaneFilter";
  const ALL_LANES = "all";
  const UNASSIGNED_LANE_ID = "unassigned";
  const GLOBAL_PROJECT_ID = "__all__";
  const AVATAR_URL_RE = /^\/api\/alphas\/[A-Za-z0-9_-]+\/avatar$/;

  // --- pure helpers (Node-testable) ---------------------------------------

  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normalizeLaneSelection(value, laneIds) {
    const id = String(value == null ? "" : value).trim();
    if (!id || id === ALL_LANES) return ALL_LANES;
    if (Array.isArray(laneIds) && laneIds.indexOf(id) < 0) return ALL_LANES;
    return id;
  }

  function readStoredLaneSelection(laneIds, storage) {
    try {
      const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
      if (!store || typeof store.getItem !== "function") return ALL_LANES;
      const raw = String(store.getItem(LS_KEY) == null ? "" : store.getItem(LS_KEY)).trim();
      if (!raw) return ALL_LANES;
      if (raw === ALL_LANES) return ALL_LANES;
      // laneIds === null/undefined: return the raw value unvalidated; the
      // controller re-checks it once the project's lanes actually arrive.
      if (Array.isArray(laneIds)) return normalizeLaneSelection(raw, laneIds);
      return raw;
    } catch (_) {
      return ALL_LANES;
    }
  }

  function writeStoredLaneSelection(laneId, storage) {
    try {
      const store = storage || (typeof localStorage !== "undefined" ? localStorage : null);
      if (!store || typeof store.setItem !== "function") return false;
      store.setItem(LS_KEY, String(laneId || ALL_LANES));
      return true;
    } catch (_) {
      return false;
    }
  }

  function safeAvatarUrl(url) {
    const text = String(url == null ? "" : url).trim();
    return AVATAR_URL_RE.test(text) ? text : "";
  }

  function beadIdOf(item) {
    if (!item || typeof item !== "object") return "";
    return String(item.id || item.bead_id || item.issue_id || "").trim();
  }

  function isEpicItem(item) {
    if (!item || typeof item !== "object") return false;
    return String(item.issue_type || item.type || "task").toLowerCase() === "epic";
  }

  function laneOfItem(item, beadLaneMap) {
    if (!beadLaneMap || typeof beadLaneMap !== "object") return "";
    const id = beadIdOf(item);
    if (!id) return "";
    const lane = beadLaneMap[id];
    return lane == null ? "" : String(lane);
  }

  // Keep every row mapped to the selected Lane, plus the epic rows that anchor
  // a kept task (via epic_id / parent) so the Initiatives strip never loses a
  // pillar. "all"/empty keeps the input untouched (zero drop).
  function filterItemsByLane(items, beadLaneMap, laneId) {
    const list = Array.isArray(items) ? items : [];
    const want = String(laneId == null ? "" : laneId).trim();
    if (!want || want === ALL_LANES) return list;
    const map = beadLaneMap && typeof beadLaneMap === "object" ? beadLaneMap : {};
    const refs = Object.create(null);
    const seen = Object.create(null);
    const out = [];
    let i;
    let it;
    let lane;
    for (i = 0; i < list.length; i++) {
      it = list[i];
      if (!it || typeof it !== "object") continue;
      lane = laneOfItem(it, map);
      if (lane !== want) continue;
      out.push(it);
      const id = beadIdOf(it);
      if (id) seen[id] = true;
      if (!isEpicItem(it)) {
        const anchor = String(it.epic_id || it.parent || "").trim();
        if (anchor) refs[anchor] = true;
      }
    }
    for (i = 0; i < list.length; i++) {
      it = list[i];
      if (!it || typeof it !== "object" || !isEpicItem(it)) continue;
      const eid = beadIdOf(it);
      if (!eid || seen[eid] || !refs[eid]) continue;
      out.push(it);
      seen[eid] = true;
    }
    return out;
  }

  function buildLanePillModel(lanes) {
    const list = Array.isArray(lanes) ? lanes : [];
    const pills = [];
    let total = 0;
    let closed = 0;
    for (let i = 0; i < list.length; i++) {
      const lane = list[i];
      if (!lane || typeof lane !== "object") continue;
      const id = String(lane.id || "").trim();
      if (!id) continue;
      const count = Number(lane.total_beads) || 0;
      const laneClosed = Number(lane.closed_beads) || 0;
      total += count;
      closed += laneClosed;
      pills.push({
        id: id,
        name: String(lane.name || id),
        alphaHandle: String(lane.alpha_handle || ""),
        avatar: safeAvatarUrl(lane.alpha_avatar),
        count: count,
        pct: Number(lane.pct_complete) || 0,
        isUnassigned: id === UNASSIGNED_LANE_ID,
      });
    }
    return {
      all: {
        id: ALL_LANES,
        name: "All Lanes",
        count: total,
        pct: total > 0 ? Math.round((closed * 100) / total) : 0,
      },
      lanes: pills,
    };
  }

  function lanePillHtml(pill, selectedId) {
    const id = String((pill && pill.id) || "");
    const active = id === String(selectedId == null ? ALL_LANES : selectedId);
    const count = Number(pill && pill.count) || 0;
    let pct = Number(pill && pill.pct) || 0;
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    const handle = String((pill && pill.alphaHandle) || "");
    const avatar = safeAvatarUrl(pill && pill.avatar);
    const name = String((pill && pill.name) || id);
    let html = '<button type="button" class="beads-lane-pill'
      + (active ? " is-active" : "")
      + (pill && pill.isUnassigned ? " is-unassigned" : "")
      + '" data-lane-id="' + escapeHtml(id) + '"'
      + ' aria-pressed="' + (active ? "true" : "false") + '"'
      + ' title="' + escapeHtml(handle ? "@" + handle + " — " + name + " lane" : name + " lane") + '">';
    if (avatar) {
      html += '<img class="beads-lane-avatar" src="' + escapeHtml(avatar)
        + '" alt="" loading="lazy" width="20" height="20">';
    }
    html += '<span class="beads-lane-pill-name">' + escapeHtml(name) + "</span>";
    if (handle) {
      html += '<span class="beads-lane-pill-handle">@' + escapeHtml(handle) + "</span>";
    }
    html += '<span class="beads-lane-pill-count">' + count + "</span>";
    html += '<span class="beads-lane-pill-progress" aria-hidden="true">'
      + '<span class="beads-lane-pill-progress-fill" style="width:' + pct + '%"></span></span>';
    html += "</button>";
    return html;
  }

  function renderLanesBarHtml(model, selectedId) {
    const m = model && typeof model === "object" ? model : buildLanePillModel([]);
    const lanes = Array.isArray(m.lanes) ? m.lanes : [];
    // The controller already validated the selection against the project's
    // real lanes; here an unknown/stale id degrades to the All Lanes pill
    // instead of re-normalizing against an empty lane list.
    let sel = String(selectedId == null ? "" : selectedId).trim();
    if (!sel || sel === ALL_LANES) {
      sel = ALL_LANES;
    } else {
      let found = false;
      for (let i = 0; i < lanes.length; i++) {
        if (String((lanes[i] && lanes[i].id) || "") === sel) {
          found = true;
          break;
        }
      }
      if (!found) sel = ALL_LANES;
    }
    let html = '<span class="beads-lanes-label">Lanes</span>';
    html += '<div class="beads-lanes-pills">';
    html += lanePillHtml(m.all || { id: ALL_LANES, name: "All Lanes", count: 0, pct: 0 }, sel);
    for (let i = 0; i < lanes.length; i++) {
      html += lanePillHtml(lanes[i], sel);
    }
    html += "</div>";
    return html;
  }

  // --- browser controller --------------------------------------------------

  const state = {
    mounted: false,
    bar: null,
    projectId: null,
    lanes: [],
    beadLaneMap: null,
    selected: ALL_LANES,
    seq: 0,
  };

  function laneIds() {
    const ids = [];
    for (let i = 0; i < state.lanes.length; i++) {
      const id = String((state.lanes[i] && state.lanes[i].id) || "").trim();
      if (id) ids.push(id);
    }
    return ids;
  }

  function currentSelection() {
    // Before the first payload lands the raw stored value is kept unvalidated;
    // afterwards a stale seat id falls back to All Lanes.
    if (!state.lanes.length) return state.selected;
    return normalizeLaneSelection(state.selected, laneIds());
  }

  function dispatchLaneChanged() {
    try {
      if (typeof document !== "undefined" && typeof CustomEvent === "function") {
        document.dispatchEvent(new CustomEvent("wolfeden:lanes-filter-changed", {
          detail: { laneId: currentSelection() },
        }));
      }
    } catch (_) {
      /* a missing CustomEvent only costs the re-render, never the selection */
    }
  }

  function renderBar() {
    if (!state.bar || typeof state.bar.innerHTML === "undefined") return;
    const sel = state.lanes.length ? currentSelection() : ALL_LANES;
    const model = buildLanePillModel(state.lanes);
    state.bar.innerHTML = renderLanesBarHtml(model, sel);
  }

  function fetchLanes(pid) {
    const seq = ++state.seq;
    if (typeof fetch !== "function") return;
    const url = "/api/beads/lanes?project_id=" + encodeURIComponent(pid);
    try {
      fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" })
        .then(function (res) {
          return res && res.ok ? res.json() : null;
        })
        .then(function (data) {
          // Stale-response guard: a newer project switch (or a failed fetch)
          // bumped state.seq / state.projectId while this request was in flight.
          if (seq !== state.seq || state.projectId !== pid) return;
          if (!data || data.ok !== true || !Array.isArray(data.lanes)) {
            state.lanes = [];
            state.beadLaneMap = null;
            renderBar();
            return;
          }
          state.lanes = data.lanes;
          state.beadLaneMap =
            data.bead_lanes && typeof data.bead_lanes === "object" ? data.bead_lanes : {};
          state.selected = normalizeLaneSelection(state.selected, laneIds());
          renderBar();
          if (state.selected !== ALL_LANES) dispatchLaneChanged();
        })
        .catch(function () {
          if (seq !== state.seq || state.projectId !== pid) return;
          // Degrade to the All-Lanes-only bar; the next project switch retries.
          state.lanes = [];
          state.beadLaneMap = null;
          renderBar();
        });
    } catch (_) {
      /* fetch throwing synchronously degrades to the All-Lanes-only bar */
    }
  }

  // Called by index.html's renderUnifiedBeadsCockpit() on every cockpit render.
  // Returns the items the Initiatives strip and every layout should display.
  function applyLaneFilter(items, projectId) {
    const list = Array.isArray(items) ? items : [];
    const pid = String(projectId == null ? "" : projectId).trim();
    if (!pid || pid === GLOBAL_PROJECT_ID) {
      // Global fleet view: per-lane filtering is unavailable (the lanes API is
      // project-scoped), so the bar degrades to All Lanes only. The stored
      // selection is kept in state + localStorage so returning to a project
      // re-applies it once that project's lanes payload arrives.
      if (state.projectId !== (pid || null) || state.lanes.length || state.beadLaneMap) {
        state.projectId = pid || null;
        state.lanes = [];
        state.beadLaneMap = null;
        renderBar();
      }
      return list;
    }
    if (state.projectId !== pid) {
      state.projectId = pid;
      state.lanes = [];
      state.beadLaneMap = null;
      fetchLanes(pid);
      renderBar();
    }
    if (!state.beadLaneMap) return list;
    const sel = currentSelection();
    if (sel === ALL_LANES) return list;
    return filterItemsByLane(list, state.beadLaneMap, sel);
  }

  function selectLane(id) {
    const next = normalizeLaneSelection(id, laneIds());
    if (next === currentSelection()) return;
    state.selected = next;
    writeStoredLaneSelection(next);
    renderBar();
    dispatchLaneChanged();
  }

  function onBarClick(ev) {
    const target =
      ev && ev.target && typeof ev.target.closest === "function"
        ? ev.target.closest("[data-lane-id]")
        : null;
    if (!target || target.disabled) return;
    const id = String(target.getAttribute("data-lane-id") || "");
    if (!id) return;
    selectLane(id);
  }

  function init(doc) {
    if (state.mounted) return;
    const rootDoc = doc || (typeof document !== "undefined" ? document : null);
    if (!rootDoc || typeof rootDoc.getElementById !== "function") return;
    const bar = rootDoc.getElementById("beadsLanesBar");
    if (!bar) return;
    state.bar = bar;
    state.mounted = true;
    state.selected = readStoredLaneSelection(null);
    if (typeof bar.addEventListener === "function") {
      bar.addEventListener("click", onBarClick);
    }
    renderBar();
  }

  function getSnapshot() {
    return {
      projectId: state.projectId,
      lanes: state.lanes.map(function (lane) { return lane && lane.id; }),
      selected: currentSelection(),
      hasMap: Boolean(state.beadLaneMap),
    };
  }

  // Self-mount in the browser; the Node harness never reaches this branch.
  if (typeof document !== "undefined" && typeof window !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () {
        init(document);
      });
    } else {
      init(document);
    }
  }

  return {
    LS_KEY: LS_KEY,
    ALL_LANES: ALL_LANES,
    UNASSIGNED_LANE_ID: UNASSIGNED_LANE_ID,
    escapeHtml: escapeHtml,
    normalizeLaneSelection: normalizeLaneSelection,
    readStoredLaneSelection: readStoredLaneSelection,
    writeStoredLaneSelection: writeStoredLaneSelection,
    safeAvatarUrl: safeAvatarUrl,
    filterItemsByLane: filterItemsByLane,
    buildLanePillModel: buildLanePillModel,
    renderLanesBarHtml: renderLanesBarHtml,
    applyLaneFilter: applyLaneFilter,
    selectLane: selectLane,
    init: init,
    getSnapshot: getSnapshot,
  };
});