"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");

const {
  DEFAULT_BACKOFF_MS,
  DEFAULT_MAX_CRASH_RETRIES,
  MAX_DIAGNOSTICS_BYTES,
  MAX_LOG_LINES,
  buildDenOrigin,
  buildDiagnosticsSummary,
  buildHowlArgs,
  createSupervisor,
  isAllowedExternalUrl,
  isAllowedInternalUrl,
  normalizeHost,
  normalizePort,
  resolveHowlBinary,
  runDiagnostics,
} = require("../src/supervisor");

class FakeChildProcess extends EventEmitter {
  constructor(pid = 4242, options = {}) {
    super();
    this.pid = pid;
    this.stdout = new EventEmitter();
    this.stderr = new EventEmitter();
    this.exitCode = null;
    this.signals = [];
    this.ignoreSigterm = Boolean(options.ignoreSigterm);
  }

  kill(signal = "SIGTERM") {
    this.signals.push(signal);
    if (signal === "SIGKILL" || !this.ignoreSigterm) {
      this.exitCode = signal === "SIGKILL" ? 137 : 0;
      setImmediate(() => {
        this.emit("exit", this.exitCode, signal);
        this.emit("close", this.exitCode, signal);
      });
    }
    return true;
  }
}

async function flushMicrotasks(turns = 10) {
  for (let i = 0; i < turns; i += 1) {
    await new Promise((resolve) => setImmediate(resolve));
  }
}

describe("WolfeDen supervisor", () => {
  it("normalizes hosts, ports, and howl CLI args safely", () => {
    assert.equal(normalizeHost(""), "127.0.0.1");
    assert.equal(normalizeHost("0.0.0.0"), "127.0.0.1");
    assert.equal(normalizeHost("::"), "127.0.0.1");
    assert.equal(normalizeHost("192.168.1.10"), "127.0.0.1");
    assert.equal(normalizeHost("evil.example.com"), "127.0.0.1");
    assert.equal(normalizeHost("127.0.0.1.evil.example"), "127.0.0.1");
    assert.equal(normalizeHost("127.0.0.1"), "127.0.0.1");
    assert.equal(normalizeHost("  127.0.0.1  "), "127.0.0.1");
    assert.equal(normalizeHost("::1"), "::1");
    assert.equal(normalizeHost("  ::1 "), "::1");
    assert.equal(normalizeHost("localhost"), "localhost");
    assert.equal(normalizeHost("  LOCALHOST  "), "localhost");

    assert.equal(normalizePort(0), 4100);
    assert.equal(normalizePort(70000), 4100);
    assert.equal(normalizePort("4205"), 4205);

    assert.equal(buildDenOrigin("0.0.0.0", 4100), "http://127.0.0.1:4100");
    assert.deepEqual(
      buildHowlArgs({ host: "0.0.0.0", port: 4105, defaultCwd: "C:\\work" }),
      ["den", "serve", "--host", "127.0.0.1", "--port", "4105", "--explicit-host", "--default-cwd", "C:\\work"],
    );
  });

  it("resolves howl binary precedence cleanly", () => {
    const prev = process.env.WOLFEPACK_HOWL_BIN;
    try {
      delete process.env.WOLFEPACK_HOWL_BIN;
      assert.equal(resolveHowlBinary({ howlBin: "C:\\custom\\howl.exe" }), "C:\\custom\\howl.exe");

      process.env.WOLFEPACK_HOWL_BIN = "C:\\env\\howl.exe";
      assert.equal(resolveHowlBinary({}), "C:\\env\\howl.exe");

      delete process.env.WOLFEPACK_HOWL_BIN;
      assert.equal(
        resolveHowlBinary({
          platform: "win32",
          resourcesPath: "C:\\app\\resources",
          existsSyncImpl: (p) => p.endsWith("bin\\howl.exe") || p.endsWith("bin/howl.exe"),
        }),
        process.platform === "win32" ? "C:\\app\\resources\\bin\\howl.exe" : "C:\\app\\resources/bin/howl.exe",
      );

      assert.equal(
        resolveHowlBinary({ resourcesPath: "C:\\app\\resources", existsSyncImpl: () => false }),
        "howl",
      );
    } finally {
      if (prev === undefined) {
        delete process.env.WOLFEPACK_HOWL_BIN;
      } else {
        process.env.WOLFEPACK_HOWL_BIN = prev;
      }
    }
  });

  it("attaches to an existing healthy WolfeDen server without spawning or killing it", async () => {
    let spawnCalls = 0;
    const requestedUrls = [];
    const sup = createSupervisor({
      host: "127.0.0.1",
      port: 4100,
      spawnImpl: () => {
        spawnCalls += 1;
        return new FakeChildProcess();
      },
      fetchImpl: async (url) => {
        requestedUrls.push(url);
        return { status: 200 };
      },
    });

    const started = await sup.start();
    assert.equal(started.state, "attached");
    assert.equal(started.mode, "attached");
    assert.equal(started.attached, true);
    assert.equal(started.healthy, true);
    assert.equal(started.url, "http://127.0.0.1:4100/");
    assert.equal(spawnCalls, 0);
    assert.deepEqual(requestedUrls, ["http://127.0.0.1:4100/api/health"]);

    const stopped = await sup.stop();
    assert.equal(stopped.state, "stopped");
    assert.equal(spawnCalls, 0);
  });

  it("spawns howl den serve and polls /api/health until ready", async () => {
    const spawns = [];
    const states = [];
    let healthCalls = 0;

    const sup = createSupervisor({
      host: "127.0.0.1",
      port: 4123,
      howlBin: "howl-test",
      platform: "linux",
      healthPollIntervalMs: 1,
      sleepImpl: async () => {},
      onStatusChange: (s) => states.push(s.state),
      spawnImpl: (bin, args, opts) => {
        const proc = new FakeChildProcess(9001);
        spawns.push({ bin, args, opts, proc });
        return proc;
      },
      fetchImpl: async (url) => {
        assert.equal(url, "http://127.0.0.1:4123/api/health");
        healthCalls += 1;
        if (healthCalls < 4) {
          throw new Error("ECONNREFUSED");
        }
        return { status: 200 };
      },
    });

    const started = await sup.start();
    assert.equal(started.state, "running");
    assert.equal(started.mode, "managed");
    assert.equal(started.pid, 9001);
    assert.equal(started.healthy, true);
    assert.equal(spawns.length, 1);
    assert.equal(spawns[0].bin, "howl-test");
    assert.deepEqual(spawns[0].args, ["den", "serve", "--host", "127.0.0.1", "--port", "4123", "--explicit-host"]);
    assert.equal(spawns[0].opts.shell, false);
    assert.equal(spawns[0].opts.windowsHide, true);
    assert.ok(states.includes("checking"));
    assert.ok(states.includes("starting"));
    assert.equal(states.at(-1), "running");

    // Idempotent second start does not spawn a duplicate supervisor.
    await sup.start();
    assert.equal(spawns.length, 1);

    const stopped = await sup.stop();
    assert.equal(stopped.state, "stopped");
    assert.deepEqual(spawns[0].proc.signals, ["SIGTERM"]);
  });

  it("falls back to /api/config when /api/health returns 404", async () => {
    const seen = [];
    const sup = createSupervisor({
      fetchImpl: async (url) => {
        seen.push(url);
        if (url.endsWith("/api/health")) {
          return { status: 404 };
        }
        return { status: 200 };
      },
    });

    const res = await sup.checkHealth();
    assert.equal(res.ok, true);
    assert.equal(res.endpoint, "/api/config");
    assert.deepEqual(seen, [
      "http://127.0.0.1:4100/api/health",
      "http://127.0.0.1:4100/api/config",
    ]);
  });

  it("restarts on crash with backoff and stops permanently after 3 retries", async () => {
    const children = [];
    const backoffDelays = [];
    const states = [];
    let isUp = false;

    const sup = createSupervisor({
      maxCrashRetries: DEFAULT_MAX_CRASH_RETRIES,
      backoffMs: DEFAULT_BACKOFF_MS,
      healthPollIntervalMs: 1,
      sleepImpl: async (ms) => {
        backoffDelays.push(ms);
      },
      onStatusChange: (s) => states.push(s.state),
      spawnImpl: () => {
        const proc = new FakeChildProcess(1000 + children.length);
        children.push(proc);
        isUp = true;
        return proc;
      },
      fetchImpl: async () => (isUp ? { status: 200 } : { status: 503 }),
    });

    const initial = await sup.start();
    assert.equal(initial.state, "running");
    assert.equal(children.length, 1);

    // Crash 1, 2, 3 -> trigger restarts with [500, 2000, 5000].
    for (let i = 0; i < 3; i += 1) {
      isUp = false;
      children[i].emit("exit", 1, null);
      await flushMicrotasks(20);
      assert.equal(children.length, i + 2);
      assert.equal(sup.getStatus().state, "running");
    }

    assert.deepEqual(backoffDelays, [500, 2000, 5000]);
    assert.equal(sup.getStatus().restarts, 3);
    assert.equal(sup.getStatus().crashCount, 3);

    // Crash 4 -> exceeds retry cap (3), transitions to failed without respawning.
    isUp = false;
    children[3].emit("exit", 2, null);
    await flushMicrotasks(20);

    assert.equal(children.length, 4);
    const failed = sup.getStatus();
    assert.equal(failed.state, "failed");
    assert.equal(failed.crashCount, 4);
    assert.equal(failed.healthy, false);
    assert.ok(failed.lastError.includes("exit code=2"));
    assert.equal(states.at(-1), "failed");
  });

  it("escalates to SIGKILL when managed process ignores SIGTERM", async () => {
    const proc = new FakeChildProcess(7777, { ignoreSigterm: true });
    let firstProbe = true;
    const sup = createSupervisor({
      platform: "linux",
      stopTimeoutMs: 25,
      sleepImpl: async () => {},
      spawnImpl: () => proc,
      fetchImpl: async () => {
        if (firstProbe) {
          firstProbe = false;
          throw new Error("not running yet");
        }
        return { status: 200 };
      },
    });

    await sup.start();
    await sup.stop();
    assert.deepEqual(proc.signals, ["SIGTERM", "SIGKILL"]);
    assert.equal(sup.getStatus().state, "stopped");
  });

  it("terminates managed process tree with taskkill on win32", async () => {
    const spawns = [];
    const childProc = new FakeChildProcess(8123);
    let firstProbe = true;
    const sup = createSupervisor({
      platform: "win32",
      howlBin: "howl-win",
      stopTimeoutMs: 200,
      spawnImpl: (bin, args, opts) => {
        spawns.push({ bin, args, opts });
        if (bin === "taskkill") {
          const killer = new EventEmitter();
          killer.exitCode = null;
          setImmediate(() => {
            killer.exitCode = 0;
            killer.emit("exit", 0, null);
            killer.emit("close", 0, null);
            childProc.exitCode = 0;
            childProc.emit("exit", 0, null);
            childProc.emit("close", 0, null);
          });
          return killer;
        }
        return childProc;
      },
      fetchImpl: async () => {
        if (firstProbe) {
          firstProbe = false;
          throw new Error("not running yet");
        }
        return { status: 200 };
      },
    });

    await sup.start();
    const stopped = await sup.stop();
    assert.equal(stopped.state, "stopped");
    assert.equal(spawns.length, 2);
    assert.equal(spawns[1].bin, "taskkill");
    assert.deepEqual(spawns[1].args, ["/PID", "8123", "/T", "/F"]);
    assert.equal(spawns[1].opts.stdio, "ignore");
    assert.equal(spawns[1].opts.windowsHide, true);
    assert.equal(spawns[1].opts.shell, false);
    assert.deepEqual(childProc.signals, []);
  });

  it("falls back to proc.kill() on win32 when taskkill fails or pid is unavailable", async () => {
    // Case 1: taskkill exits non-zero
    const childWithPid = new FakeChildProcess(9234);
    let firstProbe1 = true;
    const sup1 = createSupervisor({
      platform: "win32",
      howlBin: "howl-win",
      stopTimeoutMs: 100,
      spawnImpl: (bin) => {
        if (bin === "taskkill") {
          const killer = new EventEmitter();
          killer.exitCode = null;
          setImmediate(() => {
            killer.exitCode = 1;
            killer.emit("exit", 1, null);
            killer.emit("close", 1, null);
          });
          return killer;
        }
        return childWithPid;
      },
      fetchImpl: async () => {
        if (firstProbe1) {
          firstProbe1 = false;
          throw new Error("not running yet");
        }
        return { status: 200 };
      },
    });

    await sup1.start();
    await sup1.stop();
    assert.equal(childWithPid.signals.length, 1);

    // Case 2: pid unavailable (null)
    let taskkillCalled = false;
    const childNoPid = new FakeChildProcess(null);
    let firstProbe2 = true;
    const sup2 = createSupervisor({
      platform: "win32",
      howlBin: "howl-win",
      stopTimeoutMs: 100,
      spawnImpl: (bin) => {
        if (bin === "taskkill") {
          taskkillCalled = true;
        }
        return childNoPid;
      },
      fetchImpl: async () => {
        if (firstProbe2) {
          firstProbe2 = false;
          throw new Error("not running yet");
        }
        return { status: 200 };
      },
    });

    await sup2.start();
    await sup2.stop();
    assert.equal(taskkillCalled, false);
    assert.equal(childNoPid.signals.length, 1);
  });

  it("cancels pending restart backoff immediately on graceful stop", async () => {
    const children = [];
    let firstProbe = true;

    const sup = createSupervisor({
      backoffMs: [60000, 60000, 60000],
      spawnImpl: () => {
        const proc = new FakeChildProcess(5000 + children.length);
        children.push(proc);
        return proc;
      },
      fetchImpl: async () => {
        if (firstProbe) {
          firstProbe = false;
          throw new Error("down");
        }
        return { status: 200 };
      },
    });

    await sup.start();
    assert.equal(children.length, 1);

    children[0].emit("exit", 1, null);
    await flushMicrotasks(5);
    assert.equal(sup.getStatus().state, "restarting");

    const stopped = await sup.stop();
    assert.equal(stopped.state, "stopped");
    await flushMicrotasks(5);
    assert.equal(children.length, 1);
  });

  it("caps retained stdout/stderr log buffer cleanly", async () => {
    let firstProbe = true;
    const proc = new FakeChildProcess(3333);
    const sup = createSupervisor({
      platform: "linux",
      maxLogLines: 5,
      spawnImpl: () => proc,
      fetchImpl: async () => {
        if (firstProbe) {
          firstProbe = false;
          throw new Error("down");
        }
        return { status: 200 };
      },
    });

    await sup.start();
    for (let i = 0; i < MAX_LOG_LINES; i += 1) {
      proc.stdout.emit("data", `line-${i}\n`);
    }
    const logs = sup.getRecentLogs();
    assert.equal(logs.length, 5);
    assert.equal(logs[0].line, `line-${MAX_LOG_LINES - 5}`);
    assert.equal(logs[4].line, `line-${MAX_LOG_LINES - 1}`);
    await sup.stop();
  });
});

describe("diagnostics runner", () => {
  it("runs howl den diagnostics with shell:false and windowsHide:true on success", async () => {
    const spawns = [];
    const res = await runDiagnostics({
      howlBin: "howl-diag",
      platform: "win32",
      spawnImpl: (bin, args, opts) => {
        const proc = new FakeChildProcess(5150);
        spawns.push({ bin, args, opts, proc });
        setImmediate(() => {
          proc.stdout.emit(
            "data",
            "\x1b[36m┌──────────────┐\x1b[0m\n" +
            "│ \x1b[32monline at http://127.0.0.1:4100/ (2 sessions)\x1b[0m │\n" +
            "└──────────────┘\n",
          );
          proc.exitCode = 0;
          proc.emit("exit", 0, null);
          proc.emit("close", 0, null);
        });
        return proc;
      },
    });

    assert.equal(spawns.length, 1);
    assert.equal(spawns[0].bin, "howl-diag");
    assert.deepEqual(spawns[0].args, ["den", "diagnostics"]);
    assert.equal(spawns[0].opts.shell, false);
    assert.equal(spawns[0].opts.windowsHide, true);
    assert.deepEqual(spawns[0].opts.stdio, ["ignore", "pipe", "pipe"]);

    assert.equal(res.ok, true);
    assert.equal(res.code, 0);
    assert.equal(res.timedOut, false);
    assert.equal(res.error, null);
    assert.ok(res.summary.includes("online at http://127.0.0.1:4100/ (2 sessions)"));
    assert.ok(!res.summary.includes("\x1b["));
  });

  it("exposes runDiagnostics on the supervisor using its resolved howl binary", async () => {
    const spawns = [];
    const sup = createSupervisor({
      howlBin: "howl-sup",
      platform: "linux",
      spawnImpl: (bin, args, opts) => {
        const proc = new FakeChildProcess(6060);
        spawns.push({ bin, args, opts });
        setImmediate(() => {
          proc.stdout.emit(
            "data",
            JSON.stringify({
              howl: { version: "1.5.0" },
              den: { running: false },
              redaction: { total: 3 },
            }),
          );
          proc.exitCode = 0;
          proc.emit("close", 0, null);
        });
        return proc;
      },
    });

    const res = await sup.runDiagnostics({ args: ["den", "diagnostics", "--json"] });
    assert.equal(spawns.length, 1);
    assert.equal(spawns[0].bin, "howl-sup");
    assert.deepEqual(spawns[0].args, ["den", "diagnostics", "--json"]);
    assert.equal(spawns[0].opts.shell, false);
    assert.equal(spawns[0].opts.windowsHide, true);
    assert.equal(res.ok, true);
    assert.equal(res.summary, "WolfeDen offline · howl 1.5.0 · 3 redactions");
  });

  it("handles non-zero exit codes and spawn errors cleanly", async () => {
    const nonZero = await runDiagnostics({
      howlBin: "howl-fail",
      spawnImpl: () => {
        const proc = new FakeChildProcess(7070);
        setImmediate(() => {
          proc.stderr.emit("data", "error: diagnostics bundle failed\n");
          proc.exitCode = 2;
          proc.emit("close", 2, null);
        });
        return proc;
      },
    });
    assert.equal(nonZero.ok, false);
    assert.equal(nonZero.code, 2);
    assert.equal(nonZero.timedOut, false);
    assert.equal(nonZero.error, null);
    assert.ok(nonZero.summary.includes("diagnostics bundle failed"));

    const spawnErr = await runDiagnostics({
      howlBin: "missing-howl",
      spawnImpl: () => {
        throw new Error("ENOENT");
      },
    });
    assert.equal(spawnErr.ok, false);
    assert.equal(spawnErr.code, null);
    assert.equal(spawnErr.timedOut, false);
    assert.equal(spawnErr.error, "ENOENT");
    assert.ok(spawnErr.summary.includes("ENOENT"));
  });

  it("enforces hard timeout and terminates a hung diagnostics process", async () => {
    const proc = new FakeChildProcess(8080);
    const res = await runDiagnostics({
      howlBin: "howl-hang",
      platform: "linux",
      timeoutMs: 25,
      spawnImpl: () => proc,
    });

    assert.equal(res.ok, false);
    assert.equal(res.code, null);
    assert.equal(res.timedOut, true);
    assert.ok(res.error.includes("timed out"));
    assert.ok(res.summary.includes("timed out"));
    assert.deepEqual(proc.signals, ["SIGKILL"]);
  });

  it("kills full process tree via taskkill on win32 timeout (and falls back if taskkill throws)", async () => {
    const proc = new FakeChildProcess(8181);
    const spawns = [];
    const res = await runDiagnostics({
      howlBin: "howl-hang-win",
      platform: "win32",
      timeoutMs: 25,
      spawnImpl: (bin, args, opts) => {
        spawns.push({ bin, args, opts });
        if (bin === "taskkill") {
          return new FakeChildProcess(9999);
        }
        return proc;
      },
    });

    assert.equal(res.ok, false);
    assert.equal(res.code, null);
    assert.equal(res.timedOut, true);
    assert.ok(res.error.includes("timed out"));
    assert.equal(spawns.length, 2);
    assert.equal(spawns[1].bin, "taskkill");
    assert.deepEqual(spawns[1].args, ["/PID", String(proc.pid), "/T", "/F"]);
    assert.equal(spawns[1].opts.shell, false);
    assert.equal(spawns[1].opts.windowsHide, true);
    assert.deepEqual(proc.signals, []);

    const fallbackProc = new FakeChildProcess(8282);
    const fallbackRes = await runDiagnostics({
      howlBin: "howl-hang-win-fallback",
      platform: "win32",
      timeoutMs: 25,
      spawnImpl: (bin) => {
        if (bin === "taskkill") {
          throw new Error("taskkill unavailable");
        }
        return fallbackProc;
      },
    });
    assert.equal(fallbackRes.timedOut, true);
    assert.deepEqual(fallbackProc.signals, ["SIGTERM"]);
  });

  it("caps stdout and stderr capture cleanly to the byte limit", async () => {
    const res = await runDiagnostics({
      howlBin: "howl-loud",
      spawnImpl: () => {
        const proc = new FakeChildProcess(9090);
        setImmediate(() => {
          const bigChunk = "A".repeat(MAX_DIAGNOSTICS_BYTES + 4096);
          proc.stdout.emit("data", bigChunk);
          proc.stderr.emit("data", "B".repeat(MAX_DIAGNOSTICS_BYTES + 2048));
          proc.exitCode = 0;
          proc.emit("close", 0, null);
        });
        return proc;
      },
    });

    assert.equal(res.ok, true);
    assert.equal(Buffer.byteLength(res.stdout, "utf8"), MAX_DIAGNOSTICS_BYTES);
    assert.equal(Buffer.byteLength(res.stderr, "utf8"), MAX_DIAGNOSTICS_BYTES);
  });

  it("builds safe summaries for empty, JSON, and non-JSON results without throwing", () => {
    assert.equal(buildDiagnosticsSummary(null), "Diagnostics unavailable.");
    assert.equal(buildDiagnosticsSummary(undefined), "Diagnostics unavailable.");
    assert.equal(buildDiagnosticsSummary({ ok: true, stdout: "", stderr: "" }), "Diagnostics completed successfully.");
    assert.equal(buildDiagnosticsSummary({ ok: false, code: 1, stdout: "", stderr: "" }), "Diagnostics failed (exit code 1).");
    assert.equal(buildDiagnosticsSummary({ ok: true, stdout: "{truncated json" }), "{truncated json");
    assert.equal(
      buildDiagnosticsSummary({
        ok: true,
        stdout: JSON.stringify({
          den: { running: true, sessions: 4 },
          howl: { version: "1.5.0" },
          redaction: { total: 0 },
        }),
      }),
      "WolfeDen online (4 sessions) · howl 1.5.0 · 0 redactions",
    );
  });
});

describe("URL security allowlists", () => {
  it("allows only http: and https: external URLs", () => {
    assert.equal(isAllowedExternalUrl("https://github.com/dion-hagan/wolfepack"), true);
    assert.equal(isAllowedExternalUrl("http://example.com/docs"), true);

    const blocked = [
      "",
      null,
      undefined,
      "not-a-url",
      "javascript:alert(1)",
      "JAVASCRIPT:alert(1)",
      "data:text/html,<script>alert(1)</script>",
      "file:///C:/Windows/System32/cmd.exe",
      "vbscript:msgbox(1)",
      "ms-msdt:/id PCWDiagnostic",
      "ftp://example.com/file",
      "mailto:test@example.com",
    ];
    for (const candidate of blocked) {
      assert.equal(isAllowedExternalUrl(candidate), false, `expected blocked: ${String(candidate)}`);
    }
  });

  it("restricts internal BrowserWindow navigation strictly to http://127.0.0.1:<port>", () => {
    assert.equal(isAllowedInternalUrl("http://127.0.0.1:4100/", "127.0.0.1", 4100), true);
    assert.equal(isAllowedInternalUrl("http://127.0.0.1:4100/mobile?tab=health", "127.0.0.1", 4100), true);

    const blocked = [
      "",
      "https://127.0.0.1:4100/",
      "http://127.0.0.1:4101/",
      "http://localhost:4100/",
      "http://127.0.0.1.evil.example:4100/",
      "http://user:pass@127.0.0.1:4100/",
      "file:///C:/code/index.html",
      "javascript:void(0)",
    ];
    for (const candidate of blocked) {
      assert.equal(
        isAllowedInternalUrl(candidate, "127.0.0.1", 4100),
        false,
        `expected blocked internal URL: ${candidate}`,
      );
    }
  });
});
