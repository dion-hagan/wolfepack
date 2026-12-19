package hardware

import (
	"bytes"
	"context"
	"fmt"
	"os/exec"
	"runtime"
	"strconv"
	"strings"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)

// Specs captures detected workstation CPU, RAM, and GPU/VRAM capability.
type Specs struct {
	OS         string `json:"os"`
	Arch       string `json:"arch"`
	CPUCores   int    `json:"cpu_cores"`
	RAMGB      int    `json:"ram_gb"`
	GPUName    string `json:"gpu_name"`
	VRAMGB     int    `json:"vram_gb"`
	UnifiedMem bool   `json:"unified_memory"`
	LocalTier  string `json:"local_tier"` // e.g. "workstation-32gb", "mid-16gb", "cpu-only"
}

// PackRecommendation describes a recommended 5-role frontier model assignment.
type PackRecommendation struct {
	Headline      string            `json:"headline"`
	Summary       string            `json:"summary"`
	Workload      string            `json:"workload"`
	Budget        string            `json:"budget"`
	Preferred     string            `json:"preferred"`
	Slots         map[string]string `json:"slots"` // alpha, beta, pup, reviewer, scout
	EstimatedCost string            `json:"estimated_weekly_cost"`
}

// Detect inspects the current machine's CPU, OS, GPU, and VRAM quickly (<3s).
func Detect() Specs {
	s := Specs{
		OS:       runtime.GOOS,
		Arch:     runtime.GOARCH,
		CPUCores: runtime.NumCPU(),
		GPUName:  "None detected",
	}

	// Probe NVIDIA GPU first (Windows & Linux).
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if cmd := exec.CommandContext(ctx, "nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"); cmd != nil {
		procutil.HideWindow(cmd) // console probe: no window flash on Windows
		var out bytes.Buffer
		cmd.Stdout = &out
		if err := cmd.Run(); err == nil {
			line := strings.TrimSpace(strings.Split(out.String(), "\n")[0])
			if parts := strings.SplitN(line, ",", 2); len(parts) == 2 {
				s.GPUName = strings.TrimSpace(parts[0])
				if mb, err := strconv.Atoi(strings.TrimSpace(parts[1])); err == nil && mb > 0 {
					s.VRAMGB = (mb + 512) / 1024
					s.GPUName = fmt.Sprintf("%s (%d GB)", s.GPUName, s.VRAMGB)
				}
			} else if line != "" {
				s.GPUName = line
			}
		}
	}

	// Probe Apple Silicon / macOS unified memory.
	if runtime.GOOS == "darwin" {
		s.UnifiedMem = true
		if out, err := exec.CommandContext(ctx, "sysctl", "-n", "machdep.cpu.brand_string").Output(); err == nil {
			if txt := strings.TrimSpace(string(out)); txt != "" {
				s.GPUName = txt
			}
		}
		if out, err := exec.CommandContext(ctx, "sysctl", "-n", "hw.memsize").Output(); err == nil {
			if b, err := strconv.ParseInt(strings.TrimSpace(string(out)), 10, 64); err == nil && b > 0 {
				s.RAMGB = int(b / (1024 * 1024 * 1024))
				if s.VRAMGB == 0 && strings.Contains(strings.ToLower(s.GPUName), "apple") {
					// ~75% of Apple Silicon unified memory is usable for local weights.
					s.VRAMGB = (s.RAMGB * 3) / 4
				}
			}
		}
	}

	switch {
	case s.VRAMGB >= 24:
		s.LocalTier = fmt.Sprintf("strong-gpu-%dgb", s.VRAMGB)
	case s.VRAMGB >= 12:
		s.LocalTier = fmt.Sprintf("mid-gpu-%dgb", s.VRAMGB)
	default:
		s.LocalTier = "cpu-or-light-gpu"
	}
	return s
}

// Recommend builds a tailored 2026 frontier pack recommendation from hardware, workload, and preference.
func Recommend(specs Specs, workload, preferred string, weeklyBudgetUSD float64) PackRecommendation {
	wl := strings.ToLower(strings.TrimSpace(workload))
	if wl == "" {
		wl = "medium"
	}
	pref := strings.ToLower(strings.TrimSpace(preferred))
	if pref == "" {
		pref = "claude"
	}

	scoutModel := "qwen4 (Qwen4-35B-A3B via OpenRouter, $0.02/$0.15 per 1M; fallback: deepseek -> glm)"
	if specs.VRAMGB >= 20 {
		scoutModel = "local-basalt (Qwen4-35B-A3B, $0)"
	}

	rec := PackRecommendation{
		Workload:  wl,
		Preferred: pref,
		Budget:    fmt.Sprintf("$%.0f/wk", weeklyBudgetUSD),
		Slots: map[string]string{
			"scout": scoutModel,
		},
	}

	switch pref {
	case "local_only":
		rec.Headline = "Zero-Spend Local Pack"
		rec.Summary = "100% local open-weights execution using Basalt (:8085) and vLLM (:8100)."
		if specs.VRAMGB >= 24 {
			rec.Slots["alpha"] = "local-basalt (Qwen4-35B-A3B)"
			rec.Slots["beta"] = "local-basalt (Qwen4-35B-A3B)"
			rec.Slots["pup"] = "local-basalt (Qwen4-35B-A3B)"
			rec.Slots["reviewer"] = "local-vllm (Qwen4-35B-A3B)"
		} else {
			rec.Summary = "Local-only requested with <24 GB VRAM; Qwen4-35B-A3B requires 24+ GB VRAM (low-cost fallback: qwen4 via OpenRouter/qwen/qwen4-35b-a3b, $0.02/$0.15 per 1M)."
			rec.Slots["alpha"] = "local-basalt (Qwen4-35B-A3B)"
			rec.Slots["beta"] = "local-basalt (Qwen4-35B-A3B)"
			rec.Slots["pup"] = "local-vllm (Qwen4-35B-A3B)"
			rec.Slots["reviewer"] = "local-vllm (Qwen4-35B-A3B)"
		}
		rec.EstimatedCost = "$0/wk (local electricity only)"
	case "codex":
		rec.Headline = "Codex-First Pack (Astra / Sol / Terra / Luna)"
		rec.Summary = "GPT-6.2 Astra/Sol planning + Terra/Luna Pups with zero-cost local scouts."
		rec.Slots["alpha"] = "codex-gpt (GPT-6.2 Sol)"
		rec.Slots["beta"] = "codex-gpt (GPT-6.2 Sol)"
		rec.Slots["pup"] = "codex-mini (GPT-6 Luna)"
		rec.Slots["reviewer"] = "glm-pro (GLM-5.4)"
		rec.EstimatedCost = "$12-30/wk (depending on PR volume)"
	case "neon", "gemini", "antigravity":
		rec.Headline = "Neon-First Pack (Neon / Carbon / Argon / Hydrogen)"
		rec.Summary = "Gemini 4 Neon planning + Argon/Hydrogen Pups with GLM-5.4 code audit."
		rec.Slots["alpha"] = "antigravity-pro (Gemini 4 Neon)"
		rec.Slots["beta"] = "antigravity-flash (Gemini 4 Argon)"
		rec.Slots["pup"] = "antigravity-flash-lite (Gemini 4 Hydrogen)"
		rec.Slots["reviewer"] = "glm-pro (GLM-5.4)"
		rec.EstimatedCost = "$15-35/wk"
	default:
		rec.Headline = "Claude Hybrid Pack (Fable/Opus Alpha + Qwen4/DeepSeek/GLM Pups + Local Qwen4)"
		rec.Summary = "Keeps Claude Opus/Fable fresh for architecture & merges while offloading loops ~80-90%."
		rec.Slots["alpha"] = "Claude Opus 5.5 (Pro/Max subscription)"
		rec.Slots["beta"] = "Claude Opus 5.5 or Sonnet 5.5 (Pro/Max)"
		rec.Slots["pup"] = "qwen4 (Qwen4-35B-A3B OpenRouter) -> deepseek -> glm"
		rec.Slots["reviewer"] = "glm-pro (GLM-5.4)"
		rec.EstimatedCost = "$5-25/wk OpenRouter + $0 subscription overflow"
	}

	return rec
}
