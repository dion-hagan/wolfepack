package config

import (
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
)

// DefaultPort is the default WolfeDen HTTP server port.
const DefaultPort = 4100

// DefaultBasaltURL is the default root of the local Basalt server, which serves
// the Qwen4 35B-A3B models over OpenAI-compatible (/v1/models) and Anthropic
// (/v1/messages) endpoints on the same port.
const DefaultBasaltURL = "http://127.0.0.1:8085"

// BuiltinRouteKeys lists all short model keys accepted by `howl run`.
var BuiltinRouteKeys = map[string]string{
	"qwen4":                  "OpenRouter/qwen/qwen4-35b-a3b",
	"deepseek":               "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
	"glm":                    "OpenRouter/z-ai/glm-5.3-flash[1m]",
	"glm-pro":                "OpenRouter/z-ai/glm-5.4",
	"claude-opus":            "Anthropic/claude-opus",
	"claude-sonnet":          "Anthropic/claude-sonnet",
	"claude-haiku":           "Anthropic/claude-haiku",
	"helium":                 "gemini-helium-high",
	"gemini-helium":          "gemini-helium-high",
	"gemini-helium-low":      "gemini-helium-low",
	"gemini-helium-medium":   "gemini-helium-medium",
	"gemini-helium-high":     "gemini-helium-high",
	"gemini-helium-xhigh":    "gemini-helium-xhigh",
	"antigravity-helium":     "gemini-helium-high",
	"antigravity-pro":        "gemini-4-neon-high",
	"gemini-4-neon":          "gemini-4-neon-high",
	"gemini-4-neon-low":      "gemini-4-neon-low",
	"gemini-4-neon-medium":   "gemini-4-neon-medium",
	"gemini-4-neon-high":     "gemini-4-neon-high",
	"gemini-4-neon-xhigh":    "gemini-4-neon-xhigh",
	"antigravity-carbon":     "OpenRouter/google/gemini-4-carbon",
	"antigravity-flash":      "OpenRouter/google/gemini-4-argon",
	"antigravity-flash-lite": "OpenRouter/google/gemini-4-hydrogen",
	"codex-astra":            "OpenRouter/openai/gpt-6.2-astra",
	"codex-gpt":              "OpenRouter/openai/gpt-6.2-sol",
	"codex-mini":             "OpenRouter/openai/gpt-6-luna",
	"local-vllm":             "vLLM/qwen4-35b-a3b",
	"local-basalt":           "basalt/qwen4-35b-a3b",
}

// NativeClaudeCLIModels maps native Claude aliases to the --model flag value
// accepted directly by the native `claude` CLI (bypassing CCR).
var NativeClaudeCLIModels = map[string]string{
	"claude-opus":   "opus",
	"claude-sonnet": "sonnet",
	"claude-haiku":  "haiku",
}

// DefaultCloudFallbackChain is the escalation order for OpenRouter cloud Pup
// builders: qwen4 (OpenRouter Qwen4-35B-A3B) first, then deepseek, then glm.
var DefaultCloudFallbackChain = []string{"qwen4", "deepseek", "glm"}

// DefaultSpilloverModel is the default target when a local-basalt slot is full:
// Gemini 4 Helium ($0 Antigravity Plan credits) ahead of OpenRouter.
const DefaultSpilloverModel = "helium"

// DefaultSpilloverChain is the default spillover order for local-basalt runs:
// helium ($0 Antigravity Plan while quota < threshold) -> qwen4 -> deepseek -> glm.
var DefaultSpilloverChain = []string{"helium", "qwen4", "deepseek", "glm"}

// DefaultAntigravitySpilloverMaxPct is the default Antigravity 5h/7d quota
// utilization threshold (%) at or above which helium spillover is skipped in
// favor of OpenRouter (qwen4 -> deepseek -> glm).
const DefaultAntigravitySpilloverMaxPct = 95.0

// Engine mode presets and local-engine capacity / context constants (wp-vvg.2).
const (
	EngineModeQuality                = "quality"
	EngineModePerformance            = "performance"
	DefaultLocalVLLMMaxConcurrent    = 6
	DefaultLocalVLLMMaxBuilders      = 5
	DefaultLocalVLLMMaxReviewers     = 2
	VLLMMaxNumSeqs                   = 8
	BasaltContextWindowTokens        = 262144
	VLLMContextWindowTokens          = 65536
	DefaultVLLMContextGuardrailTokens = 48000
)

// DefaultLocalBasaltMaxConcurrent is how many local-basalt Pups may run at once
// before `howl run` queues or spills new runs over to OpenRouter. Four fits the
// RTX 5090's Slot 2 KV cache without thrashing it (2 Builders + 2 Reviewers).
const DefaultLocalBasaltMaxConcurrent = 4

// DefaultLocalBasaltMaxBuilders caps concurrent local-basalt Builder Pups (role
// pup/worker) so builder KV load never starves Reviewers or triggers thrash.
const DefaultLocalBasaltMaxBuilders = 2

// DefaultLocalBasaltMaxReviewers caps concurrent local-basalt Reviewer Pups
// (role reviewer) within the 4-slot combined hard cap (2B + 2R <= 4).
const DefaultLocalBasaltMaxReviewers = 2

// DefaultMaxTotalActiveAgents is the workstation-wide active agent ceiling
// (Alphas + 2-3 Betas + Pups + Reviewers) above which Stopped% rises sharply.
const DefaultMaxTotalActiveAgents = 10

// DefaultMaxPupsPerBeta caps concurrent active Builder Pups spawned under one
// parent Beta so runaway retry loops cannot storm the host.
const DefaultMaxPupsPerBeta = 2

// DefaultPupDedupeWindowSeconds is the dedupe window for identical Pup spawns
// under the same parent.
const DefaultPupDedupeWindowSeconds = 60

// MaxLocalBasaltConcurrent is the hard ceiling a resolved cap is clamped to, so
// a typo in a config file can never hand the local Basalt server more
// concurrent Pups than the GPU can hold.
const MaxLocalBasaltConcurrent = 12

// LocalBasaltCapConfig is the resolved local-engine concurrency policy: how many
// local Pups may run at once (total and per role), whether excess builders
// queue first, whether a run that exceeds the cap spills over, which models it
// falls back through, and the active engine preset metadata (Quality/Basalt vs
// Performance/vLLM).
type LocalBasaltCapConfig struct {
	MaxConcurrent              int
	MaxBuilders                int
	MaxReviewers               int
	AllowOpenRouterSpillover   bool
	BuilderSpilloverPolicy     string // "queue" (default) or "spillover"
	WaitSeconds                int    // optional queue wait timeout before spill/fail (default 0)
	SpilloverModel             string
	SpilloverChain             []string
	AntigravitySpilloverMaxPct float64 // quota ceiling (%) for helium spillover (default 95)
	Source                     string  // "default", "config_yaml", "wolfeden_json", "fleet_policy", "env"
	EngineMode                 string  // "quality" or "performance"
	EngineModeExplicit         bool
	ActiveLocalModel           string // "local-basalt" or "local-vllm"
	ContextWindow              int    // 262144 (Basalt) or 65536 (vLLM)
	ContextGuardrailTokens     int    // 0 in quality, 48000 in performance
	MaxNumSeqs                 int    // 0 in quality, 8 in performance
	SpilloverStrategy          string // "active_plan" in quality, "optional_burst" in performance
}

// EffectiveSpilloverChain returns the ordered, deduplicated model list a
// spilled-over run walks. The preferred SpilloverModel leads (defaulting to
// DefaultSpilloverModel "helium"), followed by SpilloverChain (defaulting to
// DefaultSpilloverChain), with blanks dropped and the order preserved.
func (c LocalBasaltCapConfig) EffectiveSpilloverChain() []string {
	primary := strings.TrimSpace(c.SpilloverModel)
	if primary == "" {
		primary = DefaultSpilloverModel
	}
	rest := c.SpilloverChain
	if len(rest) == 0 {
		rest = DefaultSpilloverChain
	}
	seen := map[string]bool{}
	var chain []string
	for _, m := range append([]string{primary}, rest...) {
		m = strings.TrimSpace(m)
		if m == "" || seen[m] {
			continue
		}
		seen[m] = true
		chain = append(chain, m)
	}
	return chain
}

// clampLocalBasaltCap keeps a resolved cap inside [1, MaxLocalBasaltConcurrent].
func clampLocalBasaltCap(n int) (int, bool) {
	if n <= 0 {
		return 0, false
	}
	if n > MaxLocalBasaltConcurrent {
		n = MaxLocalBasaltConcurrent
	}
	return n, true
}

// parseConfigYAMLInt scans a hand-edited wolfepack.config.yaml for one
// `KEY: VALUE` line, ignoring comments and blanks. It reports whether the key
// appeared with a parseable positive integer; unparseable values leave ok false
// so the caller keeps the layer it already had.
func parseConfigYAMLInt(path string, keys []string) (int, bool) {
	b, err := os.ReadFile(path)
	if err != nil {
		return 0, false
	}
	wanted := map[string]bool{}
	for _, k := range keys {
		wanted[strings.ToLower(k)] = true
	}
	for _, line := range strings.Split(string(b), "\n") {
		line = strings.TrimSpace(strings.TrimSuffix(line, "\r"))
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		key, value, found := strings.Cut(line, ":")
		if !found || !wanted[strings.ToLower(strings.TrimSpace(key))] {
			continue
		}
		value = strings.TrimSpace(value)
		if i := strings.IndexAny(value, "#"); i >= 0 {
			value = strings.TrimSpace(value[:i])
		}
		if n, err := strconv.Atoi(value); err == nil {
			return n, true
		}
	}
	return 0, false
}

// firstPositiveInt reports the first key in keys whose value is a positive
// integer, so a caller can accept several spellings of the same setting.
func firstPositiveInt(raw map[string]interface{}, keys ...string) (int, bool) {
	for _, key := range keys {
		v, ok := raw[key]
		if !ok {
			continue
		}
		if n, ok := v.(float64); ok && n > 0 && n == float64(int(n)) {
			return int(n), true
		}
	}
	return 0, false
}

// clampLocalVLLMCap keeps a resolved vLLM cap inside [1, VLLMMaxNumSeqs].
func clampLocalVLLMCap(n int) (int, bool) {
	return clampRange(n, 1, VLLMMaxNumSeqs)
}

// ReadEngineMode reads the persisted local engine preset ("quality" or
// "performance") from paths.EngineModeStateFile (falling back to the
// WOLFEPACK_ENGINE_MODE_STATE_FILE env var when the field is empty). Returns
// (mode, true) only when the file exists and carries a valid mode; otherwise
// returns (EngineModeQuality, false).
func ReadEngineMode(paths Paths) (mode string, explicit bool) {
	statePath := strings.TrimSpace(paths.EngineModeStateFile)
	if statePath == "" {
		statePath = strings.TrimSpace(os.Getenv("WOLFEPACK_ENGINE_MODE_STATE_FILE"))
	}
	if statePath == "" {
		return EngineModeQuality, false
	}
	b, err := os.ReadFile(statePath)
	if err != nil {
		return EngineModeQuality, false
	}
	var payload struct {
		Mode string `json:"mode"`
	}
	if err := json.Unmarshal(b, &payload); err != nil {
		return EngineModeQuality, false
	}
	switch strings.ToLower(strings.TrimSpace(payload.Mode)) {
	case "quality", "basalt", "local-basalt":
		return EngineModeQuality, true
	case "performance", "vllm", "local-vllm":
		return EngineModePerformance, true
	default:
		return EngineModeQuality, false
	}
}

// ReadLocalBasaltCapConfig resolves the local-engine concurrency policy from,
// lowest precedence to highest: built-in defaults, wolfepack.config.yaml,
// wolfeden.json, wolfeden-fleet-policy.json, then environment variables. An
// invalid, non-positive or unparseable layer is ignored rather than zeroing the
// cap, so a malformed config never silently disables the guardrail.
func ReadLocalBasaltCapConfig(paths Paths) LocalBasaltCapConfig {
	mode, explicit := ReadEngineMode(paths)

	cfg := LocalBasaltCapConfig{
		MaxConcurrent:              DefaultLocalBasaltMaxConcurrent,
		MaxBuilders:                DefaultLocalBasaltMaxBuilders,
		MaxReviewers:               DefaultLocalBasaltMaxReviewers,
		AllowOpenRouterSpillover:   true,
		BuilderSpilloverPolicy:     "queue",
		SpilloverModel:             DefaultSpilloverModel,
		SpilloverChain:             append([]string{}, DefaultSpilloverChain...),
		AntigravitySpilloverMaxPct: DefaultAntigravitySpilloverMaxPct,
		Source:                     "default",
		EngineMode:                 EngineModeQuality,
		EngineModeExplicit:         explicit,
		ActiveLocalModel:           "local-basalt",
		ContextWindow:              BasaltContextWindowTokens,
		SpilloverStrategy:          "active_plan",
	}

	if mode == EngineModePerformance {
		cfg.EngineMode = EngineModePerformance
		cfg.ActiveLocalModel = "local-vllm"
		cfg.ContextWindow = VLLMContextWindowTokens
		cfg.ContextGuardrailTokens = DefaultVLLMContextGuardrailTokens
		cfg.MaxNumSeqs = VLLMMaxNumSeqs
		cfg.SpilloverStrategy = "optional_burst"
		cfg.MaxConcurrent = DefaultLocalVLLMMaxConcurrent
		cfg.MaxBuilders = DefaultLocalVLLMMaxBuilders
		cfg.MaxReviewers = DefaultLocalVLLMMaxReviewers
	}

	if mode == EngineModeQuality {
		// 1. wolfepack.config.yaml: ~/.claude first, then the repo checkout so the
		// project's file wins (matching config.example.yaml and basalt_slots.py).
		yamlKeys := []string{"LOCAL_BASALT_MAX_CONCURRENT_PUPS", "max_local_basalt_pups"}
		builderYAMLKeys := []string{"LOCAL_BASALT_MAX_BUILDERS", "max_basalt_builders"}
		reviewerYAMLKeys := []string{"LOCAL_BASALT_MAX_REVIEWERS", "max_basalt_reviewers"}
		yamlPaths := []string{filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml")}
		if paths.RepoRoot != "" {
			yamlPaths = append(yamlPaths, filepath.Join(paths.RepoRoot, "wolfepack.config.yaml"))
		}
		for _, p := range yamlPaths {
			if n, ok := parseConfigYAMLInt(p, yamlKeys); ok {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxConcurrent = clamped
					cfg.Source = "config_yaml"
				}
			}
			if n, ok := parseConfigYAMLInt(p, builderYAMLKeys); ok {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxBuilders = clamped
				}
			}
			if n, ok := parseConfigYAMLInt(p, reviewerYAMLKeys); ok {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxReviewers = clamped
				}
			}
		}
	}

	// 2. wolfeden.json.
	if raw, err := LoadWolfedenRaw(paths.WolfedenCfg); err == nil {
		if mode == EngineModePerformance {
			if n, ok := firstPositiveInt(raw, "vllm_pup_cap"); ok {
				if clamped, valid := clampLocalVLLMCap(n); valid {
					cfg.MaxConcurrent = clamped
					cfg.Source = "wolfeden_json"
				}
			}
			if n, ok := firstPositiveInt(raw, "max_vllm_builders"); ok {
				if clamped, valid := clampLocalVLLMCap(n); valid {
					cfg.MaxBuilders = clamped
				}
			}
			if n, ok := firstPositiveInt(raw, "max_vllm_reviewers"); ok {
				if clamped, valid := clampLocalVLLMCap(n); valid {
					cfg.MaxReviewers = clamped
				}
			}
		} else {
			if n, ok := firstPositiveInt(raw, "local_basalt_max_concurrent_pups", "max_local_basalt_pups", "basalt_pup_cap"); ok {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxConcurrent = clamped
					cfg.Source = "wolfeden_json"
				}
			}
			if n, ok := firstPositiveInt(raw, "max_basalt_builders", "local_basalt_max_builders"); ok {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxBuilders = clamped
				}
			}
			if n, ok := firstPositiveInt(raw, "max_basalt_reviewers", "local_basalt_max_reviewers"); ok {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxReviewers = clamped
				}
			}
		}
	}

	// 3. wolfeden-fleet-policy.json.
	if raw, err := LoadWolfedenRaw(paths.FleetPolicyCfg); err == nil {
		if mode == EngineModePerformance {
			if n, ok := firstPositiveInt(raw, "vllm_pup_cap"); ok {
				if clamped, valid := clampLocalVLLMCap(n); valid {
					cfg.MaxConcurrent = clamped
					cfg.Source = "fleet_policy"
				}
			}
			if n, ok := firstPositiveInt(raw, "max_vllm_builders"); ok {
				if clamped, valid := clampLocalVLLMCap(n); valid {
					cfg.MaxBuilders = clamped
				}
			}
			if n, ok := firstPositiveInt(raw, "max_vllm_reviewers"); ok {
				if clamped, valid := clampLocalVLLMCap(n); valid {
					cfg.MaxReviewers = clamped
				}
			}
		} else {
			if n, ok := firstPositiveInt(raw, "basalt_pup_cap"); ok {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxConcurrent = clamped
					cfg.Source = "fleet_policy"
				}
			}
			if n, ok := firstPositiveInt(raw, "max_basalt_builders"); ok {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxBuilders = clamped
				}
			}
			if n, ok := firstPositiveInt(raw, "max_basalt_reviewers"); ok {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxReviewers = clamped
				}
			}
		}
		if v, ok := raw["allow_openrouter_spillover"].(bool); ok {
			cfg.AllowOpenRouterSpillover = v
		}
		if s, ok := raw["builder_spillover_policy"].(string); ok {
			low := strings.ToLower(strings.TrimSpace(s))
			if low == "queue" || low == "spillover" {
				cfg.BuilderSpilloverPolicy = low
			}
		}
		if s, ok := raw["spillover_model"].(string); ok && strings.TrimSpace(s) != "" {
			cfg.SpilloverModel = strings.TrimSpace(s)
		}
		if list, ok := raw["spillover_chain"].([]interface{}); ok {
			var chain []string
			for _, item := range list {
				if s, ok := item.(string); ok && strings.TrimSpace(s) != "" {
					chain = append(chain, strings.TrimSpace(s))
				}
			}
			if len(chain) > 0 {
				cfg.SpilloverChain = chain
			}
		}
		if pct, ok := raw["antigravity_spillover_max_pct"].(float64); ok && pct >= 1 && pct <= 100 {
			cfg.AntigravitySpilloverMaxPct = pct
		}
	}

	// 4. Environment variables (highest priority).
	if mode == EngineModePerformance {
		if v := strings.TrimSpace(os.Getenv("WOLFE_LOCAL_VLLM_MAX_CONCURRENT")); v != "" {
			if n, err := strconv.Atoi(v); err == nil {
				if clamped, valid := clampLocalVLLMCap(n); valid {
					cfg.MaxConcurrent = clamped
					cfg.Source = "env"
				}
			}
		}
		if v := strings.TrimSpace(os.Getenv("WOLFE_LOCAL_VLLM_MAX_BUILDERS")); v != "" {
			if n, err := strconv.Atoi(v); err == nil {
				if clamped, valid := clampLocalVLLMCap(n); valid {
					cfg.MaxBuilders = clamped
				}
			}
		}
		if v := strings.TrimSpace(os.Getenv("WOLFE_LOCAL_VLLM_MAX_REVIEWERS")); v != "" {
			if n, err := strconv.Atoi(v); err == nil {
				if clamped, valid := clampLocalVLLMCap(n); valid {
					cfg.MaxReviewers = clamped
				}
			}
		}
		if v := strings.TrimSpace(os.Getenv("WOLFE_VLLM_CTX_GUARDRAIL_TOKENS")); v != "" {
			if n, err := strconv.Atoi(v); err == nil && n >= 1000 && n <= VLLMContextWindowTokens {
				cfg.ContextGuardrailTokens = n
			}
		}
	} else {
		for _, envKey := range []string{"WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "LOCAL_BASALT_MAX_CONCURRENT_PUPS"} {
			v := strings.TrimSpace(os.Getenv(envKey))
			if v == "" {
				continue
			}
			n, err := strconv.Atoi(v)
			if err != nil {
				continue
			}
			if clamped, valid := clampLocalBasaltCap(n); valid {
				cfg.MaxConcurrent = clamped
				cfg.Source = "env"
				break
			}
		}
		if v := strings.TrimSpace(os.Getenv("WOLFE_LOCAL_BASALT_MAX_BUILDERS")); v != "" {
			if n, err := strconv.Atoi(v); err == nil {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxBuilders = clamped
				}
			}
		}
		if v := strings.TrimSpace(os.Getenv("WOLFE_LOCAL_BASALT_MAX_REVIEWERS")); v != "" {
			if n, err := strconv.Atoi(v); err == nil {
				if clamped, valid := clampLocalBasaltCap(n); valid {
					cfg.MaxReviewers = clamped
				}
			}
		}
	}
	if v := strings.TrimSpace(os.Getenv("WOLFE_LOCAL_BASALT_WAIT_SECONDS")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 0 {
			if n > 3600 {
				n = 3600
			}
			cfg.WaitSeconds = n
		}
	}
	if v := strings.TrimSpace(os.Getenv("WOLFE_LOCAL_BASALT_SPILLOVER_MODEL")); v != "" {
		cfg.SpilloverModel = v
	}
	if v := strings.TrimSpace(os.Getenv("WOLFE_LOCAL_BASALT_SPILLOVER_CHAIN")); v != "" {
		var chain []string
		for _, part := range strings.Split(v, ",") {
			if s := strings.TrimSpace(part); s != "" {
				chain = append(chain, s)
			}
		}
		if len(chain) > 0 {
			cfg.SpilloverChain = chain
		}
	}
	if v := strings.TrimSpace(os.Getenv("ANTIGRAVITY_SPILLOVER_MAX_PCT")); v != "" {
		if pct, err := strconv.ParseFloat(v, 64); err == nil && pct >= 1 && pct <= 100 {
			cfg.AntigravitySpilloverMaxPct = pct
		}
	}

	return cfg
}

// PupGuardConfig holds the resolved per-Beta Pup concurrency cap, fleet-wide
// active agent ceiling, and duplicate-Pup storm dedupe window (wp-dcu.8).
type PupGuardConfig struct {
	MaxPupsPerBeta       int
	MaxTotalActiveAgents int
	DedupeWindowSeconds  int
	Source               string // "default", "config_yaml", "wolfeden_json", "fleet_policy", "env"
}

func clampRange(n, lo, hi int) (int, bool) {
	if n < lo {
		return 0, false
	}
	if n > hi {
		n = hi
	}
	return n, true
}

// ReadPupGuardConfig resolves Pup storm-guard limits from, lowest precedence to
// highest: built-in defaults, wolfepack.config.yaml, wolfeden.json,
// wolfeden-fleet-policy.json (respecting WOLFEPACK_FLEET_POLICY_FILE), then
// environment variables (WOLFE_MAX_PUPS_PER_BETA, WOLFE_MAX_TOTAL_ACTIVE_AGENTS,
// WOLFE_PUP_DEDUPE_WINDOW_S).
func ReadPupGuardConfig(paths Paths) PupGuardConfig {
	cfg := PupGuardConfig{
		MaxPupsPerBeta:       DefaultMaxPupsPerBeta,
		MaxTotalActiveAgents: DefaultMaxTotalActiveAgents,
		DedupeWindowSeconds:  DefaultPupDedupeWindowSeconds,
		Source:               "default",
	}

	yamlPaths := []string{filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml")}
	if paths.RepoRoot != "" {
		yamlPaths = append(yamlPaths, filepath.Join(paths.RepoRoot, "wolfepack.config.yaml"))
	}
	for _, p := range yamlPaths {
		if n, ok := parseConfigYAMLInt(p, []string{"MAX_PUPS_PER_BETA", "max_pups_per_beta"}); ok {
			if clamped, valid := clampRange(n, 1, 50); valid {
				cfg.MaxPupsPerBeta = clamped
				cfg.Source = "config_yaml"
			}
		}
		if n, ok := parseConfigYAMLInt(p, []string{"MAX_TOTAL_ACTIVE_AGENTS", "max_total_active_agents"}); ok {
			if clamped, valid := clampRange(n, 1, 200); valid {
				cfg.MaxTotalActiveAgents = clamped
			}
		}
		if n, ok := parseConfigYAMLInt(p, []string{"PUP_DEDUPE_WINDOW_S", "pup_dedupe_window_s"}); ok {
			if clamped, valid := clampRange(n, 0, 3600); valid {
				cfg.DedupeWindowSeconds = clamped
			}
		}
	}

	if raw, err := LoadWolfedenRaw(paths.WolfedenCfg); err == nil {
		if n, ok := firstPositiveInt(raw, "max_pups_per_beta"); ok {
			if clamped, valid := clampRange(n, 1, 50); valid {
				cfg.MaxPupsPerBeta = clamped
				cfg.Source = "wolfeden_json"
			}
		}
		if n, ok := firstPositiveInt(raw, "max_total_active_agents"); ok {
			if clamped, valid := clampRange(n, 1, 200); valid {
				cfg.MaxTotalActiveAgents = clamped
			}
		}
		if n, ok := firstPositiveInt(raw, "pup_dedupe_window_s"); ok {
			if clamped, valid := clampRange(n, 0, 3600); valid {
				cfg.DedupeWindowSeconds = clamped
			}
		}
	}

	if raw, err := LoadWolfedenRaw(paths.FleetPolicyCfg); err == nil {
		if n, ok := firstPositiveInt(raw, "max_pups_per_beta"); ok {
			if clamped, valid := clampRange(n, 1, 50); valid {
				cfg.MaxPupsPerBeta = clamped
				cfg.Source = "fleet_policy"
			}
		}
		if n, ok := firstPositiveInt(raw, "max_total_active_agents"); ok {
			if clamped, valid := clampRange(n, 1, 200); valid {
				cfg.MaxTotalActiveAgents = clamped
			}
		}
		if v, ok := raw["pup_dedupe_window_s"].(float64); ok && v >= 0 && v == float64(int(v)) {
			if clamped, valid := clampRange(int(v), 0, 3600); valid {
				cfg.DedupeWindowSeconds = clamped
			}
		}
	}

	if v := strings.TrimSpace(os.Getenv("WOLFE_MAX_PUPS_PER_BETA")); v != "" {
		if n, err := strconv.Atoi(v); err == nil {
			if clamped, valid := clampRange(n, 1, 50); valid {
				cfg.MaxPupsPerBeta = clamped
				cfg.Source = "env"
			}
		}
	}
	if v := strings.TrimSpace(os.Getenv("WOLFE_MAX_TOTAL_ACTIVE_AGENTS")); v != "" {
		if n, err := strconv.Atoi(v); err == nil {
			if clamped, valid := clampRange(n, 1, 200); valid {
				cfg.MaxTotalActiveAgents = clamped
			}
		}
	}
	if v := strings.TrimSpace(os.Getenv("WOLFE_PUP_DEDUPE_WINDOW_S")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 0 {
			if n > 3600 {
				n = 3600
			}
			cfg.DedupeWindowSeconds = n
		}
	}

	return cfg
}

// DefaultBasaltDiscoveryTimeout is the hard upper bound for probing Basalt's
// /v1/models endpoint so model discovery never blocks CLI or runner paths.
const DefaultBasaltDiscoveryTimeout = 1500 * time.Millisecond

// DefaultBasaltDiscoveryTTL controls how long DiscoverBasaltModelsCached reuses
// a discovered model list for the same Basalt /v1/models URL.
const DefaultBasaltDiscoveryTTL = 20 * time.Second

// DefaultBasaltStaticModels is the offline fallback list returned when Basalt
// is unreachable, times out, returns non-2xx, or serves invalid JSON.
var DefaultBasaltStaticModels = []string{"qwen4-35b-a3b"}

// BasaltDiscoveryResult describes a live or cached /v1/models probe against
// the local Basalt server.
type BasaltDiscoveryResult struct {
	BaseURL   string
	ModelsURL string
	Models    []string
	Online    bool
	FromCache bool
	Fallback  bool
	Err       string
}

type basaltModelsCacheEntry struct {
	modelsURL string
	at        time.Time
	result    BasaltDiscoveryResult
}

var (
	basaltModelsCacheMu sync.Mutex
	basaltModelsCache   basaltModelsCacheEntry
)

var basaltOfflineStaticModels = []string{"qwen4-35b-a3b", "Qwen4-35B-A3B-NVFP4"}

// InvalidateBasaltModelsCache clears the TTL cache used by
// DiscoverBasaltModelsCached.
func InvalidateBasaltModelsCache() {
	basaltModelsCacheMu.Lock()
	basaltModelsCache = basaltModelsCacheEntry{}
	basaltModelsCacheMu.Unlock()
}

func cloneBasaltDiscoveryResult(r BasaltDiscoveryResult) BasaltDiscoveryResult {
	out := r
	if r.Models != nil {
		out.Models = append([]string(nil), r.Models...)
	}
	return out
}

func normalizeBasaltBaseURL(raw string) string {
	base := strings.TrimSpace(raw)
	base = strings.TrimRight(base, "/")
	if strings.HasSuffix(strings.ToLower(base), "/v1") {
		base = strings.TrimRight(base[:len(base)-3], "/")
	}
	return base
}

// BasaltBaseURL resolves the Basalt server root: WOLFEPACK_BASALT_URL, then
// BASALT_BASE_URL, then BASALT_URL, then DefaultBasaltURL. Trailing whitespace,
// "/" and "/v1" are stripped so callers can append their own path (mirrors
// providers.py's get_basalt_base_url, so the Go CLI and WolfeDen probe the
// same endpoint).
func BasaltBaseURL() string {
	for _, envKey := range []string{"WOLFEPACK_BASALT_URL", "BASALT_BASE_URL", "BASALT_URL"} {
		if base := normalizeBasaltBaseURL(os.Getenv(envKey)); base != "" {
			return base
		}
	}
	return DefaultBasaltURL
}

// BasaltModelsURL is the Basalt OpenAI-compatible models endpoint used as the
// `howl doctor` health probe.
func BasaltModelsURL() string {
	return BasaltBaseURL() + "/v1/models"
}

// DiscoverBasaltModels queries baseURL/v1/models (or BasaltBaseURL() when
// baseURL is blank) with a timeout capped at DefaultBasaltDiscoveryTimeout.
// On network, timeout, HTTP status, or JSON errors it falls back to a fresh
// copy of DefaultBasaltStaticModels with Online=false and Fallback=true.
func DiscoverBasaltModels(baseURL string, timeout time.Duration) BasaltDiscoveryResult {
	root := normalizeBasaltBaseURL(baseURL)
	if root == "" {
		root = BasaltBaseURL()
	}
	modelsURL := root + "/v1/models"

	effTimeout := timeout
	if effTimeout <= 0 || effTimeout > DefaultBasaltDiscoveryTimeout {
		effTimeout = DefaultBasaltDiscoveryTimeout
	}

	fallback := func(errMsg string) BasaltDiscoveryResult {
		return BasaltDiscoveryResult{
			BaseURL:   root,
			ModelsURL: modelsURL,
			Models:    append([]string(nil), DefaultBasaltStaticModels...),
			Online:    false,
			Fallback:  true,
			Err:       errMsg,
		}
	}

	req, err := http.NewRequest(http.MethodGet, modelsURL, nil)
	if err != nil {
		return fallback(err.Error())
	}
	req.Header.Set("Accept", "application/json")

	client := &http.Client{Timeout: effTimeout}
	resp, err := client.Do(req)
	if err != nil {
		return fallback(err.Error())
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return fallback(err.Error())
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fallback("HTTP " + strconv.Itoa(resp.StatusCode))
	}

	var payload struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
		Models []json.RawMessage `json:"models"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		return fallback(err.Error())
	}

	seen := map[string]bool{}
	var models []string
	add := func(raw string) {
		id := strings.TrimSpace(raw)
		if id == "" || seen[id] {
			return
		}
		seen[id] = true
		models = append(models, id)
	}
	for _, item := range payload.Data {
		add(item.ID)
	}
	for _, raw := range payload.Models {
		var s string
		if err := json.Unmarshal(raw, &s); err == nil {
			add(s)
			continue
		}
		var obj struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(raw, &obj); err == nil {
			add(obj.ID)
		}
	}

	return BasaltDiscoveryResult{
		BaseURL:   root,
		ModelsURL: modelsURL,
		Models:    models,
		Online:    true,
		Fallback:  false,
	}
}

// DiscoverBasaltModelsCached returns a cached /v1/models discovery result for
// BasaltBaseURL() while it is younger than DefaultBasaltDiscoveryTTL, or
// refreshes it when force is true, the URL changed, or the cache expired.
func DiscoverBasaltModelsCached(force bool, timeout time.Duration) BasaltDiscoveryResult {
	root := BasaltBaseURL()
	modelsURL := root + "/v1/models"

	if !force {
		basaltModelsCacheMu.Lock()
		if basaltModelsCache.modelsURL == modelsURL &&
			!basaltModelsCache.at.IsZero() &&
			time.Since(basaltModelsCache.at) < DefaultBasaltDiscoveryTTL {
			cached := cloneBasaltDiscoveryResult(basaltModelsCache.result)
			basaltModelsCacheMu.Unlock()
			cached.FromCache = true
			return cached
		}
		basaltModelsCacheMu.Unlock()
	}

	res := DiscoverBasaltModels(root, timeout)
	res.FromCache = false
	basaltModelsCacheMu.Lock()
	basaltModelsCache = basaltModelsCacheEntry{
		modelsURL: modelsURL,
		at:        time.Now(),
		result:    cloneBasaltDiscoveryResult(res),
	}
	basaltModelsCacheMu.Unlock()
	return cloneBasaltDiscoveryResult(res)
}

func matchBasaltModel(alias string, candidates []string) (string, bool) {
	for _, c := range candidates {
		if c == alias {
			return c, true
		}
	}
	for _, c := range candidates {
		if strings.EqualFold(c, alias) {
			return c, true
		}
	}
	return "", false
}

// DiscoverBasaltRouteKeys builds a fresh map of route keys for Basalt models
// served at baseURL without mutating BuiltinRouteKeys.
func DiscoverBasaltRouteKeys(baseURL string, timeout time.Duration) (map[string]string, bool) {
	res := DiscoverBasaltModels(baseURL, timeout)
	models := res.Models
	if len(models) == 0 {
		models = DefaultBasaltStaticModels
	}

	routes := make(map[string]string, len(models)*2+1)
	if matched, found := matchBasaltModel("qwen4-35b-a3b", models); found {
		routes["local-basalt"] = "basalt/" + matched
	} else if len(models) > 0 {
		routes["local-basalt"] = "basalt/" + models[0]
	} else {
		routes["local-basalt"] = BuiltinRouteKeys["local-basalt"]
	}

	for _, m := range models {
		routes[m] = "basalt/" + m
		routes["basalt/"+m] = "basalt/" + m
	}
	return routes, res.Online
}

// ResolveBasaltModel resolves "local-basalt", "basalt/<alias>", or a bare live
// model ID against Basalt's /v1/models endpoint.
func ResolveBasaltModel(model string, baseURL string, timeout time.Duration) (resolved string, online bool, ok bool) {
	m := strings.TrimSpace(model)
	res := DiscoverBasaltModels(baseURL, timeout)
	if m == "" {
		return "", res.Online, false
	}

	if strings.EqualFold(m, "local-basalt") {
		if res.Online && len(res.Models) > 0 {
			if matched, found := matchBasaltModel("qwen4-35b-a3b", res.Models); found {
				return "basalt/" + matched, true, true
			}
			return "basalt/" + res.Models[0], true, true
		}
		return "basalt/qwen4-35b-a3b", res.Online, true
	}

	if len(m) > len("basalt/") && strings.EqualFold(m[:len("basalt/")], "basalt/") {
		alias := strings.TrimSpace(m[len("basalt/"):])
		if alias == "" {
			return "", res.Online, false
		}
		if res.Online {
			if len(res.Models) > 0 {
				if matched, found := matchBasaltModel(alias, res.Models); found {
					return "basalt/" + matched, true, true
				}
				return "", true, false
			}
			if matched, found := matchBasaltModel(alias, basaltOfflineStaticModels); found {
				return "basalt/" + matched, true, true
			}
			return "", true, false
		}
		if matched, found := matchBasaltModel(alias, basaltOfflineStaticModels); found {
			return "basalt/" + matched, false, true
		}
		return "", false, false
	}

	if res.Online && len(res.Models) > 0 {
		if matched, found := matchBasaltModel(m, res.Models); found {
			return "basalt/" + matched, true, true
		}
	}

	return "", res.Online, false
}

// SupportedProviders matches setup.py's primary ecosystems.
var SupportedProviders = []string{"claude", "neon", "codex", "hybrid"}

// UpdateChannels lists supported WolfePack release channels.
var UpdateChannels = []string{"stable", "beta", "latest"}

// WolfeDenConfig mirrors ~/.claude/wolfeden.json (camelCase/snake_case fields used by server.py).
type WolfeDenConfig struct {
	DefaultCwd         string                 `json:"default_cwd,omitempty"`
	RecentCwds         []string               `json:"recent_cwds,omitempty"`
	AutoUpdate         bool                   `json:"auto_update,omitempty"`
	UpdateChannel      string                 `json:"update_channel,omitempty"`
	LowSpendMode       bool                   `json:"low_spend_mode,omitempty"`
	MaintenanceMode    bool                   `json:"maintenance_mode,omitempty"`
	NgrokEnabled       bool                   `json:"ngrok_enabled,omitempty"`
	NgrokDomain        string                 `json:"ngrok_domain,omitempty"`
	NgrokOAuthProvider string                 `json:"ngrok_oauth_provider,omitempty"`
	NgrokOAuthEmail    string                 `json:"ngrok_oauth_email,omitempty"`
	Extra              map[string]interface{} `json:"-"`
}

// Paths resolves all relevant WolfePack / Claude / CCR paths on the current OS.
type Paths struct {
	HomeDir             string
	ClaudeHome          string
	RepoRoot            string
	RunsDir             string
	WolfedenCfg         string
	ProfilesCfg         string
	FleetPolicyCfg      string
	AntigravityQuotaCfg string
	EngineModeStateFile string
	HowlInstallBin      string
	CCRCmd              string
	ClaudeCmd           string
	AgyCmd              string
}

// ResolvePaths locates directories cleanly across Windows, macOS, and Linux.
func ResolvePaths(repoOverride, claudeHomeOverride string) (Paths, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		home = "."
	}

	claudeHome := strings.TrimSpace(claudeHomeOverride)
	if claudeHome == "" {
		claudeHome = strings.TrimSpace(os.Getenv("CLAUDE_HOME"))
	}
	if claudeHome == "" {
		claudeHome = filepath.Join(home, ".claude")
	}

	repoRoot := FindRepoRoot(repoOverride)
	runsDir := ""
	if envRuns := strings.TrimSpace(os.Getenv("WOLFE_PACK_RUNS_DIR")); envRuns != "" {
		runsDir = envRuns
	} else if repoRoot != "" {
		runsRoot := resolveMainRepoRoot(repoRoot)
		runsDir = filepath.Join(runsRoot, "packages", "packrun", "runs")
	} else {
		runsDir = filepath.Join(claudeHome, "packrun-runs")
	}

	fleetPolicyCfg := strings.TrimSpace(os.Getenv("WOLFEPACK_FLEET_POLICY_FILE"))
	if fleetPolicyCfg == "" {
		fleetPolicyCfg = filepath.Join(claudeHome, "wolfeden-fleet-policy.json")
	}

	antigravityQuotaCfg := strings.TrimSpace(os.Getenv("WOLFEPACK_ANTIGRAVITY_QUOTA_FILE"))
	if antigravityQuotaCfg == "" {
		antigravityQuotaCfg = filepath.Join(claudeHome, "wolfeden-antigravity-quota.json")
	}

	engineModeStateFile := strings.TrimSpace(os.Getenv("WOLFEPACK_ENGINE_MODE_STATE_FILE"))
	if engineModeStateFile == "" {
		engineModeStateFile = filepath.Join(home, ".wolfepack", "engine-mode-state.json")
	}

	binName := "howl"
	installDir := filepath.Join(home, ".local", "bin")
	if runtime.GOOS == "windows" {
		binName = "howl.exe"
		localApp := os.Getenv("LOCALAPPDATA")
		if localApp == "" {
			localApp = filepath.Join(home, "AppData", "Local")
		}
		installDir = filepath.Join(localApp, "wolfepack", "bin")
	}

	return Paths{
		HomeDir:             home,
		ClaudeHome:          claudeHome,
		RepoRoot:            repoRoot,
		RunsDir:             runsDir,
		WolfedenCfg:         filepath.Join(claudeHome, "wolfeden.json"),
		ProfilesCfg:         filepath.Join(claudeHome, "wolfeden-profiles.json"),
		FleetPolicyCfg:      fleetPolicyCfg,
		AntigravityQuotaCfg: antigravityQuotaCfg,
		EngineModeStateFile: engineModeStateFile,
		HowlInstallBin:      filepath.Join(installDir, binName),
		CCRCmd:              FindCCRBinary(),
		ClaudeCmd:           FindClaudeBinary(),
		AgyCmd:              FindAgyBinary(),
	}, nil
}

// FindRepoRoot discovers the local WolfePack checkout by checking:
// 1. explicit override (--repo or WOLFE_PACK_REPO env)
// 2. current working directory & parents
// 3. relative to the running howl executable
// 4. common ~/code/wolfepack, ~/projects/wolfepack locations
func FindRepoRoot(override string) string {
	var candidates []string
	if strings.TrimSpace(override) != "" {
		candidates = append(candidates, override)
	}
	if envRepo := strings.TrimSpace(os.Getenv("WOLFE_PACK_REPO")); envRepo != "" {
		candidates = append(candidates, envRepo)
	}
	if wd, err := os.Getwd(); err == nil {
		cur := wd
		for i := 0; i < 6; i++ {
			candidates = append(candidates, cur)
			parent := filepath.Dir(cur)
			if parent == cur {
				break
			}
			cur = parent
		}
	}
	if exe, err := os.Executable(); err == nil {
		cur := filepath.Dir(exe)
		for i := 0; i < 5; i++ {
			candidates = append(candidates, cur)
			parent := filepath.Dir(cur)
			if parent == cur {
				break
			}
			cur = parent
		}
	}
	if home, err := os.UserHomeDir(); err == nil {
		for _, sub := range []string{
			filepath.Join("code", "wolfepack"),
			filepath.Join("projects", "wolfepack"),
			filepath.Join("dev", "wolfepack"),
			filepath.Join("src", "wolfepack"),
			"wolfepack",
		} {
			candidates = append(candidates, filepath.Join(home, sub))
		}
		if runtime.GOOS == "windows" {
			candidates = append(candidates, `C:\code\wolfepack`)
		}
	}

	seen := map[string]bool{}
	for _, c := range candidates {
		abs, err := filepath.Abs(c)
		if err != nil || seen[abs] {
			continue
		}
		seen[abs] = true
		if isWolfePackRoot(abs) {
			return abs
		}
	}
	return ""
}

func isWolfePackRoot(dir string) bool {
	if _, err := os.Stat(filepath.Join(dir, "CLAUDE.md")); err != nil {
		return false
	}
	if _, err := os.Stat(filepath.Join(dir, "packages", "wolfeden", "server.py")); err != nil {
		return false
	}
	return true
}

// resolveMainRepoRoot returns the main WolfePack checkout when repoRoot is a git
// worktree, so shared state (Pup runs) lands where WolfeDen — running from the
// main repo — can see it. A regular checkout, or anything unrecognised, is
// returned unchanged.
func resolveMainRepoRoot(repoRoot string) string {
	dotGit := filepath.Join(repoRoot, ".git")
	info, err := os.Stat(dotGit)
	if err != nil || info.IsDir() {
		// Regular checkout (a .git directory), or not a git repo at all.
		return repoRoot
	}

	// A worktree's .git is a file: "gitdir: <main>/.git/worktrees/<name>".
	b, err := os.ReadFile(dotGit)
	if err != nil {
		return repoRoot
	}
	rawGD := ""
	for _, line := range strings.Split(string(b), "\n") {
		line = strings.TrimSpace(line)
		if len(line) >= len("gitdir:") && strings.EqualFold(line[:len("gitdir:")], "gitdir:") {
			rawGD = strings.TrimSpace(line[len("gitdir:"):])
			break
		}
	}
	if rawGD == "" {
		return repoRoot
	}
	if !filepath.IsAbs(rawGD) {
		rawGD = filepath.Join(repoRoot, rawGD)
	}
	gd := filepath.Clean(rawGD)

	// <main>/.git/worktrees/<name> -> <main>
	if strings.EqualFold(filepath.Base(filepath.Dir(gd)), "worktrees") {
		mainGitDir := filepath.Dir(filepath.Dir(gd))
		mainRoot := filepath.Dir(mainGitDir)
		if isWolfePackRoot(mainRoot) {
			return mainRoot
		}
	}
	return repoRoot
}

// FindCCRBinary locates Claude Code Router across Windows, macOS, and Linux.
func FindCCRBinary() string {
	if runtime.GOOS == "windows" {
		if appData := os.Getenv("APPDATA"); appData != "" {
			cand := filepath.Join(appData, "claude-code-router", "bin", "ccr-claude-code-wrapper-claude-code.cmd")
			if _, err := os.Stat(cand); err == nil {
				return cand
			}
			npmCmd := filepath.Join(appData, "npm", "ccr.cmd")
			if _, err := os.Stat(npmCmd); err == nil {
				return npmCmd
			}
		}
	}
	for _, name := range []string{"ccr-claude-code-wrapper-claude-code", "ccr"} {
		if p := LookPathSimple(name); p != "" {
			return p
		}
	}
	return ""
}

// FindClaudeBinary locates the native Claude Code CLI across Windows, macOS,
// and Linux: PATH first, then the ~/.local/bin location the native installer
// uses. Returns "" when no claude binary exists.
func FindClaudeBinary() string {
	if p := LookPathSimple("claude"); p != "" {
		return p
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return ""
	}
	var candidates []string
	if runtime.GOOS == "windows" {
		candidates = append(candidates, filepath.Join(home, ".local", "bin", "claude.exe"))
	}
	candidates = append(candidates, filepath.Join(home, ".local", "bin", "claude"))
	for _, cand := range candidates {
		if info, err := os.Stat(cand); err == nil && !info.IsDir() {
			return cand
		}
	}
	return ""
}

// FindAgyBinary locates the native Antigravity CLI (`agy`) across Windows,
// macOS, and Linux: WOLFE_AGY_DISABLE=1 disables discovery (for hermetic tests),
// WOLFE_AGY_BIN overrides explicitly, otherwise PATH then standard install dirs.
func FindAgyBinary() string {
	switch strings.ToLower(strings.TrimSpace(os.Getenv("WOLFE_AGY_DISABLE"))) {
	case "1", "true", "yes":
		return ""
	}
	if explicit := strings.TrimSpace(os.Getenv("WOLFE_AGY_BIN")); explicit != "" {
		if info, err := os.Stat(explicit); err == nil && !info.IsDir() {
			return explicit
		}
		return ""
	}
	if p := LookPathSimple("agy"); p != "" {
		return p
	}
	home, err := os.UserHomeDir()
	if err != nil {
		home = ""
	}
	var candidates []string
	if runtime.GOOS == "windows" {
		localApp := strings.TrimSpace(os.Getenv("LOCALAPPDATA"))
		if localApp == "" && home != "" {
			localApp = filepath.Join(home, "AppData", "Local")
		}
		if localApp != "" {
			candidates = append(candidates,
				filepath.Join(localApp, "agy", "bin", "agy.exe"),
				filepath.Join(localApp, "agy", "bin", "agy.cmd"),
			)
		}
	}
	if home != "" {
		candidates = append(candidates, filepath.Join(home, ".local", "bin", "agy"))
	}
	candidates = append(candidates, "/usr/local/bin/agy")
	for _, cand := range candidates {
		if info, err := os.Stat(cand); err == nil && !info.IsDir() {
			return cand
		}
	}
	return ""
}

// LookPathSimple is a thin wrapper around PATH resolution used across packages.
func LookPathSimple(bin string) string {
	pathEnv := os.Getenv("PATH")
	if pathEnv == "" {
		return ""
	}
	exts := []string{""}
	if runtime.GOOS == "windows" {
		exts = []string{".exe", ".cmd", ".bat", ""}
	}
	for _, dir := range filepath.SplitList(pathEnv) {
		if dir == "" {
			continue
		}
		for _, ext := range exts {
			cand := filepath.Join(dir, bin+ext)
			if info, err := os.Stat(cand); err == nil && !info.IsDir() {
				return cand
			}
		}
	}
	return ""
}

// LoadWolfedenRaw reads ~/.claude/wolfeden.json preserving unknown fields.
func LoadWolfedenRaw(path string) (map[string]interface{}, error) {
	raw := map[string]interface{}{}
	b, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return raw, nil
		}
		return raw, err
	}
	if err := json.Unmarshal(b, &raw); err != nil {
		return map[string]interface{}{}, err
	}
	return raw, nil
}

// SaveWolfedenRaw writes ~/.claude/wolfeden.json cleanly (UTF-8, LF, 2-space indent).
func SaveWolfedenRaw(path string, data map[string]interface{}) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	out, err := json.MarshalIndent(data, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(out, '\n'), 0o644)
}

// LowSpendConfig captures global and pack/platform-scoped Low-Spend settings from wolfeden.json.
type LowSpendConfig struct {
	LowSpend           bool
	Maintenance        bool
	Scope              string   // "", "none", "global", "standby_exhausted", "platform:<name>"
	ExhaustedPlatforms []string // e.g. ["claude"]
	ActivePlatform     string   // e.g. "antigravity"
}

// ReadLowSpendConfig reads low_spend_mode, low_spend_scope,
// low_spend_active_platform, low_spend_exhausted_platforms and
// maintenance_mode from wolfeden.json. Scope, platform and exhausted-platform
// values are trimmed and lowercased; exhausted platforms are deduplicated.
// Maintenance Mode only counts while the global Low-Spend scope is active
// (scope "" or "global"), so a standby-only or platform-scoped exhaustion
// never pauses task runs.
func ReadLowSpendConfig(path string) LowSpendConfig {
	cfg := LowSpendConfig{}
	raw, err := LoadWolfedenRaw(path)
	if err != nil {
		return cfg
	}
	if v, ok := raw["low_spend_mode"].(bool); ok {
		cfg.LowSpend = v
	}
	if v, ok := raw["low_spend_scope"].(string); ok {
		cfg.Scope = strings.ToLower(strings.TrimSpace(v))
	}
	if v, ok := raw["low_spend_active_platform"].(string); ok {
		cfg.ActivePlatform = strings.ToLower(strings.TrimSpace(v))
	}
	if list, ok := raw["low_spend_exhausted_platforms"].([]interface{}); ok {
		seen := map[string]bool{}
		for _, item := range list {
			if s, ok := item.(string); ok {
				s = strings.ToLower(strings.TrimSpace(s))
				if s != "" && !seen[s] {
					seen[s] = true
					cfg.ExhaustedPlatforms = append(cfg.ExhaustedPlatforms, s)
				}
			}
		}
	}
	if v, ok := raw["maintenance_mode"].(bool); ok && v && cfg.LowSpend && (cfg.Scope == "" || cfg.Scope == "global") {
		cfg.Maintenance = true
	}
	return cfg
}

// ReadLowSpendFlags reads low_spend_mode and maintenance_mode from
// wolfeden.json, keeping the legacy two-flag view: Low-Spend only counts
// while the scope is global (absent or "global"), so a standby-only or
// platform-scoped exhaustion reports no global Low-Spend to older callers
// (e.g. howl doctor).
func ReadLowSpendFlags(path string) (lowSpend bool, maintenance bool) {
	c := ReadLowSpendConfig(path)
	return c.LowSpend && (c.Scope == "" || c.Scope == "global"), c.Maintenance
}

// DetectDefaultProjectsDir returns wolfeden.json default_cwd, repo parent, or ~/code fallback.
func DetectDefaultProjectsDir(paths Paths) string {
	raw, _ := LoadWolfedenRaw(paths.WolfedenCfg)
	if s, ok := raw["default_cwd"].(string); ok && strings.TrimSpace(s) != "" {
		return strings.TrimSpace(s)
	}
	if paths.RepoRoot != "" {
		parent := filepath.Dir(paths.RepoRoot)
		if parent != "" && parent != paths.RepoRoot {
			return parent
		}
	}
	for _, sub := range []string{"projects", "code", "dev", "src", "workspace", "repos"} {
		cand := filepath.Join(paths.HomeDir, sub)
		if info, err := os.Stat(cand); err == nil && info.IsDir() {
			return cand
		}
	}
	return paths.HomeDir
}
