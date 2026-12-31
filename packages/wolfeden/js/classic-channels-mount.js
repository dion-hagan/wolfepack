/* WolfeDen Classic Channels Mount (wp-06a.90)
 *
 * Mounts Initiative & System #channels (team-den-channels.js) directly onto
 * the unified Classic layout after retiring the team-den layout mode switcher.
 *
 * Guarantees:
 *   - Actively removes any stale `wolfeden_layout_mode` localStorage entry and
 *     strips `data-layout` / `.layout-team-den` from <html>.
 *   - Never hides the top Pulse strip, never injects a Team Den Roster pill,
 *     and never hides Classic nav tabs.
 *   - Hooks sidebar refreshes cleanly so project switches and session updates
 *     refresh `#tdChannelsSection`, and exposes `closeChannelView()` so
 *     selecting a normal session returns cleanly to Threads.
 *   - Safe to `require()` in Node tests (no side effects when document/window
 *     are absent).
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenClassicChannels = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const LAYOUT_LS_KEY = "wolfeden_layout_mode";
  const LAYOUT_ATTR = "data-layout";
  const LEGACY_HTML_CLASS = "layout-team-den";
  const MOUNT_KEY = "_wolfedenTeamDenChannelsMount";
  const MOUNT_GLOBAL_ALIAS = "__WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__";

  function resolveDoc(doc) {
    if (doc && typeof doc === "object") return doc;
    return typeof document !== "undefined" ? document : null;
  }

  function resolveWin(win) {
    if (win && typeof win === "object") return win;
    return typeof window !== "undefined" ? window : null;
  }

  function getMount(win) {
    const w = resolveWin(win);
    if (!w) return null;
    const handle = w[MOUNT_GLOBAL_ALIAS] || w[MOUNT_KEY] || null;
    return (handle && typeof handle === "object") ? handle : null;
  }

  function clearStaleLayoutMode(doc, win) {
    const d = resolveDoc(doc);
    const w = resolveWin(win);
    try {
      if (w && w.localStorage && typeof w.localStorage.removeItem === "function") {
        w.localStorage.removeItem(LAYOUT_LS_KEY);
      }
    } catch (_) {
      // Private mode or restricted storage — ignore cleanly.
    }
    const html = d && d.documentElement ? d.documentElement : null;
    if (html) {
      if (typeof html.removeAttribute === "function") {
        html.removeAttribute(LAYOUT_ATTR);
      }
      if (html.classList && typeof html.classList.remove === "function") {
        html.classList.remove(LEGACY_HTML_CLASS);
      }
    }
    return true;
  }

  function mount(doc, win, opts) {
    const d = resolveDoc(doc);
    const w = resolveWin(win);
    if (!d || !w) return null;
    clearStaleLayoutMode(d, w);
    const existing = getMount(w);
    if (existing && typeof existing.destroy === "function") {
      return existing;
    }
    const api = w.WolfeDenTeamDenChannels;
    if (!api || typeof api.mountTeamDenChannels !== "function") {
      return null;
    }
    const o = (opts && typeof opts === "object") ? opts : {};
    const bridge = o.bridge || w._wolfedenTeamDenBridge || null;
    const mountOpts = Object.assign({}, o, { bridge: bridge });
    try {
      return api.mountTeamDenChannels(d, w, mountOpts) || null;
    } catch (_) {
      return null;
    }
  }

  function isMounted(win) {
    return Boolean(getMount(win));
  }

  function refreshSidebar(win) {
    const handle = getMount(win);
    if (!handle || typeof handle.refreshSidebar !== "function") return false;
    try {
      handle.refreshSidebar();
      return true;
    } catch (_) {
      return false;
    }
  }

  function closeChannelView(win) {
    const handle = getMount(win);
    if (!handle || typeof handle.closeChannelView !== "function") return false;
    try {
      handle.closeChannelView();
      return true;
    } catch (_) {
      return false;
    }
  }

  // Clear stale preference immediately on script evaluation in browsers;
  // defer mounting until DOMContentLoaded so `window._wolfedenTeamDenBridge`
  // (defined at the end of index.html's inline script) is already wired and
  // channels share the single /api/events EventSource.
  if (typeof document !== "undefined" && typeof window !== "undefined") {
    clearStaleLayoutMode(document, window);
    if (document.readyState === "loading" && typeof document.addEventListener === "function") {
      document.addEventListener("DOMContentLoaded", function () {
        mount(document, window);
      });
    } else {
      mount(document, window);
    }
  }

  return {
    LAYOUT_LS_KEY: LAYOUT_LS_KEY,
    MOUNT_KEY: MOUNT_KEY,
    MOUNT_GLOBAL_ALIAS: MOUNT_GLOBAL_ALIAS,
    clearStaleLayoutMode: clearStaleLayoutMode,
    mount: mount,
    isMounted: isMounted,
    getMount: getMount,
    refreshSidebar: refreshSidebar,
    closeChannelView: closeChannelView,
  };
});
