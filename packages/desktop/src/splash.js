"use strict";

(function () {
  const badge = document.getElementById("statusBadge");
  const detail = document.getElementById("statusDetail");
  const spinner = document.getElementById("spinner");
  const actions = document.getElementById("actions");
  const openLogsBtn = document.getElementById("openLogsBtn");

  const copy = {
    checking: "Checking for an existing healthy WolfeDen…",
    starting: "Launching local howl reverse proxy supervisor…",
    restarting: "Supervisor exited; restarting with backoff…",
    attached: "Connected to existing WolfeDen instance.",
    running: "WolfeDen is ready. Opening workspace…",
    stopping: "Shutting down cleanly…",
    stopped: "Supervisor stopped.",
    failed: "Unable to start WolfeDen after retries. Open logs to inspect.",
  };

  function render(st) {
    if (!st || typeof st !== "object") {
      return;
    }
    const state = st.state || "idle";
    badge.textContent = state;
    badge.classList.remove("ok", "failed");
    if (state === "running" || state === "attached") {
      badge.classList.add("ok");
      spinner.classList.add("hidden");
      actions.classList.remove("visible");
    } else if (state === "failed") {
      badge.classList.add("failed");
      spinner.classList.add("hidden");
      actions.classList.add("visible");
    } else {
      spinner.classList.remove("hidden");
      actions.classList.remove("visible");
    }
    detail.textContent = st.lastError && state === "failed"
      ? copy.failed + " (" + st.lastError + ")"
      : (copy[state] || "Preparing WolfeDen…");
  }

  if (window.wolfedenDesktop) {
    openLogsBtn.addEventListener("click", function () {
      window.wolfedenDesktop.openLogsDir();
    });
    window.wolfedenDesktop.onStatusUpdate(render);
    window.wolfedenDesktop.getSupervisorStatus().then(render).catch(function () {});
  }
})();
