/* Gate 0 execution-mode toggle (wp-h9q.7) — Project Drawer -> Permissions.
 *
 * Self-contained browser module with zero external dependencies. Exposes
 * ``window.WolfeDenGate0ModeToggle`` for the thin hook in
 * packages/wolfeden/index.html (Monolith Freeze: the host delegates here
 * instead of growing inline logic):
 *
 *   mount(container, opts)    -> undefined  (renders the mode card into container)
 *   normalizeMode(value)      -> string     ("autonomous_in_fence" | "strict_allowlist")
 *   MODES                     -> array      (static mode catalog)
 *
 * Contract (wp-h9q.7):
 *   - Reads ``perms.gate0_mode`` (GET /api/projects/<id>/permissions,
 *     server.py) with ``permission_delegation.gate0_mode`` as fallback and
 *     normalizes like permissions.resolve_project_gate0_mode: empty ->
 *     default ``autonomous_in_fence``, unknown -> fail-safe
 *     ``strict_allowlist``.
 *   - Saving patches ``permission_delegation`` through the host's
 *     ``patchProjectDelegation(projId, currentPd, { gate0_mode })`` and then
 *     reloads the pane via ``reload(projId, undefined, "Saved ✓")`` so the
 *     server-resolved mode re-renders without losing delegation state.
 *   - The server rejects relaxing a ``strict_allowlist`` project without
 *     Human/CEO authority (403 human_approval_required); that error text is
 *     shown verbatim in the status line.
 *   - All dynamic text (flash messages, server errors) goes through
 *     textContent/setAttribute — never unescaped innerHTML. Only the static
 *     MODES catalog copy and the static hint literals are set via innerHTML
 *     (escaped).
 *
 * CSS: styled by packages/wolfeden/css/project-permissions-gate0.css (served
 * by routes_static.serve_css and linked by the host page). The module
 * injects nothing itself.
 */
(function (global) {
  "use strict";

  // Static mode catalog — ids mirror permissions.VALID_GATE0_MODES.
  var MODES = [
    {
      id: "autonomous_in_fence",
      title: "Autonomous In-Fence",
      badge: "Default",
      summary: "Hard Tier-3 red-lines (secrets, destructive ops, shell evasion, "
        + "prod/billing CLIs, Tier-3 admin routes, headless subagents) & strict "
        + "worktree/project path fence enforced first. Remaining safe in-fence dev "
        + "work auto-allowed & audited."
    },
    {
      id: "strict_allowlist",
      title: "Strict Allow-List",
      badge: "Opt-In",
      summary: "Legacy allow-list gating: only commands matching enabled presets "
        + "or explicit project rules auto-approve; novel commands and chains "
        + "require delegated approval."
    }
  ];

  var DEFAULT_MODE = MODES[0].id;   // autonomous_in_fence
  var FAILSAFE_MODE = MODES[1].id;  // strict_allowlist

  // Contextual hints per active mode (static literals; <code> spans are not
  // user data). Rendered verbatim — never interpolated with runtime values.
  var HINT_HTML = {
    autonomous_in_fence: "Every tool call is audited to <code>gate0-tool-audit.jsonl</code> "
      + "(secrets redacted); out-of-fence access blocks with <code>fail_closed:fence_violation</code>.",
    strict_allowlist: "Strict mode: the <strong>Active Presets</strong> &amp; "
      + "<strong>Custom Delegated Rules</strong> cards below gate every shell command — "
      + "novel commands and chains need delegated approval."
  };

  // Normalize like the server resolve: empty -> default, unknown -> fails
  // safe to strict_allowlist (permissions.resolve_project_gate0_mode).
  function normalizeMode(value) {
    var t = String(value == null ? "" : value).trim().toLowerCase();
    if (!t) return DEFAULT_MODE;
    for (var i = 0; i < MODES.length; i++) {
      if (MODES[i].id === t) return t;
    }
    return FAILSAFE_MODE;
  }

  function modeById(id) {
    for (var i = 0; i < MODES.length; i++) {
      if (MODES[i].id === id) return MODES[i];
    }
    return MODES[0];
  }

  function esc(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function mount(container, opts) {
    if (!container || typeof container.setAttribute !== "function") return;
    opts = opts || {};
    var projId = String(opts.projId || "");
    var currentPd = (opts.currentPd && typeof opts.currentPd === "object") ? opts.currentPd : {};
    var patchDelegation = typeof opts.patchDelegation === "function" ? opts.patchDelegation : null;
    var reload = typeof opts.reload === "function" ? opts.reload : null;
    var active = normalizeMode(opts.gate0Mode);
    var saving = false;

    container.textContent = ""; // clear any previous render

    var card = document.createElement("div");
    card.className = "proj-drawer-card gate0-mode-card";

    var head = document.createElement("div");
    head.className = "gate0-mode-head";
    var titleEl = document.createElement("div");
    titleEl.className = "proj-drawer-card-title";
    titleEl.textContent = "Gate 0 Execution Mode";
    var pill = document.createElement("span");
    pill.className = "gate0-mode-pill";
    head.appendChild(titleEl);
    head.appendChild(pill);

    var grid = document.createElement("div");
    grid.className = "gate0-mode-grid";
    grid.setAttribute("role", "radiogroup");
    grid.setAttribute("aria-label", "Gate 0 execution mode");

    var optEls = [];
    MODES.forEach(function (m) {
      var opt = document.createElement("div");
      opt.className = "gate0-mode-opt";
      opt.setAttribute("role", "radio");
      opt.setAttribute("aria-checked", "false");
      opt.setAttribute("tabindex", "-1");
      opt.setAttribute("data-gate0-mode", m.id);
      // Static catalog copy only (escaped); no runtime/user data here.
      opt.innerHTML =
        '<div class="gate0-mode-opt-head">'
          + '<span class="gate0-mode-title">' + esc(m.title) + "</span>"
          + '<span class="gate0-mode-badge">' + esc(m.badge) + "</span>"
        + "</div>"
        + '<div class="gate0-mode-desc">' + esc(m.summary) + "</div>";
      grid.appendChild(opt);
      optEls.push(opt);
    });

    var hint = document.createElement("div");
    hint.className = "gate0-mode-hint";

    var status = document.createElement("div");
    status.className = "gate0-mode-status";
    status.id = "projGate0ModeStatus";
    status.setAttribute("aria-live", "polite");

    card.appendChild(head);
    card.appendChild(grid);
    card.appendChild(hint);
    card.appendChild(status);
    container.appendChild(card);

    function setStatus(text, kind) {
      status.textContent = text || "";
      status.classList.toggle("gate0-mode-status-ok", kind === "ok");
      status.classList.toggle("gate0-mode-status-error", kind === "error");
    }

    function setBusy(busy) {
      optEls.forEach(function (opt) {
        opt.setAttribute("aria-disabled", busy ? "true" : "false");
        opt.classList.toggle("gate0-mode-opt--busy", busy);
      });
    }

    function applyActive() {
      var m = modeById(active);
      pill.textContent = m.title;
      pill.classList.toggle("gate0-mode-pill--strict", active === FAILSAFE_MODE);
      hint.innerHTML = HINT_HTML[active] || ""; // static literals only
      optEls.forEach(function (opt) {
        var on = opt.getAttribute("data-gate0-mode") === active;
        opt.classList.toggle("active", on);
        opt.setAttribute("aria-checked", on ? "true" : "false");
        if (!saving) opt.setAttribute("tabindex", on ? "0" : "-1");
      });
    }

    function focusIndex(idx) {
      var el = optEls[idx];
      if (!el) return;
      optEls.forEach(function (o) { o.setAttribute("tabindex", "-1"); });
      el.setAttribute("tabindex", "0");
      try { el.focus(); } catch (e) { /* pane hidden: focus is a no-op */ }
    }

    async function saveMode(nextMode) {
      if (saving) return;
      nextMode = normalizeMode(nextMode);
      if (nextMode === active) return;
      if (!patchDelegation || !projId) {
        setStatus("Save failed: delegation patcher unavailable.", "error");
        return;
      }
      saving = true;
      setBusy(true);
      setStatus("Saving…", null);
      var out = null;
      var networkErr = null;
      try {
        out = await patchDelegation(projId, currentPd, { gate0_mode: nextMode });
      } catch (e) {
        networkErr = e;
      }
      if (networkErr) {
        saving = false;
        setBusy(false);
        setStatus("Network error: " + (networkErr && networkErr.message
          ? networkErr.message : String(networkErr)), "error");
        return;
      }
      if (out && out.ok) {
        if (reload) {
          try {
            await reload(projId, undefined, "Saved ✓");
            return; // the pane re-rendered; this card was replaced
          } catch (e) {
            // Fall through to the in-place update below.
          }
        }
        active = nextMode;
        applyActive();
        saving = false;
        setBusy(false);
        setStatus("Saved ✓", "ok");
        return;
      }
      saving = false;
      setBusy(false);
      setStatus((out && out.data && out.data.error) || "Save failed.", "error");
    }

    grid.addEventListener("click", function (ev) {
      var opt = ev.target && ev.target.closest
        ? ev.target.closest("[data-gate0-mode]") : null;
      if (opt && grid.contains(opt)) saveMode(opt.getAttribute("data-gate0-mode"));
    });

    grid.addEventListener("keydown", function (ev) {
      var opt = ev.target && ev.target.closest
        ? ev.target.closest("[data-gate0-mode]") : null;
      if (!opt || !grid.contains(opt)) return;
      var idx = optEls.indexOf(opt);
      if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") {
        ev.preventDefault();
        saveMode(opt.getAttribute("data-gate0-mode"));
      } else if (ev.key === "ArrowDown" || ev.key === "ArrowRight") {
        ev.preventDefault();
        focusIndex((idx + 1) % optEls.length);
      } else if (ev.key === "ArrowUp" || ev.key === "ArrowLeft") {
        ev.preventDefault();
        focusIndex((idx - 1 + optEls.length) % optEls.length);
      }
    });

    applyActive();
    var flash = String(opts.flashMsg || "");
    if (flash) {
      setStatus(flash, /fail|error|denied|403/i.test(flash) ? "error" : "ok");
    }
  }

  global.WolfeDenGate0ModeToggle = {
    mount: mount,
    normalizeMode: normalizeMode,
    MODES: MODES
  };
})(window);