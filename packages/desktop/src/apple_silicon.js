"use strict";

// Apple Silicon unified-memory inference setup advisor (wp-kzl.3 Slice 2A).
// Pure Node stdlib only: zero child_process, zero shell execution, zero network.
// Every function consumes plain injected probe facts so callers and tests stay
// completely hermetic and deterministic.

const { detectLocalInferenceHint } = require("./platform");

const SETUP_PLAN_SCHEMA = "wolfeden-apple-silicon-setup.v1";
const BYTES_PER_GIB = 1024 * 1024 * 1024;
const MACOS_OS_HEADROOM_GB = 4;
const SAFE_GPU_BUDGET_RATIO = 0.7;
const DEFAULT_LOCAL_SERVER_PORT = 8085;

function normalizeLowerString(value) {
  if (typeof value !== "string") {
    return "";
  }
  return value.trim().toLowerCase();
}

function normalizeArch(value) {
  const raw = normalizeLowerString(value);
  if (raw === "aarch64") {
    return "arm64";
  }
  return raw || process.arch;
}

function normalizePlatform(value) {
  const raw = normalizeLowerString(value);
  return raw || process.platform;
}

function roundOneDecimal(value) {
  return Math.round(value * 10) / 10;
}

function isValidMemoryBytes(value) {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function computeSafeGpuBudgetGb(totalMemoryGb) {
  const ratioBudget = totalMemoryGb * SAFE_GPU_BUDGET_RATIO;
  const headroomCap = Math.max(0, totalMemoryGb - MACOS_OS_HEADROOM_GB);
  return roundOneDecimal(Math.min(ratioBudget, headroomCap));
}

function detectChipFamily(cpuModel, isAppleSilicon) {
  if (!isAppleSilicon) {
    return null;
  }
  if (typeof cpuModel === "string" && cpuModel.trim()) {
    const match = cpuModel.match(/\b(M[1-4])\b/i);
    if (match) {
      return match[1].toUpperCase();
    }
  }
  return "Apple Silicon";
}

function freezeStep(id, title, command, optional) {
  return Object.freeze({
    id,
    title,
    command,
    optional: Boolean(optional),
  });
}

/**
 * Classify Apple Silicon unified memory (bytes) into a deterministic inference
 * capacity tier. Rejects NaN, Infinity, negative, zero, boolean, and any
 * non-number input with a safe "unknown" fallback.
 */
function classifyUnifiedMemoryTier(totalMemoryBytes) {
  if (!isValidMemoryBytes(totalMemoryBytes)) {
    return Object.freeze({
      tier: "unknown",
      totalMemoryGb: null,
      safeGpuBudgetGb: null,
      maxConcurrentSlots: 1,
      recommendedContextK: 32,
      recommendedEngine: "mlx-lm / llama.cpp Metal",
      recommendedModelClass: "unknown (verify unified memory)",
    });
  }

  const rawGb = totalMemoryBytes / BYTES_PER_GIB;
  const totalMemoryGb = roundOneDecimal(rawGb);
  const safeGpuBudgetGb = computeSafeGpuBudgetGb(rawGb);

  if (rawGb < 16) {
    return Object.freeze({
      tier: "entry",
      totalMemoryGb,
      safeGpuBudgetGb,
      maxConcurrentSlots: 1,
      recommendedContextK: 32,
      recommendedEngine: "mlx-lm / llama.cpp Metal (small 7B-14B quant)",
      recommendedModelClass: "7B-14B Q4",
    });
  }

  if (rawGb < 24) {
    return Object.freeze({
      tier: "standard",
      totalMemoryGb,
      safeGpuBudgetGb,
      maxConcurrentSlots: 1,
      recommendedContextK: 64,
      recommendedEngine: "mlx-lm / llama.cpp Metal",
      recommendedModelClass: "14B-32B Q4",
    });
  }

  if (rawGb < 48) {
    return Object.freeze({
      tier: "pro",
      totalMemoryGb,
      safeGpuBudgetGb,
      maxConcurrentSlots: 2,
      recommendedContextK: 128,
      recommendedEngine: "mlx-lm / llama.cpp Metal",
      recommendedModelClass: "35B MoE Q4 (e.g. Qwen4-35B-A3B)",
    });
  }

  if (rawGb < 96) {
    return Object.freeze({
      tier: "max",
      totalMemoryGb,
      safeGpuBudgetGb,
      maxConcurrentSlots: 2,
      recommendedContextK: 256,
      recommendedEngine: "mlx-lm / llama.cpp Metal",
      recommendedModelClass: "35B MoE Q4-Q8 or 70B Q4",
    });
  }

  return Object.freeze({
    tier: "ultra",
    totalMemoryGb,
    safeGpuBudgetGb,
    maxConcurrentSlots: 4,
    recommendedContextK: 256,
    recommendedEngine: "mlx-lm / llama.cpp Metal",
    recommendedModelClass: "70B+ Q4-Q8 or multi-slot 35B MoE",
  });
}

function collectInstalledEngines(input) {
  const installed = [];
  if (input.hasMlx === true) {
    installed.push("mlx-lm");
  }
  if (input.hasOllama === true) {
    installed.push("ollama");
  }
  if (input.hasLlamaServer === true) {
    installed.push("llama-server");
  }
  return Object.freeze(installed);
}

function buildAppleSiliconSteps(input, memoryTier, packwireEnabled) {
  const hasHomebrew = input.hasHomebrew === true;
  const hasMlx = input.hasMlx === true;
  const hasOllama = input.hasOllama === true;
  const hasLlamaServer = input.hasLlamaServer === true;
  const needsAnyInstall = !hasMlx || !hasOllama || !hasLlamaServer;

  const steps = [];
  if (!hasHomebrew && needsAnyInstall) {
    steps.push(freezeStep(
      "install-homebrew",
      "Install Homebrew package manager",
      '/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"',
      false,
    ));
  }

  if (!hasMlx) {
    steps.push(freezeStep(
      "install-mlx-lm",
      "Install MLX-LM for native Apple Silicon Metal inference",
      "brew install mlx-lm",
      false,
    ));
  }

  if (!hasLlamaServer) {
    steps.push(freezeStep(
      "install-llama-cpp",
      "Install llama.cpp (Metal-accelerated llama-server)",
      "brew install llama.cpp",
      true,
    ));
  }

  if (!hasOllama) {
    steps.push(freezeStep(
      "install-ollama",
      "Install Ollama for local GGUF model management",
      "brew install ollama",
      true,
    ));
  }

  if (packwireEnabled) {
    steps.push(freezeStep(
      "configure-packwire-lan",
      `Configure PackWire LAN compute node (${memoryTier.maxConcurrentSlots} concurrent slot${memoryTier.maxConcurrentSlots === 1 ? "" : "s"}, port ${DEFAULT_LOCAL_SERVER_PORT})`,
      `mlx_lm.server --host 0.0.0.0 --port ${DEFAULT_LOCAL_SERVER_PORT}`,
      true,
    ));
  }

  steps.push(freezeStep(
    "verify-doctor",
    "Verify local inference readiness with howl doctor",
    "howl doctor",
    false,
  ));

  return Object.freeze(steps);
}

function buildFallbackSteps(platform, hint) {
  const steps = [];
  if (platform === "darwin") {
    steps.push(freezeStep(
      "intel-mac-fallback",
      "Use llama.cpp Metal (if supported) or a cloud provider on Intel Macs",
      "brew install llama.cpp",
      true,
    ));
  } else if (hint.backend === "nvidia-cuda") {
    steps.push(freezeStep(
      "use-cuda-backend",
      "Use the NVIDIA CUDA backend (Basalt or vLLM) instead of Apple Silicon setup",
      "howl doctor",
      false,
    ));
  } else {
    steps.push(freezeStep(
      "verify-fallback-provider",
      platform === "linux"
        ? "Install NVIDIA drivers/CUDA toolkit or configure a cloud provider"
        : "Configure a local GPU accelerator or a cloud provider",
      "howl doctor",
      false,
    ));
  }
  return Object.freeze(steps);
}

function buildAppleSiliconPackwireHint(memoryTier, packwireEnabled) {
  if (packwireEnabled) {
    return Object.freeze({
      enabled: true,
      role: "lan-compute-node",
      recommendedSlots: memoryTier.maxConcurrentSlots,
      recommendedPort: DEFAULT_LOCAL_SERVER_PORT,
      bindHint: `Expose the Metal inference server on the trusted LAN only (port ${DEFAULT_LOCAL_SERVER_PORT}); never forward to the public internet.`,
      notes: Object.freeze([
        `Budget <= ${memoryTier.safeGpuBudgetGb === null ? "70%" : `${memoryTier.safeGpuBudgetGb} GB`} unified memory for GPU weights/KV cache (keeping >= ${MACOS_OS_HEADROOM_GB} GB for macOS).`,
        `Recommended concurrency: ${memoryTier.maxConcurrentSlots} slot(s) at up to ${memoryTier.recommendedContextK}K context.`,
      ]),
    });
  }

  return Object.freeze({
    enabled: false,
    role: "local-only",
    recommendedSlots: memoryTier.maxConcurrentSlots,
    recommendedPort: DEFAULT_LOCAL_SERVER_PORT,
    bindHint: "Keep local inference bound to 127.0.0.1 until PackWire LAN compute sharing is enabled.",
    notes: Object.freeze([
      `When enabled later, this host can advertise up to ${memoryTier.maxConcurrentSlots} LAN slot(s) on port ${DEFAULT_LOCAL_SERVER_PORT}.`,
    ]),
  });
}

function buildFallbackPackwireHint(hint, packwireEnabled) {
  return Object.freeze({
    enabled: packwireEnabled,
    role: "not-apple-silicon",
    recommendedSlots: 0,
    recommendedPort: null,
    bindHint: hint.backend === "nvidia-cuda"
      ? "Advertise this host via the Basalt/vLLM CUDA backend for PackWire compute sharing."
      : "Connect to a GPU PackWire LAN node or configure a cloud provider.",
    notes: Object.freeze(hint.notes.slice()),
  });
}

/**
 * Build a deterministic, frozen Apple Silicon unified-memory setup plan from
 * plain injected probe facts. Never executes processes or reads secrets/paths.
 */
function buildAppleSiliconSetupPlan(probe = {}) {
  const input = probe && typeof probe === "object" ? probe : {};
  const platform = normalizePlatform(input.platform);
  const arch = normalizeArch(input.arch);
  const isAppleSilicon = platform === "darwin" && arch === "arm64";
  const packwireEnabled = input.packwireEnabled === true;
  const installedEngines = collectInstalledEngines(input);
  const hint = detectLocalInferenceHint({
    platform,
    arch,
    hasNvidiaSmi: Boolean(input.hasNvidiaSmi),
    hasMetal: Boolean(input.hasMetal),
  });

  if (isAppleSilicon) {
    const chipFamily = detectChipFamily(input.cpuModel, true);
    const memoryTier = classifyUnifiedMemoryTier(input.totalMemoryBytes);
    const steps = buildAppleSiliconSteps(input, memoryTier, packwireEnabled);
    const packwireLanHint = buildAppleSiliconPackwireHint(memoryTier, packwireEnabled);
    const warnings = [];

    if (memoryTier.tier === "unknown") {
      warnings.push("Total unified memory was missing or invalid; using conservative 1-slot / 32K defaults.");
    } else if (memoryTier.tier === "entry") {
      warnings.push("Unified memory is under 16 GB; stick to 7B-14B Q4 models and a single concurrent slot.");
    }

    if (chipFamily === "Apple Silicon") {
      warnings.push("Exact M-series chip family was not present in cpuModel; assuming generic Apple Silicon arm64.");
    }

    if (installedEngines.length === 0) {
      warnings.push("No local inference engine detected (mlx-lm, ollama, or llama-server).");
    }

    if (packwireEnabled) {
      warnings.push("PackWire LAN mode is enabled: restrict inference server access to the trusted LAN only.");
    }

    return Object.freeze({
      schema: SETUP_PLAN_SCHEMA,
      isAppleSilicon: true,
      chipFamily,
      memoryTier,
      recommendedBackend: hint.backend,
      maxConcurrentSlots: memoryTier.maxConcurrentSlots,
      recommendedContextK: memoryTier.recommendedContextK,
      safeGpuBudgetGb: memoryTier.safeGpuBudgetGb,
      installedEngines,
      steps,
      packwireLanHint,
      warnings: Object.freeze(warnings),
    });
  }

  const totalMemoryGb = isValidMemoryBytes(input.totalMemoryBytes)
    ? roundOneDecimal(input.totalMemoryBytes / BYTES_PER_GIB)
    : null;
  const fallbackMemoryTier = Object.freeze({
    tier: "not-applicable",
    totalMemoryGb,
    safeGpuBudgetGb: null,
    maxConcurrentSlots: null,
    recommendedContextK: null,
    recommendedEngine: hint.recommendedEngine,
    recommendedModelClass: hint.backend === "nvidia-cuda"
      ? "NVIDIA CUDA GPU (size by VRAM)"
      : "CPU or cloud provider",
  });

  const warnings = [];
  if (platform === "darwin") {
    warnings.push("Non-Apple-Silicon Mac detected: MLX requires Apple Silicon (darwin/arm64).");
  } else {
    warnings.push(`Host platform=${platform} arch=${arch} is not Apple Silicon; use ${hint.recommendedEngine}.`);
  }

  return Object.freeze({
    schema: SETUP_PLAN_SCHEMA,
    isAppleSilicon: false,
    chipFamily: null,
    memoryTier: fallbackMemoryTier,
    recommendedBackend: hint.backend,
    maxConcurrentSlots: null,
    recommendedContextK: null,
    safeGpuBudgetGb: null,
    installedEngines,
    steps: buildFallbackSteps(platform, hint),
    packwireLanHint: buildFallbackPackwireHint(hint, packwireEnabled),
    warnings: Object.freeze(warnings),
  });
}

/**
 * Render concise human-readable diagnostic lines for Tray / `howl doctor`.
 */
function formatSetupSummaryLines(plan) {
  if (!plan || typeof plan !== "object") {
    return ["Accelerator setup plan unavailable."];
  }

  const lines = [];
  const schemaLabel = plan.schema || SETUP_PLAN_SCHEMA;

  if (plan.isAppleSilicon) {
    const tier = plan.memoryTier && typeof plan.memoryTier === "object" ? plan.memoryTier : {};
    const chip = plan.chipFamily || "Apple Silicon";
    const tierName = tier.tier || "unknown";
    lines.push(`Apple Silicon (${chip}) [${schemaLabel}] — tier: ${tierName}, backend: ${plan.recommendedBackend || "apple-silicon-metal"}`);

    if (typeof tier.totalMemoryGb === "number") {
      lines.push(
        `Unified memory: ${tier.totalMemoryGb} GB (safe GPU budget: ${plan.safeGpuBudgetGb} GB, slots: ${plan.maxConcurrentSlots}, context: ${plan.recommendedContextK}K)`,
      );
    } else {
      lines.push(
        `Unified memory: unknown (defaults: slots: ${plan.maxConcurrentSlots}, context: ${plan.recommendedContextK}K)`,
      );
    }

    if (tier.recommendedModelClass) {
      lines.push(`Recommended model class: ${tier.recommendedModelClass}`);
    }
  } else {
    lines.push(`Non-Apple-Silicon host [${schemaLabel}] — backend: ${plan.recommendedBackend || "cpu-fallback"}`);
  }

  const engines = Array.isArray(plan.installedEngines) && plan.installedEngines.length > 0
    ? plan.installedEngines.join(", ")
    : "none detected";
  lines.push(`Installed engines: ${engines}`);

  if (plan.packwireLanHint && typeof plan.packwireLanHint === "object") {
    const lan = plan.packwireLanHint;
    const state = lan.enabled ? `enabled (${lan.role}, slots: ${lan.recommendedSlots})` : `disabled (${lan.role})`;
    lines.push(`PackWire LAN: ${state}`);
  }

  const steps = Array.isArray(plan.steps) ? plan.steps : [];
  const requiredSteps = steps.filter((step) => step && !step.optional);
  if (steps.length > 0) {
    lines.push(`Setup steps: ${steps.length} total (${requiredSteps.length} required)`);
  }

  const warnings = Array.isArray(plan.warnings) ? plan.warnings : [];
  for (const warning of warnings) {
    lines.push(`Warning: ${warning}`);
  }

  return lines;
}

module.exports = {
  SETUP_PLAN_SCHEMA,
  classifyUnifiedMemoryTier,
  buildAppleSiliconSetupPlan,
  formatSetupSummaryLines,
};
