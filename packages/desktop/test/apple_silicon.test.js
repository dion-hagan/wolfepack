"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const {
  SETUP_PLAN_SCHEMA,
  classifyUnifiedMemoryTier,
  buildAppleSiliconSetupPlan,
  formatSetupSummaryLines,
} = require("../src/apple_silicon");

const GIB = 1024 * 1024 * 1024;

describe("Apple Silicon unified-memory inference advisor (wp-kzl.3 Slice 2A)", () => {
  it("classifies every unified-memory tier boundary and preserves >= 4 GB macOS headroom", () => {
    const cases = [
      {
        gb: 8,
        tier: "entry",
        slots: 1,
        contextK: 32,
        budgetGb: 4,
        engine: "mlx-lm / llama.cpp Metal (small 7B-14B quant)",
        modelClass: "7B-14B Q4",
      },
      {
        gb: 16,
        tier: "standard",
        slots: 1,
        contextK: 64,
        budgetGb: 11.2,
        engine: "mlx-lm / llama.cpp Metal",
        modelClass: "14B-32B Q4",
      },
      {
        gb: 24,
        tier: "pro",
        slots: 2,
        contextK: 128,
        budgetGb: 16.8,
        engine: "mlx-lm / llama.cpp Metal",
        modelClass: "35B MoE Q4 (e.g. Qwen4-35B-A3B)",
      },
      {
        gb: 36,
        tier: "pro",
        slots: 2,
        contextK: 128,
        budgetGb: 25.2,
        engine: "mlx-lm / llama.cpp Metal",
        modelClass: "35B MoE Q4 (e.g. Qwen4-35B-A3B)",
      },
      {
        gb: 48,
        tier: "max",
        slots: 2,
        contextK: 256,
        budgetGb: 33.6,
        engine: "mlx-lm / llama.cpp Metal",
        modelClass: "35B MoE Q4-Q8 or 70B Q4",
      },
      {
        gb: 64,
        tier: "max",
        slots: 2,
        contextK: 256,
        budgetGb: 44.8,
        engine: "mlx-lm / llama.cpp Metal",
        modelClass: "35B MoE Q4-Q8 or 70B Q4",
      },
      {
        gb: 96,
        tier: "ultra",
        slots: 4,
        contextK: 256,
        budgetGb: 67.2,
        engine: "mlx-lm / llama.cpp Metal",
        modelClass: "70B+ Q4-Q8 or multi-slot 35B MoE",
      },
      {
        gb: 128,
        tier: "ultra",
        slots: 4,
        contextK: 256,
        budgetGb: 89.6,
        engine: "mlx-lm / llama.cpp Metal",
        modelClass: "70B+ Q4-Q8 or multi-slot 35B MoE",
      },
    ];

    for (const tc of cases) {
      const result = classifyUnifiedMemoryTier(tc.gb * GIB);
      assert.equal(result.tier, tc.tier, `${tc.gb} GB tier`);
      assert.equal(result.totalMemoryGb, tc.gb, `${tc.gb} GB totalMemoryGb`);
      assert.equal(result.safeGpuBudgetGb, tc.budgetGb, `${tc.gb} GB safeGpuBudgetGb`);
      assert.ok(result.totalMemoryGb - result.safeGpuBudgetGb >= 4, `${tc.gb} GB keeps >= 4 GB for macOS`);
      assert.equal(result.maxConcurrentSlots, tc.slots, `${tc.gb} GB maxConcurrentSlots`);
      assert.equal(result.recommendedContextK, tc.contextK, `${tc.gb} GB recommendedContextK`);
      assert.equal(result.recommendedEngine, tc.engine, `${tc.gb} GB recommendedEngine`);
      assert.equal(result.recommendedModelClass, tc.modelClass, `${tc.gb} GB recommendedModelClass`);
      assert.ok(Object.isFrozen(result));
    }

    // Extreme low memory floors safeGpuBudgetGb at 0 instead of going negative.
    const tiny = classifyUnifiedMemoryTier(2 * GIB);
    assert.equal(tiny.tier, "entry");
    assert.equal(tiny.safeGpuBudgetGb, 0);
  });

  it("returns safe unknown fallback for invalid unified-memory inputs", () => {
    const invalidInputs = [
      NaN,
      Infinity,
      -Infinity,
      0,
      -1,
      -48 * GIB,
      true,
      false,
      "48",
      null,
      undefined,
      {},
      [],
    ];

    for (const value of invalidInputs) {
      const result = classifyUnifiedMemoryTier(value);
      assert.equal(result.tier, "unknown");
      assert.equal(result.totalMemoryGb, null);
      assert.equal(result.safeGpuBudgetGb, null);
      assert.equal(result.maxConcurrentSlots, 1);
      assert.equal(result.recommendedContextK, 32);
      assert.ok(Object.isFrozen(result));
    }
  });

  it("detects Apple Silicon M1-M4 chip families across arm64 and aarch64", () => {
    const chips = [
      { cpuModel: "Apple M1", expected: "M1" },
      { cpuModel: "Apple M2 Pro", expected: "M2" },
      { cpuModel: "Apple M3 Max", expected: "M3" },
      { cpuModel: "Apple M4 Pro", expected: "M4" },
      { cpuModel: "apple m4 ultra", expected: "M4" },
    ];

    for (const tc of chips) {
      for (const arch of ["arm64", "aarch64", " ARM64 "]) {
        const plan = buildAppleSiliconSetupPlan({
          platform: "darwin",
          arch,
          cpuModel: tc.cpuModel,
          totalMemoryBytes: 48 * GIB,
          hasHomebrew: true,
          hasMlx: true,
        });
        assert.equal(plan.schema, SETUP_PLAN_SCHEMA);
        assert.equal(plan.isAppleSilicon, true);
        assert.equal(plan.chipFamily, tc.expected);
        assert.equal(plan.recommendedBackend, "apple-silicon-metal");
        assert.equal(plan.memoryTier.tier, "max");
        assert.equal(plan.maxConcurrentSlots, 2);
        assert.equal(plan.recommendedContextK, 256);
        assert.equal(plan.safeGpuBudgetGb, 33.6);
      }
    }

    // Generic arm64 without M-series string in cpuModel.
    const generic = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Unknown ARM CPU",
      totalMemoryBytes: 24 * GIB,
      hasHomebrew: true,
      hasMlx: true,
    });
    assert.equal(generic.isAppleSilicon, true);
    assert.equal(generic.chipFamily, "Apple Silicon");
    assert.ok(generic.warnings.some((w) => w.includes("Exact M-series chip family")));
  });

  it("generates accurate steps for missing vs pre-installed engines and Homebrew", () => {
    // Nothing installed: includes Homebrew, MLX-LM, llama.cpp, Ollama, and howl doctor.
    const fresh = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M4 Pro",
      totalMemoryBytes: 48 * GIB,
      hasHomebrew: false,
      hasMlx: false,
      hasOllama: false,
      hasLlamaServer: false,
      packwireEnabled: false,
    });
    assert.deepEqual(fresh.installedEngines, []);
    assert.deepEqual(
      fresh.steps.map((s) => s.id),
      ["install-homebrew", "install-mlx-lm", "install-llama-cpp", "install-ollama", "verify-doctor"],
    );
    assert.equal(fresh.steps.find((s) => s.id === "install-homebrew").optional, false);
    assert.equal(fresh.steps.find((s) => s.id === "install-mlx-lm").optional, false);
    assert.equal(fresh.steps.find((s) => s.id === "install-llama-cpp").optional, true);
    assert.equal(fresh.steps.find((s) => s.id === "install-ollama").optional, true);
    assert.ok(fresh.warnings.some((w) => w.includes("No local inference engine detected")));

    // Homebrew + MLX + llama-server present, only Ollama missing.
    const partial = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M4 Pro",
      totalMemoryBytes: 48 * GIB,
      hasHomebrew: true,
      hasMlx: true,
      hasOllama: false,
      hasLlamaServer: true,
    });
    assert.deepEqual(partial.installedEngines, ["mlx-lm", "llama-server"]);
    assert.deepEqual(partial.steps.map((s) => s.id), ["install-ollama", "verify-doctor"]);

    // All three engines installed, even without Homebrew flag: no install steps emitted.
    const complete = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M4 Max",
      totalMemoryBytes: 128 * GIB,
      hasHomebrew: false,
      hasMlx: true,
      hasOllama: true,
      hasLlamaServer: true,
    });
    assert.deepEqual(complete.installedEngines, ["mlx-lm", "ollama", "llama-server"]);
    assert.deepEqual(complete.steps.map((s) => s.id), ["verify-doctor"]);
    assert.equal(complete.maxConcurrentSlots, 4);
  });

  it("emits PackWire LAN compute node hints and freezes the returned schema", () => {
    const enabled = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M4 Pro",
      totalMemoryBytes: 48 * GIB,
      hasHomebrew: true,
      hasMlx: true,
      packwireEnabled: true,
    });

    assert.equal(enabled.packwireLanHint.enabled, true);
    assert.equal(enabled.packwireLanHint.role, "lan-compute-node");
    assert.equal(enabled.packwireLanHint.recommendedSlots, 2);
    assert.equal(enabled.packwireLanHint.recommendedPort, 8085);
    assert.notEqual(enabled.packwireLanHint.recommendedPort, 8080);
    assert.ok(enabled.steps.some((s) => s.id === "configure-packwire-lan"));
    assert.ok(enabled.warnings.some((w) => w.includes("trusted LAN")));

    // Deep immutability check.
    assert.ok(Object.isFrozen(enabled));
    assert.ok(Object.isFrozen(enabled.memoryTier));
    assert.ok(Object.isFrozen(enabled.installedEngines));
    assert.ok(Object.isFrozen(enabled.steps));
    assert.ok(enabled.steps.every((step) => Object.isFrozen(step)));
    assert.ok(Object.isFrozen(enabled.packwireLanHint));
    assert.ok(Object.isFrozen(enabled.packwireLanHint.notes));
    assert.ok(Object.isFrozen(enabled.warnings));

    const disabled = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M4 Pro",
      totalMemoryBytes: 48 * GIB,
      hasHomebrew: true,
      hasMlx: true,
      packwireEnabled: false,
    });
    assert.equal(disabled.packwireLanHint.enabled, false);
    assert.equal(disabled.packwireLanHint.role, "local-only");
    assert.ok(disabled.packwireLanHint.bindHint.includes("127.0.0.1"));
    assert.ok(!disabled.steps.some((s) => s.id === "configure-packwire-lan"));

    // Determinism check.
    const repeat = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M4 Pro",
      totalMemoryBytes: 48 * GIB,
      hasHomebrew: true,
      hasMlx: true,
      packwireEnabled: true,
    });
    assert.deepEqual(enabled, repeat);
  });

  it("warns on entry-tier and missing unified memory on Apple Silicon", () => {
    const entry = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M2",
      totalMemoryBytes: 8 * GIB,
      hasHomebrew: true,
      hasMlx: true,
    });
    assert.equal(entry.memoryTier.tier, "entry");
    assert.ok(entry.warnings.some((w) => w.includes("under 16 GB")));

    const unknownMem = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M3",
      totalMemoryBytes: NaN,
      hasHomebrew: true,
      hasMlx: true,
    });
    assert.equal(unknownMem.memoryTier.tier, "unknown");
    assert.equal(unknownMem.safeGpuBudgetGb, null);
    assert.ok(unknownMem.warnings.some((w) => w.includes("missing or invalid")));
  });

  it("falls back cleanly on Linux, Windows, and Intel Macs via detectLocalInferenceHint", () => {
    const linuxCuda = buildAppleSiliconSetupPlan({
      platform: "linux",
      arch: "x64",
      hasNvidiaSmi: true,
      totalMemoryBytes: 64 * GIB,
    });
    assert.equal(linuxCuda.isAppleSilicon, false);
    assert.equal(linuxCuda.chipFamily, null);
    assert.equal(linuxCuda.recommendedBackend, "nvidia-cuda");
    assert.equal(linuxCuda.memoryTier.tier, "not-applicable");
    assert.equal(linuxCuda.safeGpuBudgetGb, null);
    assert.equal(linuxCuda.maxConcurrentSlots, null);
    assert.equal(linuxCuda.recommendedContextK, null);
    assert.equal(linuxCuda.packwireLanHint.role, "not-apple-silicon");
    assert.equal(linuxCuda.steps[0].id, "use-cuda-backend");

    const linuxCpu = buildAppleSiliconSetupPlan({
      platform: "linux",
      arch: "x64",
      hasNvidiaSmi: false,
    });
    assert.equal(linuxCpu.isAppleSilicon, false);
    assert.equal(linuxCpu.recommendedBackend, "cpu-fallback");
    assert.ok(linuxCpu.steps[0].title.includes("CUDA"));

    const winCpu = buildAppleSiliconSetupPlan({
      platform: "win32",
      arch: "x64",
    });
    assert.equal(winCpu.isAppleSilicon, false);
    assert.equal(winCpu.recommendedBackend, "cpu-fallback");
    assert.equal(winCpu.steps[0].id, "verify-fallback-provider");

    const intelMac = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "x64",
      hasMetal: true,
    });
    assert.equal(intelMac.isAppleSilicon, false);
    assert.equal(intelMac.chipFamily, null);
    assert.equal(intelMac.recommendedBackend, "apple-silicon-metal");
    assert.equal(intelMac.steps[0].id, "intel-mac-fallback");
    assert.ok(intelMac.warnings.some((w) => w.includes("MLX requires Apple Silicon")));
  });

  it("formats concise diagnostic summary lines for Tray and howl doctor", () => {
    const plan = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M4 Pro",
      totalMemoryBytes: 48 * GIB,
      hasHomebrew: true,
      hasMlx: true,
      hasOllama: false,
      hasLlamaServer: false,
      packwireEnabled: true,
    });

    const lines = formatSetupSummaryLines(plan);
    assert.ok(Array.isArray(lines) && lines.length >= 5);
    assert.ok(lines.some((l) => l.includes("M4") && l.includes("max")));
    assert.ok(lines.some((l) => l.includes("48 GB") && l.includes("33.6 GB")));
    assert.ok(lines.some((l) => l.includes("mlx-lm")));
    assert.ok(lines.some((l) => l.includes("PackWire LAN: enabled")));
    assert.ok(lines.some((l) => l.startsWith("Warning:")));

    const unknownMemPlan = buildAppleSiliconSetupPlan({
      platform: "darwin",
      arch: "arm64",
      cpuModel: "Apple M2",
    });
    const unknownLines = formatSetupSummaryLines(unknownMemPlan);
    assert.ok(unknownLines.some((l) => l.includes("Unified memory: unknown")));

    const fallbackPlan = buildAppleSiliconSetupPlan({
      platform: "linux",
      arch: "x64",
      hasNvidiaSmi: true,
    });
    const fallbackLines = formatSetupSummaryLines(fallbackPlan);
    assert.ok(fallbackLines.some((l) => l.includes("Non-Apple-Silicon host") && l.includes("nvidia-cuda")));

    assert.deepEqual(formatSetupSummaryLines(null), ["Accelerator setup plan unavailable."]);
  });
});
