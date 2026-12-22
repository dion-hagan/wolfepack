/* Pack domain-Alpha roster (wp-bl9.3) — the registered seats of one Pack.
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfePackAlphaRoster`` so the host adapter can mount the roster
 * inside a Pack settings surface:
 *
 *   var handle = window.WolfePackAlphaRoster.mount(container, {
 *     project, pack, sessions,
 *     canEdit,          // strictly true enables editing; anything else fails closed
 *     onSave,           // (body) => PATCH-response Promise | throws | returns error
 *     onOpenThread,     // (threadId) => void
 *   });
 *   handle.destroy();
 *
 * Contract (wp-bl9.3):
 *   - The roster lists the Pack's registered ``domain_alphas`` seats,
 *     default-first: @handle, domain, Default badge, label-affinity chips,
 *     bound-thread status + Open, and the read-only model stack.
 *   - ``onSave(body)`` receives the atomic body
 *       {domain_alphas: [{handle, domain, label_affinity, thread_id, role}],
 *        default_alpha}
 *     and resolves the authoritative PATCH response
 *       {ok, pack, project, projects, thread_projects}
 *     or throws / returns an error. The module re-renders ONLY from the
 *     returned ``pack``; the host owns the request, auth and the
 *     project/projects/thread_projects refresh. The nested
 *     ``model_stack_id`` is read-only on roster edits and is never written.
 *   - On any save error the draft is preserved and the error is focused.
 *   - Removing the default seat while others remain first requires picking
 *     a replacement default.
 *   - ``canEdit`` must be exactly ``true`` (plus a callable ``onSave``) for
 *     the edit surface to appear; every other value fails closed to the
 *     read-only roster. Seat ``role`` is registration metadata and never
 *     grants authority: default resolution ignores it entirely.
 *   - All dynamic text goes through textContent — never HTML injection.
 *
 * CSS: styled by packages/wolfeden/css/pack-alpha-roster.css (served by
 * routes_static.serve_css and linked by the host page). The module injects
 * nothing itself. tests/test_pack_alpha_roster_ui.py guards the contract.
 */
(function (global) {
  "use strict";

  // Mirrors packages/wolfeden/projects.py (wp-bl9.3). Keeping the two in
  // step matters: the UI validates exactly what the strict write path accepts.
  var VALID_ROLES = ["alpha", "beta", "pup", "reviewer", "lead"];
  var MAX_SEATS = 16;                                   // MAX_DOMAIN_ALPHAS_PER_PACK
  var HANDLE_RE = /^[a-z0-9][a-z0-9_-]{0,23}$/;         // _HANDLE_RE
  var STACK_ID_RE = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/; // _STACK_ID_RE
  var DEFAULT_STACK_ID = "claude";                      // DEFAULT_MODEL_STACK_ID
  var MAX_LABELS = 32;
  var MAX_LABEL_LEN = 64;
  var MAX_DOMAIN_LEN = 64;
  var MAX_THREAD_LEN = 240;

  function normStr(v) { return v == null ? "" : String(v); }

  // projects.py _normalize_handle: strip a leading "@", trim, lowercase.
  // The UI validator is strict (the server write path is strict too); this
  // core extraction is shared by display and body building.
  function handleCore(val) {
    var text = normStr(val).trim();
    if (text.charAt(0) === "@") text = text.slice(1).trim();
    return text.toLowerCase();
  }

  function isValidHandle(val) { return HANDLE_RE.test(handleCore(val)); }

  // projects.py _normalize_domain: slug-like lowercase [a-z0-9_-]; blank
  // stays blank (a legacy-derived seat carries no domain).
  function normalizeDomain(val) {
    if (val == null || typeof val !== "string") return "";
    var text = val.trim().toLowerCase().replace(/[^a-z0-9]+/g, "-");
    text = text.replace(/-{2,}/g, "-");
    text = text.replace(/^-+/, "").replace(/-+$/, "");
    text = text.slice(0, MAX_DOMAIN_LEN);
    return text.replace(/^-+/, "").replace(/-+$/, "");
  }

  // projects.py _normalize_domain_alpha_role: unknown tokens coerce to
  // "alpha" on permissive reads. Role is metadata only — it never grants
  // authority and never influences default resolution.
  function normalizeRole(val) {
    var token = normStr(val).trim().toLowerCase();
    if (!token) return "alpha";
    return VALID_ROLES.indexOf(token) >= 0 ? token : "alpha";
  }

  // projects.py _normalize_label_affinity: list or comma string -> unique
  // lowercase tokens (max 32, each max 64 chars).
  function normalizeLabelList(val) {
    var items;
    if (val == null) items = [];
    else if (typeof val === "string") items = val.split(",");
    else if (Array.isArray(val)) items = val;
    else items = [];
    var tokens = [];
    for (var i = 0; i < items.length; i++) {
      var token = normStr(items[i]).trim().toLowerCase();
      if (!token || tokens.indexOf(token) >= 0) continue;
      tokens.push(token.slice(0, MAX_LABEL_LEN));
      if (tokens.length >= MAX_LABELS) break;
    }
    return tokens;
  }

  // projects.py: a seat thread binding is _clean_str(val, 240) or None.
  function normalizeThreadId(val) {
    var text = normStr(val).trim();
    if (!text) return null;
    return text.slice(0, MAX_THREAD_LEN);
  }

  // projects.py _normalize_model_stack_id (read/display path only — the
  // roster never writes a stack).
  function normalizeStackId(val) {
    var text = normStr(val).trim();
    if (!text) return DEFAULT_STACK_ID;
    return STACK_ID_RE.test(text) ? text : DEFAULT_STACK_ID;
  }

  // CEO clarification (projects.py _normalize_domain_alpha_seat): canonical
  // ``label_affinity`` wins when non-null (including []); ``labels`` stays
  // the legacy alias and is only read when label_affinity is absent.
  function seatLabels(seat) {
    if (!seat || typeof seat !== "object") return [];
    if (seat.label_affinity != null) return normalizeLabelList(seat.label_affinity);
    if (seat.labels != null) return normalizeLabelList(seat.labels);
    return [];
  }
  // The registered seats of a Pack, in registration order. Permissive read
  // semantics mirror _normalize_domain_alpha_list: non-dict and handleless
  // entries, duplicate handles and duplicate thread ids are skipped, and
  // the 16-seat cap truncates like the backend.
  function readSeats(pack) {
    var out = [];
    if (!pack || typeof pack !== "object") return out;
    var raw = pack.domain_alphas;
    if (!Array.isArray(raw)) return out;
    var fallbackStack = pack.model_stack_id;
    var seenHandles = {};
    var seenThreads = {};
    for (var i = 0; i < raw.length; i++) {
      if (out.length >= MAX_SEATS) break;
      var seat = raw[i];
      if (!seat || typeof seat !== "object") continue;
      var handle = handleCore(seat.handle);
      if (!handle || seenHandles[handle]) continue;
      var tid = normalizeThreadId(seat.thread_id);
      if (tid && seenThreads[tid]) continue;
      seenHandles[handle] = true;
      if (tid) seenThreads[tid] = true;
      out.push({
        handle: handle,
        domain: normalizeDomain(seat.domain),
        label_affinity: seatLabels(seat),
        thread_id: tid,
        model_stack_id: normalizeStackId(seat.model_stack_id || fallbackStack),
        role: normalizeRole(seat.role),
      });
    }
    return out;
  }

  // projects.py _resolve_pack_default_seat_handle: declared default when it
  // names a registered seat, then the legacy lead mirror, then the first
  // seat in registration order. "" when there are no seats (the caller
  // keeps the legacy lead fields). Role never participates.
  function resolveDefaultHandle(declaredDefault, leadHandle, seats) {
    if (!seats || !seats.length) return "";
    var declared = handleCore(declaredDefault);
    if (declared) {
      for (var i = 0; i < seats.length; i++) {
        if (seats[i].handle === declared) return declared;
      }
    }
    var lead = handleCore(leadHandle);
    if (lead) {
      for (var j = 0; j < seats.length; j++) {
        if (seats[j].handle === lead) return lead;
      }
    }
    return handleCore(seats[0].handle);
  }

  // projects.py list_pack_domain_alphas legacy branch: a seatless Pack
  // derives exactly one effective seat from its lead fields, so a
  // single-Alpha Pack works without migration.
  function legacyFallbackSeat(pack) {
    if (!pack || typeof pack !== "object") return null;
    var handle = handleCore(pack.lead_alpha_handle);
    var threadId = normalizeThreadId(pack.lead_thread_id);
    if (!handle && !threadId) return null;
    return {
      handle: handle,
      domain: "",
      label_affinity: [],
      thread_id: threadId,
      model_stack_id: normalizeStackId(pack.model_stack_id),
      role: "alpha",
      is_default: true,
      legacy: true,
    };
  }

  // The effective roster for display: registered seats default-first, or
  // the legacy lead seat when nothing is registered ([] when neither).
  function effectiveSeats(pack) {
    var seats = readSeats(pack);
    if (!seats.length) {
      var legacy = legacyFallbackSeat(pack);
      return legacy ? [legacy] : [];
    }
    var def = resolveDefaultHandle(
      pack.default_alpha, pack.lead_alpha_handle, seats
    );
    var primary = [];
    var rest = [];
    for (var i = 0; i < seats.length; i++) {
      var s = seats[i];
      var item = {
        handle: s.handle,
        domain: s.domain,
        label_affinity: s.label_affinity,
        thread_id: s.thread_id,
        model_stack_id: s.model_stack_id,
        role: s.role,
        is_default: s.handle === def,
        legacy: false,
      };
      if (item.is_default) primary.push(item);
      else rest.push(item);
    }
    return primary.concat(rest);
  }

  // The atomic save body (wp-bl9.3): registered seats + the default handle.
  // Exactly the five writable seat keys — the nested model_stack_id is
  // read-only on roster edits (_enforce_seat_stack_readonly) and is NEVER
  // written here. thread_id is null or a string; arrays are fresh copies so
  // the body can never alias the draft.
  function buildSaveBody(rows, defaultHandle) {
    var list = Array.isArray(rows) ? rows : [];
    var alphas = [];
    for (var i = 0; i < list.length; i++) {
      var r = list[i] || {};
      alphas.push({
        handle: handleCore(r.handle),
        domain: normalizeDomain(r.domain),
        label_affinity: normalizeLabelList(r.label_affinity).slice(),
        thread_id: normalizeThreadId(r.thread_id),
        role: normalizeRole(r.role),
      });
    }
    var chosen = "";
    if (alphas.length) {
      var want = handleCore(defaultHandle);
      var found = false;
      for (var j = 0; j < alphas.length; j++) {
        if (alphas[j].handle === want) { found = true; break; }
      }
      // Defense in depth: validateDraft gates the UI; an unresolved default
      // falls back deterministically like the backend resolver.
      chosen = found ? want : alphas[0].handle;
    }
    return { domain_alphas: alphas, default_alpha: chosen || null };
  }

  // Client-side mirror of the strict write path. Each error:
  // {field, rowIndex, message}; rowIndex indexes the draft rows.
  function validateDraft(rows, defaultHandle) {
    var errors = [];
    var list = Array.isArray(rows) ? rows : [];
    if (list.length > MAX_SEATS) {
      errors.push({
        field: "count", rowIndex: -1,
        message: "A Pack registers at most " + MAX_SEATS + " domain Alphas.",
      });
    }
    var seenHandles = {};
    var seenThreads = {};
    for (var i = 0; i < list.length; i++) {
      var r = list[i] || {};
      var raw = normStr(r.handle).trim();
      var handle = handleCore(r.handle);
      if (!raw) {
        errors.push({
          field: "handle", rowIndex: i,
          message: "Seat " + (i + 1) + ": a handle is required.",
        });
      } else if (!HANDLE_RE.test(handle)) {
        errors.push({
          field: "handle", rowIndex: i,
          message: "Seat " + (i + 1) + ": '" + raw + "' is not a valid handle — use lowercase letters, numbers, '-' or '_', max 24 chars, starting with a letter or number.",
        });
      } else if (seenHandles[handle]) {
        errors.push({
          field: "handle", rowIndex: i,
          message: "Duplicate handle '" + handle + "' — every seat needs a unique handle.",
        });
      } else {
        seenHandles[handle] = true;
      }
      if (normStr(r.domain).trim() && !normalizeDomain(r.domain))
        errors.push({ field: "domain", rowIndex: i, message: "Domain must contain a letter or number." });
      var tid = normalizeThreadId(r.thread_id);
      if (tid) {
        if (seenThreads[tid]) {
          errors.push({
            field: "thread", rowIndex: i,
            message: "Thread '" + tid + "' is already bound to another seat.",
          });
        } else {
          seenThreads[tid] = true;
        }
      }
    }
    if (list.length && (!handleCore(defaultHandle) || !seenHandles[handleCore(defaultHandle)])) {
      errors.push({
        field: "default", rowIndex: -1,
        message: "Choose which seat is the default.",
      });
    }
    return { errors: errors, ok: errors.length === 0 };
  }
  // --- thread scoping ------------------------------------------------------

  // Lenient session id: the app's session records carry ``id``; tolerate
  // ``thread_id`` too.
  function sessionThreadId(sess) {
    if (!sess || typeof sess !== "object") return "";
    return normStr(sess.id || sess.thread_id).trim();
  }

  // Scope the thread picker to the project + pack being edited: a session
  // qualifies when the project attributes its thread to this pack
  // (thread_packs / pack_id), or when the session is unattributed but says
  // it belongs to this project. A session attributed to another pack is
  // out. Without project/pack context the picker degrades to all sessions.
  function threadInScope(sess, project, pack) {
    var tid = sessionThreadId(sess);
    if (!tid) return false;
    if (!project || typeof project !== "object") return true;
    if (!pack || typeof pack !== "object") return true;
    var packId = normStr(pack.id).trim();
    var projId = normStr(project.id).trim();
    var tp = (project.thread_packs && typeof project.thread_packs === "object")
      ? project.thread_packs : {};
    var attributed = normStr(tp[tid]).trim() || normStr(sess.pack_id).trim();
    if (packId && attributed === packId) return true;
    if (attributed) return false; // another pack (or unknown) — out of scope
    return Boolean(projId && normStr(sess.project_id).trim() === projId);
  }

  function findSession(sessions, tid) {
    if (!tid) return null;
    var list = Array.isArray(sessions) ? sessions : [];
    for (var i = 0; i < list.length; i++) {
      if (sessionThreadId(list[i]) === tid) return list[i];
    }
    return null;
  }

  function sessionTitle(sess) {
    if (!sess || typeof sess !== "object") return "";
    return normStr(sess.title || sess.name || sessionThreadId(sess)).trim();
  }

  // Read-only thread line data: no binding, unknown thread (bound id not
  // in the sessions list), or the session's status.
  function threadDisplay(tid, sessions) {
    if (!tid) return { text: "no thread", cls: "" };
    var sess = findSession(sessions, tid);
    if (!sess) return { text: "unknown thread", cls: "unknown" };
    var st = normStr(sess.status || sess.state).trim().toLowerCase();
    return { text: st || "connected", cls: st };
  }

  // Status strings become CSS modifier classes; keep them token-safe.
  function sanitizeClass(val) {
    return normStr(val).toLowerCase().replace(/[^a-z0-9_-]/g, "");
  }

  function errText(e) {
    if (e && e.message) return String(e.message);
    if (typeof e === "string" && e) return e;
    if (e != null) {
      var s = String(e);
      if (s && s !== "null" && s !== "undefined") return s;
    }
    return "Save failed.";
  }

  // Classify what onSave resolved/rejected with. Success is the
  // authoritative PATCH response carrying ``pack``; an Error, an ``error``
  // field, ``ok: false``, a bare string or a packless response are
  // failures (the draft survives every one of them).
  function classifySaveResult(res) {
    if (res instanceof Error) return { ok: false, message: errText(res) };
    if (!res || typeof res !== "object") {
      return { ok: false, message: errText(res === "" ? null : res) };
    }
    if (res.error) return { ok: false, message: errText(res.error) };
    if (res.ok === false) {
      return { ok: false, message: errText(res.message || "Save rejected by the server.") };
    }
    if (res.pack && typeof res.pack === "object") return { ok: true, pack: res.pack };
    return { ok: false, message: "Save failed: the response carried no authoritative pack." };
  }

  // --- mount ----------------------------------------------------------------

  var idSeq = 0;

  function mount(container, opts) {
    opts = (opts && typeof opts === "object") ? opts : {};
    if (!container || typeof container.appendChild !== "function") {
      return { destroy: function () {} };
    }
    var uid = "wd-par-" + (++idSeq);
    var destroyed = false;
    var state = {
      pack: (opts.pack && typeof opts.pack === "object") ? opts.pack : null,
      project: (opts.project && typeof opts.project === "object") ? opts.project : null,
      sessions: Array.isArray(opts.sessions) ? opts.sessions : [],
      // Fail closed: editing needs canEdit === true AND a callable onSave.
      canEdit: opts.canEdit === true && typeof opts.onSave === "function",
      onSave: opts.onSave,
      onOpenThread: typeof opts.onOpenThread === "function" ? opts.onOpenThread : null,
      editing: false,
      rows: [],        // draft rows (registered seats only), insertion order
      defaultKey: "",  // draft row key chosen as default
      keySeq: 0,
      saving: false,
      root: null,
      editBtn: null,
      addBtn: null,
      saveBtn: null,
      errorEl: null,
      rowEls: {},
      radios: [],
      focusHint: null,
    };

    function doc() { return (typeof document !== "undefined") ? document : null; }

    function currentDefaultHandle() {
      for (var i = 0; i < state.rows.length; i++) {
        if (state.rows[i].key === state.defaultKey) return handleCore(state.rows[i].handle);
      }
      return "";
    }

    // Display order: the default row first, then registration order.
    function orderedRows() {
      var def = null;
      var rest = [];
      for (var i = 0; i < state.rows.length; i++) {
        if (state.rows[i].key === state.defaultKey) def = state.rows[i];
        else rest.push(state.rows[i]);
      }
      return def ? [def].concat(rest) : rest;
    }

    function clearContainer() {
      if (state.root && state.root.parentNode) {
        try { state.root.parentNode.removeChild(state.root); } catch (_) {}
      }
      state.root = null;
    }

    function scopedSessions() {
      var out = [];
      for (var i = 0; i < state.sessions.length; i++) {
        if (threadInScope(state.sessions[i], state.project, state.pack)) out.push(state.sessions[i]);
      }
      return out;
    }

    function makeEl(tag, classes, text) {
      var d = doc();
      var n = d.createElement(tag);
      if (classes) {
        var parts = String(classes).split(/\s+/);
        for (var i = 0; i < parts.length; i++) {
          if (parts[i]) n.classList.add(parts[i]);
        }
      }
      if (text != null) n.textContent = String(text);
      return n;
    }

    function appendOption(parent, value, label) {
      var opt = makeEl("option", null, label);
      opt.setAttribute("value", value);
      opt.value = value;
      parent.appendChild(opt);
      return opt;
    }
    // --- error display ------------------------------------------------------

    function showError(messages) {
      if (!state.errorEl) return;
      var list = Array.isArray(messages) ? messages : [messages];
      var parts = [];
      for (var i = 0; i < list.length; i++) parts.push(normStr(list[i]));
      state.errorEl.textContent = parts.join("\n");
      state.errorEl.hidden = false;
    }

    function clearError() {
      if (!state.errorEl) return;
      state.errorEl.textContent = "";
      state.errorEl.hidden = true;
    }

    function focusErrorRegion() {
      if (state.errorEl && typeof state.errorEl.focus === "function") {
        try { state.errorEl.focus(); } catch (_) {}
      }
    }

    // Focus the control the user must fix: the offending row field, the
    // default radio group, the Add button, or the error region itself.
    function focusValidationError(err) {
      var target = null;
      if (err && typeof err.rowIndex === "number" && err.rowIndex >= 0) {
        var row = state.rows[err.rowIndex];
        var els = row ? state.rowEls[row.key] : null;
        if (els) {
          if (err.field === "handle") target = els.handleInput;
          else if (err.field === "thread") target = els.threadSelect;
          else if (err.field === "domain") target = els.domainInput;
          else if (err.field === "labels") target = els.labelsInput;
          else if (err.field === "role") target = els.roleSelect;
        }
      }
      if (!target && err && err.field === "default") {
        var radios = state.radios || [];
        for (var i = 0; i < radios.length; i++) {
          if (!radios[i].checked) { target = radios[i]; break; }
        }
        if (!target && radios.length) target = radios[0];
      }
      if (!target && err && err.field === "count") target = state.addBtn;
      if (target && typeof target.focus === "function") {
        try { target.focus(); } catch (_) {}
        return;
      }
      focusErrorRegion();
    }

    function setBusy(busy) {
      if (state.saveBtn) {
        state.saveBtn.disabled = !!busy;
        state.saveBtn.textContent = busy ? "Saving…" : "Save";
      }
      if (state.addBtn) state.addBtn.disabled = !!busy;
      if (state.root) {
        if (busy) state.root.setAttribute("aria-busy", "true");
        else state.root.removeAttribute("aria-busy");
      }
    }

    // --- render -------------------------------------------------------------

    function packSubtitle() {
      if (!state.pack) return "";
      var name = normStr(state.pack.name).trim();
      var slug = normStr(state.pack.slug).trim();
      if (name && slug) return name + " · #" + slug;
      return name || (slug ? "#" + slug : "");
    }

    function render() {
      if (destroyed) return;
      var d = doc();
      if (!d || typeof d.createElement !== "function") return;
      clearContainer();
      state.rowEls = {};
      state.radios = [];
      state.editBtn = null;
      state.addBtn = null;
      state.saveBtn = null;
      state.errorEl = null;

      var root = makeEl("div", "wd-par" + (state.editing ? " wd-par-editing" : ""));
      root.setAttribute("data-wd-par", uid);
      if (state.saving) root.setAttribute("aria-busy", "true");

      var head = makeEl("div", "wd-par-head");
      var titleBox = makeEl("div", "wd-par-titlebox");
      titleBox.appendChild(makeEl("div", "wd-par-title", "Domain Alphas"));
      var sub = packSubtitle();
      if (sub) titleBox.appendChild(makeEl("div", "wd-par-sub", sub));
      head.appendChild(titleBox);
      if (state.canEdit && !state.editing) {
        var editBtn = makeEl("button", "wd-par-btn wd-par-edit-btn", "Edit roster");
        editBtn.setAttribute("type", "button");
        editBtn.addEventListener("click", function () { enterEdit(); });
        head.appendChild(editBtn);
        state.editBtn = editBtn;
      }
      root.appendChild(head);

      if (state.editing) renderEditBody(root);
      else renderReadOnlyBody(root);

      container.appendChild(root);
      state.root = root;
      applyFocusHint();
    }

    function renderReadOnlyBody(root) {
      var seats = effectiveSeats(state.pack);
      if (!seats.length) {
        root.appendChild(makeEl("div", "wd-par-empty", "No domain Alphas registered for this Pack."));
        return;
      }
      var list = makeEl("ul", "wd-par-list");
      for (var i = 0; i < seats.length; i++) {
        var seat = seats[i];
        var cls = "wd-par-row";
        if (seat.is_default) cls += " is-default";
        if (seat.legacy) cls += " is-legacy";
        var li = makeEl("li", cls);

        var idline = makeEl("div", "wd-par-idline");
        idline.appendChild(makeEl("span", "wd-par-handle", "@" + seat.handle));
        if (seat.is_default) {
          idline.appendChild(makeEl("span", "wd-par-badge wd-par-badge-default", "Default"));
        }
        idline.appendChild(makeEl("span", "wd-par-badge wd-par-badge-role", seat.role));
        if (seat.legacy) {
          idline.appendChild(makeEl("span", "wd-par-badge wd-par-badge-legacy", "legacy lead"));
        }
        li.appendChild(idline);

        var meta = makeEl("div", "wd-par-meta");
        if (seat.domain) meta.appendChild(makeEl("span", "wd-par-domain", "domain: " + seat.domain));
        if (seat.label_affinity && seat.label_affinity.length) {
          var chips = makeEl("span", "wd-par-chips");
          for (var c = 0; c < seat.label_affinity.length; c++) {
            chips.appendChild(makeEl("span", "wd-par-chip", seat.label_affinity[c]));
          }
          meta.appendChild(chips);
        }
        meta.appendChild(makeEl("span", "wd-par-stack", "stack: " + seat.model_stack_id + " · read-only"));
        li.appendChild(meta);
        li.appendChild(buildThreadLine(seat.thread_id));
        list.appendChild(li);
      }
      root.appendChild(list);
    }

    function buildThreadLine(tid) {
      var wrap = makeEl("div", "wd-par-thread");
      if (!tid) {
        wrap.appendChild(makeEl("span", "wd-par-nobind", "no thread"));
        return wrap;
      }
      var info = threadDisplay(tid, state.sessions);
      var dotCls = "wd-par-dot";
      if (info.cls) dotCls += " wd-par-dot-" + sanitizeClass(info.cls);
      wrap.appendChild(makeEl("span", dotCls));
      wrap.appendChild(makeEl("span", "wd-par-thread-status", info.text));
      if (state.onOpenThread) {
        var open = makeEl("button", "wd-par-btn wd-par-open", "Open");
        open.setAttribute("type", "button");
        open.setAttribute("aria-label", "Open bound thread " + tid);
        open.addEventListener("click", function () { state.onOpenThread(tid); });
        wrap.appendChild(open);
      }
      return wrap;
    }
    function renderEditBody(root) {
      var err = makeEl("div", "wd-par-error");
      err.setAttribute("role", "alert");
      err.setAttribute("aria-live", "assertive");
      err.setAttribute("tabindex", "-1");
      err.hidden = true;
      root.appendChild(err);
      state.errorEl = err;

      var legacyLead = legacyFallbackSeat(state.pack);
      if (!state.rows.length && legacyLead) {
        var leadName = legacyLead.handle ? "@" + legacyLead.handle : "(handleless)";
        root.appendChild(makeEl("div", "wd-par-legacy-note",
          "This Pack still seats its legacy lead " + leadName +
          ". Adding a seat registers a roster and starts from that handle; saving with no seats keeps the legacy lead."));
      }
      if (!state.rows.length && !legacyLead) {
        root.appendChild(makeEl("div", "wd-par-empty", "No domain Alphas registered for this Pack."));
      }

      var list = makeEl("ul", "wd-par-list wd-par-list-edit");
      var ordered = orderedRows();
      for (var i = 0; i < ordered.length; i++) {
        list.appendChild(buildEditRow(ordered[i]));
      }
      root.appendChild(list);

      var addBtn = makeEl("button", "wd-par-btn wd-par-add", "Add seat");
      addBtn.setAttribute("type", "button");
      addBtn.addEventListener("click", function () { addRow(); });
      root.appendChild(addBtn);
      state.addBtn = addBtn;

      var actions = makeEl("div", "wd-par-actions");
      var cancelBtn = makeEl("button", "wd-par-btn wd-par-cancel", "Cancel");
      cancelBtn.setAttribute("type", "button");
      cancelBtn.addEventListener("click", function () { cancelEdit(); });
      var saveBtn = makeEl("button", "wd-par-btn wd-par-save", state.saving ? "Saving…" : "Save");
      saveBtn.setAttribute("type", "button");
      if (state.saving) saveBtn.disabled = true;
      saveBtn.addEventListener("click", function () { doSave(); });
      actions.appendChild(cancelBtn);
      actions.appendChild(saveBtn);
      root.appendChild(actions);
      state.saveBtn = saveBtn;

      root.appendChild(makeEl("div", "wd-par-note",
        "Role and model stack are registration metadata only — they never grant authority. Stacks change through the Pack stack proposal flow; they are read-only here."));
    }

    function fieldWrap(labelText) {
      var wrap = makeEl("label", "wd-par-field");
      wrap.appendChild(makeEl("span", "wd-par-label", labelText));
      return wrap;
    }

    function buildEditRow(row) {
      var isDefault = row.key === state.defaultKey;
      var li = makeEl("li", "wd-par-row wd-par-row-edit" + (isDefault ? " is-default" : ""));
      li.setAttribute("data-wd-par-key", String(row.key));

      var rowhead = makeEl("div", "wd-par-rowhead");
      var pick = makeEl("label", "wd-par-defaultpick");
      var radio = makeEl("input", "wd-par-radio");
      radio.setAttribute("type", "radio");
      radio.name = uid + "-default";
      radio.value = String(row.key);
      radio.checked = isDefault;
      radio.setAttribute("aria-label", "Make @" + (handleCore(row.handle) || ("seat " + row.key)) + " the default seat");
      pick.appendChild(radio);
      pick.appendChild(makeEl("span", null, "Default"));
      rowhead.appendChild(pick);
      if (isDefault) {
        rowhead.appendChild(makeEl("span", "wd-par-badge wd-par-badge-default", "Default"));
      }
      var removeBtn = makeEl("button", "wd-par-btn wd-par-remove", "Remove");
      removeBtn.setAttribute("type", "button");
      var rmName = handleCore(row.handle);
      removeBtn.setAttribute("aria-label", "Remove seat " + (rmName ? "@" + rmName : row.key));
      removeBtn.addEventListener("click", function () { removeRow(row); });
      rowhead.appendChild(removeBtn);
      li.appendChild(rowhead);

      var fields = makeEl("div", "wd-par-fields");

      var hWrap = fieldWrap("Handle");
      var handleInput = makeEl("input", "wd-par-handle-input");
      handleInput.setAttribute("type", "text");
      handleInput.value = row.handle;
      handleInput.setAttribute("autocomplete", "off");
      handleInput.setAttribute("spellcheck", "false");
      handleInput.setAttribute("aria-label", "Handle for seat " + row.key);
      hWrap.appendChild(handleInput);
      fields.appendChild(hWrap);

      var dWrap = fieldWrap("Domain");
      var domainInput = makeEl("input", "wd-par-domain-input");
      domainInput.setAttribute("type", "text");
      domainInput.value = row.domain;
      domainInput.setAttribute("autocomplete", "off");
      domainInput.setAttribute("aria-label", "Domain for seat " + row.key);
      dWrap.appendChild(domainInput);
      fields.appendChild(dWrap);

      var lWrap = fieldWrap("Label affinity");
      var labelsInput = makeEl("input", "wd-par-labels-input");
      labelsInput.setAttribute("type", "text");
      labelsInput.value = Array.isArray(row.label_affinity)
        ? row.label_affinity.join(", ")
        : normStr(row.label_affinity);
      labelsInput.setAttribute("placeholder", "comma, separated");
      labelsInput.setAttribute("autocomplete", "off");
      labelsInput.setAttribute("aria-label", "Label affinity for seat " + row.key);
      lWrap.appendChild(labelsInput);
      fields.appendChild(lWrap);

      var tWrap = fieldWrap("Thread");
      var threadSelect = makeEl("select", "wd-par-thread-select");
      threadSelect.setAttribute("aria-label", "Bound thread for seat " + row.key);
      buildThreadOptions(threadSelect, row);
      tWrap.appendChild(threadSelect);
      fields.appendChild(tWrap);

      var rWrap = fieldWrap("Role");
      var roleSelect = makeEl("select", "wd-par-role-select");
      roleSelect.setAttribute("aria-label", "Role for seat " + row.key);
      for (var v = 0; v < VALID_ROLES.length; v++) {
        appendOption(roleSelect, VALID_ROLES[v], VALID_ROLES[v]);
      }
      roleSelect.value = row.role;
      rWrap.appendChild(roleSelect);
      fields.appendChild(rWrap);

      li.appendChild(fields);
      li.appendChild(makeEl("div", "wd-par-stack",
        "stack: " + (row.stack || normalizeStackId(state.pack ? state.pack.model_stack_id : "")) + " · read-only"));

      var els = {
        handleInput: handleInput, domainInput: domainInput, labelsInput: labelsInput,
        threadSelect: threadSelect, roleSelect: roleSelect, radio: radio, removeBtn: removeBtn,
      };
      state.rowEls[row.key] = els;
      state.radios.push(radio);
      bindRowEvents(row, els);
      return li;
    }

    function buildThreadOptions(selectEl, row) {
      appendOption(selectEl, "", "(no thread)");
      var current = row.thread_id || "";
      var scoped = scopedSessions();
      var inScope = false;
      if (current) {
        for (var i = 0; i < scoped.length; i++) {
          if (sessionThreadId(scoped[i]) === current) { inScope = true; break; }
        }
      }
      // An existing binding the scope cannot explain stays selectable and
      // visible (unknown thread), instead of silently reading as "(none)".
      if (current && !inScope) {
        appendOption(selectEl, current, "bound thread " + current + " (not in this list)");
      }
      for (var j = 0; j < scoped.length; j++) {
        var tid = sessionThreadId(scoped[j]);
        if (!tid) continue;
        var title = sessionTitle(scoped[j]);
        var st = normStr(scoped[j].status || scoped[j].state).trim().toLowerCase();
        appendOption(selectEl, tid, title + (st ? " · " + st : ""));
      }
      selectEl.value = current;
    }

    function bindRowEvents(row, els) {
      els.handleInput.addEventListener("input", function (ev) {
        row.handle = ev.target.value;
      });
      els.domainInput.addEventListener("input", function (ev) {
        row.domain = ev.target.value;
      });
      els.labelsInput.addEventListener("input", function (ev) {
        row.label_affinity = ev.target.value;
      });
      els.threadSelect.addEventListener("change", function (ev) {
        row.thread_id = ev.target.value || null;
      });
      els.roleSelect.addEventListener("change", function (ev) {
        row.role = ev.target.value;
      });
      els.radio.addEventListener("change", function (ev) {
        if (!ev.target || !ev.target.checked) return;
        // The value round-trips through the DOM as a string; row keys are
        // numbers, so normalize before comparing.
        var key = Number(ev.target.value);
        state.defaultKey = key;
        state.focusHint = { field: "radio", rowKey: key };
        render();
      });
    }
    // --- edit actions ---------------------------------------------------------

    function enterEdit() {
      if (destroyed || !state.canEdit || state.editing) return;
      var seats = readSeats(state.pack);
      state.rows = [];
      for (var i = 0; i < seats.length; i++) {
        state.rows.push({
          key: ++state.keySeq,
          handle: seats[i].handle,
          domain: seats[i].domain,
          label_affinity: seats[i].label_affinity.slice(),
          thread_id: seats[i].thread_id,
          role: seats[i].role,
          stack: seats[i].model_stack_id,
        });
      }
      var def = resolveDefaultHandle(
        state.pack ? state.pack.default_alpha : "",
        state.pack ? state.pack.lead_alpha_handle : "",
        seats
      );
      state.defaultKey = "";
      for (var j = 0; j < state.rows.length; j++) {
        if (state.rows[j].handle === def) { state.defaultKey = state.rows[j].key; break; }
      }
      if (!state.defaultKey && state.rows.length) state.defaultKey = state.rows[0].key;
      state.editing = true;
      var ordered = orderedRows();
      state.focusHint = ordered.length
        ? { field: "handle", rowKey: ordered[0].key }
        : { field: "add" };
      render();
    }

    function addRow() {
      if (destroyed) return;
      if (state.rows.length >= MAX_SEATS) {
        showError(["A Pack registers at most " + MAX_SEATS + " domain Alphas."]);
        focusValidationError({ field: "count", rowIndex: -1 });
        return;
      }
      clearError();
      var row = {
        key: ++state.keySeq,
        handle: "",
        domain: "",
        label_affinity: [],
        thread_id: null,
        role: "alpha",
        stack: normalizeStackId(state.pack ? state.pack.model_stack_id : ""),
      };
      // The first seat of a legacy Pack starts from the legacy lead handle.
      if (!state.rows.length && state.pack) {
        row.handle = handleCore(state.pack.lead_alpha_handle);
      }
      state.rows.push(row);
      if (!state.defaultKey) state.defaultKey = row.key;
      state.focusHint = { field: "handle", rowKey: row.key };
      render();
    }

    function removeRow(row) {
      if (destroyed) return;
      var idx = state.rows.indexOf(row);
      if (idx < 0) return;
      var isDefault = row.key === state.defaultKey;
      if (isDefault && state.rows.length > 1) {
        // Replacement required: a Pack with seats must keep a default.
        var name = handleCore(row.handle);
        showError(["Pick a new default before removing " + (name ? "@" + name : "this seat") + " — other seats remain."]);
        focusValidationError({ field: "default", rowIndex: -1 });
        return;
      }
      clearError();
      state.rows.splice(idx, 1);
      if (isDefault) {
        state.defaultKey = state.rows.length ? state.rows[0].key : "";
      }
      state.focusHint = { field: "add" };
      render();
    }

    function cancelEdit() {
      if (destroyed) return;
      state.editing = false;
      state.rows = [];
      state.defaultKey = "";
      state.focusHint = { field: "edit" };
      render();
    }

    // --- save ------------------------------------------------------------------

    function doSave() {
      if (destroyed || state.saving) return;
      if (typeof state.onSave !== "function") {
        showError(["Save handler unavailable."]);
        focusErrorRegion();
        return;
      }
      var check = validateDraft(state.rows, currentDefaultHandle());
      if (!check.ok) {
        var msgs = [];
        for (var i = 0; i < check.errors.length; i++) msgs.push(check.errors[i].message);
        showError(msgs);
        focusValidationError(check.errors[0]);
        return;
      }
      clearError();
      var body = buildSaveBody(state.rows, currentDefaultHandle());
      state.saving = true;
      setBusy(true);
      var p;
      try {
        p = Promise.resolve(state.onSave(body));
      } catch (e) {
        state.saving = false;
        setBusy(false);
        showError([errText(e)]);
        focusErrorRegion();
        return;
      }
      p.then(function (res) { finishSave(res); }, function (e) { finishSave(e); });
    }

    function finishSave(res) {
      state.saving = false;
      if (destroyed) return;
      setBusy(false);
      var outcome = classifySaveResult(res);
      if (!outcome.ok) {
        // Preserve the draft: rows and the edit DOM stay exactly as they were.
        showError([outcome.message]);
        focusErrorRegion();
        return;
      }
      // Update from the returned pack only — the host owns project,
      // projects and thread_projects refresh (its adapter serializes them).
      state.pack = outcome.pack;
      state.editing = false;
      state.rows = [];
      state.defaultKey = "";
      render();
    }

    // --- focus hints -----------------------------------------------------------

    function applyFocusHint() {
      var hint = state.focusHint;
      state.focusHint = null;
      if (!hint) return;
      var target = null;
      var els = null;
      if (hint.rowKey) els = state.rowEls[hint.rowKey];
      if (hint.field === "error") target = state.errorEl;
      else if (hint.field === "edit") target = state.editBtn;
      else if (hint.field === "add") target = state.addBtn;
      else if (els && hint.field === "handle") target = els.handleInput;
      else if (els && hint.field === "thread") target = els.threadSelect;
      else if (els && hint.field === "radio") target = els.radio;
      if (target && typeof target.focus === "function") {
        try { target.focus(); } catch (_) {}
      }
    }

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      clearContainer();
      state.rowEls = {};
      state.radios = [];
      state.editBtn = null;
      state.addBtn = null;
      state.saveBtn = null;
      state.errorEl = null;
      state.rows = [];
    }

    render();
    return { destroy: destroy };
  }

  global.WolfePackAlphaRoster = {
    mount: mount,
    // Pure helpers, exported for tests/test_pack_alpha_roster_ui.py.
    MAX_SEATS: MAX_SEATS,
    VALID_ROLES: VALID_ROLES,
    handleCore: handleCore,
    isValidHandle: isValidHandle,
    normalizeDomain: normalizeDomain,
    normalizeRole: normalizeRole,
    normalizeLabelList: normalizeLabelList,
    normalizeThreadId: normalizeThreadId,
    normalizeStackId: normalizeStackId,
    seatLabels: seatLabels,
    readSeats: readSeats,
    resolveDefaultHandle: resolveDefaultHandle,
    legacyFallbackSeat: legacyFallbackSeat,
    effectiveSeats: effectiveSeats,
    buildSaveBody: buildSaveBody,
    validateDraft: validateDraft,
    sessionThreadId: sessionThreadId,
    threadInScope: threadInScope,
    threadDisplay: threadDisplay,
    classifySaveResult: classifySaveResult,
  };
})(typeof window !== "undefined" ? window : globalThis);