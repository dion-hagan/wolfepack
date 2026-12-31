"use strict";

const { contextBridge, ipcRenderer } = require("electron");

const STATUS_CHANNEL = "wolfeden:status-update";

/**
 * Narrow, validated IPC bridge exposed to the renderer as window.wolfedenDesktop.
 * Keeps Electron internals, raw ipcRenderer, and Node globals strictly isolated.
 * Total IPC surface: 6 invoke channels + 1 status event channel (<= 10 per RFC §4.1).
 */
const desktopBridge = Object.freeze({
  notify(payload) {
    if (typeof payload === "string") {
      return ipcRenderer.invoke("wolfeden:notify", { title: "WolfeDen", body: payload });
    }
    if (!payload || typeof payload !== "object") {
      return Promise.resolve({ ok: false, error: "invalid notification payload" });
    }
    const clean = {
      title: typeof payload.title === "string" ? payload.title.slice(0, 120) : "WolfeDen",
      body: typeof payload.body === "string" ? payload.body.slice(0, 500) : "",
      silent: Boolean(payload.silent),
    };
    return ipcRenderer.invoke("wolfeden:notify", clean);
  },

  getVersion() {
    return ipcRenderer.invoke("wolfeden:get-version");
  },

  getSupervisorStatus() {
    return ipcRenderer.invoke("wolfeden:get-supervisor-status");
  },

  toggleAutoStart(enabled) {
    const value = typeof enabled === "boolean" ? enabled : undefined;
    return ipcRenderer.invoke("wolfeden:toggle-auto-start", value);
  },

  openLogsDir() {
    return ipcRenderer.invoke("wolfeden:open-logs-dir");
  },

  checkHealth() {
    return ipcRenderer.invoke("wolfeden:check-health");
  },

  onStatusUpdate(callback) {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, status) => {
      callback(status);
    };
    ipcRenderer.on(STATUS_CHANNEL, listener);
    return () => {
      ipcRenderer.removeListener(STATUS_CHANNEL, listener);
    };
  },
});

contextBridge.exposeInMainWorld("wolfedenDesktop", desktopBridge);
