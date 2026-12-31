/* ==========================================================================
 * onboarding-deps-modal.js — Dependency Readiness Table & Skip Modal (wp-gwn.4)
 * ==========================================================================
 * UMD browser module with zero external dependencies.
 *
 * Public API:
 *   window.WolfeDenOnboardingDeps = {
 *     DEPS_ENDPOINT,
 *     SKIP_ENDPOINT,
 *     ACK_LABEL,
 *     STATUS_LABELS,
 *     buildSkipPayload,
 *     formatConsequenceText,
 *     fetchDependencies,
 *     renderDependencyStatusTable,
 *     openSkipConsequenceModal,
 *     closeActiveModal
 *   }
 *
 * Security contract:
 *   - Pure DOM construction only (createElement / textContent / appendChild).
 *   - Zero HTML string injection sinks.
 *
 * Theme contract:
 *   - Dark & Light theme-safe using WolfeDen CSS variables only
 *     (--surface, --bg, --text, --muted, --warn, --border, --accent).
 * ========================================================================== */
(function (root, factory) {
  "use strict";
  var api = factory(root);
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.WolfeDenOnboardingDeps = api;
  }
})(typeof window !== "undefined" ? window : globalThis, function (global) {
  "use strict";

  var DEPS_ENDPOINT = "/api/onboarding/dependencies";
  var SKIP_ENDPOINT = "/api/onboarding/dependencies/skip";
  var STYLE_ID = "wd-ob-deps-style";
  var ACK_LABEL = "I understand what will not work until I install this";
  var STATUS_LABELS = {
    installed: "Installed",
    missing: "Missing",
    skipped: "Skipped"
  };

  var activeModal = null;
  var modalSeq = 0;

  function getDoc(opts) {
    if (opts && opts.document) return opts.document;
    if (typeof document !== "undefined") return document;
    if (global && global.document) return global.document;
    return null;
  }

  function getFetch(opts) {
    if (opts && typeof opts.fetchFn === "function") return opts.fetchFn;
    if (typeof fetch === "function") return fetch;
    if (global && typeof global.fetch === "function") return global.fetch;
    return null;
  }

  function normStr(val) {
    return val == null ? "" : String(val);
  }

  function buildSkipPayload(depId, acknowledged, clear) {
    if (clear === true) {
      return {
        dependency_id: normStr(depId).trim(),
        clear: true
      };
    }
    return {
      dependency_id: normStr(depId).trim(),
      acknowledged_consequence: acknowledged === true
    };
  }

  function formatConsequenceText(dep) {
    var d = dep && typeof dep === "object" ? dep : {};
    var explicit = normStr(d.skip_consequence).trim();
    if (explicit) return explicit;
    var name = normStr(d.name).trim() || normStr(d.id).trim() || "this dependency";
    return "Skipping " + name + " means related features will not work until installed.";
  }

  function formatLocalTimestamp(isoStr) {
    var raw = normStr(isoStr).trim();
    if (!raw) return "";
    var dt = new Date(raw);
    if (isNaN(dt.getTime())) return raw;
    try {
      return new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
        timeZoneName: "short"
      }).format(dt);
    } catch (_err) {
      return raw;
    }
  }

  function clearNode(node) {
    if (!node) return;
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function makeEl(doc, tag, className, text) {
    var el = doc.createElement(tag);
    if (className) el.className = className;
    if (text != null) el.textContent = String(text);
    return el;
  }

  function ensureStyles(doc) {
    if (!doc || typeof doc.getElementById !== "function" || !doc.head) return;
    if (doc.getElementById(STYLE_ID)) return;
    var style = doc.createElement("style");
    style.id = STYLE_ID;
    style.textContent = [
      ".wd-ob-deps-wrap{width:100%;overflow-x:auto;border:1px solid var(--border);border-radius:10px;background:var(--surface);color:var(--text);}",
      ".wd-ob-deps-table{width:100%;border-collapse:collapse;font-size:13px;line-height:1.45;}",
      ".wd-ob-deps-table th,.wd-ob-deps-table td{padding:10px 12px;text-align:left;vertical-align:top;border-bottom:1px solid var(--border);}",
      ".wd-ob-deps-table tr:last-child td{border-bottom:none;}",
      ".wd-ob-deps-table th{font-size:12px;font-weight:600;color:var(--muted);background:var(--bg);}",
      ".wd-ob-deps-name-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-weight:600;color:var(--text);}",
      ".wd-ob-deps-desc{margin:4px 0 0;color:var(--muted);font-size:12px;}",
      ".wd-ob-deps-meta{margin:4px 0 0;color:var(--muted);font-size:12px;}",
      ".wd-ob-deps-code{display:inline-block;padding:2px 6px;border-radius:6px;border:1px solid var(--border);background:var(--bg);color:var(--text);font-size:12px;word-break:break-word;}",
      ".wd-ob-deps-badge{display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;border:1px solid var(--border);background:var(--bg);color:var(--text);}",
      ".wd-ob-deps-badge.is-installed{border-color:var(--accent);color:var(--accent);}",
      ".wd-ob-deps-badge.is-missing{border-color:var(--warn);color:var(--warn);}",
      ".wd-ob-deps-badge.is-skipped{border-color:var(--muted);color:var(--muted);}",
      ".wd-ob-deps-tag{display:inline-flex;align-items:center;padding:1px 6px;border-radius:999px;font-size:11px;border:1px solid var(--border);color:var(--muted);}",
      ".wd-ob-deps-btn{min-height:44px;min-width:44px;padding:8px 14px;border-radius:8px;border:1px solid var(--border);background:var(--bg);color:var(--text);font:inherit;font-weight:600;cursor:pointer;}",
      ".wd-ob-deps-btn:hover:not(:disabled){border-color:var(--accent);}",
      ".wd-ob-deps-btn:focus-visible{outline:2px solid var(--accent);outline-offset:2px;}",
      ".wd-ob-deps-btn.is-warn{border-color:var(--warn);color:var(--warn);}",
      ".wd-ob-deps-btn.is-primary{border-color:var(--accent);background:var(--accent);color:var(--bg);}",
      ".wd-ob-deps-btn:disabled{opacity:0.5;cursor:not-allowed;}",
      ".wd-ob-deps-backdrop{position:fixed;inset:0;z-index:1800;display:flex;align-items:center;justify-content:center;padding:20px;box-sizing:border-box;background:color-mix(in srgb,var(--bg) 72%,transparent);}",
      ".wd-ob-deps-modal{width:100%;max-width:520px;box-sizing:border-box;border-radius:12px;border:1px solid var(--border);background:var(--surface);color:var(--text);padding:20px;display:flex;flex-direction:column;gap:14px;}",
      ".wd-ob-deps-modal-title{margin:0;font-size:18px;font-weight:700;color:var(--text);}",
      ".wd-ob-deps-warning{margin:0;padding:12px;border-radius:8px;border:1px solid var(--warn);background:var(--bg);color:var(--warn);font-size:13px;line-height:1.45;}",
      ".wd-ob-deps-install{margin:0;font-size:12px;color:var(--muted);line-height:1.45;}",
      ".wd-ob-deps-ack{display:flex;align-items:flex-start;gap:10px;padding:10px;border-radius:8px;border:1px solid var(--border);background:var(--bg);color:var(--text);font-size:13px;cursor:pointer;min-height:44px;box-sizing:border-box;}",
      ".wd-ob-deps-ack input{margin-top:2px;width:18px;height:18px;accent-color:var(--accent);flex-shrink:0;}",
      ".wd-ob-deps-error{margin:0;padding:10px;border-radius:8px;border:1px solid var(--warn);background:var(--bg);color:var(--warn);font-size:12px;}",
      ".wd-ob-deps-actions{display:flex;justify-content:flex-end;gap:10px;flex-wrap:wrap;}"
    ].join("\n");
    doc.head.appendChild(style);
  }

  function postSkipRequest(depId, acknowledged, clear, opts) {
    var fetchFn = getFetch(opts);
    var payload = buildSkipPayload(depId, acknowledged, clear);
    if (!fetchFn) {
      return Promise.resolve({ ok: true, localOnly: true, payload: payload });
    }
    return fetchFn(SKIP_ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    }).then(function (res) {
      var jsonPromise = res && typeof res.json === "function"
        ? res.json().catch(function () { return {}; })
        : Promise.resolve({});
      return jsonPromise.then(function (data) {
        if (!res || !res.ok) {
          var errMsg = (data && data.error) ? String(data.error) : "Could not update dependency skip state.";
          var err = new Error(errMsg);
          err.status = res ? res.status : 0;
          err.code = data && data.code ? String(data.code) : "skip_failed";
          throw err;
        }
        return data;
      });
    });
  }

  function fetchDependencies(opts) {
    var fetchFn = getFetch(opts);
    if (!fetchFn) {
      return Promise.reject(new Error("fetch is unavailable"));
    }
    return fetchFn(DEPS_ENDPOINT, {
      method: "GET",
      cache: "no-store"
    }).then(function (res) {
      var jsonPromise = res && typeof res.json === "function"
        ? res.json().catch(function () { return {}; })
        : Promise.resolve({});
      return jsonPromise.then(function (data) {
        if (!res || !res.ok) {
          var errMsg = (data && data.error) ? String(data.error) : "Could not load dependency readiness.";
          throw new Error(errMsg);
        }
        return data;
      });
    });
  }

  function closeActiveModal(reason) {
    if (!activeModal) return;
    var ctx = activeModal;
    activeModal = null;
    if (ctx.doc && typeof ctx.doc.removeEventListener === "function") {
      ctx.doc.removeEventListener("keydown", ctx.onKeyDown, true);
    }
    if (ctx.backdrop && ctx.backdrop.parentNode && typeof ctx.backdrop.parentNode.removeChild === "function") {
      ctx.backdrop.parentNode.removeChild(ctx.backdrop);
    }
    if (ctx.prevFocus && typeof ctx.prevFocus.focus === "function") {
      try {
        ctx.prevFocus.focus();
      } catch (_err) {
        /* ignore focus restore failure */
      }
    }
    if (reason === "cancel" && typeof ctx.onCancel === "function") {
      ctx.onCancel(ctx.dep);
    }
  }

  function openSkipConsequenceModal(dep, onConfirm, onCancel, opts) {
    var options = opts && typeof opts === "object" ? opts : {};
    var doc = getDoc(options);
    if (!doc) {
      throw new Error("document is required to open the skip confirmation modal");
    }
    ensureStyles(doc);
    if (activeModal) {
      closeActiveModal("replace");
    }

    var item = dep && typeof dep === "object" ? dep : {};
    var depName = normStr(item.name).trim() || normStr(item.id).trim() || "Dependency";
    var depId = normStr(item.id).trim();
    var consequenceText = formatConsequenceText(item);
    var guidanceText = normStr(item.install_guidance).trim();

    modalSeq += 1;
    var uid = "wd-ob-deps-modal-" + modalSeq;
    var prevFocus = doc.activeElement || null;

    var backdrop = makeEl(doc, "div", "wd-ob-deps-backdrop");
    backdrop.setAttribute("data-dep-id", depId);

    var dialog = makeEl(doc, "div", "wd-ob-deps-modal");
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-labelledby", uid + "-title");
    dialog.setAttribute("aria-describedby", uid + "-consequence");

    var title = makeEl(doc, "h2", "wd-ob-deps-modal-title", "Skip " + depName + "?");
    title.setAttribute("id", uid + "-title");
    dialog.appendChild(title);

    var warning = makeEl(doc, "p", "wd-ob-deps-warning", consequenceText);
    warning.setAttribute("id", uid + "-consequence");
    dialog.appendChild(warning);

    if (guidanceText) {
      var install = makeEl(doc, "p", "wd-ob-deps-install", "Install later: " + guidanceText);
      dialog.appendChild(install);
    }

    var ackWrap = makeEl(doc, "label", "wd-ob-deps-ack");
    var checkbox = doc.createElement("input");
    checkbox.setAttribute("type", "checkbox");
    checkbox.setAttribute("id", uid + "-ack");
    checkbox.checked = false;
    var ackSpan = makeEl(doc, "span", null, ACK_LABEL);
    ackWrap.setAttribute("for", uid + "-ack");
    ackWrap.appendChild(checkbox);
    ackWrap.appendChild(ackSpan);
    dialog.appendChild(ackWrap);

    var errorEl = makeEl(doc, "p", "wd-ob-deps-error", "");
    errorEl.setAttribute("role", "alert");
    errorEl.style.display = "none";
    dialog.appendChild(errorEl);

    var actions = makeEl(doc, "div", "wd-ob-deps-actions");
    var cancelBtn = makeEl(doc, "button", "wd-ob-deps-btn", "Cancel");
    cancelBtn.setAttribute("type", "button");
    var confirmBtn = makeEl(doc, "button", "wd-ob-deps-btn is-warn", "Confirm Skip");
    confirmBtn.setAttribute("type", "button");
    confirmBtn.disabled = true;
    confirmBtn.setAttribute("aria-disabled", "true");
    actions.appendChild(cancelBtn);
    actions.appendChild(confirmBtn);
    dialog.appendChild(actions);

    backdrop.appendChild(dialog);

    function syncConfirmState() {
      var ready = checkbox.checked === true;
      confirmBtn.disabled = !ready;
      confirmBtn.setAttribute("aria-disabled", ready ? "false" : "true");
    }

    function onKeyDown(evt) {
      if (!evt) return;
      if (evt.key === "Escape" || evt.key === "Esc") {
        if (typeof evt.preventDefault === "function") evt.preventDefault();
        if (typeof evt.stopPropagation === "function") evt.stopPropagation();
        closeActiveModal("cancel");
      }
    }

    checkbox.addEventListener("change", syncConfirmState);

    cancelBtn.addEventListener("click", function () {
      closeActiveModal("cancel");
    });

    backdrop.addEventListener("click", function (evt) {
      if (evt && evt.target === backdrop) {
        closeActiveModal("cancel");
      }
    });

    confirmBtn.addEventListener("click", function () {
      if (checkbox.checked !== true) {
        syncConfirmState();
        return;
      }
      errorEl.textContent = "";
      errorEl.style.display = "none";
      confirmBtn.disabled = true;
      confirmBtn.setAttribute("aria-disabled", "true");
      cancelBtn.disabled = true;

      Promise.resolve()
        .then(function () {
          return postSkipRequest(depId, true, false, options);
        })
        .then(function (data) {
          var cb = onConfirm;
          closeActiveModal("confirm");
          if (typeof cb === "function") {
            return cb(item, data);
          }
          return data;
        })
        .catch(function (err) {
          cancelBtn.disabled = false;
          syncConfirmState();
          errorEl.textContent = (err && err.message) ? err.message : "Could not save skip confirmation.";
          errorEl.style.display = "block";
        });
    });

    activeModal = {
      dep: item,
      doc: doc,
      backdrop: backdrop,
      dialog: dialog,
      checkbox: checkbox,
      confirmBtn: confirmBtn,
      cancelBtn: cancelBtn,
      prevFocus: prevFocus,
      onKeyDown: onKeyDown,
      onCancel: onCancel
    };

    if (typeof doc.addEventListener === "function") {
      doc.addEventListener("keydown", onKeyDown, true);
    }

    var mount = options.mount || doc.body || doc.documentElement;
    if (mount && typeof mount.appendChild === "function") {
      mount.appendChild(backdrop);
    }

    if (typeof checkbox.focus === "function") {
      try {
        checkbox.focus();
      } catch (_err) {
        /* ignore focus failure in non-interactive hosts */
      }
    }

    return {
      backdrop: backdrop,
      dialog: dialog,
      checkbox: checkbox,
      confirmBtn: confirmBtn,
      cancelBtn: cancelBtn,
      warning: warning,
      errorEl: errorEl,
      close: function () {
        closeActiveModal("cancel");
      }
    };
  }

  function renderDependencyStatusTable(container, deps, opts) {
    var options = opts && typeof opts === "object" ? opts : {};
    var doc = getDoc(options) || (container && container.ownerDocument) || null;
    if (!container || !doc) {
      throw new Error("container and document are required");
    }
    ensureStyles(doc);
    clearNode(container);

    var list = Array.isArray(deps) ? deps : [];
    var wrap = makeEl(doc, "div", "wd-ob-deps-wrap");
    var table = makeEl(doc, "table", "wd-ob-deps-table");
    table.setAttribute("aria-label", "Dependency readiness status");

    var thead = doc.createElement("thead");
    var headRow = doc.createElement("tr");
    var headers = ["Dependency", "Status", "Install guidance", "Action"];
    for (var h = 0; h < headers.length; h++) {
      var th = makeEl(doc, "th", null, headers[h]);
      th.setAttribute("scope", "col");
      headRow.appendChild(th);
    }
    thead.appendChild(headRow);
    table.appendChild(thead);

    var tbody = doc.createElement("tbody");

    for (var i = 0; i < list.length; i++) {
      (function (dep) {
        var row = doc.createElement("tr");
        row.setAttribute("data-dep-id", normStr(dep.id));

        // Column 1: Name, required tag, description
        var nameTd = doc.createElement("td");
        var nameRow = makeEl(doc, "div", "wd-ob-deps-name-row");
        nameRow.appendChild(makeEl(doc, "span", null, normStr(dep.name || dep.id)));
        nameRow.appendChild(
          makeEl(doc, "span", "wd-ob-deps-tag", dep.required ? "Required" : "Optional")
        );
        nameTd.appendChild(nameRow);
        if (dep.description) {
          nameTd.appendChild(makeEl(doc, "p", "wd-ob-deps-desc", normStr(dep.description)));
        }
        row.appendChild(nameTd);

        // Column 2: Status badge + detected path or skipped timestamp
        var statusTd = doc.createElement("td");
        var statusKey = STATUS_LABELS[dep.status] ? dep.status : "missing";
        var badge = makeEl(
          doc,
          "span",
          "wd-ob-deps-badge is-" + statusKey,
          STATUS_LABELS[statusKey]
        );
        statusTd.appendChild(badge);
        if (statusKey === "installed" && dep.detected_path) {
          statusTd.appendChild(makeEl(doc, "p", "wd-ob-deps-meta", normStr(dep.detected_path)));
        } else if (statusKey === "skipped" && dep.skipped_at) {
          statusTd.appendChild(
            makeEl(doc, "p", "wd-ob-deps-meta", "Skipped " + formatLocalTimestamp(dep.skipped_at))
          );
        }
        row.appendChild(statusTd);

        // Column 3: Install guidance
        var guideTd = doc.createElement("td");
        if (statusKey === "installed") {
          guideTd.appendChild(makeEl(doc, "span", "wd-ob-deps-meta", "Ready to use"));
        } else {
          guideTd.appendChild(
            makeEl(doc, "code", "wd-ob-deps-code", normStr(dep.install_guidance || ""))
          );
        }
        row.appendChild(guideTd);

        // Column 4: Action button
        var actionTd = doc.createElement("td");
        if (statusKey === "missing") {
          var skipBtn = makeEl(doc, "button", "wd-ob-deps-btn is-warn", "Skip");
          skipBtn.setAttribute("type", "button");
          skipBtn.setAttribute("aria-label", "Skip " + normStr(dep.name || dep.id));
          skipBtn.addEventListener("click", function () {
            openSkipConsequenceModal(
              dep,
              function (confirmedDep, data) {
                if (typeof options.onConfirm === "function") {
                  options.onConfirm(confirmedDep, data);
                }
                if (typeof options.onChange === "function") {
                  options.onChange(confirmedDep, data);
                }
              },
              options.onCancel,
              options
            );
          });
          actionTd.appendChild(skipBtn);
        } else if (statusKey === "skipped" && options.allowClear !== false) {
          var clearBtn = makeEl(doc, "button", "wd-ob-deps-btn", "Undo Skip");
          clearBtn.setAttribute("type", "button");
          clearBtn.setAttribute("aria-label", "Clear skip for " + normStr(dep.name || dep.id));
          clearBtn.addEventListener("click", function () {
            clearBtn.disabled = true;
            postSkipRequest(dep.id, false, true, options)
              .then(function (data) {
                if (typeof options.onClear === "function") {
                  options.onClear(dep, data);
                }
                if (typeof options.onChange === "function") {
                  options.onChange(dep, data);
                }
              })
              .catch(function () {
                clearBtn.disabled = false;
              });
          });
          actionTd.appendChild(clearBtn);
        } else {
          actionTd.appendChild(makeEl(doc, "span", "wd-ob-deps-meta", "—"));
        }
        row.appendChild(actionTd);

        tbody.appendChild(row);
      })(list[i]);
    }

    table.appendChild(tbody);
    wrap.appendChild(table);
    container.appendChild(wrap);
    return wrap;
  }

  return {
    DEPS_ENDPOINT: DEPS_ENDPOINT,
    SKIP_ENDPOINT: SKIP_ENDPOINT,
    ACK_LABEL: ACK_LABEL,
    STATUS_LABELS: STATUS_LABELS,
    buildSkipPayload: buildSkipPayload,
    formatConsequenceText: formatConsequenceText,
    fetchDependencies: fetchDependencies,
    renderDependencyStatusTable: renderDependencyStatusTable,
    openSkipConsequenceModal: openSkipConsequenceModal,
    closeActiveModal: closeActiveModal
  };
});
