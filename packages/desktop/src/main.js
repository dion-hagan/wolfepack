"use strict";

const {
  app,
  BrowserWindow,
  ipcMain,
  Menu,
  Notification,
  Tray,
  nativeImage,
  session,
  shell,
} = require("electron");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const {
  DEFAULT_HOST,
  DEFAULT_PORT,
  buildDenOrigin,
  createSupervisor,
  isAllowedExternalUrl,
  isAllowedInternalUrl,
  normalizeHost,
  normalizePort,
} = require("./supervisor");

// Minimal 16x16 Warm Obsidian + Amber dot PNG fallback so Tray always renders
// cleanly even before packaged .ico assets are generated.
const FALLBACK_TRAY_ICON_DATA_URL =
  "data:image/png;base64," +
  "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAKklEQVR42mNg" +
  "GAWjYBSMAiKAwYHh////jIxs////Z2RkYGBkYGAABQQAqL4F+d8nL8UAAAAASUVORK5CYII=";

const STATUS_CHANNEL = "wolfeden:status-update";

const DEN_HOST = normalizeHost(process.env.WOLFEDEN_HOST || DEFAULT_HOST);
const DEN_PORT = normalizePort(process.env.WOLFEDEN_PORT || DEFAULT_PORT);
const DEN_ORIGIN = buildDenOrigin(DEN_HOST, DEN_PORT);
const IS_SANDBOX = process.env.WOLFEDEN_SANDBOX === "1";
const SPLASH_PATH = path.join(__dirname, "splash.html");
const SPLASH_URL = pathToFileURL(SPLASH_PATH).href;

let mainWindow = null;
let tray = null;
let isQuitting = false;
let supervisor = null;
let loadedDenUi = false;
let diagnosticsInFlight = false;

function resolveLogsDir() {
  const wolfepackLogs = path.join(os.homedir(), ".wolfepack", "logs");
  if (fs.existsSync(wolfepackLogs)) {
    return wolfepackLogs;
  }
  const claudeHome = (process.env.CLAUDE_HOME || "").trim() || path.join(os.homedir(), ".claude");
  const claudeLogs = path.join(claudeHome, "logs");
  if (fs.existsSync(claudeLogs)) {
    return claudeLogs;
  }
  fs.mkdirSync(wolfepackLogs, { recursive: true });
  return wolfepackLogs;
}

function isFirstRun() {
  const marker = path.join(os.homedir(), ".wolfepack", "onboarding-complete.json");
  const legacyCfg = path.join(os.homedir(), ".claude", "wolfeden.json");
  return !fs.existsSync(marker) && !fs.existsSync(legacyCfg);
}

function buildInitialDenUrl() {
  const base = `${DEN_ORIGIN}/`;
  return isFirstRun() ? `${base}?onboarding=1` : base;
}

function isTrustedSender(event) {
  const frameUrl = event && event.senderFrame ? event.senderFrame.url : "";
  if (!frameUrl) {
    return false;
  }
  return frameUrl === SPLASH_URL || isAllowedInternalUrl(frameUrl, DEN_HOST, DEN_PORT);
}

function getAutoStartEnabled() {
  if (IS_SANDBOX) {
    return false;
  }
  try {
    const settings = app.getLoginItemSettings();
    return Boolean(settings && settings.openAtLogin);
  } catch {
    return false;
  }
}

function setAutoStartEnabled(enabled) {
  if (IS_SANDBOX) {
    return {
      ok: false,
      enabled: false,
      error: "auto-start disabled in sandbox mode",
    };
  }
  try {
    app.setLoginItemSettings({ openAtLogin: Boolean(enabled) });
    updateTrayMenu();
    return { ok: true, enabled: getAutoStartEnabled() };
  } catch (err) {
    return {
      ok: false,
      enabled: getAutoStartEnabled(),
      error: err && err.message ? err.message : String(err),
    };
  }
}

function showNotification(title, body, silent = false, onClick = null) {
  try {
    if (!Notification.isSupported()) {
      return { ok: false, error: "notifications not supported" };
    }
    const n = new Notification({
      title: String(title || "WolfeDen").slice(0, 120),
      body: String(body || "").slice(0, 500),
      silent: Boolean(silent),
    });
    n.on("click", () => {
      if (typeof onClick === "function") {
        onClick();
        return;
      }
      showMainWindow();
    });
    n.show();
    return { ok: true };
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : String(err) };
  }
}

function handleExternalUrl(rawUrl) {
  if (!isAllowedExternalUrl(rawUrl)) {
    return false;
  }
  void shell.openExternal(rawUrl);
  return true;
}

function showMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    createMainWindow();
  }
  if (mainWindow.isMinimized()) {
    mainWindow.restore();
  }
  mainWindow.show();
  mainWindow.focus();
}

function broadcastStatus(status) {
  if (mainWindow && !mainWindow.isDestroyed() && mainWindow.webContents) {
    mainWindow.webContents.send(STATUS_CHANNEL, status);
  }
  updateTrayMenu(status);
  if (
    mainWindow &&
    !mainWindow.isDestroyed() &&
    !loadedDenUi &&
    (status.state === "running" || status.state === "attached")
  ) {
    loadedDenUi = true;
    void mainWindow.loadURL(buildInitialDenUrl());
  }
}

function getAppIconCandidates() {
  const candidates = [];
  if (process.resourcesPath) {
    candidates.push(path.join(process.resourcesPath, "icon.ico"));
    candidates.push(path.join(process.resourcesPath, "icon.png"));
  }
  candidates.push(path.join(__dirname, "..", "build", "icon.ico"));
  candidates.push(path.join(__dirname, "..", "build", "icon.png"));
  return candidates;
}

function resolveAppIconPath() {
  for (const candidate of getAppIconCandidates()) {
    try {
      if (fs.existsSync(candidate)) {
        return candidate;
      }
    } catch {
      // Ignore unreadable candidate and continue fallback chain.
    }
  }
  return null;
}

function createAppIcon() {
  for (const candidate of getAppIconCandidates()) {
    try {
      if (!fs.existsSync(candidate)) {
        continue;
      }
      const img = nativeImage.createFromPath(candidate);
      if (img && !img.isEmpty()) {
        return img;
      }
    } catch {
      // Ignore unreadable or corrupt candidate and continue fallback chain.
    }
  }
  return undefined;
}

function createTrayIcon() {
  const appIcon = createAppIcon();
  if (appIcon) {
    return appIcon;
  }
  return nativeImage.createFromDataURL(FALLBACK_TRAY_ICON_DATA_URL);
}

function updateTrayMenu(statusOverride) {
  if (!tray) {
    return;
  }
  const st = statusOverride || (supervisor ? supervisor.getStatus() : { state: "idle" });
  const autoStart = getAutoStartEnabled();
  const stateLabel = st.state ? `Status: ${st.state}` : "Status: idle";

  const contextMenu = Menu.buildFromTemplate([
    { label: stateLabel, enabled: false },
    { type: "separator" },
    {
      label: "Open WolfeDen",
      click: () => showMainWindow(),
    },
    {
      label: "Open First-Run Guide",
      click: () => {
        showMainWindow();
        if (mainWindow && !mainWindow.isDestroyed()) {
          loadedDenUi = true;
          void mainWindow.loadURL(`${DEN_ORIGIN}/?onboarding=1`);
        }
      },
    },
    {
      label: "Check Health",
      click: () => {
        if (!supervisor) {
          return;
        }
        void supervisor.checkHealth().then((result) => {
          const msg = result.ok
            ? `WolfeDen is healthy at ${DEN_ORIGIN} (${result.status})`
            : `WolfeDen health check failed (${result.status || result.error || "unreachable"})`;
          showNotification("WolfeDen Health", msg);
        });
      },
    },
    {
      label: "Run Diagnostics",
      click: () => {
        if (!supervisor || diagnosticsInFlight) {
          return;
        }
        diagnosticsInFlight = true;
        void supervisor.runDiagnostics()
          .then((result) => {
            showNotification(
              "WolfeDen Diagnostics",
              result && result.summary ? result.summary : "Diagnostics finished.",
              false,
              () => {
                void shell.openPath(resolveLogsDir());
              },
            );
          })
          .catch((err) => {
            showNotification(
              "WolfeDen Diagnostics",
              `Diagnostics failed: ${err && err.message ? err.message : String(err)}`,
            );
          })
          .finally(() => {
            diagnosticsInFlight = false;
          });
      },
    },
    {
      label: "Open Logs / Diagnostics",
      click: () => {
        void shell.openPath(resolveLogsDir());
      },
    },
    {
      label: "Start on Login",
      type: "checkbox",
      enabled: !IS_SANDBOX,
      checked: IS_SANDBOX ? false : autoStart,
      click: (menuItem) => {
        setAutoStartEnabled(Boolean(menuItem.checked));
      },
    },
    { type: "separator" },
    {
      label: "Quit WolfeDen",
      click: () => {
        isQuitting = true;
        app.quit();
      },
    },
  ]);

  tray.setToolTip(`WolfeDen — ${st.state || "idle"} (${DEN_ORIGIN})`);
  tray.setContextMenu(contextMenu);
}

function createTray() {
  if (tray) {
    return tray;
  }
  tray = new Tray(createTrayIcon());
  tray.on("click", () => showMainWindow());
  tray.on("double-click", () => showMainWindow());
  updateTrayMenu();
  return tray;
}

function configureNavigationGuards(win) {
  const { webContents } = win;

  webContents.on("will-navigate", (event, targetUrl) => {
    if (targetUrl === SPLASH_URL || isAllowedInternalUrl(targetUrl, DEN_HOST, DEN_PORT)) {
      return;
    }
    event.preventDefault();
    handleExternalUrl(targetUrl);
  });

  webContents.on("will-redirect", (event, targetUrl) => {
    if (targetUrl === SPLASH_URL || isAllowedInternalUrl(targetUrl, DEN_HOST, DEN_PORT)) {
      return;
    }
    event.preventDefault();
    handleExternalUrl(targetUrl);
  });

  webContents.setWindowOpenHandler(({ url }) => {
    handleExternalUrl(url);
    return { action: "deny" };
  });
}

function createMainWindow() {
  const appIcon = createAppIcon();
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 960,
    minHeight: 640,
    title: IS_SANDBOX ? "WolfeDen (First-Run Sandbox)" : "WolfeDen",
    icon: appIcon,
    backgroundColor: "#161311",
    show: false,
    autoHideMenuBar: true,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
      webviewTag: false,
      allowRunningInsecureContent: false,
      preload: path.join(__dirname, "preload.js"),
    },
  });

  configureNavigationGuards(mainWindow);

  mainWindow.once("ready-to-show", () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.show();
    }
  });

  mainWindow.on("close", (event) => {
    if (!isQuitting && !IS_SANDBOX) {
      event.preventDefault();
      mainWindow.hide();
    }
  });

  mainWindow.on("closed", () => {
    mainWindow = null;
  });

  loadedDenUi = false;
  void mainWindow.loadFile(SPLASH_PATH);
  return mainWindow;
}

function registerPermissionPolicy() {
  session.defaultSession.setPermissionRequestHandler((webContents, permission, callback) => {
    const pageUrl = webContents ? webContents.getURL() : "";
    if (permission === "notifications" && isAllowedInternalUrl(pageUrl, DEN_HOST, DEN_PORT)) {
      callback(true);
      return;
    }
    callback(false);
  });
}

function registerIpcHandlers() {
  ipcMain.handle("wolfeden:notify", (event, payload) => {
    if (!isTrustedSender(event)) {
      return { ok: false, error: "unauthorized sender" };
    }
    const title = payload && typeof payload.title === "string" ? payload.title : "WolfeDen";
    const body = payload && typeof payload.body === "string" ? payload.body : "";
    const silent = Boolean(payload && payload.silent);
    return showNotification(title, body, silent);
  });

  ipcMain.handle("wolfeden:get-version", (event) => {
    if (!isTrustedSender(event)) {
      return null;
    }
    return app.getVersion();
  });

  ipcMain.handle("wolfeden:get-supervisor-status", (event) => {
    if (!isTrustedSender(event)) {
      return null;
    }
    return supervisor ? supervisor.getStatus() : null;
  });

  ipcMain.handle("wolfeden:toggle-auto-start", (event, enabled) => {
    if (!isTrustedSender(event)) {
      return { ok: false, error: "unauthorized sender" };
    }
    const target = typeof enabled === "boolean" ? enabled : !getAutoStartEnabled();
    return setAutoStartEnabled(target);
  });

  ipcMain.handle("wolfeden:open-logs-dir", async (event) => {
    if (!isTrustedSender(event)) {
      return { ok: false, error: "unauthorized sender" };
    }
    const dir = resolveLogsDir();
    const err = await shell.openPath(dir);
    return err ? { ok: false, error: err, path: dir } : { ok: true, path: dir };
  });

  ipcMain.handle("wolfeden:check-health", async (event) => {
    if (!isTrustedSender(event)) {
      return { ok: false, status: 0, error: "unauthorized sender" };
    }
    return supervisor ? supervisor.checkHealth() : { ok: false, status: 0 };
  });
}

function initApp() {
  const customUserData = (process.env.WOLFEDEN_ELECTRON_USER_DATA || "").trim();
  if (customUserData) {
    app.setPath("userData", path.resolve(customUserData));
  }

  const gotLock = app.requestSingleInstanceLock();
  if (!gotLock) {
    app.quit();
    return;
  }

  app.on("second-instance", () => {
    showMainWindow();
  });

  app.on("window-all-closed", () => {
    // In sandbox mode, exit cleanly when the window closes instead of hiding in the tray.
    if (isQuitting || IS_SANDBOX) {
      app.quit();
    }
  });

  app.on("activate", () => {
    showMainWindow();
  });

  app.on("before-quit", (event) => {
    if (isQuitting && !supervisor) {
      return;
    }
    isQuitting = true;
    if (supervisor) {
      event.preventDefault();
      const sup = supervisor;
      supervisor = null;
      void sup.stop().finally(() => {
        app.quit();
      });
    }
  });

  void app.whenReady().then(() => {
    registerPermissionPolicy();
    registerIpcHandlers();

    supervisor = createSupervisor({
      host: DEN_HOST,
      port: DEN_PORT,
      onStatusChange: (status) => broadcastStatus(status),
    });

    createMainWindow();
    createTray();

    void supervisor.start();
  });
}

initApp();
