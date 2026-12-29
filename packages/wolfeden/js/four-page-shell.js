/* WolfeDen 4-Page Shell helper module (wp-dop.1)
 * Pure, DOM-free helpers shared by browser runtime (window.WolfeDenShell)
 * and Node.js unit tests (module.exports).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenShell = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const TOP_PAGES = Object.freeze(["threads", "inbox", "command", "settings"]);

  const COMMAND_SUBPAGES = Object.freeze([
    Object.freeze({
      id: "tasks",
      label: "Tasks",
      breadcrumb: "Tasks",
      subtitle: "Beads cockpit & Kanban",
      hash: "#command/tasks",
      pillId: "tasksCountPill",
    }),
    Object.freeze({
      id: "performance",
      label: "Performance",
      breadcrumb: "Performance",
      subtitle: "Live activity & GPU scaling",
      hash: "#command/performance",
      pillId: "perfActiveCountPill",
    }),
    Object.freeze({
      id: "usage",
      label: "Usage",
      breadcrumb: "Usage",
      subtitle: "Spend, quotas & savings",
      hash: "#command/usage",
      pillId: "",
    }),
    Object.freeze({
      id: "schedules",
      label: "Cron",
      breadcrumb: "Cron",
      subtitle: "Schedules & watchers",
      hash: "#command/cron",
      pillId: "schedulesCountPill",
    }),
    Object.freeze({
      id: "memory",
      label: "Memory",
      breadcrumb: "Memory",
      subtitle: "Rules & skill curator",
      hash: "#command/memory",
      pillId: "memoryProposalsPill",
    }),
    Object.freeze({
      id: "projects",
      label: "Projects",
      breadcrumb: "Projects",
      subtitle: "Workspaces & packs",
      hash: "#command/projects",
      pillId: "projectsCountPill",
    }),
  ]);

  const COMMAND_VIEW_IDS = Object.freeze(COMMAND_SUBPAGES.map(function (p) { return p.id; }));
  const COMMAND_VIEW_SET = new Set(COMMAND_VIEW_IDS);

  const VIEW_ALIASES = Object.freeze({
    threads: "threads",
    thread: "threads",
    inbox: "inbox",
    tasks: "tasks",
    beads: "tasks",
    "bead-show": "bead-show",
    performance: "performance",
    perf: "performance",
    usage: "usage",
    schedules: "schedules",
    schedule: "schedules",
    cron: "schedules",
    memory: "memory",
    projects: "projects",
    project: "projects",
    settings: "settings",
  });

  function isValidCommandView(view) {
    return COMMAND_VIEW_SET.has(String(view || "").trim().toLowerCase());
  }

  function normalizeViewName(view, lastCommandView) {
    const raw = String(view || "").trim().toLowerCase();
    if (!raw) return "threads";
    if (raw === "command") {
      const fallback = String(lastCommandView || "").trim().toLowerCase();
      return isValidCommandView(fallback) ? fallback : "tasks";
    }
    if (Object.prototype.hasOwnProperty.call(VIEW_ALIASES, raw)) {
      return VIEW_ALIASES[raw];
    }
    return "threads";
  }

  function resolvePageForView(view) {
    const raw = String(view || "").trim().toLowerCase();
    if (raw === "inbox") return "inbox";
    if (raw === "settings") return "settings";
    if (raw === "command" || raw === "bead-show" || isValidCommandView(raw) || raw === "cron" || raw === "perf") {
      return "command";
    }
    return "threads";
  }

  function getCommandSubpage(view) {
    const raw = String(view || "").trim().toLowerCase();
    const key = raw === "bead-show" ? "tasks" : (raw === "cron" ? "schedules" : (raw === "perf" ? "performance" : raw));
    for (let i = 0; i < COMMAND_SUBPAGES.length; i += 1) {
      if (COMMAND_SUBPAGES[i].id === key) return COMMAND_SUBPAGES[i];
    }
    return null;
  }

  function parseShellHashRoute(hashStr) {
    const raw = String(hashStr || "").trim();
    if (!raw || raw === "#") return null;
    const stripped = raw.charAt(0) === "#" ? raw.slice(1) : raw;
    if (!stripped) return null;

    if (stripped.indexOf("bead=") === 0) {
      const beadPart = stripped.slice(5).trim();
      if (!beadPart) return null;
      let beadId = beadPart;
      try { beadId = decodeURIComponent(beadPart); } catch (_) {}
      return { view: "bead-show", page: "command", beadId: beadId, outputId: "" };
    }

    const parts = stripped.split("/").filter(Boolean);
    if (!parts.length) return null;
    const head = parts[0].toLowerCase();
    const tail = parts.length > 1 ? parts.slice(1).join("/").trim() : "";

    if (head === "threads" || head === "thread") {
      return { view: "threads", page: "threads", beadId: "", outputId: "" };
    }
    if (head === "inbox") {
      let outputId = "";
      if (tail) {
        outputId = tail;
        try { outputId = decodeURIComponent(tail); } catch (_) {}
      }
      return { view: "inbox", page: "inbox", beadId: "", outputId: outputId };
    }
    if (head === "command") {
      if (!tail) {
        return { view: "command", page: "command", beadId: "", outputId: "" };
      }
      const sub = tail.toLowerCase();
      if (sub === "settings") {
        return { view: "settings", page: "settings", beadId: "", outputId: "" };
      }
      if (sub === "performance" || sub === "perf") {
        return { view: "performance", page: "command", beadId: "", outputId: "" };
      }
      if (sub === "cron" || sub === "schedule" || sub === "schedules" || sub === "cron/lights" || sub === "schedule/lights" || sub === "schedules/lights") {
        return { view: "schedules", page: "command", beadId: "", outputId: "" };
      }
      if (sub === "beads" || sub === "tasks") {
        return { view: "tasks", page: "command", beadId: "", outputId: "" };
      }
      if (sub === "memory" || sub === "usage" || sub === "projects") {
        return { view: sub, page: "command", beadId: "", outputId: "" };
      }
      return { view: "command", page: "command", beadId: "", outputId: "" };
    }
    if (head === "tasks" || head === "beads") {
      return { view: "tasks", page: "command", beadId: "", outputId: "" };
    }
    if (head === "performance" || head === "perf") {
      return { view: "performance", page: "command", beadId: "", outputId: "" };
    }
    if (head === "cron" || head === "schedules" || head === "schedule") {
      return { view: "schedules", page: "command", beadId: "", outputId: "" };
    }
    if (head === "memory" || head === "usage" || head === "projects" || head === "project") {
      const normalized = head === "project" ? "projects" : head;
      return { view: normalized, page: "command", beadId: "", outputId: "" };
    }
    if (head === "settings") {
      return { view: "settings", page: "settings", beadId: "", outputId: "" };
    }
    return null;
  }

  function formatStandalonePillMeta(activeCount, totalCount, midDot) {
    const activeNum = Math.max(0, Number.isFinite(Number(activeCount)) ? Math.floor(Number(activeCount)) : 0);
    const totalNum = Math.max(0, Number.isFinite(Number(totalCount)) ? Math.floor(Number(totalCount)) : 0);
    const sep = midDot ? String(midDot) : "\u00b7";
    return activeNum + " active " + sep + " " + totalNum;
  }

  return {
    TOP_PAGES: TOP_PAGES,
    COMMAND_SUBPAGES: COMMAND_SUBPAGES,
    COMMAND_VIEW_IDS: COMMAND_VIEW_IDS,
    isValidCommandView: isValidCommandView,
    normalizeViewName: normalizeViewName,
    resolvePageForView: resolvePageForView,
    getCommandSubpage: getCommandSubpage,
    parseShellHashRoute: parseShellHashRoute,
    formatStandalonePillMeta: formatStandalonePillMeta,
  };
});
