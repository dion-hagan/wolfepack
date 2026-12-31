"use strict";

// Cross-platform helpers for the WolfeDen desktop shell (wp-kzl.3 M2).
// Pure Node stdlib only: no child_process, no shell execution, no network.
// Every function accepts injected options (platform, homeDir, env, existsImpl)
// so callers and tests stay hermetic; defaults fall back to the real runtime.

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const SUPPORTED_PLATFORMS = Object.freeze(["darwin", "linux", "win32"]);

// Repo root derived from this file: packages/desktop/src -> ../../..
const DEFAULT_REPO_ROOT = path.resolve(__dirname, "..", "..", "..");

function normalizePlatform(value) {
  if (typeof value !== "string") {
    return process.platform;
  }
  const trimmed = value.trim().toLowerCase();
  if (!trimmed) {
    return process.platform;
  }
  return trimmed;
}

function safeExists(existsImpl, candidate) {
  try {
    return Boolean(existsImpl(candidate));
  } catch {
    return false;
  }
}

/**
 * Resolve the platform-appropriate logs directory for WolfeDen.
 *
 * - darwin:  ~/Library/Logs/WolfeDen preferred, ~/.wolfepack/logs fallback.
 * - linux:   $XDG_STATE_HOME/wolfepack/logs preferred when set,
 *            ~/.wolfepack/logs fallback.
 * - win32 (and anything else): ~/.wolfepack/logs preferred, ~/.claude/logs fallback.
 *
 * Returns the first candidate that already exists; when none exist, returns
 * the platform-preferred path so the caller can create it. Never creates or
 * modifies anything itself.
 */
function resolvePlatformLogsDir(options = {}) {
  const platform = normalizePlatform(options.platform);
  const homeDir = typeof options.homeDir === "string" && options.homeDir.trim()
    ? options.homeDir.trim()
    : os.homedir();
  const env = options.env && typeof options.env === "object" ? options.env : process.env;
  const existsImpl = typeof options.existsSyncImpl === "function" ? options.existsSyncImpl : fs.existsSync;

  const wolfepackLogs = path.join(homeDir, ".wolfepack", "logs");
  const claudeLogs = path.join(homeDir, ".claude", "logs");

  if (platform === "darwin") {
    const libraryLogs = path.join(homeDir, "Library", "Logs", "WolfeDen");
    if (safeExists(existsImpl, libraryLogs)) {
      return libraryLogs;
    }
    if (safeExists(existsImpl, wolfepackLogs)) {
      return wolfepackLogs;
    }
    return libraryLogs;
  }

  if (platform === "linux") {
    const xdgStateHome = typeof env.XDG_STATE_HOME === "string" ? env.XDG_STATE_HOME.trim() : "";
    const xdgLogs = xdgStateHome ? path.join(xdgStateHome, "wolfepack", "logs") : "";
    if (xdgLogs && safeExists(existsImpl, xdgLogs)) {
      return xdgLogs;
    }
    if (safeExists(existsImpl, wolfepackLogs)) {
      return wolfepackLogs;
    }
    return xdgLogs || wolfepackLogs;
  }

  // win32 and any unrecognized platform: ~/.wolfepack/logs first.
  if (safeExists(existsImpl, wolfepackLogs)) {
    return wolfepackLogs;
  }
  if (safeExists(existsImpl, claudeLogs)) {
    return claudeLogs;
  }
  return wolfepackLogs;
}

/**
 * Deterministic local-inference hint from plain probe facts. Zero execution:
 * the caller supplies { platform, arch, hasNvidiaSmi, hasMetal } and gets a
 * recommendation back.
 *
 * Precedence: Apple Silicon (darwin/arm64) > Metal-capable Mac > NVIDIA CUDA
 * > CPU/cloud fallback. Backend names and engine strings are a fixed enum:
 *   backend:           "apple-silicon-metal" | "nvidia-cuda" | "cpu-fallback"
 *   recommendedEngine: "mlx / llama.cpp Metal" | "basalt / vLLM CUDA" | "cloud-or-cpu"
 */
function detectLocalInferenceHint(options = {}) {
  const platform = normalizePlatform(options.platform);
  const rawArch = typeof options.arch === "string" ? options.arch.trim().toLowerCase() : "";
  const arch = rawArch === "aarch64" ? "arm64" : rawArch || process.arch;
  const hasNvidiaSmi = Boolean(options.hasNvidiaSmi);
  const hasMetal = Boolean(options.hasMetal);

  const notes = [
    `Detected platform=${platform} arch=${arch} nvidia-smi=${hasNvidiaSmi ? "yes" : "no"} metal=${hasMetal ? "yes" : "no"}.`,
  ];

  if (platform === "darwin" && arch === "arm64") {
    notes.push("Apple Silicon Mac detected: Metal is the fastest local backend (MLX or llama.cpp with Metal).");
    return {
      backend: "apple-silicon-metal",
      recommendedEngine: "mlx / llama.cpp Metal",
      notes,
    };
  }

  if (platform === "darwin" && hasMetal) {
    notes.push("Metal-capable non-Apple-Silicon Mac: llama.cpp Metal may work, but MLX requires Apple Silicon.");
    return {
      backend: "apple-silicon-metal",
      recommendedEngine: "mlx / llama.cpp Metal",
      notes,
    };
  }

  if (hasNvidiaSmi) {
    notes.push("NVIDIA GPU reported via nvidia-smi: the Basalt/vLLM CUDA engine is recommended.");
    return {
      backend: "nvidia-cuda",
      recommendedEngine: "basalt / vLLM CUDA",
      notes,
    };
  }

  notes.push("No local GPU accelerator reported: fall back to CPU inference or a cloud provider.");
  if (platform === "linux") {
    notes.push("Install NVIDIA drivers/CUDA toolkit, or configure a cloud provider, to enable GPU acceleration.");
  }
  return {
    backend: "cpu-fallback",
    recommendedEngine: "cloud-or-cpu",
    notes,
  };
}

/**
 * Policy helper: should the app keep running (tray/menu-bar resident) when
 * all windows close? True on macOS by convention, and true anywhere when a
 * tray is active; false otherwise (the window close quits the app).
 */
function shouldKeepAliveOnAllWindowsClosed(platform = process.platform, options = {}) {
  const normalized = normalizePlatform(platform);
  if (normalized === "darwin") {
    return true;
  }
  const opts = options && typeof options === "object" ? options : {};
  if (opts.trayActive === true || Boolean(opts.tray)) {
    return true;
  }
  return false;
}

/**
 * Build the ordered list of `howl` binary candidates for the platform:
 * packaged resources/bin, the repo packages/howl/bin directory, then every
 * existing match on PATH. Ends with the bare binary name so the process
 * launcher can still resolve it through PATH as a last resort.
 * Existence-filtered where a probe implementation is available; never
 * executes anything.
 *
 * Each entry: { source: "resources" | "repo" | "path" | "path-fallback",
 *               binName, path }.
 */
function formatHowlBinaryCandidates(options = {}) {
  const platform = normalizePlatform(options.platform);
  const binName = platform === "win32" ? "howl.exe" : "howl";
  const existsImpl = typeof options.existsSyncImpl === "function" ? options.existsSyncImpl : fs.existsSync;
  const env = options.env && typeof options.env === "object" ? options.env : process.env;

  const candidates = [];
  const seen = new Set();
  const add = (source, candidatePath) => {
    if (!candidatePath || seen.has(candidatePath)) {
      return;
    }
    seen.add(candidatePath);
    candidates.push({ source, binName, path: candidatePath });
  };

  const resourcesPath = typeof options.resourcesPath === "string" && options.resourcesPath.trim()
    ? options.resourcesPath.trim()
    : (typeof process.resourcesPath === "string" ? process.resourcesPath : "");
  if (resourcesPath) {
    const candidate = path.join(resourcesPath, "bin", binName);
    if (safeExists(existsImpl, candidate)) {
      add("resources", candidate);
    }
  }

  const repoRoot = typeof options.repoRoot === "string" && options.repoRoot.trim()
    ? options.repoRoot.trim()
    : DEFAULT_REPO_ROOT;
  const repoCandidate = path.join(repoRoot, "packages", "howl", "bin", binName);
  if (safeExists(existsImpl, repoCandidate)) {
    add("repo", repoCandidate);
  }

  const rawPathEnv = typeof options.pathEnv === "string"
    ? options.pathEnv
    : (env.PATH || env.Path || "");
  const separator = platform === "win32" ? ";" : ":";
  for (const dir of String(rawPathEnv).split(separator)) {
    const trimmedDir = dir.trim();
    if (!trimmedDir) {
      continue;
    }
    const full = path.join(trimmedDir, binName);
    if (safeExists(existsImpl, full)) {
      add("path", full);
    }
  }

  // Last resort: bare name so the process launcher resolves it through PATH itself.
  add("path-fallback", binName);
  return candidates;
}

module.exports = {
  SUPPORTED_PLATFORMS,
  resolvePlatformLogsDir,
  detectLocalInferenceHint,
  shouldKeepAliveOnAllWindowsClosed,
  formatHowlBinaryCandidates,
};