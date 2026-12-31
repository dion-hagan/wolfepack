"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const {
  resolvePlatformLogsDir,
  detectLocalInferenceHint,
  shouldKeepAliveOnAllWindowsClosed,
  formatHowlBinaryCandidates,
} = require("../src/platform");

const HOME = "/home/tester";

function existsSet(paths) {
  const set = new Set(paths);
  return (candidate) => set.has(candidate);
}

describe("WolfeDen platform helpers (wp-kzl.3)", () => {
  it("resolves macOS logs dir preferring ~/Library/Logs/WolfeDen", () => {
    const libraryLogs = path.join(HOME, "Library", "Logs", "WolfeDen");
    const wolfepackLogs = path.join(HOME, ".wolfepack", "logs");

    assert.equal(
      resolvePlatformLogsDir({
        platform: "darwin",
        homeDir: HOME,
        env: {},
        existsSyncImpl: existsSet([libraryLogs]),
      }),
      libraryLogs,
    );

    assert.equal(
      resolvePlatformLogsDir({
        platform: "darwin",
        homeDir: HOME,
        env: {},
        existsSyncImpl: existsSet([wolfepackLogs]),
      }),
      wolfepackLogs,
    );

    // Nothing exists yet: return the preferred path for the caller to create.
    assert.equal(
      resolvePlatformLogsDir({
        platform: "darwin",
        homeDir: HOME,
        env: {},
        existsSyncImpl: existsSet([]),
      }),
      libraryLogs,
    );
  });

  it("resolves Linux logs dir via XDG_STATE_HOME with ~/.wolfepack fallback", () => {
    const xdgLogs = path.join("/run/user/1000/state", "wolfepack", "logs");
    const wolfepackLogs = path.join(HOME, ".wolfepack", "logs");

    assert.equal(
      resolvePlatformLogsDir({
        platform: "linux",
        homeDir: HOME,
        env: { XDG_STATE_HOME: "/run/user/1000/state" },
        existsSyncImpl: existsSet([xdgLogs]),
      }),
      xdgLogs,
    );

    // XDG set but empty, legacy dir exists: fall back to ~/.wolfepack/logs.
    assert.equal(
      resolvePlatformLogsDir({
        platform: "linux",
        homeDir: HOME,
        env: { XDG_STATE_HOME: "/run/user/1000/state" },
        existsSyncImpl: existsSet([wolfepackLogs]),
      }),
      wolfepackLogs,
    );

    // XDG set, nothing exists: prefer the XDG path.
    assert.equal(
      resolvePlatformLogsDir({
        platform: "linux",
        homeDir: HOME,
        env: { XDG_STATE_HOME: "/run/user/1000/state" },
        existsSyncImpl: existsSet([]),
      }),
      xdgLogs,
    );

    // No XDG_STATE_HOME: ~/.wolfepack/logs when it exists...
    assert.equal(
      resolvePlatformLogsDir({
        platform: "linux",
        homeDir: HOME,
        env: {},
        existsSyncImpl: existsSet([wolfepackLogs]),
      }),
      wolfepackLogs,
    );

    // ...and as the default when nothing exists.
    assert.equal(
      resolvePlatformLogsDir({
        platform: "linux",
        homeDir: HOME,
        env: {},
        existsSyncImpl: existsSet([]),
      }),
      wolfepackLogs,
    );
  });

  it("resolves Windows logs dir preferring ~/.wolfepack/logs over ~/.claude/logs", () => {
    const wolfepackLogs = path.join(HOME, ".wolfepack", "logs");
    const claudeLogs = path.join(HOME, ".claude", "logs");

    assert.equal(
      resolvePlatformLogsDir({
        platform: "win32",
        homeDir: HOME,
        env: {},
        existsSyncImpl: existsSet([wolfepackLogs, claudeLogs]),
      }),
      wolfepackLogs,
    );

    assert.equal(
      resolvePlatformLogsDir({
        platform: "win32",
        homeDir: HOME,
        env: {},
        existsSyncImpl: existsSet([claudeLogs]),
      }),
      claudeLogs,
    );

    assert.equal(
      resolvePlatformLogsDir({
        platform: "win32",
        homeDir: HOME,
        env: {},
        existsSyncImpl: existsSet([]),
      }),
      wolfepackLogs,
    );
  });

  it("hints Apple Silicon Metal for darwin arm64 (and aarch64 alias)", () => {
    for (const arch of ["arm64", "aarch64", " ARM64 "]) {
      const hint = detectLocalInferenceHint({ platform: "darwin", arch });
      assert.equal(hint.backend, "apple-silicon-metal");
      assert.equal(hint.recommendedEngine, "mlx / llama.cpp Metal");
      assert.ok(Array.isArray(hint.notes) && hint.notes.length >= 1);
    }
  });

  it("hints Metal for non-Apple-Silicon Macs but notes the MLX limit", () => {
    const hint = detectLocalInferenceHint({ platform: "darwin", arch: "x64", hasMetal: true });
    assert.equal(hint.backend, "apple-silicon-metal");
    assert.equal(hint.recommendedEngine, "mlx / llama.cpp Metal");
    assert.ok(hint.notes.some((note) => note.includes("MLX requires Apple Silicon")));
  });

  it("hints NVIDIA CUDA when nvidia-smi is reported", () => {
    const hint = detectLocalInferenceHint({ platform: "linux", arch: "x64", hasNvidiaSmi: true });
    assert.equal(hint.backend, "nvidia-cuda");
    assert.equal(hint.recommendedEngine, "basalt / vLLM CUDA");
  });

  it("falls back to cloud-or-cpu with no accelerator reported", () => {
    const winHint = detectLocalInferenceHint({ platform: "win32", arch: "x64" });
    assert.equal(winHint.backend, "cpu-fallback");
    assert.equal(winHint.recommendedEngine, "cloud-or-cpu");

    const linuxHint = detectLocalInferenceHint({ platform: "linux", arch: "x64" });
    assert.equal(linuxHint.backend, "cpu-fallback");
    assert.equal(linuxHint.recommendedEngine, "cloud-or-cpu");
    assert.ok(linuxHint.notes.some((note) => note.includes("CUDA")));
  });

  it("prioritizes Apple Silicon over NVIDIA and stays deterministic", () => {
    const both = detectLocalInferenceHint({
      platform: "darwin",
      arch: "arm64",
      hasNvidiaSmi: true,
      hasMetal: true,
    });
    assert.equal(both.backend, "apple-silicon-metal");

    const first = detectLocalInferenceHint({ platform: "win32", arch: "x64" });
    const second = detectLocalInferenceHint({ platform: "win32", arch: "x64" });
    assert.deepEqual(first, second);
    assert.match(first.notes[0], /platform=win32 arch=x64 nvidia-smi=no metal=no/);
  });

  it("keeps the app alive on macOS or whenever a tray is active", () => {
    assert.equal(shouldKeepAliveOnAllWindowsClosed("darwin"), true);
    assert.equal(shouldKeepAliveOnAllWindowsClosed("linux", { trayActive: true }), true);
    assert.equal(shouldKeepAliveOnAllWindowsClosed("win32", { trayActive: true }), true);
    assert.equal(shouldKeepAliveOnAllWindowsClosed("linux", { tray: {} }), true);
    assert.equal(shouldKeepAliveOnAllWindowsClosed("linux"), false);
    assert.equal(shouldKeepAliveOnAllWindowsClosed("win32"), false);
    assert.equal(shouldKeepAliveOnAllWindowsClosed("linux", {}), false);
  });

  it("formats Windows howl candidates from resources, repo, PATH and bare fallback", () => {
    const resources = path.join("/opt", "wolfe", "resources");
    const resourcesBin = path.join(resources, "bin", "howl.exe");
    const repoBin = path.join("/repo", "packages", "howl", "bin", "howl.exe");
    const pathBin = path.join("/usr", "local", "bin", "howl.exe");

    const candidates = formatHowlBinaryCandidates({
      platform: "win32",
      resourcesPath: resources,
      repoRoot: "/repo",
      pathEnv: "/usr/bin;/usr/local/bin;/usr/bin",
      existsSyncImpl: existsSet([resourcesBin, repoBin, pathBin]),
    });

    assert.deepEqual(candidates, [
      { source: "resources", binName: "howl.exe", path: resourcesBin },
      { source: "repo", binName: "howl.exe", path: repoBin },
      { source: "path", binName: "howl.exe", path: pathBin },
      { source: "path-fallback", binName: "howl.exe", path: "howl.exe" },
    ]);
  });

  it("formats POSIX howl candidates with a colon-separated PATH", () => {
    const repoBin = path.join("/repo", "packages", "howl", "bin", "howl");
    const pathDir = "/usr/local/bin";
    const pathBin = path.join(pathDir, "howl");

    const candidates = formatHowlBinaryCandidates({
      platform: "darwin",
      resourcesPath: "",
      repoRoot: "/repo",
      pathEnv: `/usr/bin:${pathDir}`,
      existsSyncImpl: existsSet([repoBin, pathBin]),
    });

    assert.deepEqual(candidates, [
      { source: "repo", binName: "howl", path: repoBin },
      { source: "path", binName: "howl", path: pathBin },
      { source: "path-fallback", binName: "howl", path: "howl" },
    ]);

    const linuxCandidates = formatHowlBinaryCandidates({
      platform: "linux",
      repoRoot: "/repo",
      pathEnv: "",
      existsSyncImpl: existsSet([]),
    });
    assert.deepEqual(linuxCandidates, [
      { source: "path-fallback", binName: "howl", path: "howl" },
    ]);
  });
});