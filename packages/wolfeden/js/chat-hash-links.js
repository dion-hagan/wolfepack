/* WolfeDen chat internal hash links (wp-mow)
 *
 * Dual-runtime UMD:
 *   - Browser: window.WolfeDenChatHashLinks
 *   - Node.js: module.exports
 *
 * Renders chat markdown internal links — [Open Inbox](#inbox),
 * [View Report](#inbox/<outputId>), [Open Bead](#bead=<id>),
 * [Command Center](#command) — as same-tab pills and routes their clicks
 * through the existing WolfeDen host APIs (never a new tab, never a raw
 * href navigation). Only strictly allow-listed hashes resolve; every
 * other hash is left as literal markdown text.
 *
 * View names are verified against switchView() in index.html and
 * VIEW_ALIASES / normalizeViewName() in js/four-page-shell.js. `#fleet`
 * is deliberately NOT a route: no fleet view exists, so it would
 * silently land on Threads.
 *
 * Security: formatInline() HTML-escapes the markdown before matching, so
 * hashes arrive entity-encoded. resolveChatHashHref() decodes them back
 * and validates against tight character-class allow-lists (output ids,
 * bead ids, view names). Anything with traversal segments, scheme
 * prefixes, markup characters, quotes, spaces or percent-encoding
 * resolves to null and is never rendered as a link.
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenChatHashLinks = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  // Strict allow-lists. <, >, quotes, spaces, % and other junk simply
  // cannot match these character classes.
  const OUTPUT_ID_RE = /^[a-zA-Z0-9._:/-]{1,120}$/;
  const BEAD_ID_RE = /^[a-zA-Z0-9][a-zA-Z0-9._-]{1,48}$/;
  const SCHEME_PREFIX_RE = /^(javascript|vbscript|data):/i;

  // Hash body -> switchView() view name. Only names that really resolve
  // (VIEW_ALIASES in js/four-page-shell.js). Everything else falls
  // through to null and stays literal text.
  const VIEW_ROUTES = Object.freeze({
    command: "command",
    threads: "threads",
    projects: "projects",
    tasks: "tasks",
    beads: "tasks",
    schedules: "schedules",
  });

  const VIEW_FALLBACK_LABELS = Object.freeze({
    command: "Command Center",
    threads: "Threads",
    projects: "Projects",
    tasks: "Tasks",
    schedules: "Schedules",
  });

  // Exact inverse of index.html's esc(), which escapes & < > " '.
  const ENTITY_MAP = Object.freeze({
    amp: "&",
    lt: "<",
    gt: ">",
    quot: '"',
    "#39": "'",
  });

  function decodeEntities(text) {
    return String(text == null ? "" : text)
      .replace(/&(amp|lt|gt|quot|#39);/g, function (_, name) {
        return ENTITY_MAP[name];
      });
  }

  function defaultEsc(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function isSafeOutputId(value) {
    if (!value || value.length > 120) return false;
    if (!OUTPUT_ID_RE.test(value)) return false;
    if (value.indexOf("..") !== -1) return false;
    if (SCHEME_PREFIX_RE.test(value)) return false;
    if (value.indexOf("//") === 0) return false;
    return true;
  }

  function resolveChatHashHref(hrefEsc) {
    const raw = decodeEntities(hrefEsc).trim();
    if (raw.charAt(0) !== "#") return null;
    const body = raw.slice(1).trim();
    if (!body) return null;

    if (body === "inbox") {
      return { kind: "inbox", outputId: "", target: "", labelFallback: "Inbox" };
    }
    if (body.indexOf("inbox/") === 0) {
      const outputId = body.slice("inbox/".length);
      if (!isSafeOutputId(outputId)) return null;
      return { kind: "inbox", outputId: outputId, target: outputId, labelFallback: "Inbox output" };
    }
    if (body.indexOf("bead=") === 0 || body.indexOf("bead/") === 0) {
      const beadId = body.slice(5);
      if (!BEAD_ID_RE.test(beadId)) return null;
      return { kind: "bead", beadId: beadId, target: beadId, labelFallback: "Bead" };
    }
    if (Object.prototype.hasOwnProperty.call(VIEW_ROUTES, body)) {
      const view = VIEW_ROUTES[body];
      return {
        kind: "view",
        view: view,
        target: view,
        labelFallback: VIEW_FALLBACK_LABELS[view] || view,
      };
    }
    return null;
  }

  function renderChatHashLinkHtml(labelEsc, hrefEsc, escFn) {
    const resolved = resolveChatHashHref(hrefEsc);
    if (!resolved) return null;
    const esc = typeof escFn === "function" ? escFn : defaultEsc;
    // labelEsc arrives already HTML-escaped by formatInline()'s esc(raw)
    // pass, so it is interpolated verbatim (re-escaping would surface the
    // entities as literal text). Only the fallback label is escaped here.
    let label = labelEsc == null ? "" : String(labelEsc);
    if (!label) label = esc(resolved.labelFallback);
    return '<a href="#" class="md-hash-link" role="button"'
      + ' data-chat-hash="' + esc(String(hrefEsc == null ? "" : hrefEsc)) + '"'
      + ' data-hash-kind="' + esc(resolved.kind) + '"'
      + ' data-hash-target="' + esc(resolved.target) + '"'
      + ">" + label + "</a>";
  }

  function _window() {
    if (typeof window !== "undefined" && window) return window;
    return null;
  }

  // Default host: thin adapters over the globals index.html already
  // exposes. Preference order mirrors the Visual Inbox controller wiring
  // (_wolfedenInboxHost.switchView -> _onInboxViewOpened -> _switchView).
  function defaultHost() {
    return {
      openInbox: function (outputId) {
        const win = _window();
        if (!win) return false;
        const opts = outputId ? { outputId: outputId } : {};
        const inboxHost = win._wolfedenInboxHost;
        if (inboxHost && typeof inboxHost.switchView === "function") {
          inboxHost.switchView("inbox", opts);
          return true;
        }
        if (typeof win._onInboxViewOpened === "function") {
          win._onInboxViewOpened(opts);
          return true;
        }
        if (typeof win._switchView === "function") {
          win._switchView("inbox", opts);
          return true;
        }
        return false;
      },
      openBead: function (beadId) {
        const win = _window();
        if (!win) return false;
        if (typeof win._openBeadShowPage === "function") {
          win._openBeadShowPage(beadId);
          return true;
        }
        if (typeof win._switchView === "function") {
          win._switchView("bead-show", { beadId: beadId });
          return true;
        }
        return false;
      },
      switchView: function (view) {
        const win = _window();
        if (!win) return false;
        if (typeof win._switchView === "function") {
          win._switchView(view);
          return true;
        }
        const inboxHost = win._wolfedenInboxHost;
        if (inboxHost && typeof inboxHost.switchView === "function") {
          inboxHost.switchView(view);
          return true;
        }
        return false;
      },
    };
  }

  function handleChatHashClick(anchorEl, host) {
    if (!anchorEl || typeof anchorEl.getAttribute !== "function") return false;
    const hrefEsc = String(anchorEl.getAttribute("data-chat-hash") || "");
    const resolved = resolveChatHashHref(hrefEsc);
    if (!resolved) return false;
    const h = (host && typeof host === "object") ? host : defaultHost();
    if (resolved.kind === "inbox") {
      if (typeof h.openInbox !== "function") return false;
      return h.openInbox(resolved.outputId) !== false;
    }
    if (resolved.kind === "bead") {
      if (typeof h.openBead !== "function") return false;
      return h.openBead(resolved.beadId) !== false;
    }
    if (resolved.kind === "view") {
      if (typeof h.switchView !== "function") return false;
      return h.switchView(resolved.view) !== false;
    }
    return false;
  }

  const DELEGATE_SELECTOR = "a.md-hash-link[data-chat-hash]";
  const _installedDocs = new WeakSet();

  function installDelegation(doc) {
    const target = doc || (typeof document !== "undefined" ? document : null);
    if (!target || typeof target.addEventListener !== "function") return false;
    if (_installedDocs.has(target)) return false;
    _installedDocs.add(target);
    target.addEventListener("click", function (ev) {
      const t = ev && ev.target;
      const anchor = (t && typeof t.closest === "function") ? t.closest(DELEGATE_SELECTOR) : null;
      if (!anchor) return;
      if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
      handleChatHashClick(anchor);
    });
    return true;
  }

  // Auto-install in the browser. Under Node (tests) `document` is absent
  // and installDelegation() is called explicitly with a fake doc.
  if (typeof document !== "undefined" && document) {
    installDelegation(document);
  }

  return {
    version: "1.0.0",
    VIEW_ROUTES: VIEW_ROUTES,
    resolveChatHashHref: resolveChatHashHref,
    renderChatHashLinkHtml: renderChatHashLinkHtml,
    handleChatHashClick: handleChatHashClick,
    installDelegation: installDelegation,
    decodeEntities: decodeEntities,
    defaultHost: defaultHost,
  };
});