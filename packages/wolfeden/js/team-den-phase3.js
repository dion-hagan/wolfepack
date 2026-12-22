/* WolfeDen Team Den Layout Mode Phase 3 module (wp-06a.16)
 * Strictly scoped to data-layout="team-den" (Classic layout remains untouched):
 *   1. Verbose Beta/Pup callbacks fold into 1-line clickable thread pills
 *      ("🧵 N replies · View thread") opening full execution chatter in #sideDrawer
 *   2. Hovering/focusing any message reveals a floating quick-action bar with
 *      lightweight persisted emoji reactions (👀, ✅, 🔥, 🚀) stored locally
 *      without ever triggering an LLM turn
 *   3. Subtle animated live working/typing presence line right above #composerWrap
 *
 * Dual-runtime UMD:
 *   - Browser: window.WolfeDenTeamDenPhase3
 *   - Node.js: module.exports
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenTeamDenPhase3 = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  const REACTIONS_LS_KEY = "wolfeden_td_reactions_v1";
  const DEFAULT_REACTIONS = Object.freeze(["\ud83d\udc40", "\u2705", "\ud83d\udd25", "\ud83d\ude80"]);
  const CALLBACK_FOLD_MIN_CHARS = 140;
  const CALLBACK_FOLD_MIN_LINES = 3;
  const WORKING_STATES = Object.freeze(["running", "working", "streaming", "in_progress"]);

  let _enhancing = false;
  let _threadObserver = null;
  let _layoutObserver = null;
  let _enhanceTimer = null;
  let _threadDrawerActive = false;
  let _activeThreadPayload = null;
  let _typingPollTimer = null;

  function resolveDoc(doc) {
    if (doc) return doc;
    if (typeof document !== "undefined" && document) return document;
    return null;
  }

  function resolveWin(win) {
    if (win) return win;
    if (typeof window !== "undefined" && window) return window;
    return null;
  }

  function resolveBridge(bridge, win) {
    if (bridge && typeof bridge === "object") return bridge;
    const w = resolveWin(win);
    if (w && w._wolfedenTeamDenBridge && typeof w._wolfedenTeamDenBridge === "object") {
      return w._wolfedenTeamDenBridge;
    }
    return null;
  }

  function resolveStorage(explicit, win) {
    if (explicit && typeof explicit.getItem === "function" && typeof explicit.setItem === "function") {
      return explicit;
    }
    const w = resolveWin(win);
    try {
      if (w && w.localStorage) return w.localStorage;
    } catch (_) {}
    try {
      if (typeof localStorage !== "undefined" && localStorage) return localStorage;
    } catch (_) {}
    return null;
  }

  function escHtml(raw) {
    return String(raw === null || raw === undefined ? "" : raw)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function getAttr(node, name) {
    if (!node || typeof node.getAttribute !== "function") return "";
    const val = node.getAttribute(name);
    return val === null || val === undefined ? "" : String(val);
  }

  function hasClass(node, cls) {
    if (!node || !cls) return false;
    if (node.classList && typeof node.classList.contains === "function") {
      return Boolean(node.classList.contains(cls));
    }
    if (typeof node.className === "string") {
      return node.className.split(/\s+/).indexOf(cls) !== -1;
    }
    return false;
  }

  function queryOne(node, selector) {
    if (!node || typeof node.querySelector !== "function") return null;
    try {
      return node.querySelector(selector);
    } catch (_) {
      return null;
    }
  }

  function queryAll(node, selector) {
    if (!node || typeof node.querySelectorAll !== "function") return [];
    try {
      return Array.prototype.slice.call(node.querySelectorAll(selector));
    } catch (_) {
      return [];
    }
  }

  function getText(node) {
    if (!node) return "";
    const raw = node.textContent;
    return raw === null || raw === undefined ? "" : String(raw).trim();
  }

  function isTeamDenActive(doc) {
    const d = resolveDoc(doc);
    if (!d) return false;
    const html = d.documentElement || null;
    if (!html) return false;
    return getAttr(html, "data-layout") === "team-den" || hasClass(html, "layout-team-den");
  }

  function simpleHash(str) {
    const s = String(str || "");
    let h = 2166136261;
    for (let i = 0; i < s.length; i += 1) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(36);
  }

  function computeMessageKey(msgEl, fallbackIndex) {
    if (!msgEl) return "msg:" + String(fallbackIndex || 0);
    const explicit = getAttr(msgEl, "data-msg-id") || getAttr(msgEl, "data-msg-index");
    if (explicit) return "idx:" + explicit;
    const roleName = getText(queryOne(msgEl, ".msg-sender-name")) || "msg";
    const ts = getText(queryOne(msgEl, ".ts")) || "";
    const body = getText(queryOne(msgEl, ".md")).slice(0, 96);
    return "h:" + simpleHash(roleName + "|" + ts + "|" + body + "|" + String(fallbackIndex || 0));
  }

  function isReactableMessage(node) {
    if (!node || typeof node !== "object") return false;
    if (typeof node.nodeType === "number" && node.nodeType !== 1) return false;
    if (hasClass(node, "msg-decision") || hasClass(node, "msg-optimistic")) return false;
    return hasClass(node, "msg-user") || hasClass(node, "msg-assistant") || hasClass(node, "msg-agent");
  }

  function isCallbackMessage(node) {
    if (!node || !hasClass(node, "msg-agent")) return false;
    const kind = getAttr(node, "data-sender-kind").trim().toLowerCase();
    return kind === "beta_callback" || hasClass(node, "kind-beta_callback");
  }

  function shouldFoldCallback(text, groupedCount) {
    if (Number(groupedCount) >= 2) return true;
    const raw = String(text === null || text === undefined ? "" : text).trim();
    if (!raw) return false;
    if (raw.length >= CALLBACK_FOLD_MIN_CHARS) return true;
    const lines = raw.split(/\r?\n/).filter(function (l) { return l.trim().length > 0; });
    return lines.length >= CALLBACK_FOLD_MIN_LINES;
  }

  function formatThreadPillLabel(replyCount, previewText) {
    const n = Math.max(1, Number(replyCount) || 1);
    const countPart = n === 1 ? "1 reply" : (n + " replies");
    const clean = String(previewText || "").replace(/\s+/g, " ").trim();
    const snippet = clean.length > 64 ? clean.slice(0, 63) + "\u2026" : clean;
    return {
      countText: "\ud83e\uddf5 " + countPart + " \u00b7 View thread",
      snippet: snippet,
    };
  }

  function readReactionsStore(storage, win) {
    const store = resolveStorage(storage, win);
    if (!store) return {};
    try {
      const raw = store.getItem(REACTIONS_LS_KEY);
      if (!raw) return {};
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
    } catch (_) {
      return {};
    }
  }

  function writeReactionsStore(data, storage, win) {
    const store = resolveStorage(storage, win);
    if (!store) return false;
    try {
      store.setItem(REACTIONS_LS_KEY, JSON.stringify(data || {}));
      return true;
    } catch (_) {
      return false;
    }
  }

  function getMessageReactions(threadId, msgKey, storage, win) {
    const tid = String(threadId || "default");
    const mk = String(msgKey || "");
    if (!mk) return {};
    const all = readReactionsStore(storage, win);
    const byThread = all[tid];
    if (!byThread || typeof byThread !== "object") return {};
    const entry = byThread[mk];
    return entry && typeof entry === "object" ? Object.assign({}, entry) : {};
  }

  function toggleMessageReaction(threadId, msgKey, emoji, storage, win) {
    const tid = String(threadId || "default");
    const mk = String(msgKey || "");
    const em = String(emoji || "").trim();
    if (!mk || !em) return {};

    const all = readReactionsStore(storage, win);
    if (!all[tid] || typeof all[tid] !== "object") all[tid] = {};
    const current = (all[tid][mk] && typeof all[tid][mk] === "object")
      ? Object.assign({}, all[tid][mk])
      : {};

    if (current[em] && current[em] > 0) {
      delete current[em];
    } else {
      current[em] = 1;
    }

    if (Object.keys(current).length === 0) {
      delete all[tid][mk];
    } else {
      all[tid][mk] = current;
    }
    if (Object.keys(all[tid]).length === 0) {
      delete all[tid];
    }

    writeReactionsStore(all, storage, win);
    return current;
  }

  function computeTypingPresence(sessions, activeId) {
    const list = Array.isArray(sessions) ? sessions : [];
    const aid = String(activeId || "").trim();
    if (!aid) return { visible: false, names: [], text: "" };

    const activeWorkers = [];
    const seenIds = Object.create(null);

    for (let i = 0; i < list.length; i += 1) {
      const s = list[i];
      if (!s || !s.id || s.archived) continue;
      const sid = String(s.id);
      const pid = String(s.parent_id || "");
      const status = String(s.status || s.state || "").trim().toLowerCase();
      if (WORKING_STATES.indexOf(status) === -1) continue;
      if (sid !== aid && pid !== aid) continue;
      if (seenIds[sid]) continue;
      seenIds[sid] = true;

      const label = String(s.display_title || s.title || s.label || s.role || "Agent").trim();
      const shortName = label.split(/\u00b7|\|/)[0].trim() || label;
      activeWorkers.push({
        id: sid,
        name: shortName.length > 32 ? shortName.slice(0, 31) + "\u2026" : shortName,
        isSelf: sid === aid,
      });
    }

    if (activeWorkers.length === 0) {
      return { visible: false, names: [], text: "" };
    }

    // Show child Pups/Betas first, then self Alpha
    activeWorkers.sort(function (a, b) {
      if (a.isSelf !== b.isSelf) return a.isSelf ? 1 : -1;
      return 0;
    });

    const names = activeWorkers.map(function (w) { return w.name; });
    let text = "";
    if (names.length === 1) {
      text = names[0] + " is working\u2026";
    } else if (names.length === 2) {
      text = names[0] + " and " + names[1] + " are working\u2026";
    } else {
      const rest = names.length - 2;
      text = names[0] + ", " + names[1] + ", and " + rest + (rest === 1 ? " other are working\u2026" : " others are working\u2026");
    }

    return {
      visible: true,
      names: names,
      text: text,
    };
  }

  function renderThreadDrawerHtml(payload) {
    const p = payload || {};
    const title = String(p.title || "Pup Sub-Thread").trim();
    const replies = Array.isArray(p.replies) ? p.replies : [];

    const itemsHtml = replies.map(function (r, idx) {
      const sender = String(r.sender || "Pup").trim();
      const ts = String(r.timestamp || "").trim();
      const meta = String(r.meta || "").trim();
      const body = String(r.body || "").trim();
      const details = String(r.details || "").trim();
      return (
        '<article class="td-thread-drawer-item" data-reply-index="' + idx + '">' +
          '<div class="td-thread-drawer-item-head">' +
            '<span class="td-thread-drawer-sender">' + escHtml(sender) + '</span>' +
            (meta ? '<span class="td-thread-drawer-meta">' + escHtml(meta) + '</span>' : '') +
            (ts ? '<span class="td-thread-drawer-ts">' + escHtml(ts) + '</span>' : '') +
          '</div>' +
          '<div class="td-thread-drawer-body">' + escHtml(body).replace(/\r?\n/g, "<br>") + '</div>' +
          (details ? '<details class="td-thread-drawer-details"><summary>Metadata</summary><pre>' + escHtml(details) + '</pre></details>' : '') +
        '</article>'
      );
    }).join("");

    return (
      '<div class="td-thread-drawer-panel">' +
        '<header class="td-thread-drawer-head">' +
          '<div class="td-thread-drawer-title-wrap">' +
            '<span class="td-thread-drawer-title">\ud83e\uddf5 ' + escHtml(title) + '</span>' +
            '<span class="td-thread-drawer-sub">' + escHtml(replies.length + (replies.length === 1 ? " reply" : " replies")) + '</span>' +
          '</div>' +
          '<button type="button" class="btn-ghost td-thread-expand-inline-btn" data-td-toggle-inline="1">Toggle inline</button>' +
        '</header>' +
        '<div class="td-thread-drawer-list">' +
          (itemsHtml || '<div class="td-thread-drawer-empty">No execution details captured.</div>') +
        '</div>' +
      '</div>'
    );
  }

  function ensureThreadDrawerTab(doc, bridge, win) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return null;
    const drawer = d.getElementById("sideDrawer");
    if (!drawer) return null;
    const tabsBar = queryOne(drawer, ".drawer-tabs");
    if (!tabsBar) return null;

    let tabBtn = d.getElementById("drawerTabThread");
    if (!tabBtn && typeof d.createElement === "function") {
      tabBtn = d.createElement("button");
      tabBtn.id = "drawerTabThread";
      tabBtn.type = "button";
      tabBtn.className = "drawer-tab td-drawer-thread-tab";
      // Uses data-td-dtab (NOT data-dtab) to preserve the 5 Classic drawer tabs invariant.
      if (typeof tabBtn.setAttribute === "function") {
        tabBtn.setAttribute("data-td-dtab", "thread");
        tabBtn.setAttribute("role", "tab");
        tabBtn.setAttribute("aria-selected", "false");
        tabBtn.setAttribute("aria-controls", "drawerThreadBody");
      }
      tabBtn.innerHTML = 'Thread <span class="count-pill" id="drawerThreadBadge" style="display:none;margin-left:2px">0</span>';
      tabsBar.appendChild(tabBtn);
    }

    let bodyEl = d.getElementById("drawerThreadBody");
    if (!bodyEl && typeof d.createElement === "function") {
      bodyEl = d.createElement("div");
      bodyEl.id = "drawerThreadBody";
      bodyEl.className = "drawer-body td-drawer-thread-body";
      if (typeof bodyEl.setAttribute === "function") {
        bodyEl.setAttribute("data-td-dbody", "thread");
        bodyEl.setAttribute("role", "tabpanel");
      }
      if (bodyEl.style) bodyEl.style.display = "none";
      drawer.appendChild(bodyEl);
    }

    if (tabBtn && typeof tabBtn.addEventListener === "function" && getAttr(tabBtn, "data-td-bound") !== "1") {
      tabBtn.setAttribute("data-td-bound", "1");
      tabBtn.addEventListener("click", function () {
        if (_activeThreadPayload) {
          openSubThreadInDrawer(d, _activeThreadPayload, bridge, win);
        }
      });
    }

    // Deactivate Thread drawer tab when clicking any Classic tab OR the Phase 2 Roster tab
    const otherTabs = queryAll(tabsBar, ".drawer-tab");
    for (let i = 0; i < otherTabs.length; i += 1) {
      const ot = otherTabs[i];
      if (!ot || ot === tabBtn) continue;
      if (typeof ot.addEventListener === "function" && getAttr(ot, "data-td-thread-deact") !== "1") {
        ot.setAttribute("data-td-thread-deact", "1");
        ot.addEventListener("click", function () {
          deactivateThreadDrawerTab(d);
        });
      }
    }

    if (bodyEl && typeof bodyEl.addEventListener === "function" && getAttr(bodyEl, "data-td-bound") !== "1") {
      bodyEl.setAttribute("data-td-bound", "1");
      bodyEl.addEventListener("click", function (ev) {
        const target = ev && ev.target ? ev.target : null;
        const btn = target && typeof target.closest === "function" ? target.closest("[data-td-toggle-inline]") : null;
        if (!btn || !_activeThreadPayload || !_activeThreadPayload.anchorNode) return;
        const anchor = _activeThreadPayload.anchorNode;
        const expanded = getAttr(anchor, "data-td-thread-expanded") === "1";
        if (typeof anchor.setAttribute === "function") {
          anchor.setAttribute("data-td-thread-expanded", expanded ? "0" : "1");
        }
        if (anchor.classList && typeof anchor.classList.toggle === "function") {
          anchor.classList.toggle("td-callback-expanded", !expanded);
        }
      });
    }

    return { tabBtn: tabBtn, bodyEl: bodyEl };
  }

  function deactivateThreadDrawerTab(doc) {
    const d = resolveDoc(doc);
    _threadDrawerActive = false;
    if (!d || typeof d.getElementById !== "function") return;
    const tabBtn = d.getElementById("drawerTabThread");
    const bodyEl = d.getElementById("drawerThreadBody");
    if (tabBtn) {
      if (tabBtn.classList && typeof tabBtn.classList.remove === "function") tabBtn.classList.remove("active");
      if (typeof tabBtn.setAttribute === "function") tabBtn.setAttribute("aria-selected", "false");
    }
    if (bodyEl && bodyEl.style) bodyEl.style.display = "none";
  }

  function openSubThreadInDrawer(doc, payload, bridge, win) {
    const d = resolveDoc(doc);
    if (!d || !isTeamDenActive(d)) return false;
    const parts = ensureThreadDrawerTab(d, bridge, win);
    if (!parts || !parts.tabBtn || !parts.bodyEl) return false;

    _activeThreadPayload = payload || { title: "Pup Sub-Thread", replies: [] };

    const br = resolveBridge(bridge, win);
    const drawer = typeof d.getElementById === "function" ? d.getElementById("sideDrawer") : null;
    if (br && typeof br.setDrawerOpen === "function") {
      br.setDrawerOpen(true);
    } else if (drawer && drawer.classList && typeof drawer.classList.add === "function") {
      drawer.classList.add("open");
    }

    if (drawer) {
      const allTabs = queryAll(drawer, ".drawer-tab");
      for (let i = 0; i < allTabs.length; i += 1) {
        const t = allTabs[i];
        if (t === parts.tabBtn) continue;
        if (t.classList && typeof t.classList.remove === "function") t.classList.remove("active");
        if (typeof t.setAttribute === "function") t.setAttribute("aria-selected", "false");
      }
      const allBodies = queryAll(drawer, ".drawer-body");
      for (let j = 0; j < allBodies.length; j += 1) {
        const b = allBodies[j];
        if (b === parts.bodyEl) continue;
        if (b.style) b.style.display = "none";
      }
      if (drawer.classList && typeof drawer.classList.remove === "function") {
        drawer.classList.remove("is-side-tab");
      }
    }

    const w = resolveWin(win);
    if (w && w.WolfeDenTeamDenPhase2 && typeof w.WolfeDenTeamDenPhase2.deactivatePackRosterTab === "function") {
      w.WolfeDenTeamDenPhase2.deactivatePackRosterTab(d);
    }

    const refreshBtn = typeof d.getElementById === "function" ? d.getElementById("refreshDiffBtn") : null;
    if (refreshBtn && refreshBtn.style) refreshBtn.style.display = "none";

    if (parts.tabBtn.classList && typeof parts.tabBtn.classList.add === "function") {
      parts.tabBtn.classList.add("active");
      parts.tabBtn.classList.add("has-thread");
    }
    if (typeof parts.tabBtn.setAttribute === "function") {
      parts.tabBtn.setAttribute("aria-selected", "true");
    }
    if (parts.bodyEl.style) parts.bodyEl.style.display = "flex";
    parts.bodyEl.innerHTML = renderThreadDrawerHtml(_activeThreadPayload);

    const badge = typeof d.getElementById === "function" ? d.getElementById("drawerThreadBadge") : null;
    const count = Array.isArray(_activeThreadPayload.replies) ? _activeThreadPayload.replies.length : 0;
    if (badge) {
      badge.textContent = String(count);
      if (badge.style) badge.style.display = count > 0 ? "" : "none";
    }

    _threadDrawerActive = true;
    return true;
  }

  function renderReactionChipsIntoNode(doc, msgEl, threadId, msgKey, countsMap, storage, win) {
    let bar = queryOne(msgEl, ".td-reactions-bar");
    const keys = Object.keys(countsMap || {}).filter(function (em) { return Number(countsMap[em]) > 0; });
    if (keys.length === 0) {
      if (bar && bar.parentNode) bar.parentNode.removeChild(bar);
      return;
    }
    if (!bar && typeof doc.createElement === "function") {
      bar = doc.createElement("div");
      bar.className = "td-reactions-bar";
      if (typeof bar.setAttribute === "function") {
        bar.setAttribute("role", "group");
        bar.setAttribute("aria-label", "Message reactions");
      }
      msgEl.appendChild(bar);
    }
    if (!bar) return;

    while (bar.firstChild) bar.removeChild(bar.firstChild);
    for (let i = 0; i < keys.length; i += 1) {
      const emoji = keys[i];
      const count = Number(countsMap[emoji]) || 1;
      const chip = doc.createElement("button");
      chip.type = "button";
      chip.className = "td-reaction-chip is-reacted";
      if (typeof chip.setAttribute === "function") {
        chip.setAttribute("data-td-react", emoji);
        chip.setAttribute("aria-pressed", "true");
        chip.setAttribute("title", "Toggle " + emoji + " reaction (local only — does not wake agent)");
      }
      chip.textContent = emoji + " " + String(count);
      if (typeof chip.addEventListener === "function") {
        chip.addEventListener("click", function (ev) {
          if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
          const next = toggleMessageReaction(threadId, msgKey, emoji, storage, win);
          renderReactionChipsIntoNode(doc, msgEl, threadId, msgKey, next, storage, win);
        });
      }
      bar.appendChild(chip);
    }
  }

  function attachQuickActionsToMessage(doc, msgEl, threadId, msgKey, storage, win) {
    if (!doc || !msgEl) return;
    if (typeof msgEl.setAttribute === "function") {
      msgEl.setAttribute("data-td-msg-key", msgKey);
    }

    let bar = queryOne(msgEl, ".td-quick-actions");
    if (!bar && typeof doc.createElement === "function") {
      bar = doc.createElement("div");
      bar.className = "td-quick-actions";
      if (typeof bar.setAttribute === "function") {
        bar.setAttribute("role", "toolbar");
        bar.setAttribute("aria-label", "Quick reactions");
      }
      for (let i = 0; i < DEFAULT_REACTIONS.length; i += 1) {
        const emoji = DEFAULT_REACTIONS[i];
        const btn = doc.createElement("button");
        btn.type = "button";
        btn.className = "td-quick-react-btn";
        if (typeof btn.setAttribute === "function") {
          btn.setAttribute("data-td-react", emoji);
          btn.setAttribute("aria-label", "React with " + emoji);
          btn.setAttribute("title", "React " + emoji + " (no LLM turn)");
        }
        btn.textContent = emoji;
        if (typeof btn.addEventListener === "function") {
          btn.addEventListener("click", function (ev) {
            if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
            const next = toggleMessageReaction(threadId, msgKey, emoji, storage, win);
            renderReactionChipsIntoNode(doc, msgEl, threadId, msgKey, next, storage, win);
          });
        }
        bar.appendChild(btn);
      }
      msgEl.appendChild(bar);
    }

    const saved = getMessageReactions(threadId, msgKey, storage, win);
    renderReactionChipsIntoNode(doc, msgEl, threadId, msgKey, saved, storage, win);
  }

  function extractCallbackReply(node) {
    return {
      sender: getText(queryOne(node, ".msg-sender-name")) || "Pup",
      meta: getText(queryOne(node, ".msg-agent-meta")) || "",
      timestamp: getText(queryOne(node, ".ts")) || "",
      body: getText(queryOne(node, ".md")) || "",
      details: getText(queryOne(node, ".msg-agent-details")) || "",
    };
  }

  function enhanceThreadInteractions(doc, bridge, win, storage) {
    const d = resolveDoc(doc);
    if (!d || _enhancing) return { active: false, pills: 0, reactable: 0 };
    const threadInner = typeof d.getElementById === "function" ? d.getElementById("threadInner") : null;
    if (!threadInner) return { active: false, pills: 0, reactable: 0 };

    const teamDen = isTeamDenActive(d);
    const children = threadInner.children ? Array.prototype.slice.call(threadInner.children) : [];

    _enhancing = true;
    try {
      if (!teamDen) {
        for (let c = 0; c < children.length; c += 1) {
          const ch = children[c];
          if (!ch) continue;
          if (ch.classList && typeof ch.classList.remove === "function") {
            ch.classList.remove("td-callback-folded");
            ch.classList.remove("td-callback-expanded");
            ch.classList.remove("td-callback-grouped-hidden");
          }
          if (typeof ch.removeAttribute === "function") {
            ch.removeAttribute("data-td-thread-folded");
          }
        }
        return { active: false, pills: 0, reactable: 0 };
      }

      const br = resolveBridge(bridge, win);
      const threadId = (br && typeof br.getActiveId === "function" && br.getActiveId()) || "default";
      const store = resolveStorage(storage, win);

      let pillsCount = 0;
      let reactableCount = 0;

      // 1. Fold verbose Beta/Pup callbacks (and consecutive callback runs) into 1-line thread pills
      let idx = 0;
      while (idx < children.length) {
        const node = children[idx];
        if (!isCallbackMessage(node)) {
          idx += 1;
          continue;
        }
        // Collect consecutive beta_callback nodes into a single thread pill group
        const run = [node];
        let j = idx + 1;
        while (j < children.length && isCallbackMessage(children[j])) {
          run.push(children[j]);
          j += 1;
        }

        const primary = run[0];
        const replies = run.map(extractCallbackReply);
        const combinedBody = replies.map(function (r) { return r.body; }).join("\n");

        if (shouldFoldCallback(combinedBody, run.length)) {
          pillsCount += 1;
          if (primary.classList && typeof primary.classList.add === "function") {
            primary.classList.add("td-callback-folded");
          }
          if (typeof primary.setAttribute === "function") {
            primary.setAttribute("data-td-thread-folded", "1");
          }
          for (let h = 1; h < run.length; h += 1) {
            if (run[h].classList && typeof run[h].classList.add === "function") {
              run[h].classList.add("td-callback-grouped-hidden");
            }
          }

          const pillLabels = formatThreadPillLabel(replies.length, replies[0].body);
          let pillBtn = queryOne(primary, ".td-thread-pill");
          if (!pillBtn && typeof d.createElement === "function") {
            pillBtn = d.createElement("button");
            pillBtn.type = "button";
            pillBtn.className = "td-thread-pill";
            if (typeof pillBtn.setAttribute === "function") {
              pillBtn.setAttribute("data-td-open-thread", "1");
            }
            const countSpan = d.createElement("span");
            countSpan.className = "td-thread-pill-count";
            const snippetSpan = d.createElement("span");
            snippetSpan.className = "td-thread-pill-snippet";
            pillBtn.appendChild(countSpan);
            pillBtn.appendChild(snippetSpan);
            primary.appendChild(pillBtn);
          }

          if (pillBtn) {
            const cSpan = queryOne(pillBtn, ".td-thread-pill-count");
            const sSpan = queryOne(pillBtn, ".td-thread-pill-snippet");
            if (cSpan) cSpan.textContent = pillLabels.countText;
            if (sSpan) sSpan.textContent = pillLabels.snippet;

            const threadTitle = (replies[0].sender || "Pup") + " \u00b7 Execution Thread";
            pillBtn._tdThreadPayload = {
              title: threadTitle,
              replies: replies,
              anchorNode: primary,
            };
            if (typeof pillBtn.addEventListener === "function" && getAttr(pillBtn, "data-td-bound") !== "1") {
              pillBtn.setAttribute("data-td-bound", "1");
              pillBtn.addEventListener("click", function (ev) {
                if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
                openSubThreadInDrawer(d, pillBtn._tdThreadPayload, bridge, win);
              });
            }
          }
        }
        idx = j;
      }

      // 2. Attach hover quick-action reaction bar & persisted chips to every reactable message
      for (let m = 0; m < children.length; m += 1) {
        const msg = children[m];
        if (!isReactableMessage(msg)) continue;
        if (hasClass(msg, "td-callback-grouped-hidden")) continue;
        reactableCount += 1;
        const msgKey = computeMessageKey(msg, m);
        attachQuickActionsToMessage(d, msg, threadId, msgKey, store, win);
      }

      return { active: true, pills: pillsCount, reactable: reactableCount };
    } finally {
      _enhancing = false;
    }
  }

  function syncTypingPresence(doc, bridge, win) {
    const d = resolveDoc(doc);
    if (!d || typeof d.getElementById !== "function") return null;
    const el = d.getElementById("tdTypingPresence");
    if (!el) return null;

    if (!isTeamDenActive(d)) {
      if (el.classList && typeof el.classList.remove === "function") el.classList.remove("is-visible");
      if (typeof el.setAttribute === "function") el.setAttribute("aria-hidden", "true");
      if (typeof el.removeAttribute === "function") el.removeAttribute("data-td-typing-text");
      if (el.innerHTML) el.innerHTML = "";
      return { visible: false, names: [], text: "" };
    }

    const br = resolveBridge(bridge, win);
    const sessions = br && typeof br.getSessions === "function" ? br.getSessions() : [];
    const activeId = br && typeof br.getActiveId === "function" ? br.getActiveId() : "";
    const info = computeTypingPresence(sessions, activeId);

    if (el.classList && typeof el.classList.toggle === "function") {
      el.classList.toggle("is-visible", info.visible);
    }
    if (typeof el.setAttribute === "function") {
      el.setAttribute("aria-hidden", info.visible ? "false" : "true");
    }

    const prevText = typeof el.getAttribute === "function" ? el.getAttribute("data-td-typing-text") : null;
    if (info.visible) {
      if (prevText !== info.text) {
        if (typeof el.setAttribute === "function") el.setAttribute("data-td-typing-text", info.text);
        el.innerHTML =
          '<span class="td-typing-dots" aria-hidden="true"><span></span><span></span><span></span></span>' +
          '<span class="td-typing-text">' + escHtml(info.text) + '</span>';
      }
    } else if (prevText !== null || el.innerHTML) {
      if (typeof el.removeAttribute === "function") el.removeAttribute("data-td-typing-text");
      el.innerHTML = "";
    }

    return info;
  }

  function handleLayoutModeChanged(doc, bridge, win, storage) {
    const d = resolveDoc(doc);
    if (!d) return;
    const teamDen = isTeamDenActive(d);
    if (!teamDen) {
      const wasOpen = _threadDrawerActive;
      deactivateThreadDrawerTab(d);
      if (wasOpen && typeof d.getElementById === "function") {
        const fallback = d.getElementById("drawerTabArtifacts");
        if (fallback && typeof fallback.click === "function") fallback.click();
      }
      enhanceThreadInteractions(d, bridge, win, storage);
      syncTypingPresence(d, bridge, win);
      return;
    }

    ensureThreadDrawerTab(d, bridge, win);
    enhanceThreadInteractions(d, bridge, win, storage);
    syncTypingPresence(d, bridge, win);
  }

  function scheduleEnhance(doc, bridge, win, storage) {
    if (_enhancing || _enhanceTimer !== null) return;
    const w = resolveWin(win);
    const setT = (w && typeof w.setTimeout === "function") ? w.setTimeout.bind(w) : setTimeout;
    _enhanceTimer = setT(function () {
      _enhanceTimer = null;
      enhanceThreadInteractions(doc, bridge, win, storage);
      syncTypingPresence(doc, bridge, win);
    }, 0);
  }

  function initTeamDenPhase3(doc, win, bridge) {
    const d = resolveDoc(doc);
    const w = resolveWin(win);
    if (!d) return null;

    const storage = resolveStorage(null, w);
    ensureThreadDrawerTab(d, bridge, w);
    enhanceThreadInteractions(d, bridge, w, storage);
    syncTypingPresence(d, bridge, w);

    const MO = (w && typeof w.MutationObserver === "function")
      ? w.MutationObserver
      : (typeof MutationObserver === "function" ? MutationObserver : null);

    if (MO && d.documentElement) {
      if (_layoutObserver && typeof _layoutObserver.disconnect === "function") {
        _layoutObserver.disconnect();
      }
      _layoutObserver = new MO(function () {
        handleLayoutModeChanged(d, bridge, w, storage);
      });
      _layoutObserver.observe(d.documentElement, {
        attributes: true,
        attributeFilter: ["data-layout"],
      });
    }

    const threadInner = typeof d.getElementById === "function" ? d.getElementById("threadInner") : null;
    if (MO && threadInner) {
      if (_threadObserver && typeof _threadObserver.disconnect === "function") {
        _threadObserver.disconnect();
      }
      _threadObserver = new MO(function () {
        if (_enhancing) return;
        scheduleEnhance(d, bridge, w, storage);
      });
      _threadObserver.observe(threadInner, {
        childList: true,
      });
    }

    if (w && typeof w.setInterval === "function" && !_typingPollTimer) {
      _typingPollTimer = w.setInterval(function () {
        if (isTeamDenActive(d)) syncTypingPresence(d, bridge, w);
      }, 2500);
    }

    return { active: isTeamDenActive(d) };
  }

  function onSidebarRendered(doc, bridge, win) {
    const d = resolveDoc(doc);
    if (!d) return;
    if (isTeamDenActive(d)) {
      syncTypingPresence(d, bridge, win);
    }
  }

  // Auto-initialize in browser environments only (never during Node require()).
  if (typeof document !== "undefined" && typeof window !== "undefined") {
    if (document.readyState === "loading" && typeof document.addEventListener === "function") {
      document.addEventListener("DOMContentLoaded", function () {
        initTeamDenPhase3(document, window);
      });
    } else {
      initTeamDenPhase3(document, window);
    }
  }

  return {
    REACTIONS_LS_KEY: REACTIONS_LS_KEY,
    DEFAULT_REACTIONS: DEFAULT_REACTIONS,
    CALLBACK_FOLD_MIN_CHARS: CALLBACK_FOLD_MIN_CHARS,
    CALLBACK_FOLD_MIN_LINES: CALLBACK_FOLD_MIN_LINES,
    escHtml: escHtml,
    computeMessageKey: computeMessageKey,
    shouldFoldCallback: shouldFoldCallback,
    formatThreadPillLabel: formatThreadPillLabel,
    readReactionsStore: readReactionsStore,
    writeReactionsStore: writeReactionsStore,
    getMessageReactions: getMessageReactions,
    toggleMessageReaction: toggleMessageReaction,
    computeTypingPresence: computeTypingPresence,
    renderThreadDrawerHtml: renderThreadDrawerHtml,
    ensureThreadDrawerTab: ensureThreadDrawerTab,
    openSubThreadInDrawer: openSubThreadInDrawer,
    deactivateThreadDrawerTab: deactivateThreadDrawerTab,
    enhanceThreadInteractions: enhanceThreadInteractions,
    syncTypingPresence: syncTypingPresence,
    handleLayoutModeChanged: handleLayoutModeChanged,
    onSidebarRendered: onSidebarRendered,
    initTeamDenPhase3: initTeamDenPhase3,
  };
});
