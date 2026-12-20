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

  document.addEventListener("DOMContentLoaded", function () {
    initTheme();
    initMobileNav();
    initWaitlistForm();
  });
})();
