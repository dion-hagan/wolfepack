/* WolfePack Public Site — Client Interactions (Zero External Dependencies) */
(function () {
  "use strict";

  var THEME_KEY = "wolfepack-theme";

  function applyTheme(theme) {
    var resolved = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", resolved);
    var btns = document.querySelectorAll("[data-theme-toggle]");
    btns.forEach(function (btn) {
      var isLight = resolved === "light";
      btn.setAttribute("aria-pressed", String(isLight));
      btn.setAttribute(
        "aria-label",
        isLight ? "Switch to dark theme" : "Switch to light theme"
      );
      var label = btn.querySelector("[data-theme-label]");
      if (label) {
        label.textContent = isLight ? "Dark" : "Light";
      }
      var icon = btn.querySelector("[data-theme-icon]");
      if (icon) {
        icon.textContent = isLight ? "\u263E" : "\u2600";
      }
    });
  }

  function initTheme() {
    var saved = null;
    try {
      saved = window.localStorage.getItem(THEME_KEY);
    } catch (_err) {
      saved = null;
    }
    var initial =
      saved === "light" || saved === "dark"
        ? saved
        : document.documentElement.getAttribute("data-theme") || "dark";
    applyTheme(initial);

    document.querySelectorAll("[data-theme-toggle]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var current = document.documentElement.getAttribute("data-theme") || "dark";
        var next = current === "light" ? "dark" : "light";
        try {
          window.localStorage.setItem(THEME_KEY, next);
        } catch (_err) {
          /* ignore storage failures */
        }
        applyTheme(next);
      });
    });
  }

  function initMobileNav() {
    var toggle = document.querySelector("[data-nav-toggle]");
    var nav = document.getElementById("primary-nav");
    if (!toggle || !nav) return;

    toggle.addEventListener("click", function () {
      var open = nav.classList.toggle("is-open");
      toggle.setAttribute("aria-expanded", String(open));
    });

    nav.querySelectorAll("a").forEach(function (link) {
      link.addEventListener("click", function () {
        if (nav.classList.contains("is-open")) {
          nav.classList.remove("is-open");
          toggle.setAttribute("aria-expanded", "false");
        }
      });
    });
  }

  function initWaitlistForm() {
    var form = document.getElementById("waitlist-form");
    if (!form) return;

    var statusEl = document.getElementById("waitlist-status");
    var submitBtn = form.querySelector('button[type="submit"]');
    var emailInput = form.querySelector('input[name="email"]');
    var roleInput = form.querySelector('[name="role"]');
    var stackInput = form.querySelector('[name="stack"]');
    var hpInput = form.querySelector('input[name="website"]');

    function setStatus(kind, message) {
      if (!statusEl) return;
      statusEl.className = "form-status is-visible is-" + kind;
      statusEl.textContent = message;
    }

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      var email = emailInput ? emailInput.value.trim() : "";
      if (!email || email.indexOf("@") === -1) {
        setStatus("error", "Please enter a valid work or personal email address.");
        if (emailInput) emailInput.focus();
        return;
      }

      var payload = {
        email: email,
        role: roleInput ? roleInput.value.trim() : "",
        stack: stackInput ? stackInput.value.trim() : "",
        website: hpInput ? hpInput.value : ""
      };

      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.dataset.originalLabel = submitBtn.textContent;
        submitBtn.textContent = "Reserving spot\u2026";
      }

      fetch("/api/waitlist", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Accept": "application/json"
        },
        body: JSON.stringify(payload)
      })
        .then(function (resp) {
          return resp.json().catch(function () {
            return { ok: false, error: "unexpected_response" };
          }).then(function (data) {
            return { status: resp.status, data: data };
          });
        })
        .then(function (result) {
          var data = result.data || {};
          if (result.status === 201 && data.ok) {
            setStatus(
              "success",
              "You\u2019re on the WolfePack Early Access list. We\u2019ll reach out as new invite waves open."
            );
            form.reset();
          } else if (result.status === 200 && data.ok && data.already_registered) {
            setStatus(
              "info",
              "You\u2019re already on the Early Access list \u2014 no need to sign up twice. We have your spot saved."
            );
          } else if (result.status === 200 && data.ok) {
            setStatus(
              "success",
              "Thanks \u2014 your Early Access request has been received."
            );
            form.reset();
          } else if (result.status === 429) {
            setStatus(
              "error",
              "Too many requests in a short window. Please wait a minute and try again."
            );
          } else {
            setStatus(
              "error",
              data.message || "Could not submit your email right now. Please check the address and try again."
            );
          }
        })
        .catch(function () {
          setStatus(
            "error",
            "Network error while contacting the waitlist endpoint. Please try again shortly."
          );
        })
        .finally(function () {
          if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = submitBtn.dataset.originalLabel || "Join Early Access";
          }
        });
    });
  }

  function fallbackCopyText(text) {
    var area = document.createElement("textarea");
    area.value = text;
    area.className = "sr-copy-area";
    area.setAttribute("readonly", "");
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_err) {
      ok = false;
    }
    document.body.removeChild(area);
    return ok;
  }

  function initCopyCodeButtons() {
    var buttons = document.querySelectorAll("[data-copy-code]");
    if (!buttons.length) return;

    buttons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var block = btn.closest(".code-block");
        var codeEl = block ? block.querySelector("pre code") : null;
        if (!codeEl) return;
        var text = codeEl.textContent || "";

        function markCopied() {
          btn.textContent = "Copied!";
          btn.classList.add("is-copied");
          btn.setAttribute("aria-label", "Copied code to clipboard");
          if (btn._copyTimer) {
            window.clearTimeout(btn._copyTimer);
          }
          btn._copyTimer = window.setTimeout(function () {
            btn.textContent = "Copy";
            btn.classList.remove("is-copied");
            btn.setAttribute("aria-label", "Copy code to clipboard");
          }, 2000);
        }

        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
          navigator.clipboard.writeText(text).then(markCopied, function () {
            fallbackCopyText(text);
            markCopied();
          });
        } else {
          fallbackCopyText(text);
          markCopied();
        }
      });
    });
  }

  function initResponsiveToc() {
    var tocDetails = document.querySelectorAll("[data-toc], [data-doc-chapters]");
    if (!tocDetails.length) return;

    var mq = window.matchMedia("(max-width: 1024px)");
    function syncDetailsState() {
      tocDetails.forEach(function (el) {
        if (mq.matches) {
          el.removeAttribute("open");
        } else {
          el.setAttribute("open", "");
        }
      });
    }
    syncDetailsState();
    if (typeof mq.addEventListener === "function") {
      mq.addEventListener("change", syncDetailsState);
    }

    var tocLinks = Array.prototype.slice.call(
      document.querySelectorAll(".toc-list a, .guide-toc-list a")
    );
    if (!tocLinks.length) return;

    tocLinks.forEach(function (link) {
      link.addEventListener("click", function () {
        if (mq.matches) {
          var parentDetails = link.closest("details");
          if (parentDetails) {
            parentDetails.removeAttribute("open");
          }
        }
      });
    });

    if (typeof window.IntersectionObserver !== "function") return;
    var headingMap = new Map();
    tocLinks.forEach(function (link) {
      var href = link.getAttribute("href") || "";
      if (href.charAt(0) === "#") {
        var target = document.getElementById(href.slice(1));
        if (target) {
          headingMap.set(target, link);
        }
      }
    });
    if (!headingMap.size) return;

    var observer = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            tocLinks.forEach(function (a) {
              a.classList.remove("is-active");
            });
            var activeLink = headingMap.get(entry.target);
            if (activeLink) {
              activeLink.classList.add("is-active");
            }
          }
        });
      },
      { rootMargin: "-88px 0px -65% 0px", threshold: 0 }
    );

    headingMap.forEach(function (_link, heading) {
      observer.observe(heading);
    });
  }

  function initEssayToc() {
    if (document.querySelector("[data-toc], [data-doc-chapters]")) return;
    var links = Array.prototype.slice.call(document.querySelectorAll(".guide-toc-list a"));
    if (!links.length || typeof window.IntersectionObserver !== "function") return;
    var map = new Map();
    links.forEach(function (link) {
      var href = link.getAttribute("href") || "";
      if (href.charAt(0) === "#") {
        var target = document.getElementById(href.slice(1));
        if (target) map.set(target, link);
      }
    });
    if (!map.size) return;
    var obs = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            links.forEach(function (a) { a.classList.remove("active"); });
            var active = map.get(entry.target);
            if (active) active.classList.add("active");
          }
        });
      },
      { rootMargin: "-84px 0px -68% 0px", threshold: 0 }
    );
    map.forEach(function (_link, el) { obs.observe(el); });
  }

  function initSiteSearch() {
    var widget = document.querySelector("[data-search-widget]");
    if (!widget) return;

    var input = widget.querySelector("[data-site-search]");
    var clearBtn = widget.querySelector("[data-search-clear]");
    var statusEl = widget.querySelector("[data-search-status]");
    var resultsEl = widget.querySelector("[data-search-results]");
    var pills = Array.prototype.slice.call(widget.querySelectorAll("[data-filter-pill]"));
    var catalog = document.querySelector("[data-catalog-container]");
    var scope = widget.getAttribute("data-search-scope") || "all";

    if (!input || !resultsEl) return;

    var indexEntries = null;
    var indexPromise = null;
    var activeFilter = "all";

    function loadIndex() {
      if (indexEntries) return Promise.resolve(indexEntries);
      if (!indexPromise) {
        indexPromise = fetch("/search-index.json", {
          headers: { Accept: "application/json" }
        })
          .then(function (resp) {
            if (!resp.ok) throw new Error("Failed to load search index");
            return resp.json();
          })
          .then(function (data) {
            indexEntries = Array.isArray(data && data.entries) ? data.entries : [];
            return indexEntries;
          })
          .catch(function () {
            indexEntries = [];
            return indexEntries;
          });
      }
      return indexPromise;
    }

    function applyFilterPill(filterKey) {
      activeFilter = filterKey;
      pills.forEach(function (pill) {
        var key = pill.getAttribute("data-filter-pill");
        var selected = key === filterKey;
        pill.classList.toggle("is-active", selected);
        pill.setAttribute("aria-pressed", String(selected));
      });
      if (!catalog) return;
      catalog.querySelectorAll("[data-filter-section]").forEach(function (sec) {
        var secKey = sec.getAttribute("data-filter-section");
        if (filterKey === "all" || secKey === filterKey) {
          sec.classList.remove("is-hidden");
        } else {
          sec.classList.add("is-hidden");
        }
      });
    }

    pills.forEach(function (pill) {
      pill.addEventListener("click", function () {
        var key = pill.getAttribute("data-filter-pill") || "all";
        if (input.value.trim()) {
          input.value = "";
          renderQuery("");
        }
        applyFilterPill(key);
      });
    });

    function scoreEntry(entry, terms) {
      var title = (entry.title || "").toLowerCase();
      var summary = (entry.summary || "").toLowerCase();
      var category = (entry.category || "").toLowerCase();
      var section = (entry.section || "").toLowerCase();
      var headings = Array.isArray(entry.headings)
        ? entry.headings.join(" ").toLowerCase()
        : "";
      var body = (entry.body || "").toLowerCase();
      var combined = title + " " + category + " " + section + " " + headings + " " + summary + " " + body;

      var score = 0;
      for (var i = 0; i < terms.length; i++) {
        var t = terms[i];
        if (combined.indexOf(t) === -1) return 0;
        if (title.indexOf(t) !== -1) score += 10;
        if (headings.indexOf(t) !== -1) score += 6;
        if (category.indexOf(t) !== -1 || section.indexOf(t) !== -1) score += 5;
        if (summary.indexOf(t) !== -1) score += 4;
        if (body.indexOf(t) !== -1) score += 2;
      }
      if (scope === entry.type) {
        score += 1;
      }
      return score;
    }

    function renderResults(entries, query) {
      while (resultsEl.firstChild) {
        resultsEl.removeChild(resultsEl.firstChild);
      }

      var terms = query
        .toLowerCase()
        .split(/\s+/)
        .filter(function (s) {
          return s.length > 0;
        });

      var scored = [];
      for (var i = 0; i < entries.length; i++) {
        var s = scoreEntry(entries[i], terms);
        if (s > 0) {
          scored.push({ entry: entries[i], score: s });
        }
      }
      scored.sort(function (a, b) {
        return b.score - a.score;
      });

      if (statusEl) {
        statusEl.textContent =
          scored.length === 1
            ? '1 match across blog, docs & pages for "' + query + '"'
            : scored.length + ' matches across blog, docs & pages for "' + query + '"';
      }

      if (!scored.length) {
        var empty = document.createElement("div");
        empty.className = "search-empty";
        empty.textContent =
          'No blog stories or docs matched "' + query + '". Try searching for RTX 5090, Beads, Council, 70ms, or Pack Model.';
        resultsEl.appendChild(empty);
        return;
      }

      scored.forEach(function (item) {
        var entry = item.entry;
        var card = document.createElement("a");
        card.className = "search-result-item";
        card.setAttribute("href", entry.route);

        var meta = document.createElement("div");
        meta.className = "search-result-meta";

        var badge = document.createElement("span");
        var badgeClass = "search-result-badge";
        var badgePrefix = "Blog · ";
        if (entry.type === "doc") {
          badgeClass += " is-doc";
          badgePrefix = "Doc · ";
        } else if (entry.type === "concept") {
          badgeClass += " is-concept";
          badgePrefix = "Concept · ";
        } else if (entry.type === "page") {
          badgeClass += " is-page";
          badgePrefix = "Page · ";
        }
        badge.className = badgeClass;
        badge.textContent =
          badgePrefix +
          (entry.badge || "") +
          (entry.category ? " · " + entry.category : "");

        var timeSpan = document.createElement("span");
        timeSpan.textContent = entry.reading_time || "";

        meta.appendChild(badge);
        meta.appendChild(timeSpan);

        var heading = document.createElement("h3");
        heading.className = "search-result-title";
        heading.textContent = entry.title || "";

        var summary = document.createElement("p");
        summary.className = "search-result-summary";
        summary.textContent = entry.summary || "";

        card.appendChild(meta);
        card.appendChild(heading);
        card.appendChild(summary);
        resultsEl.appendChild(card);
      });
    }

    function renderQuery(raw) {
      var query = raw.trim();
      if (clearBtn) {
        clearBtn.classList.toggle("is-hidden", query.length === 0);
      }
      if (!query) {
        resultsEl.classList.add("is-hidden");
        if (catalog) catalog.classList.remove("is-hidden");
        if (statusEl) statusEl.textContent = "";
        applyFilterPill(activeFilter);
        return;
      }
      if (catalog) catalog.classList.add("is-hidden");
      resultsEl.classList.remove("is-hidden");
      loadIndex().then(function (entries) {
        if (input.value.trim() === query) {
          renderResults(entries, query);
        }
      });
    }

    input.addEventListener("focus", function () {
      loadIndex();
    });

    input.addEventListener("input", function () {
      renderQuery(input.value);
    });

    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") {
        input.value = "";
        renderQuery("");
      }
    });

    if (clearBtn) {
      clearBtn.addEventListener("click", function () {
        input.value = "";
        renderQuery("");
        input.focus();
      });
    }
  }

  function initFounderPawTooltip() {
    var wraps = document.querySelectorAll(".founder-paw-wrap");
    if (!wraps.length) return;

    function closeAll(exceptWrap, dismiss) {
      wraps.forEach(function (w) {
        if (w === exceptWrap) return;
        w.classList.remove("is-open");
        if (dismiss) w.classList.add("is-dismissed");
        var b = w.querySelector(".founder-paw-btn");
        if (b) b.setAttribute("aria-expanded", "false");
      });
    }

    wraps.forEach(function (wrap) {
      var btn = wrap.querySelector(".founder-paw-btn");
      if (!btn) return;

      wrap.addEventListener("pointerenter", function () {
        wrap.classList.remove("is-dismissed");
      });
      wrap.addEventListener("pointerleave", function () {
        wrap.classList.remove("is-dismissed");
      });
      btn.addEventListener("blur", function () {
        wrap.classList.remove("is-dismissed");
      });

      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        var nextOpen = !wrap.classList.contains("is-open");
        closeAll(nextOpen ? wrap : null, false);
        wrap.classList.toggle("is-open", nextOpen);
        wrap.classList.toggle("is-dismissed", !nextOpen);
        btn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
      });
    });

    document.addEventListener("click", function (ev) {
      wraps.forEach(function (wrap) {
        if (!wrap.contains(ev.target)) {
          wrap.classList.remove("is-open", "is-dismissed");
          var b = wrap.querySelector(".founder-paw-btn");
          if (b) b.setAttribute("aria-expanded", "false");
        }
      });
    });

    document.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") return;
      wraps.forEach(function (wrap) {
        var b = wrap.querySelector(".founder-paw-btn");
        var isActive = wrap.classList.contains("is-open") || (b && document.activeElement === b);
        if (isActive) {
          wrap.classList.remove("is-open");
          wrap.classList.add("is-dismissed");
          if (b) {
            b.setAttribute("aria-expanded", "false");
            b.focus();
          }
        }
      });
    });
  }

  function initFounderPhotoSwitcher() {
    var galleries = document.querySelectorAll("[data-hugo-gallery]");
    if (!galleries.length) return;

    function getThemePhoto() {
      var theme = document.documentElement.getAttribute("data-theme") || "dark";
      return theme === "light" ? "beach" : "night";
    }

    galleries.forEach(function (gallery) {
      var buttons = Array.prototype.slice.call(
        gallery.querySelectorAll("[data-hugo-photo-btn]")
      );
      var photos = Array.prototype.slice.call(
        gallery.querySelectorAll("[data-hugo-photo]")
      );
      if (!buttons.length) return;

      var userSelected = gallery.getAttribute("data-user-selected") === "true";

      function setActivePhoto(name, isManual) {
        var resolved = name === "beach" ? "beach" : "night";
        if (isManual) {
          userSelected = true;
          gallery.setAttribute("data-user-selected", "true");
        }
        gallery.setAttribute("data-active-photo", resolved);
        photos.forEach(function (img) {
          img.classList.toggle(
            "is-active",
            img.getAttribute("data-hugo-photo") === resolved
          );
        });
        buttons.forEach(function (btn) {
          var active = btn.getAttribute("data-hugo-photo-btn") === resolved;
          btn.classList.toggle("is-active", active);
          btn.setAttribute("aria-pressed", active ? "true" : "false");
        });
      }

      setActivePhoto(getThemePhoto(), false);

      buttons.forEach(function (btn, index) {
        btn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          setActivePhoto(btn.getAttribute("data-hugo-photo-btn"), true);
        });
        btn.addEventListener("keydown", function (ev) {
          var targetIndex = null;
          if (ev.key === "ArrowRight") {
            targetIndex = (index + 1) % buttons.length;
          } else if (ev.key === "ArrowLeft") {
            targetIndex = (index - 1 + buttons.length) % buttons.length;
          }
          if (targetIndex !== null) {
            ev.preventDefault();
            var targetBtn = buttons[targetIndex];
            setActivePhoto(targetBtn.getAttribute("data-hugo-photo-btn"), true);
            targetBtn.focus();
          }
        });
      });

      if (typeof MutationObserver === "function") {
        var observer = new MutationObserver(function (mutations) {
          if (userSelected) return;
          for (var i = 0; i < mutations.length; i += 1) {
            if (mutations[i].attributeName === "data-theme") {
              setActivePhoto(getThemePhoto(), false);
              break;
            }
          }
        });
        observer.observe(document.documentElement, {
          attributes: true,
          attributeFilter: ["data-theme"]
        });
      }
    });
  }

  function initCommitTicker() {
    var root = document.getElementById("commit-ticker");
    if (!root) return;

    var odometerEl = root.querySelector("[data-ticker-odometer]");
    var deltaEl = root.querySelector("[data-ticker-delta]");
    var cadenceEl = root.querySelector("[data-ticker-cadence]");
    var lastShipEl = root.querySelector("[data-ticker-last-ship-el]");

    var currentCount = parseInt(root.getAttribute("data-ticker-count") || "0", 10);
    if (!Number.isFinite(currentCount) || currentCount < 0) currentCount = 0;

    var deltaTimer = null;
    var flareTimer = null;
    var pollTimer = null;
    var reconnectTimer = null;
    var connectDelayTimer = null;
    var reconnectDelayMs = 5000;
    var es = null;
    var pageClosed = false;

    function formatLocalShipTime(isoStr) {
      if (!isoStr) return "";
      var dt = new Date(isoStr);
      if (Number.isNaN(dt.getTime())) return "";
      try {
        return new Intl.DateTimeFormat(undefined, {
          month: "short",
          day: "numeric",
          hour: "numeric",
          minute: "2-digit",
          timeZoneName: "short",
        }).format(dt);
      } catch (_err) {
        return dt.toLocaleString();
      }
    }

    function updateShipTime(isoStr) {
      if (!isoStr || !lastShipEl) return;
      var formatted = formatLocalShipTime(isoStr);
      if (formatted) {
        lastShipEl.textContent = formatted;
        lastShipEl.setAttribute("datetime", isoStr);
        root.setAttribute("data-ticker-last-ship", isoStr);
      }
    }

    function renderDigits(nextCount, animateChanged) {
      if (!odometerEl) return;
      var prevStr = String(currentCount);
      var nextStr = String(nextCount);
      var maxLen = Math.max(prevStr.length, nextStr.length);
      var prevPadded = prevStr.padStart(maxLen, " ");
      var nextPadded = nextStr.padStart(maxLen, " ");

      var frag = document.createDocumentFragment();
      for (var i = 0; i < nextPadded.length; i += 1) {
        var ch = nextPadded.charAt(i);
        if (ch === " ") continue;
        var span = document.createElement("span");
        span.className = "ticker-digit";
        span.setAttribute("data-digit", ch);
        span.textContent = ch;
        if (animateChanged && prevPadded.charAt(i) !== ch) {
          span.classList.add("is-rolling");
        }
        frag.appendChild(span);
      }
      odometerEl.textContent = "";
      odometerEl.appendChild(frag);
    }

    function triggerFlareAndBadge(delta) {
      root.classList.remove("is-flaring");
      void root.offsetWidth;
      root.classList.add("is-flaring");
      if (flareTimer) window.clearTimeout(flareTimer);
      flareTimer = window.setTimeout(function () {
        root.classList.remove("is-flaring");
      }, 1100);

      if (deltaEl && delta > 0) {
        deltaEl.textContent = "+" + String(delta) + " SHIPPED";
        deltaEl.hidden = false;
        deltaEl.classList.remove("is-visible");
        void deltaEl.offsetWidth;
        deltaEl.classList.add("is-visible");
        if (deltaTimer) window.clearTimeout(deltaTimer);
        deltaTimer = window.setTimeout(function () {
          deltaEl.classList.remove("is-visible");
          deltaEl.hidden = true;
        }, 4200);
      }
    }

    function applyTickerData(payload, isLiveCommit) {
      if (!payload || typeof payload.count !== "number" || !Number.isFinite(payload.count)) {
        return;
      }
      var nextCount = Math.floor(payload.count);
      if (nextCount < currentCount) return;

      var diff = nextCount - currentCount;
      var delta = typeof payload.delta === "number" && payload.delta > 0
        ? Math.floor(payload.delta)
        : diff;

      if (diff > 0) {
        renderDigits(nextCount, true);
        currentCount = nextCount;
        root.setAttribute("data-ticker-count", String(currentCount));
        if (isLiveCommit && delta > 0) {
          triggerFlareAndBadge(delta);
        }
      } else if (isLiveCommit && delta > 0) {
        triggerFlareAndBadge(delta);
      }

      if (typeof payload.commits_per_day === "number" && Number.isFinite(payload.commits_per_day)) {
        var cadStr = payload.commits_per_day.toFixed(1);
        root.setAttribute("data-ticker-cadence", cadStr);
        if (cadenceEl) cadenceEl.textContent = "~" + cadStr + "/day";
      }
      if (typeof payload.last_ship_at === "string" && payload.last_ship_at) {
        updateShipTime(payload.last_ship_at);
      }
    }

    function pollTicker() {
      if (pageClosed || typeof window.fetch !== "function") return;
      window.fetch("/api/ticker", {
        cache: "no-store",
        headers: { Accept: "application/json" },
      })
        .then(function (resp) {
          if (!resp.ok) return null;
          return resp.json();
        })
        .then(function (data) {
          if (data && data.ok) {
            applyTickerData(data, false);
          }
        })
        .catch(function () {});
    }

    function startPolling() {
      root.classList.add("is-polling");
      root.setAttribute("data-ticker-transport", "poll");
      if (pollTimer) return;
      pollTimer = window.setInterval(pollTicker, 60000);
    }

    function stopPolling() {
      root.classList.remove("is-polling");
      if (pollTimer) {
        window.clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    function scheduleReconnect() {
      if (pageClosed || reconnectTimer) return;
      var delay = reconnectDelayMs;
      reconnectDelayMs = Math.min(60000, reconnectDelayMs * 2);
      reconnectTimer = window.setTimeout(function () {
        reconnectTimer = null;
        connectStream();
      }, delay);
    }

    function connectStream() {
      if (pageClosed || typeof window.EventSource !== "function") {
        startPolling();
        return;
      }
      if (es) {
        es.close();
        es = null;
      }
      try {
        es = new window.EventSource("/api/ticker/stream");
      } catch (_err) {
        startPolling();
        scheduleReconnect();
        return;
      }

      es.addEventListener("snapshot", function (ev) {
        stopPolling();
        reconnectDelayMs = 5000;
        root.setAttribute("data-ticker-transport", "sse");
        try {
          applyTickerData(JSON.parse(ev.data), false);
        } catch (_err) {}
      });

      es.addEventListener("commit", function (ev) {
        stopPolling();
        reconnectDelayMs = 5000;
        root.setAttribute("data-ticker-transport", "sse");
        try {
          applyTickerData(JSON.parse(ev.data), true);
        } catch (_err) {}
      });

      es.onerror = function () {
        if (es) {
          es.close();
          es = null;
        }
        startPolling();
        scheduleReconnect();
      };
    }

    // Immediately upgrade the initial baked-in UTC fallback to viewer local timezone.
    updateShipTime(root.getAttribute("data-ticker-last-ship") || "");
    root.setAttribute("data-ticker-transport", "init");

    // Defer SSE open slightly past window load so initial paint and idle checks stay snappy.
    function armStream() {
      if (pageClosed) return;
      connectDelayTimer = window.setTimeout(function () {
        connectDelayTimer = null;
        connectStream();
      }, 650);
    }

    if (document.readyState === "complete") {
      armStream();
    } else {
      window.addEventListener("load", armStream, { once: true });
    }

    window.addEventListener("pagehide", function () {
      pageClosed = true;
      if (connectDelayTimer) window.clearTimeout(connectDelayTimer);
      if (reconnectTimer) window.clearTimeout(reconnectTimer);
      if (pollTimer) window.clearInterval(pollTimer);
      if (deltaTimer) window.clearTimeout(deltaTimer);
      if (flareTimer) window.clearTimeout(flareTimer);
      if (es) {
        es.close();
        es = null;
      }
    });
  }

  function initTermTooltips() {
    var popover = document.getElementById("termTooltip");
    if (!popover) return;

    var activeTrigger = null;
    var hideTimer = null;

    function clearHideTimer() {
      if (hideTimer) {
        window.clearTimeout(hideTimer);
        hideTimer = null;
      }
    }

    function hideTip() {
      clearHideTimer();
      popover.classList.remove("is-open");
      popover.setAttribute("aria-hidden", "true");
      if (activeTrigger) {
        activeTrigger.setAttribute("aria-expanded", "false");
        activeTrigger = null;
      }
    }

    function scheduleHideTip() {
      clearHideTimer();
      hideTimer = window.setTimeout(hideTip, 160);
    }

    function positionTip(el) {
      var rect = el.getBoundingClientRect();
      var popRect = popover.getBoundingClientRect();
      var pad = 12;
      var gap = 8;

      var left = rect.left + (rect.width - popRect.width) / 2;
      if (left < pad) left = pad;
      if (left + popRect.width > window.innerWidth - pad) {
        left = Math.max(pad, window.innerWidth - popRect.width - pad);
      }

      var top = rect.bottom + gap;
      if (top + popRect.height > window.innerHeight - pad) {
        var above = rect.top - popRect.height - gap;
        if (above >= pad) {
          top = above;
        } else {
          top = Math.max(pad, window.innerHeight - popRect.height - pad);
        }
      }

      popover.style.left = Math.round(left) + "px";
      popover.style.top = Math.round(top) + "px";
    }

    function showTip(el) {
      clearHideTimer();
      var termTitle = el.getAttribute("data-term") || el.textContent.trim();
      var termDef = el.getAttribute("data-def") || "";
      var termHref = el.getAttribute("data-href") || "";
      if (!termDef) return;

      if (activeTrigger && activeTrigger !== el) {
        activeTrigger.setAttribute("aria-expanded", "false");
      }
      activeTrigger = el;
      el.setAttribute("aria-expanded", "true");

      while (popover.firstChild) {
        popover.removeChild(popover.firstChild);
      }

      var head = document.createElement("div");
      head.className = "term-popover-head";
      var titleEl = document.createElement("span");
      titleEl.className = "term-popover-title";
      titleEl.textContent = termTitle;
      head.appendChild(titleEl);
      popover.appendChild(head);

      var bodyEl = document.createElement("p");
      bodyEl.className = "term-popover-body";
      bodyEl.textContent = termDef;
      popover.appendChild(bodyEl);

      if (termHref && termHref.charAt(0) === "/") {
        var linkEl = document.createElement("a");
        linkEl.className = "term-popover-link";
        linkEl.setAttribute("href", termHref);
        linkEl.textContent = "Learn more →";
        linkEl.addEventListener("click", hideTip);
        linkEl.addEventListener("focus", clearHideTimer);
        linkEl.addEventListener("blur", scheduleHideTip);
        popover.appendChild(linkEl);
      }

      popover.classList.add("is-open");
      popover.setAttribute("aria-hidden", "false");
      positionTip(el);
    }

    popover.addEventListener("mouseenter", clearHideTimer);
    popover.addEventListener("mouseleave", scheduleHideTip);

    var triggers = document.querySelectorAll(".term[data-def]");
    if (!triggers.length) return;

    Array.prototype.forEach.call(triggers, function (el) {
      var wasOpenBeforePointer = null;
      var lastFocusOpenAt = 0;
      el.setAttribute("aria-expanded", "false");
      el.setAttribute("aria-describedby", "termTooltip");

      el.addEventListener("pointerdown", function () {
        wasOpenBeforePointer = activeTrigger === el && popover.classList.contains("is-open");
      });
      el.addEventListener("mouseenter", function () { showTip(el); });
      el.addEventListener("mouseleave", scheduleHideTip);
      el.addEventListener("focus", function () {
        if (activeTrigger !== el || !popover.classList.contains("is-open")) {
          lastFocusOpenAt = Date.now();
        }
        showTip(el);
      });
      el.addEventListener("blur", scheduleHideTip);
      el.addEventListener("click", function (ev) {
        ev.stopPropagation();
        var pointerWasOpen = wasOpenBeforePointer;
        wasOpenBeforePointer = null;
        if (pointerWasOpen === false) {
          showTip(el);
          return;
        }
        if (pointerWasOpen === null && Date.now() - lastFocusOpenAt < 300) {
          showTip(el);
          return;
        }
        if (activeTrigger === el && popover.classList.contains("is-open")) {
          hideTip();
        } else {
          showTip(el);
        }
      });
    });

    document.addEventListener("click", function (ev) {
      if (!popover.classList.contains("is-open")) return;
      if (popover.contains(ev.target)) return;
      if (activeTrigger && activeTrigger.contains(ev.target)) return;
      hideTip();
    });

    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && popover.classList.contains("is-open")) {
        var prev = activeTrigger;
        hideTip();
        if (prev && popover.contains(document.activeElement)) {
          prev.focus();
        }
      }
    });

    window.addEventListener("scroll", function () {
      if (activeTrigger && popover.classList.contains("is-open")) {
        positionTip(activeTrigger);
      }
    }, { passive: true });

    window.addEventListener("resize", function () {
      if (activeTrigger && popover.classList.contains("is-open")) {
        positionTip(activeTrigger);
      }
    });
  }

  function initUserStoryTabs() {
    var root = document.getElementById("user-stories");
    if (!root) return;
    var tablist = root.querySelector('[role="tablist"]');
    if (!tablist) return;
    var tabs = Array.prototype.slice.call(tablist.querySelectorAll('[role="tab"]'));
    if (!tabs.length) return;

    function activateTab(nextTab, moveFocus) {
      tabs.forEach(function (tab) {
        var selected = tab === nextTab;
        tab.setAttribute("aria-selected", selected ? "true" : "false");
        tab.setAttribute("tabindex", selected ? "0" : "-1");
        tab.classList.toggle("is-active", selected);

        var panelId = tab.getAttribute("aria-controls");
        if (panelId) {
          var panel = document.getElementById(panelId);
          if (panel) {
            if (selected) {
              panel.removeAttribute("hidden");
            } else {
              panel.setAttribute("hidden", "");
            }
          }
        }
      });
      if (moveFocus) {
        nextTab.focus();
      }
    }

    tabs.forEach(function (tab, index) {
      tab.addEventListener("click", function () {
        activateTab(tab, false);
      });
      tab.addEventListener("keydown", function (ev) {
        var targetIndex = null;
        if (ev.key === "ArrowRight") {
          targetIndex = (index + 1) % tabs.length;
        } else if (ev.key === "ArrowLeft") {
          targetIndex = (index - 1 + tabs.length) % tabs.length;
        } else if (ev.key === "Home") {
          targetIndex = 0;
        } else if (ev.key === "End") {
          targetIndex = tabs.length - 1;
        }
        if (targetIndex !== null) {
          ev.preventDefault();
          activateTab(tabs[targetIndex], true);
        }
      });
    });
  }

  // Founder Mode Phase 2 (wp-643.40): lazy copy-editor trigger — normal visitors
  // never load /static/copy-editor.js. Activates only via ?edit=1 (sticky for the
  // session), Ctrl/Cmd+Shift+E, or the __wolfepackEnableCopyEditor() bookmarklet.
  function initCopyEditorLoader() {
    var loaded = false;
    function load() {
      if (loaded) return;
      loaded = true;
      try { window.sessionStorage.setItem("wolfepack-copy-editor", "1"); } catch (_err) {}
      var script = document.createElement("script");
      script.src = "/static/copy-editor.js";
      script.defer = true;
      document.head.appendChild(script);
    }
    window.__wolfepackEnableCopyEditor = load;
    try {
      if (window.sessionStorage.getItem("wolfepack-copy-editor") === "1") { load(); return; }
    } catch (_err) {}
    if (/[?&]edit=1(&|$)/.test(window.location.search)) load();
    document.addEventListener("keydown", function (ev) {
      if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey &&
          ev.key && ev.key.toLowerCase() === "e") {
        ev.preventDefault();
        load();
      }
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initTheme();
    initMobileNav();
    initWaitlistForm();
    initCopyCodeButtons();
    initResponsiveToc();
    initEssayToc();
    initTermTooltips();
    initUserStoryTabs();
    initSiteSearch();
    initFounderPawTooltip();
    initFounderPhotoSwitcher();
    initCommitTicker();
    initCopyEditorLoader();
  });
})();
