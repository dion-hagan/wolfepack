/* WolfeDen Agent Profile Page (wp-3s5)
 *
 * Dual-runtime UMD:
 *   - Browser: window.WolfeDenAgentProfile
 *   - Node.js: module.exports
 *
 * Capabilities:
 *   1. ``#agent=<handle>`` hash deep-link routed to a full-screen Agent
 *      Profile overlay appended to <body>. The chat DOM is never touched, so
 *      closing the profile (Back / X / Escape / hash change) loses nothing:
 *      no re-render, no lost thread, no lost scroll.
 *   2. ``GET /api/agents/<handle>/profile`` (alias ``/api/alphas/...``)
 *      fetch with ``?thread_id=`` / ``?name=`` pass-through, rendered as:
 *      hero identity header (PFP, name, @handle, role/tier + pronouns + model
 *      + pack/project pills, persona bio), three telemetry cards (Efficacy /
 *      Efficiency / Speed) and a Recent Activity list with a clean empty
 *      state. Loading and error states are first-class.
 *   3. Emoji PFP integration: the hero's "Change Emoji Avatar" button opens
 *      the shared emoji picker (``WolfeDenEmojiPfp.openPicker``) anchored on
 *      the profile, with live hero preview, clear and "let agent pick" modes.
 *      The "+ New Agent" modal picker is untouched.
 *   4. Portrait actions via ``WolfeDenAlphaSelfPfp``: Alphas get "Regenerate
 *      Portrait"; the Human profile (handle ``human``) gets Upload + optional
 *      prompt Regenerate. Only the persona bio is shown — the image-generation
 *      prompt of a portrait is never rendered here.
 *
 * Click routing lives in emoji-pfp-picker.js (handleDelegatedClick): any
 * ``[data-epfp-edit="1"]`` agent PFP calls ``WolfeDenAgentProfile.open()``;
 * the user's own PFP opens the ``human`` profile. A thread-scoped PFP with no
 * roster handle keeps the legacy inline popover (there is no persistent agent
 * identity for the profile page to resolve).
 *
 * All dynamic text is set with textContent / createElement — never innerHTML.
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenAgentProfile = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const HASH_PREFIX = "#agent=";
  const ROOT_ID = "wpapRoot";
  const ROOT_CLASS = "wpap-root";
  const BODY_LOCK_CLASS = "wpap-body-lock";
  const HUMAN_HANDLE = "human";

  const _cfg = {
    doc: null,
    win: null,
    fetchImpl: null,
    autoStart: true,
  };

  function freshState(seq) {
    return {
      open: false,
      handle: "",
      opts: null,
      root: null,
      seq: seq || 0,
      loading: false,
      error: "",
      data: null,
      avatarBust: 0,
      pushedHash: false,
      statusMsg: "",
      statusKind: "",
    };
  }

  let _state = freshState(0);
  let _listenersBound = false;

  function docOf() {
    if (_cfg.doc) return _cfg.doc;
    const w = winOf();
    return (w && w.document) || (typeof document !== "undefined" ? document : null);
  }

  function winOf() {
    if (_cfg.win) return _cfg.win;
    return (typeof window !== "undefined" ? window : root) || null;
  }

  // -----------------------------------------------------------------------
  // Tiny DOM builders (textContent only — no innerHTML anywhere)
  // -----------------------------------------------------------------------

  function el(tag, className, text) {
    const doc = docOf();
    const node = doc.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null && text !== "") node.textContent = String(text);
    return node;
  }

  function button(className, text, onClick) {
    const node = el("button", className, text);
    node.type = "button";
    if (typeof onClick === "function") node.addEventListener("click", onClick);
    return node;
  }

  function statRow(label, value, sub) {
    const row = el("div", "wpap-stat");
    row.appendChild(el("span", "wpap-stat-label", label));
    const val = el("span", "wpap-stat-value", value);
    row.appendChild(val);
    if (sub) row.appendChild(el("span", "wpap-stat-sub", sub));
    return row;
  }

  function pill(text, extraClass) {
    return el("span", "wpap-pill" + (extraClass ? " " + extraClass : ""), text);
  }

  function initialLetter(name) {
    const cleaned = String(name || "").replace(/^[^A-Za-z0-9]+/, "");
    const ch = (cleaned || String(name || "")).charAt(0).toUpperCase();
    return ch || "?";
  }

  // -----------------------------------------------------------------------
  // Formatting (null-safe; "—" for the graceful no-data state)
  // -----------------------------------------------------------------------

  function isNil(v) {
    return v === null || v === undefined || v === "" || (typeof v === "number" && !isFinite(v));
  }

  function fmtPct(v) {
    return isNil(v) ? "—" : String(Math.round(Number(v) * 10) / 10) + "%";
  }

  function fmtMoney(v) {
    if (isNil(v)) return "—";
    return "$" + String(Math.round(Number(v) * 10000) / 10000);
  }

  function fmtDur(v) {
    if (isNil(v)) return "—";
    const s = Number(v);
    if (s >= 60) {
      const m = Math.floor(s / 60);
      return m + "m " + Math.round(s % 60) + "s";
    }
    return String(Math.round(s * 10) / 10) + "s";
  }

  function fmtTokS(v) {
    return isNil(v) ? "—" : String(Math.round(Number(v) * 10) / 10) + " tok/s";
  }

  function fmtTokens(v) {
    if (isNil(v)) return "—";
    const n = Number(v);
    if (n >= 1000) return String(Math.round(n / 100) / 10) + "k";
    return String(n);
  }

  function fmtCount(v) {
    return isNil(v) ? "—" : String(v);
  }

  function runStatusClass(status) {
    const s = String(status || "").toLowerCase();
    if (["done", "completed", "success", "succeeded"].indexOf(s) !== -1) return "is-done";
    if (["failed", "error", "errored", "crashed", "timeout", "timed_out"].indexOf(s) !== -1) return "is-bad";
    if (["stopped", "killed", "cancelled", "canceled", "aborted", "interrupted"].indexOf(s) !== -1) return "is-bad";
    if (["blocked", "needs_input", "waiting_approval"].indexOf(s) !== -1) return "is-warn";
    if (["partial"].indexOf(s) !== -1) return "is-warn";
    if (["running", "started", "pending"].indexOf(s) !== -1) return "is-run";
    return "";
  }

  // -----------------------------------------------------------------------
  // Hash routing
  // -----------------------------------------------------------------------

  function hashToHandle(hash) {
    const h = String(hash || "");
    if (h.indexOf(HASH_PREFIX) !== 0) return "";
    const raw = h.slice(HASH_PREFIX.length).trim();
    if (!raw) return "";
    try {
      return decodeURIComponent(raw);
    } catch (_) {
      return raw;
    }
  }

  function currentHash() {
    const w = winOf();
    return (w && w.location && w.location.hash) || "";
  }

  function agentHashFor(handle) {
    return HASH_PREFIX + encodeURIComponent(String(handle || ""));
  }

  function setHash(handle) {
    const w = winOf();
    if (!w || !w.location) return false;
    try {
      w.location.hash = agentHashFor(handle);
      return true;
    } catch (_) {
      return false;
    }
  }

  function clearHash() {
    const w = winOf();
    if (!w || !w.location) return;
    if (!w.history || typeof w.history.replaceState !== "function") return;
    const base = (w.location.pathname || "/") + (w.location.search || "");
    try {
      w.history.replaceState(null, "", base);
    } catch (_) {
      /* replaceState can throw on opaque origins; the overlay is gone anyway */
    }
  }

  // -----------------------------------------------------------------------
  // Sibling module resolution (picker + self-PFP; both optional)
  // -----------------------------------------------------------------------

  function pickerApi() {
    const w = winOf();
    if (!w) return null;
    return w.WolfeDenEmojiPfpPicker || w.WolfeDenEmojiPfp || null;
  }

  function selfPfpApi() {
    const w = winOf();
    return (w && w.WolfeDenAlphaSelfPfp) || null;
  }

  // -----------------------------------------------------------------------
  // Profile fetch
  // -----------------------------------------------------------------------

  function fetchProfile(handle, opts) {
    const params = [];
    if (opts && opts.threadId) params.push("thread_id=" + encodeURIComponent(String(opts.threadId)));
    if (opts && opts.name) params.push("name=" + encodeURIComponent(String(opts.name)));
    const qs = params.length ? "?" + params.join("&") : "";
    const url = "/api/agents/" + encodeURIComponent(String(handle || "")) + "/profile" + qs;
    let f = _cfg.fetchImpl;
    if (typeof f !== "function") {
      const w = winOf();
      f = (w && typeof w.fetch === "function") ? function (u, init) { return w.fetch(u, init); } : null;
    }
    if (!f) return Promise.reject(new Error("fetch unavailable"));
    return Promise.resolve(f(url, { method: "GET", headers: { Accept: "application/json" } })).then(function (resp) {
      const status = resp && (resp.status !== undefined ? resp.status : (resp.ok ? 200 : 0));
      const ok = status >= 200 && status < 300;
      return Promise.resolve(resp && typeof resp.json === "function" ? resp.json() : {})
        .catch(function () { return {}; })
        .then(function (data) {
          if (!ok) {
            const err = new Error((data && data.error) || ("HTTP " + status));
            err.status = status;
            err.body = data;
            throw err;
          }
          return data || {};
        });
    });
  }

  function load(handle, opts) {
    const seq = _state.seq;
    _state.loading = true;
    _state.error = "";
    _state.statusMsg = "";
    _state.statusKind = "";
    renderBody();
    fetchProfile(handle, opts).then(function (data) {
      if (seq !== _state.seq || !_state.open) return;
      _state.data = data;
      _state.loading = false;
      renderBody();
    }).catch(function (err) {
      if (seq !== _state.seq || !_state.open) return;
      _state.loading = false;
      _state.error = (err && err.message) || "Could not load this profile";
      renderBody();
    });
  }

  // -----------------------------------------------------------------------
  // Rendering
  // -----------------------------------------------------------------------

  function setStatus(msg, kind) {
    _state.statusMsg = String(msg || "");
    _state.statusKind = kind ? "is-bad" : "is-ok";
    const host = _state.root && _state.root.querySelector(".wpap-action-msg");
    if (!host) return;
    host.textContent = _state.statusMsg;
    host.className = "wpap-action-msg" + (_state.statusMsg ? " " + _state.statusKind : "");
  }

  function buildTopbar(handle) {
    const bar = el("div", "wpap-topbar");
    const back = button("wpap-btn wpap-back-btn", "← Back to chat", function () { close(); });
    back.setAttribute("data-wpap", "back");
    bar.appendChild(back);
    bar.appendChild(el("span", "wpap-topbar-title", "Agent profile"));
    const x = button("wpap-btn wpap-close-btn", "✕ Close", function () { close(); });
    x.setAttribute("data-wpap", "close");
    bar.appendChild(x);
    return bar;
  }

  function buildHero(identity) {
    const section = el("section", "wpap-hero");
    const slot = el("div", "wpap-hero-pfp");
    slot.setAttribute("data-wpap", "hero-pfp");
    section.appendChild(slot);

    const main = el("div", "wpap-hero-main");
    const name = String(identity.name || identity.handle || "Agent");
    main.appendChild(el("h2", "wpap-name", name));
    if (identity.handle) main.appendChild(el("div", "wpap-handle", "@" + identity.handle));
    main.appendChild(buildPills(identity));
    const bio = String(identity.bio || identity.persona_prompt || "").trim();
    if (bio) main.appendChild(el("p", "wpap-bio", bio));
    main.appendChild(buildHeroActions(identity));
    main.appendChild(el("div", "wpap-action-msg", ""));
    section.appendChild(main);
    return section;
  }

  function buildPills(identity) {
    const row = el("div", "wpap-pills");
    const roleText = identity.role ? String(identity.role) + (identity.tier ? " · " + identity.tier : "") : "";
    if (roleText) row.appendChild(pill(roleText, "wpap-pill-role"));
    if (identity.pronouns) row.appendChild(pill(identity.pronouns));
    if (identity.model) row.appendChild(pill(identity.model, "wpap-pill-model"));
    if (identity.pack) row.appendChild(pill("Pack · " + identity.pack));
    if (identity.project_name) row.appendChild(pill("Project · " + identity.project_name));
    if (!row.childNodes.length) row.remove();
    return row;
  }

  function buildHeroActions(identity) {
    const row = el("div", "wpap-hero-actions");
    const isHuman = String(identity.handle || _state.handle || "") === HUMAN_HANDLE;
    const emojiBtn = button("wpap-btn wpap-emoji-btn", "Change Emoji Avatar", onEmojiClick);
    emojiBtn.setAttribute("data-wpap", "emoji");
    row.appendChild(emojiBtn);

    const aspfp = selfPfpApi();
    if (aspfp) {
      if (!isHuman && typeof aspfp.regenerateAlpha === "function") {
        const regen = button("wpap-btn wpap-regen-btn", "Regenerate Portrait", function () {
          onRegenerateAlpha(String(identity.handle || _state.handle || ""));
        });
        regen.setAttribute("data-wpap", "regen");
        row.appendChild(regen);
      }
      if (isHuman) {
        if (typeof aspfp.uploadUserAvatar === "function") {
          const file = el("input", "wpap-file-input");
          file.type = "file";
          file.accept = "image/*";
          file.addEventListener("change", function () {
            if (file.files && file.files[0]) onUploadUser(file.files[0]);
            file.value = "";
          });
          const up = button("wpap-btn wpap-upload-btn", "Upload Photo", function () {
            if (typeof file.click === "function") file.click();
          });
          up.setAttribute("data-wpap", "upload");
          row.appendChild(up);
          row.appendChild(file);
        }
        if (typeof aspfp.generateUserAvatar === "function") {
          const prompt = el("input", "wpap-prompt-input");
          prompt.type = "text";
          prompt.placeholder = "Optional portrait prompt";
          prompt.setAttribute("data-wpap", "prompt");
          const regenUser = button("wpap-btn wpap-regen-user-btn", "Regenerate", function () {
            onRegenerateUser(prompt.value || "");
          });
          regenUser.setAttribute("data-wpap", "regen-user");
          row.appendChild(prompt);
          row.appendChild(regenUser);
        }
      }
    }
    return row;
  }

  function buildCards(telemetry) {
    const wrap = el("section", "wpap-cards");
    const eff = telemetry && telemetry.efficacy ? telemetry.efficacy : {};
    const efi = telemetry && telemetry.efficiency ? telemetry.efficiency : {};
    const spd = telemetry && telemetry.speed ? telemetry.speed : {};

    const effCard = el("div", "wpap-card");
    effCard.appendChild(el("h3", "wpap-card-title", "Efficacy"));
    effCard.appendChild(statRow("Completion", fmtPct(eff.completion_rate_pct),
      fmtCount(eff.completed_runs) + " of " + fmtCount(eff.total_runs) + " runs"));
    effCard.appendChild(statRow("Review approvals", fmtPct(eff.review_approval_rate_pct),
      fmtCount(eff.review_approvals) + " of " + fmtCount(eff.review_total) + " reviews"));
    effCard.appendChild(statRow("Blocked", fmtPct(eff.blocked_rate_pct),
      fmtCount(eff.blocked_runs) + " runs"));
    wrap.appendChild(effCard);

    const efiCard = el("div", "wpap-card");
    efiCard.appendChild(el("h3", "wpap-card-title", "Efficiency"));
    efiCard.appendChild(statRow("Avg cost / run", fmtMoney(efi.avg_cost_usd),
      "Total " + fmtMoney(efi.total_cost_usd)));
    efiCard.appendChild(statRow("Local runs", fmtPct(efi.local_ratio_pct),
      fmtCount(efi.local_runs) + " local · " + fmtCount(efi.cloud_runs) + " cloud"));
    efiCard.appendChild(statRow("Tokens / run", fmtTokens(efi.avg_tokens_per_run),
      "Cache hit " + fmtPct(efi.cache_hit_rate_pct)));
    wrap.appendChild(efiCard);

    const spdCard = el("div", "wpap-card");
    spdCard.appendChild(el("h3", "wpap-card-title", "Speed"));
    spdCard.appendChild(statRow("Median duration", fmtDur(spd.median_duration_s)));
    spdCard.appendChild(statRow("Avg duration", fmtDur(spd.avg_duration_s)));
    spdCard.appendChild(statRow("Throughput", fmtTokS(spd.avg_tok_s)));
    wrap.appendChild(spdCard);
    return wrap;
  }

  function buildActivity(runs) {
    const section = el("section", "wpap-activity");
    section.appendChild(el("h3", "wpap-activity-title", "Recent Activity"));
    const list = Array.isArray(runs) ? runs : [];
    if (!list.length) {
      section.appendChild(el("div", "wpap-empty", "No runs recorded yet."));
      return section;
    }
    const ul = el("div", "wpap-runs");
    for (let i = 0; i < list.length; i += 1) {
      const run = list[i] || {};
      const row = el("div", "wpap-run-row");
      row.appendChild(el("span", "wpap-run-dot " + runStatusClass(run.status), run.status || "?"));
      const main = el("div", "wpap-run-main");
      main.appendChild(el("span", "wpap-run-label", run.label || run.run_id || "Run"));
      const bits = [];
      if (run.model) bits.push(String(run.model));
      if (!isNil(run.duration_s)) bits.push(fmtDur(run.duration_s));
      if (!isNil(run.cost_usd)) bits.push(fmtMoney(run.cost_usd));
      if (run.started_at) bits.push(String(run.started_at));
      if (bits.length) main.appendChild(el("span", "wpap-run-meta", bits.join(" · ")));
      row.appendChild(main);
      if (run.bead_id) row.appendChild(el("span", "wpap-run-bead", run.bead_id));
      ul.appendChild(row);
    }
    section.appendChild(ul);
    return section;
  }

  function renderBody() {
    const rootEl = _state.root;
    if (!rootEl) return;
    const body = rootEl.querySelector(".wpap-body");
    if (!body) return;
    while (body.firstChild) body.removeChild(body.firstChild);
    if (_state.loading) {
      body.appendChild(el("div", "wpap-loading", "Loading profile…"));
      return;
    }
    if (_state.error) {
      const errBox = el("div", "wpap-error");
      errBox.appendChild(el("div", "wpap-error-text", _state.error));
      errBox.appendChild(button("wpap-btn wpap-retry-btn", "Retry", function () {
        load(_state.handle, _state.opts);
      }));
      body.appendChild(errBox);
      return;
    }
    const data = _state.data || {};
    body.appendChild(buildHero(data.identity || {}));
    body.appendChild(buildCards(data.telemetry || {}));
    body.appendChild(buildActivity(data.recent_runs || []));
    updateHeroPfp();
  }

  function updateHeroPfp() {
    const rootEl = _state.root;
    if (!rootEl) return;
    const slot = rootEl.querySelector('[data-wpap="hero-pfp"]');
    if (!slot) return;
    while (slot.firstChild) slot.removeChild(slot.firstChild);
    const identity = (_state.data && _state.data.identity) || {};
    const handle = _state.handle;
    const isUser = handle === HUMAN_HANDLE;
    const api = pickerApi();
    let emoji = "";
    if (api && typeof api.resolveEmojiPfp === "function") {
      try {
        emoji = api.resolveEmojiPfp({
          kind: isUser ? "user" : "",
          handle: isUser ? "" : handle,
          threadId: identity.thread_id || (_state.opts && _state.opts.threadId) || "",
          name: identity.name || handle,
        }) || "";
      } catch (_) {
        emoji = "";
      }
    }
    if (!emoji) emoji = String(identity.emoji || "").trim();
    const displayName = String(identity.name || handle || "Agent");
    if (identity.has_avatar && identity.avatar_url) {
      const img = docOf().createElement("img");
      img.className = "wpap-hero-img";
      img.alt = "";
      img.setAttribute("decoding", "async");
      const bust = _state.avatarBust;
      img.src = bust
        ? identity.avatar_url + (identity.avatar_url.indexOf("?") >= 0 ? "&" : "?") + "v=" + bust
        : identity.avatar_url;
      img.addEventListener("error", function () {
        if (img.parentNode) img.parentNode.removeChild(img);
        slot.appendChild(buildFallbackNode(emoji, displayName));
      });
      slot.appendChild(img);
      return;
    }
    slot.appendChild(buildFallbackNode(emoji, displayName));
  }

  function buildFallbackNode(emoji, name) {
    const isEmoji = Boolean(emoji);
    return el("span", "wpap-hero-fallback" + (isEmoji ? " is-emoji" : " is-initial"),
      isEmoji ? emoji : initialLetter(name));
  }

  // -----------------------------------------------------------------------
  // Emoji picker + portrait actions
  // -----------------------------------------------------------------------

  function onEmojiClick() {
    const api = pickerApi();
    const rootEl = _state.root;
    if (!api || typeof api.openPicker !== "function" || !rootEl) return;
    const anchor = rootEl.querySelector('[data-wpap="emoji"]');
    const identity = (_state.data && _state.data.identity) || {};
    const isUser = _state.handle === HUMAN_HANDLE;
    const threadId = identity.thread_id || (_state.opts && _state.opts.threadId) || "";
    const current = (typeof api.resolveEmojiPfp === "function")
      ? (api.resolveEmojiPfp({
          kind: isUser ? "user" : "",
          handle: isUser ? "" : _state.handle,
          threadId: threadId,
          name: identity.name || _state.handle,
        }) || String(identity.emoji || "").trim())
      : "";
    api.openPicker(anchor || rootEl, {
      title: "Emoji PFP · " + String(identity.name || _state.handle),
      current: current,
      allowAuto: !isUser,
      allowClear: true,
      onSelect: function (val) {
        const resolved = (typeof api.isAutoPick === "function" && api.isAutoPick(val))
          ? (typeof api.pickRandomAnimalEmoji === "function" ? api.pickRandomAnimalEmoji(isUser ? "user" : _state.handle) : val)
          : val;
        const target = isUser
          ? { type: "user", key: "user", handle: "", threadId: "" }
          : { type: "handle", key: "handle:" + _state.handle, handle: _state.handle, threadId: threadId };
        if (typeof api.setEmojiPfp === "function") {
          Promise.resolve(api.setEmojiPfp(target, resolved)).then(function () {
            updateHeroPfp();
          }).catch(function () {
            updateHeroPfp();
          });
        } else {
          updateHeroPfp();
        }
      },
    });
  }

  function afterAvatarChange() {
    if (_state.data && _state.data.identity) _state.data.identity.has_avatar = true;
    _state.avatarBust = Date.now();
    updateHeroPfp();
  }

  function onRegenerateAlpha(handle) {
    const api = selfPfpApi();
    if (!api || typeof api.regenerateAlpha !== "function" || !handle) return;
    setStatus("Regenerating portrait…");
    Promise.resolve(api.regenerateAlpha(handle, {})).then(function (res) {
      if (res && res.ok) {
        setStatus("Portrait updated.");
        afterAvatarChange();
      } else {
        setStatus((res && res.error) || "Portrait regeneration failed", true);
      }
    }).catch(function (err) {
      setStatus((err && err.message) || "Portrait regeneration failed", true);
    });
  }

  function onRegenerateUser(promptText) {
    const api = selfPfpApi();
    if (!api || typeof api.generateUserAvatar !== "function") return;
    setStatus("Generating portrait…");
    Promise.resolve(api.generateUserAvatar(promptText || "", {})).then(function (res) {
      if (res && res.ok) {
        setStatus("Portrait updated.");
        afterAvatarChange();
      } else {
        setStatus((res && res.error) || "Portrait generation failed", true);
      }
    }).catch(function (err) {
      setStatus((err && err.message) || "Portrait generation failed", true);
    });
  }

  function onUploadUser(file) {
    const api = selfPfpApi();
    const w = winOf();
    if (!api || typeof api.uploadUserAvatar !== "function" || !file) return;
    if (!w || typeof w.FileReader !== "function") {
      setStatus("Upload is unavailable in this browser", true);
      return;
    }
    setStatus("Uploading photo…");
    const reader = new w.FileReader();
    reader.onload = function () {
      Promise.resolve(api.uploadUserAvatar(String(reader.result || ""))).then(function (res) {
        if (res && res.ok) {
          setStatus("Profile picture updated.");
          afterAvatarChange();
        } else {
          setStatus((res && res.error) || "Upload failed", true);
        }
      }).catch(function (err) {
        setStatus((err && err.message) || "Upload failed", true);
      });
    };
    reader.onerror = function () {
      setStatus("Could not read the selected file", true);
    };
    reader.readAsDataURL(file);
  }

  // -----------------------------------------------------------------------
  // Open / close
  // -----------------------------------------------------------------------

  function lockBody() {
    const doc = docOf();
    if (doc && doc.body && typeof doc.body.classList !== "undefined") {
      doc.body.classList.add(BODY_LOCK_CLASS);
    }
  }

  function unlockBody() {
    const doc = docOf();
    if (doc && doc.body && typeof doc.body.classList !== "undefined") {
      doc.body.classList.remove(BODY_LOCK_CLASS);
    }
  }

  function unmountRoot() {
    const rootEl = _state.root;
    if (rootEl && rootEl.parentNode) rootEl.parentNode.removeChild(rootEl);
    _state.root = null;
  }

  function mountRoot() {
    const doc = docOf();
    if (!doc || !doc.body) return false;
    unmountRoot();
    const rootEl = doc.createElement("div");
    rootEl.className = ROOT_CLASS;
    rootEl.id = ROOT_ID;
    rootEl.setAttribute("role", "dialog");
    rootEl.setAttribute("aria-modal", "true");
    rootEl.setAttribute("aria-label", "Agent profile");
    const sheet = el("div", "wpap-sheet");
    sheet.appendChild(buildTopbar(_state.handle));
    sheet.appendChild(el("div", "wpap-body"));
    rootEl.appendChild(sheet);
    doc.body.appendChild(rootEl);
    _state.root = rootEl;
    lockBody();
    return true;
  }

  function normalizeHandleKey(raw) {
    return String(raw === undefined || raw === null ? "" : raw).trim().toLowerCase().replace(/^@+/, "");
  }

  function open(handle, opts) {
    const o = (opts && typeof opts === "object") ? opts : {};
    const slug = normalizeHandleKey(handle);
    const doc = docOf();
    if (!doc || !slug) return false;
    const seq = _state.seq + 1;
    _state = freshState(seq);
    _state.open = true;
    _state.handle = slug;
    _state.opts = o;
    if (!o.skipHash && currentHash() !== agentHashFor(slug)) {
      _state.pushedHash = setHash(slug);
    }
    if (!mountRoot()) {
      _state = freshState(seq);
      return false;
    }
    load(slug, o);
    return true;
  }

  function close(opts) {
    const o = (opts && typeof opts === "object") ? opts : {};
    const wasOpen = _state.open;
    const pushed = _state.pushedHash;
    unmountRoot();
    unlockBody();
    _state = freshState(_state.seq + 1);
    if (!wasOpen) return false;
    if (!o.skipHash && hashToHandle(currentHash())) {
      const w = winOf();
      if (pushed && w && w.history && typeof w.history.back === "function") {
        // Pop the entry this open() pushed; the resulting hashchange finds the
        // overlay already closed and does nothing.
        w.history.back();
      } else {
        clearHash();
      }
    }
    return true;
  }

  function isOpen() {
    return Boolean(_state.open);
  }

  function current() {
    return { open: _state.open, handle: _state.handle, data: _state.data };
  }

  function refresh() {
    if (!_state.open || !_state.handle) return false;
    load(_state.handle, _state.opts);
    return true;
  }

  // -----------------------------------------------------------------------
  // Global listeners + auto-start
  // -----------------------------------------------------------------------

  function onHashChange() {
    const h = hashToHandle(currentHash());
    if (h) {
      if (!_state.open || h !== _state.handle) open(h, { skipHash: true, fromHash: true });
      return;
    }
    if (_state.open) close({ skipHash: true });
  }

  function onKeyDown(ev) {
    if (!_state.open) return;
    const key = ev && (ev.key || ev.keyCode);
    if (key === "Escape" || key === "Esc" || key === 27) {
      if (typeof ev.preventDefault === "function") ev.preventDefault();
      close();
    }
  }

  function bindGlobalListeners() {
    if (_listenersBound) return;
    const w = winOf();
    if (!w || typeof w.addEventListener !== "function") return;
    _listenersBound = true;
    w.addEventListener("hashchange", onHashChange);
    w.addEventListener("keydown", onKeyDown);
  }

  function autoStart() {
    bindGlobalListeners();
    const h = hashToHandle(currentHash());
    if (h) open(h, { skipHash: true, fromHash: true });
  }

  function init(opts) {
    if (opts && typeof opts === "object") {
      if (opts.doc) _cfg.doc = opts.doc;
      if (opts.win) _cfg.win = opts.win;
      if (typeof opts.fetchImpl === "function") _cfg.fetchImpl = opts.fetchImpl;
      if (opts.autoStart === false) _cfg.autoStart = false;
    }
    bindGlobalListeners();
    const doc = docOf();
    if (doc && doc.readyState === "loading" && typeof doc.addEventListener === "function") {
      doc.addEventListener("DOMContentLoaded", function () {
        if (_cfg.autoStart) autoStart();
      });
    } else if (_cfg.autoStart && doc) {
      autoStart();
    }
  }

  function reset() {
    close({ skipHash: true });
    _state = freshState(0);
    _listenersBound = false;
    _cfg.doc = null;
    _cfg.win = null;
    _cfg.fetchImpl = null;
    _cfg.autoStart = true;
  }

  // Browser bootstrap: auto-start from the initial ``#agent=<handle>`` hash and
  // listen for later hash changes. A no-op in Node (docOf() is null there), so
  // unit tests drive open()/close()/init() explicitly.
  try {
    if (docOf()) init({});
  } catch (_) {
    /* a malformed host document must not break module export */
  }

  return {
    HASH_PREFIX: HASH_PREFIX,
    ROOT_ID: ROOT_ID,
    HUMAN_HANDLE: HUMAN_HANDLE,
    open: open,
    close: close,
    isOpen: isOpen,
    current: current,
    refresh: refresh,
    hashToHandle: hashToHandle,
    init: init,
    reset: reset,
  };
});