"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const DEFAULT_HOST = "127.0.0.1";
const DEFAULT_PORT = 4100;
const DEFAULT_MAX_CRASH_RETRIES = 3;
const DEFAULT_BACKOFF_MS = Object.freeze([500, 2000, 5000]);
const DEFAULT_HEALTH_TIMEOUT_MS = 2000;
const DEFAULT_HEALTH_POLL_INTERVAL_MS = 250;
const DEFAULT_MAX_HEALTH_ATTEMPTS = 60;
const DEFAULT_STOP_TIMEOUT_MS = 5000;
const DEFAULT_DIAGNOSTICS_TIMEOUT_MS = 15000;
const MAX_DIAGNOSTICS_BYTES = 64 * 1024;
const DEFAULT_DIAGNOSTICS_ARGS = Object.freeze(["den", "diagnostics"]);
const MAX_LOG_LINES = 200;

const ALLOWED_EXTERNAL_SCHEMES = new Set(["http:", "https:"]);
const ALLOWED_LOOPBACK_HOSTS = new Set(["127.0.0.1", "::1", "localhost"]);

/**
 * Normalize loopback host string strictly to the allowed loopback set
 * ("127.0.0.1", "::1", "localhost"). Any other value falls back to 127.0.0.1.
 */
function normalizeHost(host) {
  const trimmed = typeof host === "string" ? host.trim().toLowerCase() : "";
  if (!ALLOWED_LOOPBACK_HOSTS.has(trimmed)) {
    return DEFAULT_HOST;
  }
  return trimmed;
}

/**
 * Validate and normalize TCP port number.
 */
function normalizePort(port) {
  const n = Number(port);
  if (!Number.isInteger(n) || n < 1 || n > 65535) {
    return DEFAULT_PORT;
  }
  return n;
}

/**
 * Build the canonical loopback origin URL for WolfeDen.
 */
function buildDenOrigin(host = DEFAULT_HOST, port = DEFAULT_PORT) {
  const h = normalizeHost(host);
  const p = normalizePort(port);
  const formattedHost = h.includes(":") && !h.startsWith("[") ? `[${h}]` : h;
  return `http://${formattedHost}:${p}`;
}

/**
 * Return true iff rawUrl is strictly within the local WolfeDen origin
 * (http://<host>:<port>/*) with no embedded credentials.
 */
function isAllowedInternalUrl(rawUrl, host = DEFAULT_HOST, port = DEFAULT_PORT) {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) {
    return false;
  }
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return false;
  }
  if (parsed.protocol !== "http:") {
    return false;
  }
  if (parsed.username || parsed.password) {
    return false;
  }
  const expectedHost = normalizeHost(host).toLowerCase();
  const actualHost = parsed.hostname.replace(/^\[|\]$/g, "").toLowerCase();
  const expectedPort = String(normalizePort(port));
  const actualPort = parsed.port || "80";
  return actualHost === expectedHost && actualPort === expectedPort;
}

/**
 * Return true iff rawUrl uses an explicitly allowlisted external scheme
 * (http: or https:) and has a non-empty hostname.
 */
function isAllowedExternalUrl(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) {
    return false;
  }
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return false;
  }
  if (!ALLOWED_EXTERNAL_SCHEMES.has(parsed.protocol)) {
    return false;
  }
  return Boolean(parsed.hostname);
}

/**
 * Build CLI arguments for `howl den serve` matching packages/howl/internal/cli/den.go.
 */
function buildHowlArgs(options = {}) {
  const host = normalizeHost(options.host);
  const port = normalizePort(options.port);
  const args = [
    "den",
    "serve",
    "--host",
    host,
    "--port",
    String(port),
    "--explicit-host",
  ];
  if (typeof options.defaultCwd === "string" && options.defaultCwd.trim()) {
    args.push("--default-cwd", options.defaultCwd.trim());
  }
  if (Array.isArray(options.extraRunsDirs)) {
    for (const dir of options.extraRunsDirs) {
      if (typeof dir === "string" && dir.trim()) {
        args.push("--extra-runs-dir", dir.trim());
      }
    }
  }
  return args;
}

/**
 * Resolve the `howl` binary path without relying on shell expansion.
 * Precedence: explicit option -> WOLFEPACK_HOWL_BIN -> bundled resources/bin -> PATH "howl".
 */
function resolveHowlBinary(options = {}) {
  if (typeof options.howlBin === "string" && options.howlBin.trim()) {
    return options.howlBin.trim();
  }
  const envBin = typeof process.env.WOLFEPACK_HOWL_BIN === "string"
    ? process.env.WOLFEPACK_HOWL_BIN.trim()
    : "";
  if (envBin) {
    return envBin;
  }
  const platform = options.platform || process.platform;
  const binName = platform === "win32" ? "howl.exe" : "howl";
  const resourcesPath = options.resourcesPath || process.resourcesPath || "";
  const existsImpl = options.existsSyncImpl || fs.existsSync;
  if (resourcesPath) {
    const candidate = path.join(resourcesPath, "bin", binName);
    try {
      if (existsImpl(candidate)) {
        return candidate;
      }
    } catch {
      // Fall through to PATH lookup.
    }
  }
  return "howl";
}

function defaultSleep(ms, signal) {
  return new Promise((resolve) => {
    if (signal && signal.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(() => {
      cleanup();
      resolve();
    }, ms);
    if (typeof timer.unref === "function") {
      timer.unref();
    }
    const onAbort = () => {
      clearTimeout(timer);
      cleanup();
      resolve();
    };
    const cleanup = () => {
      if (signal) {
        signal.removeEventListener("abort", onAbort);
      }
    };
    if (signal) {
      signal.addEventListener("abort", onAbort, { once: true });
    }
  });
}

function safeFetchResponseOk(res) {
  if (!res || typeof res.status !== "number") {
    return false;
  }
  return res.status >= 200 && res.status < 400;
}

const ANSI_ESCAPE_RE = /\x1b\[[0-9;?]*[ -/]*[@-~]/g;

function stripAnsi(text) {
  return String(text || "").replace(ANSI_ESCAPE_RE, "");
}

function createBoundedCollector(maxBytes) {
  const limit = Number.isInteger(maxBytes) && maxBytes > 0 ? maxBytes : MAX_DIAGNOSTICS_BYTES;
  const chunks = [];
  let totalBytes = 0;

  return {
    push(chunk) {
      if (chunk === null || chunk === undefined || totalBytes >= limit) {
        return;
      }
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk), "utf8");
      if (buf.length === 0) {
        return;
      }
      const remaining = limit - totalBytes;
      if (buf.length <= remaining) {
        chunks.push(buf);
        totalBytes += buf.length;
      } else {
        chunks.push(buf.subarray(0, remaining));
        totalBytes = limit;
      }
    },
    toString() {
      if (chunks.length === 0) {
        return "";
      }
      return Buffer.concat(chunks, totalBytes).toString("utf8");
    },
  };
}

function truncateSingleLine(text, maxLen = 180) {
  const collapsed = String(text || "").replace(/\s+/g, " ").trim();
  if (collapsed.length <= maxLen) {
    return collapsed;
  }
  return `${collapsed.slice(0, maxLen - 1).trimEnd()}…`;
}

/**
 * Extract a concise, human-readable single-line summary from a diagnostics
 * command result for desktop notifications. Never throws on empty or non-JSON output.
 */
function buildDiagnosticsSummary(result) {
  try {
    if (!result || typeof result !== "object") {
      return "Diagnostics unavailable.";
    }
    if (result.timedOut) {
      const ms = Number(result.timeoutMs);
      return Number.isFinite(ms) && ms > 0
        ? `Diagnostics timed out after ${ms}ms.`
        : "Diagnostics timed out.";
    }

    const rawStdout = stripAnsi(result.stdout || "").trim();
    const rawStderr = stripAnsi(result.stderr || "").trim();

    if (rawStdout.startsWith("{")) {
      try {
        const parsed = JSON.parse(rawStdout);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          const parts = [];
          if (parsed.den && typeof parsed.den === "object") {
            if (parsed.den.running) {
              const sessions = Number.isFinite(parsed.den.sessions) ? parsed.den.sessions : 0;
              parts.push(`WolfeDen online (${sessions} sessions)`);
            } else {
              parts.push("WolfeDen offline");
            }
          }
          if (parsed.howl && typeof parsed.howl === "object" && parsed.howl.version) {
            parts.push(`howl ${parsed.howl.version}`);
          }
          if (parsed.redaction && typeof parsed.redaction === "object" && Number.isFinite(parsed.redaction.total)) {
            parts.push(`${parsed.redaction.total} redactions`);
          }
          if (parts.length > 0) {
            return truncateSingleLine(parts.join(" · "));
          }
        }
      } catch {
        // Non-JSON or truncated JSON; fall through to line-based extraction.
      }
    }

    if (!result.ok && result.error) {
      return truncateSingleLine(`Diagnostics failed: ${result.error}`);
    }

    const sourceText = result.ok ? rawStdout || rawStderr : rawStderr || rawStdout;
    if (sourceText) {
      const lines = sourceText
        .split(/\r?\n/)
        .map((line) => line.replace(/[│┃║]/g, " ").replace(/\s+/g, " ").trim())
        .filter((line) => line.length > 0 && !/^[┌┐└┘├┤┬┴┼─━═╭╮╰╯+\-\s]+$/.test(line));

      const preferred = lines.find((line) =>
        /\b(online|offline|healthy|unhealthy|error|failed|collected|redactions)\b/i.test(line),
      );
      if (preferred) {
        return truncateSingleLine(preferred);
      }
      if (lines.length > 0) {
        return truncateSingleLine(lines[0]);
      }
    }

    if (result.ok) {
      return "Diagnostics completed successfully.";
    }
    if (typeof result.code === "number") {
      return `Diagnostics failed (exit code ${result.code}).`;
    }
    return "Diagnostics failed.";
  } catch {
    return "Diagnostics completed.";
  }
}

/**
 * Run `howl den diagnostics` with shell:false, windowsHide:true, a hard
 * timeout, and bounded stdout/stderr capture.
 */
function runDiagnostics(options = {}) {
  const howlBin = resolveHowlBinary(options);
  const args = Array.isArray(options.args) && options.args.length > 0
    ? options.args.map((arg) => String(arg))
    : DEFAULT_DIAGNOSTICS_ARGS.slice();
  const timeoutMs = Number.isFinite(options.timeoutMs) && options.timeoutMs > 0
    ? options.timeoutMs
    : DEFAULT_DIAGNOSTICS_TIMEOUT_MS;
  const maxBytes = Number.isInteger(options.maxBytes) && options.maxBytes > 0
    ? options.maxBytes
    : MAX_DIAGNOSTICS_BYTES;
  const platform = options.platform || process.platform;
  const spawnImpl = options.spawnImpl || spawn;

  return new Promise((resolve) => {
    const stdoutBuf = createBoundedCollector(maxBytes);
    const stderrBuf = createBoundedCollector(maxBytes);
    let settled = false;
    let timedOut = false;
    let spawnError = null;
    let exitFallbackTimer = null;
    let proc = null;

    const clearTimers = () => {
      clearTimeout(timeoutTimer);
      if (exitFallbackTimer) {
        clearImmediate(exitFallbackTimer);
        exitFallbackTimer = null;
      }
    };

    const finalize = (code) => {
      if (settled) {
        return;
      }
      settled = true;
      clearTimers();
      const stdout = stdoutBuf.toString();
      const stderr = stderrBuf.toString();
      const normalizedCode = typeof code === "number" ? code : null;
      const error = timedOut
        ? `diagnostics timed out after ${timeoutMs}ms`
        : spawnError;
      const ok = !timedOut && !spawnError && normalizedCode === 0;
      const summary = buildDiagnosticsSummary({
        ok,
        code: normalizedCode,
        timedOut,
        timeoutMs,
        stdout,
        stderr,
        error,
      });
      resolve({
        ok,
        code: normalizedCode,
        timedOut,
        summary,
        stdout,
        stderr,
        error,
      });
    };

    const timeoutTimer = setTimeout(() => {
      timedOut = true;
      if (proc && (proc.exitCode === null || proc.exitCode === undefined)) {
        try {
          if (platform === "win32") {
            const hasPid = Number.isInteger(proc.pid) && proc.pid > 0;
            let taskkillSpawned = false;
            if (hasPid) {
              try {
                const killer = spawnImpl("taskkill", ["/PID", String(proc.pid), "/T", "/F"], {
                  stdio: "ignore",
                  windowsHide: true,
                  shell: false,
                });
                if (killer && typeof killer.on === "function") {
                  killer.on("error", () => {
                    if (proc.exitCode === null || proc.exitCode === undefined) {
                      try {
                        proc.kill();
                      } catch {
                        // Process may already be gone.
                      }
                    }
                  });
                }
                taskkillSpawned = true;
              } catch {
                taskkillSpawned = false;
              }
            }
            if (!taskkillSpawned) {
              proc.kill();
            }
          } else {
            proc.kill("SIGKILL");
          }
        } catch {
          // Process may already be gone.
        }
      }
      finalize(null);
    }, timeoutMs);
    if (typeof timeoutTimer.unref === "function") {
      timeoutTimer.unref();
    }

    try {
      proc = spawnImpl(howlBin, args, {
        stdio: ["ignore", "pipe", "pipe"],
        windowsHide: true,
        shell: false,
      });
    } catch (err) {
      spawnError = err && err.message ? err.message : String(err);
      finalize(null);
      return;
    }

    if (proc.stdout && typeof proc.stdout.on === "function") {
      proc.stdout.on("data", (chunk) => stdoutBuf.push(chunk));
    }
    if (proc.stderr && typeof proc.stderr.on === "function") {
      proc.stderr.on("data", (chunk) => stderrBuf.push(chunk));
    }
    if (typeof proc.on === "function") {
      proc.on("error", (err) => {
        spawnError = err && err.message ? err.message : String(err);
        finalize(null);
      });
      proc.on("close", (code) => {
        finalize(code);
      });
      proc.on("exit", (code) => {
        if (!settled && !exitFallbackTimer) {
          exitFallbackTimer = setImmediate(() => finalize(code));
        }
      });
    } else {
      finalize(0);
    }
  });
}

/**
 * Create a testable WolfeDen supervisor delegating process management to
 * `howl den serve`.
 */
function createSupervisor(options = {}) {
  const host = normalizeHost(options.host);
  const port = normalizePort(options.port);
  const origin = buildDenOrigin(host, port);
  const maxCrashRetries = Number.isInteger(options.maxCrashRetries) && options.maxCrashRetries >= 0
    ? options.maxCrashRetries
    : DEFAULT_MAX_CRASH_RETRIES;
  const backoffMs = Array.isArray(options.backoffMs) && options.backoffMs.length > 0
    ? options.backoffMs.slice()
    : DEFAULT_BACKOFF_MS.slice();
  const healthTimeoutMs = Number.isFinite(options.healthTimeoutMs) && options.healthTimeoutMs > 0
    ? options.healthTimeoutMs
    : DEFAULT_HEALTH_TIMEOUT_MS;
  const healthPollIntervalMs = Number.isFinite(options.healthPollIntervalMs) && options.healthPollIntervalMs >= 0
    ? options.healthPollIntervalMs
    : DEFAULT_HEALTH_POLL_INTERVAL_MS;
  const maxHealthAttempts = Number.isInteger(options.maxHealthAttempts) && options.maxHealthAttempts > 0
    ? options.maxHealthAttempts
    : DEFAULT_MAX_HEALTH_ATTEMPTS;
  const stopTimeoutMs = Number.isFinite(options.stopTimeoutMs) && options.stopTimeoutMs > 0
    ? options.stopTimeoutMs
    : DEFAULT_STOP_TIMEOUT_MS;
  const maxLogLines = Number.isInteger(options.maxLogLines) && options.maxLogLines > 0
    ? options.maxLogLines
    : MAX_LOG_LINES;

  const platform = options.platform || process.platform;
  const spawnImpl = options.spawnImpl || spawn;
  const fetchImpl = options.fetchImpl || globalThis.fetch;
  const sleepImpl = options.sleepImpl || defaultSleep;
  const nowImpl = options.nowImpl || (() => Date.now());
  const onStatusChange = typeof options.onStatusChange === "function" ? options.onStatusChange : null;
  const howlBin = resolveHowlBinary(options);
  const howlArgs = buildHowlArgs({
    host,
    port,
    defaultCwd: options.defaultCwd,
    extraRunsDirs: options.extraRunsDirs,
  });

  let state = "idle";
  let mode = "none"; // "none" | "attached" | "managed"
  let healthy = false;
  let crashCount = 0;
  let restarts = 0;
  let lastError = null;
  let startedAt = null;
  let stopping = false;
  let child = null;
  let childGeneration = 0;
  let sleepAbortController = null;
  let logLines = [];

  function pushLog(stream, chunk) {
    const text = String(chunk || "");
    if (!text) {
      return;
    }
    const lines = text.split(/\r?\n/);
    for (const line of lines) {
      if (!line) {
        continue;
      }
      logLines.push({ ts: nowImpl(), stream, line });
    }
    if (logLines.length > maxLogLines) {
      logLines = logLines.slice(logLines.length - maxLogLines);
    }
  }

  function getStatus() {
    return {
      state,
      mode,
      url: `${origin}/`,
      origin,
      host,
      port,
      pid: child && typeof child.pid === "number" ? child.pid : null,
      crashCount,
      maxCrashRetries,
      restarts,
      lastError,
      startedAt,
      healthy,
      attached: mode === "attached",
    };
  }

  function getRecentLogs() {
    return logLines.slice();
  }

  function emitStatus() {
    if (onStatusChange) {
      try {
        onStatusChange(getStatus());
      } catch {
        // Never allow listener errors to disrupt supervision.
      }
    }
  }

  function setState(nextState, extra = {}) {
    state = nextState;
    if (Object.prototype.hasOwnProperty.call(extra, "mode")) {
      mode = extra.mode;
    }
    if (Object.prototype.hasOwnProperty.call(extra, "healthy")) {
      healthy = Boolean(extra.healthy);
    }
    if (Object.prototype.hasOwnProperty.call(extra, "lastError")) {
      lastError = extra.lastError;
    }
    emitStatus();
  }

  function computeBackoff(attemptIndex) {
    const idx = Math.max(0, Math.min(attemptIndex, backoffMs.length - 1));
    return backoffMs[idx];
  }

  async function abortableSleep(ms) {
    if (stopping || ms <= 0) {
      return;
    }
    const controller = new AbortController();
    sleepAbortController = controller;
    try {
      await sleepImpl(ms, controller.signal);
    } finally {
      if (sleepAbortController === controller) {
        sleepAbortController = null;
      }
    }
  }

  async function fetchWithTimeout(url) {
    if (typeof fetchImpl !== "function") {
      throw new Error("fetch implementation is unavailable");
    }
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), healthTimeoutMs);
    if (typeof timer.unref === "function") {
      timer.unref();
    }
    try {
      return await fetchImpl(url, {
        method: "GET",
        signal: controller.signal,
        headers: { Accept: "application/json" },
      });
    } finally {
      clearTimeout(timer);
    }
  }

  /**
   * Probe /api/health, falling back to /api/config on HTTP 404 (matching howl's
   * HealthCheck contract in packages/howl/internal/den/den.go).
   */
  async function checkHealth() {
    try {
      const res = await fetchWithTimeout(`${origin}/api/health`);
      if (safeFetchResponseOk(res)) {
        healthy = true;
        return { ok: true, status: res.status, endpoint: "/api/health" };
      }
      if (res && res.status === 404) {
        const fb = await fetchWithTimeout(`${origin}/api/config`);
        const ok = safeFetchResponseOk(fb);
        healthy = ok;
        return { ok, status: fb ? fb.status : 0, endpoint: "/api/config" };
      }
      healthy = false;
      return { ok: false, status: res ? res.status : 0, endpoint: "/api/health" };
    } catch (err) {
      healthy = false;
      return {
        ok: false,
        status: 0,
        endpoint: "/api/health",
        error: err && err.message ? err.message : String(err),
      };
    }
  }

  function waitForExit(proc, timeoutMs) {
    return new Promise((resolve) => {
      let settled = false;
      const done = (exited) => {
        if (settled) {
          return;
        }
        settled = true;
        clearTimeout(timer);
        if (typeof proc.removeListener === "function") {
          proc.removeListener("exit", onExit);
          proc.removeListener("close", onExit);
        }
        resolve(exited);
      };
      const onExit = () => done(true);
      const timer = setTimeout(() => done(false), timeoutMs);
      if (typeof timer.unref === "function") {
        timer.unref();
      }
      if (typeof proc.once === "function") {
        proc.once("exit", onExit);
        proc.once("close", onExit);
      } else {
        done(true);
      }
    });
  }

  function waitForTaskkill(killer, timeoutMs) {
    return new Promise((resolve) => {
      if (!killer) {
        resolve(false);
        return;
      }
      if (killer.exitCode !== null && killer.exitCode !== undefined) {
        resolve(killer.exitCode === 0);
        return;
      }
      if (typeof killer.once !== "function") {
        resolve(true);
        return;
      }
      let settled = false;
      const done = (ok) => {
        if (settled) {
          return;
        }
        settled = true;
        clearTimeout(timer);
        if (typeof killer.removeListener === "function") {
          killer.removeListener("error", onError);
          killer.removeListener("exit", onExit);
          killer.removeListener("close", onClose);
        }
        resolve(ok);
      };
      const onError = () => done(false);
      const onExit = (code) => done(code === 0);
      const onClose = (code) => done(code === 0);
      const timer = setTimeout(() => done(false), timeoutMs);
      if (typeof timer.unref === "function") {
        timer.unref();
      }
      killer.once("error", onError);
      killer.once("exit", onExit);
      killer.once("close", onClose);
    });
  }

  async function terminateChild(proc) {
    if (!proc || (proc.exitCode !== null && proc.exitCode !== undefined)) {
      return;
    }
    if (platform === "win32") {
      const hasPid = Number.isInteger(proc.pid) && proc.pid > 0;
      if (!hasPid) {
        const exitPromise = waitForExit(proc, stopTimeoutMs);
        try {
          proc.kill();
        } catch {
          return;
        }
        await exitPromise;
        return;
      }

      let procExited = false;
      const exitPromise = waitForExit(proc, stopTimeoutMs).then((ok) => {
        procExited = ok;
        return ok;
      });
      let killer = null;
      try {
        killer = spawnImpl("taskkill", ["/PID", String(proc.pid), "/T", "/F"], {
          stdio: "ignore",
          windowsHide: true,
          shell: false,
        });
      } catch {
        killer = null;
      }
      const taskkillOk = await waitForTaskkill(killer, stopTimeoutMs);
      if (taskkillOk) {
        const exited = await exitPromise;
        if (exited) {
          return;
        }
      }
      if (!procExited && (proc.exitCode === null || proc.exitCode === undefined)) {
        try {
          proc.kill();
        } catch {
          // Process already gone.
        }
        await exitPromise;
      }
      return;
    }

    const exitPromise = waitForExit(proc, stopTimeoutMs);
    try {
      proc.kill("SIGTERM");
    } catch {
      return;
    }
    const exitedGracefully = await exitPromise;
    if (!exitedGracefully) {
      try {
        proc.kill("SIGKILL");
      } catch {
        // Process already gone.
      }
    }
  }

  function handleUnexpectedExit(gen, reason) {
    if (gen !== childGeneration) {
      return;
    }
    child = null;
    healthy = false;
    if (stopping) {
      return;
    }
    lastError = reason;
    crashCount += 1;
    if (crashCount > maxCrashRetries) {
      pushLog("supervisor", `Crash retry cap (${maxCrashRetries}) exceeded: ${reason}`);
      setState("failed", { healthy: false, lastError: reason });
      return;
    }
    const delayMs = computeBackoff(crashCount - 1);
    pushLog("supervisor", `howl exited unexpectedly (${reason}); retrying in ${delayMs}ms (${crashCount}/${maxCrashRetries})`);
    setState("restarting", { healthy: false, lastError: reason });
    void (async () => {
      await abortableSleep(delayMs);
      if (stopping || gen !== childGeneration) {
        return;
      }
      restarts += 1;
      await spawnAndWaitHealthy();
    })();
  }

  async function spawnAndWaitHealthy() {
    if (stopping) {
      return getStatus();
    }
    childGeneration += 1;
    const gen = childGeneration;
    let exitedDuringBoot = false;
    let exitReason = null;

    setState(crashCount > 0 ? "restarting" : "starting", {
      mode: "managed",
      healthy: false,
      lastError: crashCount > 0 ? lastError : null,
    });

    let proc;
    try {
      proc = spawnImpl(howlBin, howlArgs, {
        stdio: ["ignore", "pipe", "pipe"],
        windowsHide: true,
        shell: false,
      });
    } catch (err) {
      const msg = err && err.message ? err.message : String(err);
      handleUnexpectedExit(gen, `spawn failed: ${msg}`);
      return getStatus();
    }

    child = proc;
    startedAt = nowImpl();

    let exitHandled = false;
    const onChildExit = (reason) => {
      if (exitHandled) {
        return;
      }
      exitHandled = true;
      exitedDuringBoot = true;
      exitReason = reason;
      if (gen === childGeneration && !stopping) {
        handleUnexpectedExit(gen, reason);
      }
    };

    if (proc.stdout && typeof proc.stdout.on === "function") {
      proc.stdout.on("data", (chunk) => pushLog("stdout", chunk));
    }
    if (proc.stderr && typeof proc.stderr.on === "function") {
      proc.stderr.on("data", (chunk) => pushLog("stderr", chunk));
    }
    if (typeof proc.on === "function") {
      proc.on("error", (err) => {
        const msg = err && err.message ? err.message : String(err);
        onChildExit(`process error: ${msg}`);
      });
      proc.on("exit", (code, signal) => {
        onChildExit(`exit code=${code ?? "null"} signal=${signal ?? "none"}`);
      });
    }

    for (let attempt = 1; attempt <= maxHealthAttempts; attempt += 1) {
      if (stopping || gen !== childGeneration || exitedDuringBoot) {
        return getStatus();
      }
      const probe = await checkHealth();
      if (stopping || gen !== childGeneration || exitedDuringBoot) {
        return getStatus();
      }
      if (probe.ok) {
        lastError = null;
        setState("running", { mode: "managed", healthy: true, lastError: null });
        return getStatus();
      }
      if (attempt < maxHealthAttempts) {
        await abortableSleep(healthPollIntervalMs);
      }
    }

    if (!stopping && gen === childGeneration && !exitedDuringBoot) {
      const reason = exitReason || `health check timed out after ${maxHealthAttempts} attempts`;
      const stale = child;
      child = null;
      exitHandled = true;
      await terminateChild(stale);
      handleUnexpectedExit(gen, reason);
    }
    return getStatus();
  }

  /**
   * Start supervising WolfeDen: attach cleanly if an instance is already
   * healthy on origin; otherwise spawn `howl den serve` and poll /api/health.
   */
  async function start() {
    if (state === "running" || state === "attached") {
      return getStatus();
    }
    stopping = false;
    setState("checking", { lastError: null });

    const existing = await checkHealth();
    if (stopping) {
      setState("stopped", { mode: "none", healthy: false });
      return getStatus();
    }
    if (existing.ok) {
      startedAt = nowImpl();
      pushLog("supervisor", `Attached to existing healthy WolfeDen at ${origin}`);
      setState("attached", { mode: "attached", healthy: true, lastError: null });
      return getStatus();
    }

    return spawnAndWaitHealthy();
  }

  /**
   * Gracefully stop supervision. Never kills an externally attached instance.
   */
  async function stop() {
    stopping = true;
    if (sleepAbortController) {
      sleepAbortController.abort();
      sleepAbortController = null;
    }
    setState("stopping");

    const proc = child;
    child = null;
    childGeneration += 1;

    if (mode === "managed" && proc) {
      await terminateChild(proc);
    }

    setState("stopped", { mode: "none", healthy: false });
    return getStatus();
  }

  function runSupervisorDiagnostics(diagOptions = {}) {
    return runDiagnostics({
      howlBin,
      platform,
      spawnImpl,
      ...diagOptions,
    });
  }

  return {
    start,
    stop,
    checkHealth,
    runDiagnostics: runSupervisorDiagnostics,
    getStatus,
    getRecentLogs,
    origin,
    host,
    port,
    howlBin,
    howlArgs: howlArgs.slice(),
  };
}

module.exports = {
  DEFAULT_HOST,
  DEFAULT_PORT,
  DEFAULT_MAX_CRASH_RETRIES,
  DEFAULT_BACKOFF_MS,
  DEFAULT_DIAGNOSTICS_TIMEOUT_MS,
  MAX_DIAGNOSTICS_BYTES,
  ALLOWED_EXTERNAL_SCHEMES,
  MAX_LOG_LINES,
  normalizeHost,
  normalizePort,
  buildDenOrigin,
  isAllowedInternalUrl,
  isAllowedExternalUrl,
  buildHowlArgs,
  resolveHowlBinary,
  buildDiagnosticsSummary,
  runDiagnostics,
  createSupervisor,
};
