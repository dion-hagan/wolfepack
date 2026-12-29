package runner

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

func TestResolveModel2026Frontier(t *testing.T) {
	cases := map[string]string{
		"qwen4":                    "OpenRouter/qwen/qwen4-35b-a3b",
		"deepseek":                 "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
		"glm":                      "OpenRouter/z-ai/glm-5.3-flash[1m]",
		"glm-pro":                  "OpenRouter/z-ai/glm-5.4",
		"antigravity-pro":          "gemini-4-neon-high",
		"gemini-4-neon":            "gemini-4-neon-high",
		"gemini-4-neon-xhigh":      "gemini-4-neon-xhigh",
		"antigravity-flash":        "OpenRouter/google/gemini-4-argon",
		"antigravity-flash-lite":   "OpenRouter/google/gemini-4-hydrogen",
		"codex-gpt":                "OpenRouter/openai/gpt-6.2-sol",
		"codex-mini":               "OpenRouter/openai/gpt-6-luna",
		"local-vllm":               "vLLM/qwen4-35b-a3b",
		"local-basalt":             "basalt/qwen4-35b-a3b",
		"OpenRouter/x-ai/grok-4.7": "OpenRouter/x-ai/grok-4.7",
	}
	for in, want := range cases {
		if !IsValidModel(in) {
			t.Fatalf("expected IsValidModel(%q) = true", in)
		}
		if got := ResolveModel(in); got != want {
			t.Errorf("ResolveModel(%q) = %q, want %q", in, got, want)
		}
	}
	if IsValidModel("invalid model space") {
		t.Errorf("expected invalid model string to be rejected")
	}
}

// Ollama support is gone: the local-qwen alias and every ollama/* route must
// fail validation, and Run must reject them at the --model gate before any
// worker CLI is spawned.
func TestOllamaRoutesRejected(t *testing.T) {
	for _, model := range []string{"local-qwen", "ollama/qwen4:35b-a3b", "ollama/qwen3:14b", "ollama/qwen3:8b"} {
		if IsValidModel(model) {
			t.Errorf("expected IsValidModel(%q) = false after Ollama removal", model)
		}
	}
	for _, model := range []string{"local-qwen", "ollama/qwen4:35b-a3b"} {
		res, err := Run(Options{Model: model, Task: "never executed"})
		if err == nil {
			t.Fatalf("expected Run to reject --model %q", model)
		}
		if res.ExitCode != 1 {
			t.Errorf("expected exit code 1 for %q, got %d", model, res.ExitCode)
		}
		if !strings.Contains(err.Error(), "invalid --model") {
			t.Errorf("expected an invalid --model error for %q, got %v", model, err)
		}
		// Only the hint list matters here: the message echoes the rejected
		// model name itself, so inspect the part after "expected ".
		hint := err.Error()
		if idx := strings.Index(hint, "expected "); idx >= 0 {
			hint = hint[idx:]
		}
		if strings.Contains(hint, "local-qwen") || strings.Contains(hint, "ollama") {
			t.Errorf("the invalid --model hint must not advertise Ollama routes: %v", err)
		}
	}
}

// --- Basalt (local Qwen4) routes -----------------------------------------

func TestBasaltModelAliasesValidateAndResolve(t *testing.T) {
	cases := map[string]string{
		// The short key resolves through BuiltinRouteKeys.
		"local-basalt": "basalt/qwen4-35b-a3b",
		// Fully-qualified routes pass through untouched, in either case spelling.
		"basalt/qwen4-35b-a3b":       "basalt/qwen4-35b-a3b",
		"Basalt/Qwen4-35B-A3B-NVFP4": "Basalt/Qwen4-35B-A3B-NVFP4",
		// A bare NVFP4 model name is accepted and gains the provider prefix.
		"Qwen4-35B-A3B-NVFP4": "basalt/Qwen4-35B-A3B-NVFP4",
		"qwen4-35b-a3b-nvfp4": "basalt/Qwen4-35B-A3B-NVFP4",
	}
	for in, want := range cases {
		if !IsValidModel(in) {
			t.Errorf("expected IsValidModel(%q) = true", in)
		}
		if got := ResolveModel(in); got != want {
			t.Errorf("ResolveModel(%q) = %q, want %q", in, got, want)
		}
	}

	// A bare model name that is not the NVFP4 quant stays a bare name: the
	// prefix is added only for the route the Basalt server actually serves.
	if got := ResolveModel("qwen4-35b-a3b"); got != "qwen4-35b-a3b" {
		t.Errorf("expected a bare non-NVFP4 name to pass through, got %q", got)
	}
	if IsValidModel("basalt/") || IsValidModel("basalt") {
		t.Errorf("expected a bare basalt prefix with no model name to be rejected")
	}
}

func TestApplyGuardrailsLowSpendBasalt(t *testing.T) {
	// Plan mode is read-only, so the local Basalt route is kept as-is.
	dec, err := ApplyGuardrails("local-basalt", "plan", "pup", "Explore the parser", true, false, true, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "local-basalt" || dec.PermissionMode != "plan" {
		t.Fatalf("expected local-basalt/plan kept in low-spend plan mode, got %s/%s", dec.Model, dec.PermissionMode)
	}
	if dec.ResolvedModel != "basalt/qwen4-35b-a3b" {
		t.Errorf("expected the resolved Basalt route, got %q", dec.ResolvedModel)
	}

	// A build in acceptEdits is redirected to qwen4 (OpenRouter) with a warning.
	dec, err = ApplyGuardrails("local-basalt", "acceptEdits", "pup", "Build parser", true, false, true, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "qwen4" {
		t.Fatalf("expected the local-basalt build redirect to qwen4, got %s", dec.Model)
	}
	if dec.ResolvedModel != "OpenRouter/qwen/qwen4-35b-a3b" {
		t.Errorf("expected the resolved qwen4 route, got %q", dec.ResolvedModel)
	}
	if !strings.Contains(strings.Join(dec.Warnings, "\n"), "local-basalt") {
		t.Errorf("expected a warning naming local-basalt, got %v", dec.Warnings)
	}
	if !strings.Contains(dec.PromptPrefix, "LOW-SPEND BUILDER GUARDRAIL") {
		t.Errorf("missing builder guardrail: %q", dec.PromptPrefix)
	}

	// forceModel bypasses the redirect entirely.
	dec, err = ApplyGuardrails("local-basalt", "acceptEdits", "pup", "Build parser", true, true, true, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "local-basalt" || dec.PermissionMode != "acceptEdits" {
		t.Fatalf("expected --force-model to keep local-basalt/acceptEdits, got %s/%s", dec.Model, dec.PermissionMode)
	}
	if dec.ResolvedModel != "basalt/qwen4-35b-a3b" {
		t.Errorf("expected the resolved Basalt route, got %q", dec.ResolvedModel)
	}
}

func TestBasaltModelsURLDefaultsAndEnvOverrides(t *testing.T) {
	// t.Setenv to "" clears any real value so the default is exercised.
	t.Setenv("WOLFEPACK_BASALT_URL", "")
	t.Setenv("BASALT_URL", "")
	if got := config.BasaltBaseURL(); got != config.DefaultBasaltURL {
		t.Errorf("expected default base %q, got %q", config.DefaultBasaltURL, got)
	}
	if got := config.BasaltModelsURL(); got != "http://127.0.0.1:8085/v1/models" {
		t.Errorf("expected the default models URL, got %q", got)
	}

	// WOLFEPACK_BASALT_URL wins over BASALT_URL, and trailing / and /v1 are stripped.
	t.Setenv("BASALT_URL", "http://127.0.0.1:9999")
	t.Setenv("WOLFEPACK_BASALT_URL", "  http://192.168.1.50:8085/v1/  ")
	if got := config.BasaltBaseURL(); got != "http://192.168.1.50:8085" {
		t.Errorf("expected the env override with /v1 and slashes stripped, got %q", got)
	}
	if got := config.BasaltModelsURL(); got != "http://192.168.1.50:8085/v1/models" {
		t.Errorf("expected the overridden models URL, got %q", got)
	}

	// BASALT_URL alone is honoured, and a case-varied /V1 is stripped too.
	t.Setenv("WOLFEPACK_BASALT_URL", "")
	t.Setenv("BASALT_URL", "http://10.0.0.7:8085/V1")
	if got := config.BasaltModelsURL(); got != "http://10.0.0.7:8085/v1/models" {
		t.Errorf("expected BASALT_URL to be honoured with /V1 stripped, got %q", got)
	}

	// A whitespace-only override falls back to the default rather than an empty base.
	t.Setenv("BASALT_URL", "   ")
	if got := config.BasaltModelsURL(); got != "http://127.0.0.1:8085/v1/models" {
		t.Errorf("expected a blank override to fall back to the default, got %q", got)
	}
}

func TestApplyGuardrailsLowSpendAndMaintenance(t *testing.T) {
	// Reviewer in low-spend routes to glm-pro + plan with contract.
	dec, err := ApplyGuardrails("deepseek", "acceptEdits", "reviewer", "Review PR", true, false, true, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "glm-pro" || dec.PermissionMode != "plan" {
		t.Fatalf("expected glm-pro/plan for reviewer, got %s/%s", dec.Model, dec.PermissionMode)
	}
	if !strings.Contains(dec.PromptPrefix, "LOW-SPEND REVIEWER CONTRACT") {
		t.Fatalf("missing reviewer contract: %q", dec.PromptPrefix)
	}

	// Non-plan Qwen4 build in low-spend redirects to qwen4 (OpenRouter).
	dec, err = ApplyGuardrails("local-vllm", "acceptEdits", "pup", "Build parser", true, false, true, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "qwen4" {
		t.Fatalf("expected local-vllm build redirect to qwen4, got %s", dec.Model)
	}
	if !strings.Contains(dec.PromptPrefix, "LOW-SPEND BUILDER GUARDRAIL") {
		t.Fatalf("missing builder guardrail: %q", dec.PromptPrefix)
	}

	// Every model in the cloud fallback chain is preserved in low-spend
	// acceptEdits builds; anything else redirects to the qwen4 default.
	for _, keep := range []string{"qwen4", "deepseek", "glm"} {
		dec, err = ApplyGuardrails(keep, "acceptEdits", "pup", "Build parser", true, false, true, false)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if dec.Model != keep {
			t.Errorf("expected low-spend acceptEdits to keep %s, got %s", keep, dec.Model)
		}
	}
	dec, err = ApplyGuardrails("antigravity-pro", "acceptEdits", "pup", "Build parser", true, false, true, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "qwen4" {
		t.Errorf("expected antigravity-pro build redirect to qwen4, got %s", dec.Model)
	}

	// Maintenance mode blocks normal task runs unless ForceModel is set or role/label is incident-watch.
	_, err = ApplyGuardrails("deepseek", "acceptEdits", "pup", "Add feature", true, false, true, true)
	if err == nil {
		t.Fatalf("expected maintenance mode error for feature task")
	}
	dec, err = ApplyGuardrails("deepseek", "plan", "pup", "incident-watch alert", true, false, true, true)
	if err != nil {
		t.Fatalf("expected incident-watch to be permitted in maintenance mode: %v", err)
	}
}

func TestModelPlatform(t *testing.T) {
	cases := map[string]string{
		"claude-opus":                     "claude",
		"claude-sonnet":                   "claude",
		"Anthropic/claude-haiku":          "claude",
		"opus":                            "claude",
		"sonnet":                          "claude",
		"haiku":                           "claude",
		"fable":                           "claude",
		"antigravity-pro":                 "antigravity",
		"antigravity-flash-lite":          "antigravity",
		"OpenRouter/google/gemini-4-neon": "antigravity",
		"gemini-4-pro":                    "antigravity",
		"codex-gpt":                       "codex",
		"OpenRouter/openai/gpt-6.2-sol":   "codex",
		"openai/gpt-5":                    "codex",
		"gpt-6.2-sol":                     "codex",
		"local-basalt":                    "local-basalt",
		"basalt/qwen4-35b-a3b":            "local-basalt",
		"Qwen4-35B-A3B-NVFP4":             "local-basalt",
		"local-vllm":                      "local-vllm",
		"vLLM/qwen4-35b-a3b":              "local-vllm",
		"qwen4":                           "openrouter",
		"deepseek":                        "openrouter",
		"glm":                             "openrouter",
		"glm-pro":                         "openrouter",
		"OpenRouter/qwen/qwen4-35b-a3b":   "openrouter",
		"":                                "",
		"mystery-model":                   "",
	}
	for in, want := range cases {
		if got := ModelPlatform(in); got != want {
			t.Errorf("ModelPlatform(%q) = %q, want %q", in, got, want)
		}
	}
}

// A standby-only exhaustion must never touch healthy primary-pack runs: only
// models on the exhausted platform are redirected.
func TestApplyScopedGuardrailsStandbyExhaustedDoesNotBlockHealthyPrimary(t *testing.T) {
	cfg := config.LowSpendConfig{
		Scope:              "standby_exhausted",
		ExhaustedPlatforms: []string{"claude"},
		ActivePlatform:     "antigravity",
	}

	// A healthy primary build stays exactly as requested.
	dec, err := ApplyScopedGuardrails("antigravity-pro", "acceptEdits", "pup", "Build parser", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "antigravity-pro" || dec.PermissionMode != "acceptEdits" {
		t.Errorf("expected antigravity-pro/acceptEdits kept, got %s/%s", dec.Model, dec.PermissionMode)
	}
	if dec.LowSpendActive {
		t.Errorf("expected LowSpendActive=false for a healthy primary platform")
	}
	if len(dec.Warnings) != 0 {
		t.Errorf("expected zero warnings for a healthy primary platform, got %v", dec.Warnings)
	}
	if dec.LowSpendScope != "standby_exhausted" {
		t.Errorf("expected LowSpendScope=standby_exhausted, got %q", dec.LowSpendScope)
	}
	if dec.PromptPrefix != "" {
		t.Errorf("expected no prompt contract for an untouched healthy run, got %q", dec.PromptPrefix)
	}

	// Beta leads on a healthy platform are left alone too.
	dec, err = ApplyScopedGuardrails("antigravity-pro", "acceptEdits", "beta", "Lead parser work", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "antigravity-pro" || dec.PermissionMode != "acceptEdits" || dec.LowSpendActive || len(dec.Warnings) != 0 {
		t.Errorf("expected the healthy beta run kept and unflagged, got %s/%s active=%v warnings=%v", dec.Model, dec.PermissionMode, dec.LowSpendActive, dec.Warnings)
	}

	// The local Basalt route stays untouched as well.
	dec, err = ApplyScopedGuardrails("local-basalt", "acceptEdits", "pup", "Build parser", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "local-basalt" || dec.PermissionMode != "acceptEdits" || dec.LowSpendActive || len(dec.Warnings) != 0 {
		t.Errorf("expected the healthy local-basalt run kept and unflagged, got %s/%s active=%v warnings=%v", dec.Model, dec.PermissionMode, dec.LowSpendActive, dec.Warnings)
	}
	if dec.ResolvedModel != "basalt/qwen4-35b-a3b" {
		t.Errorf("expected the resolved Basalt route, got %q", dec.ResolvedModel)
	}

	// A claude build is redirected to the qwen4 OpenRouter default.
	dec, err = ApplyScopedGuardrails("claude-opus", "acceptEdits", "pup", "Build parser", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "qwen4" || dec.PermissionMode != "acceptEdits" {
		t.Errorf("expected the claude build redirect to qwen4/acceptEdits, got %s/%s", dec.Model, dec.PermissionMode)
	}
	if !dec.LowSpendActive {
		t.Errorf("expected LowSpendActive=true for an exhausted-platform redirect")
	}
	if !strings.Contains(strings.Join(dec.Warnings, "\n"), "[low-spend:claude]") {
		t.Errorf("expected a [low-spend:claude] warning, got %v", dec.Warnings)
	}
	if !strings.Contains(dec.PromptPrefix, "LOW-SPEND BUILDER GUARDRAIL") {
		t.Errorf("missing builder guardrail: %q", dec.PromptPrefix)
	}
	if dec.ResolvedModel != "OpenRouter/qwen/qwen4-35b-a3b" {
		t.Errorf("expected the resolved qwen4 route, got %q", dec.ResolvedModel)
	}

	// A claude reviewer routes to glm-pro/plan with the reviewer contract.
	dec, err = ApplyScopedGuardrails("claude-sonnet", "acceptEdits", "reviewer", "Review PR", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "glm-pro" || dec.PermissionMode != "plan" || !dec.LowSpendActive {
		t.Errorf("expected the claude reviewer redirect to glm-pro/plan, got %s/%s active=%v", dec.Model, dec.PermissionMode, dec.LowSpendActive)
	}
	if !strings.Contains(dec.PromptPrefix, "LOW-SPEND REVIEWER CONTRACT") {
		t.Errorf("missing reviewer contract: %q", dec.PromptPrefix)
	}

	// A claude beta lead routes to glm-pro/plan without the global idle warning.
	dec, err = ApplyScopedGuardrails("claude-opus", "acceptEdits", "beta", "Lead parser work", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "glm-pro" || dec.PermissionMode != "plan" || !dec.LowSpendActive {
		t.Errorf("expected the claude beta redirect to glm-pro/plan, got %s/%s active=%v", dec.Model, dec.PermissionMode, dec.LowSpendActive)
	}
	if strings.Contains(strings.Join(dec.Warnings, "\n"), "Betas should remain idle") {
		t.Errorf("scoped exhaustion must not emit the global beta idle warning, got %v", dec.Warnings)
	}

	// --force-model bypasses the scoped redirect entirely.
	dec, err = ApplyScopedGuardrails("claude-opus", "acceptEdits", "pup", "Build parser", true, true, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "claude-opus" || dec.PermissionMode != "acceptEdits" {
		t.Errorf("expected --force-model to keep claude-opus/acceptEdits, got %s/%s", dec.Model, dec.PermissionMode)
	}
	if len(dec.Warnings) != 0 {
		t.Errorf("expected zero warnings with --force-model, got %v", dec.Warnings)
	}
}

func TestApplyScopedGuardrailsPlatformScopeAndGlobalScope(t *testing.T) {
	// platform:antigravity — only the named platform's runs are redirected.
	cfg := config.LowSpendConfig{Scope: "platform:antigravity"}

	dec, err := ApplyScopedGuardrails("antigravity-pro", "acceptEdits", "pup", "Build parser", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "qwen4" || !dec.LowSpendActive {
		t.Errorf("expected the antigravity build redirect to qwen4, got %s active=%v", dec.Model, dec.LowSpendActive)
	}
	if !strings.Contains(strings.Join(dec.Warnings, "\n"), "[low-spend:antigravity]") {
		t.Errorf("expected a [low-spend:antigravity] warning, got %v", dec.Warnings)
	}
	if dec.LowSpendScope != "platform:antigravity" {
		t.Errorf("expected LowSpendScope=platform:antigravity, got %q", dec.LowSpendScope)
	}

	for _, model := range []string{"claude-opus", "codex-gpt", "local-basalt"} {
		dec, err = ApplyScopedGuardrails(model, "acceptEdits", "pup", "Build parser", true, false, cfg)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if dec.Model != model || dec.PermissionMode != "acceptEdits" || dec.LowSpendActive || len(dec.Warnings) != 0 {
			t.Errorf("expected %s kept and unflagged under platform:antigravity, got %s/%s active=%v warnings=%v", model, dec.Model, dec.PermissionMode, dec.LowSpendActive, dec.Warnings)
		}
	}

	// low_spend_mode on with a standby-only scope still only scopes to the exhausted platform.
	cfg = config.LowSpendConfig{LowSpend: true, Scope: "standby_exhausted", ExhaustedPlatforms: []string{"claude"}}
	dec, err = ApplyScopedGuardrails("antigravity-pro", "acceptEdits", "pup", "Build parser", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "antigravity-pro" || dec.LowSpendActive || len(dec.Warnings) != 0 {
		t.Errorf("expected the healthy antigravity run untouched under standby scope, got %s active=%v warnings=%v", dec.Model, dec.LowSpendActive, dec.Warnings)
	}
	dec, err = ApplyScopedGuardrails("local-basalt", "acceptEdits", "pup", "Build parser", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "local-basalt" || dec.LowSpendActive || len(dec.Warnings) != 0 {
		t.Errorf("expected the healthy local-basalt run untouched under standby scope, got %s active=%v warnings=%v", dec.Model, dec.LowSpendActive, dec.Warnings)
	}
	dec, err = ApplyScopedGuardrails("claude-opus", "acceptEdits", "pup", "Build parser", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "qwen4" || !dec.LowSpendActive {
		t.Errorf("expected the claude build redirect under standby scope, got %s active=%v", dec.Model, dec.LowSpendActive)
	}

	// global — the historical full low-spend routing across every platform.
	cfg = config.LowSpendConfig{LowSpend: true, Scope: "global"}
	dec, err = ApplyScopedGuardrails("local-basalt", "acceptEdits", "pup", "Build parser", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "qwen4" || !dec.LowSpendActive || dec.LowSpendScope != "global" {
		t.Errorf("expected the global-scope local-basalt build redirect to qwen4, got %s active=%v scope=%q", dec.Model, dec.LowSpendActive, dec.LowSpendScope)
	}
	dec, err = ApplyScopedGuardrails("antigravity-pro", "acceptEdits", "pup", "Build parser", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "qwen4" {
		t.Errorf("expected the global-scope antigravity build redirect to qwen4, got %s", dec.Model)
	}
	dec, err = ApplyScopedGuardrails("deepseek", "acceptEdits", "reviewer", "Review PR", true, false, cfg)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "glm-pro" || dec.PermissionMode != "plan" || !strings.Contains(dec.PromptPrefix, "LOW-SPEND REVIEWER CONTRACT") {
		t.Errorf("expected the global-scope reviewer routing to glm-pro/plan with contract, got %s/%s prefix=%q", dec.Model, dec.PermissionMode, dec.PromptPrefix)
	}

	// Maintenance Mode is enforced in the global scope only.
	mcfg := config.LowSpendConfig{LowSpend: true, Maintenance: true, Scope: "global"}
	_, err = ApplyScopedGuardrails("deepseek", "acceptEdits", "pup", "Add feature", true, false, mcfg)
	if err == nil {
		t.Fatalf("expected maintenance mode error for a global-scope feature task")
	}
	dec, err = ApplyScopedGuardrails("deepseek", "plan", "pup", "incident-watch alert", true, false, mcfg)
	if err != nil {
		t.Fatalf("expected incident-watch to be permitted in maintenance mode: %v", err)
	}
	if !strings.Contains(dec.PromptPrefix, "INCIDENT-WATCH ONLY") {
		t.Errorf("expected the incident-watch contract, got %q", dec.PromptPrefix)
	}

	// A scoped config suppresses Maintenance even with maintenance_mode on.
	scfg := config.LowSpendConfig{LowSpend: true, Maintenance: true, Scope: "standby_exhausted", ExhaustedPlatforms: []string{"claude"}}
	dec, err = ApplyScopedGuardrails("antigravity-pro", "acceptEdits", "pup", "Add feature", true, false, scfg)
	if err != nil {
		t.Fatalf("expected no maintenance error in standby scope: %v", err)
	}
	if dec.Maintenance {
		t.Errorf("expected Maintenance=false outside the global scope")
	}

	// An empty scope with low_spend off is a plain no-op reported as "none".
	dec, err = ApplyScopedGuardrails("claude-opus", "acceptEdits", "pup", "Build parser", true, false, config.LowSpendConfig{})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "claude-opus" || dec.LowSpendActive || dec.LowSpendScope != "none" || len(dec.Warnings) != 0 {
		t.Errorf("expected a disabled config to be a no-op, got %s active=%v scope=%q warnings=%v", dec.Model, dec.LowSpendActive, dec.LowSpendScope, dec.Warnings)
	}

	// A legacy empty scope with low_spend on still enforces and reports global.
	dec, err = ApplyScopedGuardrails("claude-opus", "acceptEdits", "pup", "Build parser", true, false, config.LowSpendConfig{LowSpend: true})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "qwen4" || !dec.LowSpendActive || dec.LowSpendScope != "global" {
		t.Errorf("expected the legacy empty scope to enforce global low-spend, got %s active=%v scope=%q", dec.Model, dec.LowSpendActive, dec.LowSpendScope)
	}
}

func TestStreamLineWritesMetaAndEventsJSONL(t *testing.T) {
	dir := t.TempDir()
	metaPath := filepath.Join(dir, "test-run.meta.json")
	eventsPath := filepath.Join(dir, "test-run.events.jsonl")
	meta := &Meta{
		RunID:     "test-run",
		Label:     "Smoke test",
		Model:     "deepseek",
		Status:    "running",
		StartedAt: isoNow(),
	}
	if err := writeMeta(metaPath, meta); err != nil {
		t.Fatal(err)
	}
	state := newStreamState()
	state.progressWriter = &safeBuffer{}

	handleStreamLine(`{"type":"assistant","session_id":"sess-123","message":{"content":[{"type":"text","text":"Working..."}]}}`, metaPath, eventsPath, meta, state)
	handleStreamLine(`{"type":"result","subtype":"success","session_id":"sess-123","result":"All tests passed.","total_cost_usd":0.012,"num_turns":3,"duration_ms":1500,"is_error":false}`, metaPath, eventsPath, meta, state)

	if meta.SessionID == nil || *meta.SessionID != "sess-123" {
		t.Fatalf("expected session_id sess-123, got %v", meta.SessionID)
	}
	if state.finalResultText != "All tests passed." {
		t.Fatalf("unexpected finalResultText: %q", state.finalResultText)
	}
	evData, err := os.ReadFile(eventsPath)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(evData)), "\n")
	if len(lines) != 2 {
		t.Fatalf("expected 2 NDJSON lines, got %d", len(lines))
	}
	loaded := readMeta(t, metaPath)
	if loaded.Usage["total_cost_usd"] != 0.012 {
		t.Fatalf("expected total_cost_usd 0.012 in meta, got %v", loaded.Usage["total_cost_usd"])
	}
}

// --- 1. DefaultAllowedTools safety surface -------------------------------

func TestDefaultAllowedToolsIncludesSafeExcludesDestructive(t *testing.T) {
	have := map[string]bool{}
	for _, tool := range DefaultAllowedTools {
		if have[tool] {
			t.Errorf("duplicate entry in DefaultAllowedTools: %q", tool)
		}
		have[tool] = true
	}

	safeCommands := []string{
		"python -m unittest *",
		"python -m pytest *",
		"python -m ruff *",
		"python -m mypy*",
		"python -m py_compile *",
		"python -B -m unittest *",
		"python -B -m pytest *",
		"python -B -m ruff *",
		"python -B -m mypy*",
		"python -B -m py_compile *",
		"pytest *",
		"ruff *",
		"mypy *",
		"python scripts/check.py *",
		"python -B scripts/check.py *",
		"python scripts/source-index.py *",
		"python -B scripts/source-index.py *",
		"python scripts/set-preview.py *",
		"python -B scripts/set-preview.py *",
		"python .wolfepack-tmp/*.py",
		"python .wolfepack-tmp/*.py *",
		"python -B .wolfepack-tmp/*.py",
		"python -B .wolfepack-tmp/*.py *",
		"go test *",
		"go vet *",
		"go build *",
		"go version",
		"go -C * test *",
		"go -C * vet *",
		"go -C * build *",
		"deno task *",
		"node --check *",
		"git status*",
		"git diff*",
		"git -C * status*",
		"git -C * diff*",
		"git --no-pager status*",
		"git --no-pager diff*",
		"git --no-pager log*",
		"git --no-pager show*",
		"git log*",
		"git show*",
		"git -C * log*",
		"git -C * show*",
		"gofmt -l *",
		"gofmt -d *",
		"go fmt *",
		"git rev-parse *",
		"git -C * rev-parse *",
		"git rev-list *",
		"git -C * rev-list *",
		"git branch --show-current",
		"git -C * branch --show-current",
		"git branch --list*",
		"git -C * branch --list*",
		"git ls-files*",
		"git -C * ls-files*",
	}
	for _, prefix := range []string{"Bash(", "PowerShell("} {
		for _, cmd := range safeCommands {
			rule := prefix + cmd + ")"
			if !have[rule] {
				t.Errorf("DefaultAllowedTools is missing safe rule %q", rule)
			}
		}
	}

	for _, rule := range []string{"Read", "Edit", "Write", "Glob", "Grep"} {
		if !have[rule] {
			t.Errorf("DefaultAllowedTools is missing core tool %q", rule)
		}
	}

	// Gate 0 (H3): every shell rule in DefaultAllowedTools must be mirrored
	// across Bash and PowerShell with no HTTP exceptions.
	for _, tool := range DefaultAllowedTools {
		twin := mirrorShellRule(tool)
		if twin == "" {
			continue
		}
		if !have[twin] {
			t.Errorf("rule %q has no other-shell twin %q", tool, twin)
		}
	}

	// Every default rule must pass ValidateAllowedTools without error.
	if err := ValidateAllowedTools(DefaultAllowedTools); err != nil {
		t.Errorf("DefaultAllowedTools failed validation: %v", err)
	}

	disallowedShellPatterns := []string{
		"git push*", "git reset*", "git clean*", "git commit*", "git merge*", "git fetch*",
		"git -C * push*", "git -C * reset*", "git -C * commit*", "git branch -D *",
		"rm *",
		"curl *",
		"Invoke-RestMethod *",
		"python -m *",
		"python -B -m *",
		"python scripts/*",
		"python scripts\\*",
		"python -B scripts/*",
		"python -B scripts\\*",
		"python .wolfepack-tmp/*",
		"python .wolfepack-tmp\\*",
		"python -B .wolfepack-tmp/*",
		"python -B .wolfepack-tmp\\*",
		"python *",
		"python:*",
		"python3 *",
		"python -c *",
		"node",
		"node *",
		"node:*",
		"node -e *",
		"node --eval *",
		"node --test *",
	}
	for _, cmd := range disallowedShellPatterns {
		for _, prefix := range []string{"Bash(", "PowerShell("} {
			if have[prefix+cmd+")"] {
				t.Errorf("DefaultAllowedTools must not pre-approve disallowed rule %q", prefix+cmd+")")
			}
		}
	}

	// No pattern may smuggle a destructive verb, remote HTTP command, broad
	// python wildcard, or inline python -c in behind a wildcard or a flag.
	for _, tool := range DefaultAllowedTools {
		inner := strings.TrimSuffix(strings.TrimPrefix(tool, "Bash("), ")")
		inner = strings.TrimSuffix(strings.TrimPrefix(inner, "PowerShell("), ")")
		lower := strings.ToLower(inner)
		for _, verb := range []string{"push", "reset", "clean", "commit", "merge", "fetch"} {
			if strings.Contains(inner, "git "+verb) || strings.Contains(inner, " "+verb) && strings.HasPrefix(inner, "git ") {
				t.Errorf("destructive verb %q found in allowed rule %q", verb, tool)
			}
		}
		if strings.HasPrefix(inner, "rm ") || inner == "rm" {
			t.Errorf("rm found in allowed rule %q", tool)
		}
		if strings.Contains(lower, "curl") {
			t.Errorf("curl must not appear in DefaultAllowedTools: %q", tool)
		}
		if strings.Contains(lower, "invoke-restmethod") {
			t.Errorf("Invoke-RestMethod must not appear in DefaultAllowedTools: %q", tool)
		}
		if strings.Contains(lower, "python3") {
			t.Errorf("python3 wildcard must not appear in DefaultAllowedTools: %q", tool)
		}
		// python -c runs arbitrary code and must never be pre-approved.
		if strings.HasPrefix(inner, "python -c") || strings.Contains(inner, " -c") && strings.HasPrefix(inner, "python") {
			t.Errorf("python -c found in allowed rule %q", tool)
		}
	}
}

func TestValidateAllowedToolsRejectsBlockedAndAllowsReadOnly(t *testing.T) {
	allowed := []string{
		"Read",
		"Edit",
		"Write",
		"Glob",
		"Grep",
		"Bash(git -C * status*)",
		"Bash(git -C * diff*)",
		"Bash(git -C * log*)",
		"Bash(git -C * show*)",
		"Bash(git -C * rev-parse *)",
		"Bash(git -C * rev-list *)",
		"Bash(git -C * branch --show-current)",
		"Bash(git -C * branch --list*)",
		"Bash(git -C * ls-files*)",
		"PowerShell(git -C * ls-files*)",
		"Bash(python -m pytest *)",
		"Bash(python -B -m pytest *)",
		"Bash(python scripts/check.py *)",
		"Bash(python scripts/source-index.py *)",
		"Bash(python -B scripts/source-index.py *)",
		"Bash(python .wolfepack-tmp/*.py)",
		"Bash(python .wolfepack-tmp/*.py *)",
		"Bash(python -B .wolfepack-tmp/*.py)",
		"Bash(python -B .wolfepack-tmp/*.py *)",
		"Bash(node --check *)",
		"Bash(node --check packages/wolfeden/js/team-den-phase2.js)",
		"PowerShell(node --check *)",
		"Bash(go version)",
		"Bash(go -C * test *)",
		"Bash(go -C * vet *)",
		"Bash(go -C * build *)",
		"Bash(npm test *)",
		"Bash(python -m py_compile *)",
		"Bash(curl *)",
		"PowerShell(Invoke-RestMethod *)",
	}
	for _, rule := range allowed {
		if err := ValidateAllowedToolPattern(rule); err != nil {
			t.Errorf("expected safe rule %q to pass validation, got error: %v", rule, err)
		}
	}

	blocked := []struct {
		rule    string
		wantSub string
	}{
		{"Bash(*)", "blanket shell wildcard"},
		{"PowerShell(*)", "blanket shell wildcard"},
		{"Bash(:*)", "blanket shell wildcard"},
		{"Bash(git *)", "read-only git"},
		{"Bash(git:*)", "read-only git"},
		{"Bash(git)", "read-only git"},
		{"Bash(git -C *)", "read-only git"},
		{"Bash(git --no-pager *)", "read-only git"},
		{"Bash(python *)", ".wolfepack-tmp/"},
		{"Bash(python:*)", ".wolfepack-tmp/"},
		{"Bash(python)", ".wolfepack-tmp/"},
		{"Bash(python3 *)", ".wolfepack-tmp/"},
		{"Bash(py *)", ".wolfepack-tmp/"},
		{"Bash(python -*)", ".wolfepack-tmp/"},
		{"Bash(python -B *)", ".wolfepack-tmp/"},
		{"Bash(python -m *)", "python -m *"},
		{"Bash(python -B -m *)", "python -m *"},
		{"Bash(python3 -m *)", "python -m *"},
		{"Bash(python -m:*)", "python -m *"},
		{"PowerShell(python -m *)", "python -m *"},
		{"Bash(py -m *)", "python -m *"},
		// Gate 0 (wp-8zf.1): blanket `python scripts/*` directory wildcards.
		{"Bash(python scripts/*)", "python scripts/*"},
		{"Bash(python scripts\\*)", "python scripts/*"},
		{"Bash(python -B scripts/*)", "python scripts/*"},
		{"Bash(python -B scripts\\*)", "python scripts/*"},
		{"Bash(python3 scripts/*)", "python scripts/*"},
		{"Bash(py scripts/*)", "python scripts/*"},
		// Gate 0 (wp-8zf.1): only the syntax-only `node --check` form is safe;
		// everything else executes the script argument.
		{"Bash(node)", "node --check"},
		{"Bash(node *)", "node --check"},
		{"Bash(node:*)", "node --check"},
		{"Bash(node.exe *)", "node --check"},
		{"Bash(node -e *)", "node --check"},
		{"Bash(node --eval *)", "node --check"},
		{"Bash(node -p *)", "node --check"},
		{"Bash(node --print *)", "node --check"},
		{"Bash(node -r ./x.js --check a.js)", "node --check"},
		{"Bash(node --require *)", "node --check"},
		{"Bash(node --import *)", "node --check"},
		{"Bash(node --loader *)", "node --check"},
		{"Bash(node --inspect *)", "node --check"},
		{"Bash(node --test *)", "node --check"},
		{"PowerShell(node -e *)", "node --check"},
		{"Bash(python -c *)", ".wolfepack-tmp/"},
		{"PowerShell(python -c *)", ".wolfepack-tmp/"},
		{"Bash(python3 -c *)", ".wolfepack-tmp/"},
		{"Bash(python -B -c *)", ".wolfepack-tmp/"},
		{"Bash(python -Bc *)", ".wolfepack-tmp/"},
		{"Bash(python -c:*)", ".wolfepack-tmp/"},
		{"Bash(py -c *)", ".wolfepack-tmp/"},
		{"Bash(python - <<*)", ".wolfepack-tmp/"},
		{"python -c *", ".wolfepack-tmp/"},
		{"Bash(cd * && python -m pytest *)", "compound shell chaining"},
		{"Bash(git status; git diff)", "compound shell chaining"},
		{"PowerShell(pytest * || echo fail)", "compound shell chaining"},
		{"Bash(git push*)", "read-only git"},
		{"Bash(git -C * push*)", "read-only git"},
		{"Bash(git -C \"C:/code/wt with space\" reset*)", "read-only git"},
		{"Bash(git -C * commit*)", "read-only git"},
		{"Bash(git -C * clean*)", "read-only git"},
		{"Bash(git -C * merge*)", "read-only git"},
		{"Bash(git fetch*)", "read-only git"},
		{"Bash(git --no-pager checkout*)", "read-only git"},
		{"Bash(git rm *)", "read-only git"},
		{"Bash(git restore *)", "read-only git"},
		{"Bash(git stash *)", "read-only git"},
		{"Bash(git worktree remove *)", "read-only git"},
		{"Bash(git tag -d *)", "read-only git"},
		{"Bash(git remote *)", "read-only git"},
		{"Bash(git branch -D *)", "read-only git"},
		{"Bash(git -C * branch --delete *)", "read-only git"},
		{"Bash(rm -rf *)", "destructive file-removal"},
		{"Bash(rd /s *)", "destructive file-removal"},
		{"Bash(find . -delete)", "destructive file-removal"},
		{"PowerShell(Remove-Item *)", "destructive file-removal"},
		{"PowerShell(del *)", "destructive file-removal"},
	}
	for _, tc := range blocked {
		err := ValidateAllowedToolPattern(tc.rule)
		if err == nil {
			t.Errorf("expected blocked rule %q to fail validation, but it passed", tc.rule)
			continue
		}
		if !strings.Contains(err.Error(), tc.wantSub) {
			t.Errorf("error for %q = %q, want substring %q", tc.rule, err.Error(), tc.wantSub)
		}
	}

	// Run must reject blocked ExtraAllowedTools / AllowedTools before spawning any CLI.
	for _, extra := range []string{"Bash(python -c *)", "Bash(cd * && pytest *)", "Bash(git -C * push*)", "Bash(python scripts/*)", "Bash(node -e *)"} {
		res, err := Run(Options{
			Model:             "qwen4",
			Task:              "never executed",
			ExtraAllowedTools: []string{extra},
		})
		if err == nil {
			t.Fatalf("expected Run to reject ExtraAllowedTools %q", extra)
		}
		if res.ExitCode != 1 {
			t.Errorf("expected exit code 1 for rejected %q, got %d", extra, res.ExitCode)
		}
	}
}

// Gate 0 (wp-8zf.1): the bounded Pup verification surface. Retro #2 P0
// (#1 Ship First) — source-index.py, `.py`-scoped `.wolfepack-tmp` scratch
// scripts and syntax-only `node --check` are pre-approved on both shells,
// while inline eval (python -c / node -e), blanket directory wildcards
// (python scripts/*, python *) and bare node grants stay rejected.
func TestGate0PupBoundedVerificationSurface(t *testing.T) {
	have := map[string]bool{}
	for _, tool := range DefaultAllowedTools {
		have[tool] = true
	}
	for _, prefix := range []string{"Bash(", "PowerShell("} {
		for _, cmd := range []string{
			"python scripts/source-index.py *",
			"python -B scripts/source-index.py *",
			"python .wolfepack-tmp/*.py",
			"python .wolfepack-tmp/*.py *",
			"python -B .wolfepack-tmp/*.py",
			"python -B .wolfepack-tmp/*.py *",
			"node --check *",
		} {
			if !have[prefix+cmd+")"] {
				t.Errorf("DefaultAllowedTools is missing bounded verification rule %q", prefix+cmd+")")
			}
		}
	}

	allowed := []string{
		"Bash(python scripts/source-index.py *)",
		"Bash(python -B scripts/source-index.py *)",
		"Bash(python scripts/source-index.py packages/wolfeden/server.py)",
		"Bash(python scripts/source-index.py packages/wolfeden/index.html)",
		"Bash(python .wolfepack-tmp/verify.py)",
		"Bash(python .wolfepack-tmp/verify.py *)",
		"Bash(python -B .wolfepack-tmp/check.py)",
		"Bash(python -B .wolfepack-tmp/check.py *)",
		"Bash(node --check *)",
		"Bash(node --check packages/wolfeden/js/team-den-phase2.js)",
		"PowerShell(node --check *)",
	}
	for _, rule := range allowed {
		if err := ValidateAllowedToolPattern(rule); err != nil {
			t.Errorf("expected safe rule %q to pass validation, got error: %v", rule, err)
		}
	}

	blocked := []struct {
		rule    string
		wantSub string
	}{
		{"Bash(python -c *)", ".wolfepack-tmp/"},
		{"Bash(python -c print(1))", ".wolfepack-tmp/"},
		{"Bash(python *)", ".wolfepack-tmp/"},
		{"Bash(python -m *)", "python -m *"},
		{"Bash(python scripts/*)", "python scripts/*"},
		{"Bash(python -B scripts/*)", "python scripts/*"},
		{"Bash(python scripts\\*)", "python scripts/*"},
		{"Bash(node)", "node --check"},
		{"Bash(node *)", "node --check"},
		{"Bash(node:*)", "node --check"},
		{"Bash(node -e *)", "node --check"},
		{"Bash(node --eval *)", "node --check"},
		{"Bash(node -r ./x.js --check a.js)", "node --check"},
		{"Bash(node --import *)", "node --check"},
		{"Bash(node --loader *)", "node --check"},
	}
	for _, tc := range blocked {
		err := ValidateAllowedToolPattern(tc.rule)
		if err == nil {
			t.Errorf("expected blocked rule %q to fail validation, but it passed", tc.rule)
			continue
		}
		if !strings.Contains(err.Error(), tc.wantSub) {
			t.Errorf("error for %q = %q, want substring %q", tc.rule, err.Error(), tc.wantSub)
		}
	}

	if err := ValidateAllowedTools(DefaultAllowedTools); err != nil {
		t.Errorf("DefaultAllowedTools failed validation: %v", err)
	}
}

// --- 2. ResolveAllowedTools ----------------------------------------------

func TestResolveAllowedToolsAppendsDedupesAndMirrorsShells(t *testing.T) {
	base := ResolveAllowedTools(nil, nil)
	if len(base) != len(DefaultAllowedTools) {
		t.Fatalf("expected the defaults returned verbatim, got %d rules (defaults %d)", len(base), len(DefaultAllowedTools))
	}
	if !sameStrings(base, DefaultAllowedTools) {
		t.Fatalf("expected no-op resolve to preserve default order: %v", base)
	}

	got := ResolveAllowedTools(nil, []string{"Bash(npm test *)", "  ", "Bash(go test *)", "Bash(npm test *)"})
	if n := countOf(got, "Bash(npm test *)"); n != 1 {
		t.Errorf("expected one appended Bash(npm test *), found %d", n)
	}
	if n := countOf(got, "PowerShell(npm test *)"); n != 1 {
		t.Errorf("expected the Bash extra mirrored to PowerShell, found %d", n)
	}
	if n := countOf(got, "Bash(go test *)"); n != 1 {
		t.Errorf("expected default Bash(go test *) not duplicated, found %d", n)
	}
	if contains(got, "") {
		t.Errorf("blank extra tool should be trimmed away: %v", got)
	}
	for _, tool := range DefaultAllowedTools {
		if !contains(got, tool) {
			t.Fatalf("extra tools replaced defaults; %q missing", tool)
		}
	}
	if i := firstIndex(got, "Bash(npm test *)"); i < len(DefaultAllowedTools) {
		t.Errorf("extra tool landed inside the defaults region at index %d", i)
	}

	// An explicit base is honoured as-is, never merged with the defaults.
	// ("Read" is in both the base and the defaults, so it proves nothing here.)
	narrow := ResolveAllowedTools([]string{"Read"}, []string{"Bash(npm test *)"})
	if !contains(narrow, "Read") || !contains(narrow, "Bash(npm test *)") {
		t.Fatalf("explicit base + extra lost rules: %v", narrow)
	}
	for _, tool := range DefaultAllowedTools {
		if tool == "Read" {
			continue
		}
		if contains(narrow, tool) {
			t.Fatalf("explicit base must replace the defaults, but found %q", tool)
		}
	}
	if !contains(narrow, "PowerShell(npm test *)") {
		t.Errorf("explicit-base path should also mirror shells: %v", narrow)
	}

	// PowerShell extras mirror back to Bash too.
	mirrored := ResolveAllowedTools([]string{"Read"}, []string{"PowerShell(cargo test *)"})
	if !contains(mirrored, "Bash(cargo test *)") {
		t.Errorf("PowerShell extra was not mirrored to Bash: %v", mirrored)
	}

	// Options plumbing: Run merges ExtraAllowedTools onto the defaults.
	optsAll := ResolveAllowedTools(nil, []string{"Bash(npm run lint *)"})
	if !contains(optsAll, "Bash(npm run lint *)") || !contains(optsAll, "Bash(go test *)") {
		t.Errorf("ExtraAllowedTools must keep defaults and add the extra: %v", optsAll)
	}
}

// --- 3. applyHeadlessGuardrail -------------------------------------------

func TestApplyHeadlessGuardrailInjectsOnceAndSkipsPlanOrResume(t *testing.T) {
	const body = "Do the thing."

	fresh := applyHeadlessGuardrail(body, "acceptEdits", "")
	if !strings.Contains(fresh, "HEADLESS PUP GUARDRAIL") {
		t.Fatalf("expected guardrail injected for a fresh acceptEdits run: %q", fresh)
	}
	if !strings.HasSuffix(fresh, body) {
		t.Fatalf("guardrail must be prepended, not appended: %q", fresh)
	}

	if got := applyHeadlessGuardrail(body, "plan", ""); got != body {
		t.Errorf("plan mode has no tools to deny; expected no guardrail, got %q", got)
	}
	if got := applyHeadlessGuardrail(body, "acceptEdits", "sess-1"); got != body {
		t.Errorf("a resumed session already carries the hint; expected no guardrail, got %q", got)
	}

	already := applyHeadlessGuardrail(body, "acceptEdits", "")
	if got := applyHeadlessGuardrail(already, "acceptEdits", ""); got != already {
		t.Errorf("expected an already-guarded prompt to be left untouched")
	}

	// The escalation contract rides along with the guardrail: a headless Pup
	// that cannot proceed must stop and say so in a parseable block.
	if !strings.Contains(fresh, "[HEADLESS PUP GUARDRAIL:") {
		t.Errorf("expected the guardrail prefix to stay intact: %q", fresh)
	}
	for _, want := range []string{
		"2 failed attempts",
		"STOP immediately",
		"STATUS: BLOCKED",
		"Done so far:",
		"Blocker:",
		"Question for Beta:",
	} {
		if !strings.Contains(fresh, want) {
			t.Errorf("guardrail hint is missing %q: %q", want, fresh)
		}
	}

	// The Bash discipline rides along too: one command per call, no python -c,
	// scratch in .wolfepack-tmp/, and the source index before reading big files.
	for _, want := range []string{
		"Bash discipline:",
		"one command per Bash call",
		"git -C",
		"NEVER run python -c",
		".wolfepack-tmp/",
		"When scripts/source-index.py exists",
		"scripts/source-index.py",
	} {
		if !strings.Contains(fresh, want) {
			t.Errorf("guardrail hint is missing the Bash discipline %q: %q", want, fresh)
		}
	}
}

// --- 3b. ResolveMaxTurns ---------------------------------------------------

func TestResolveMaxTurns(t *testing.T) {
	cases := []struct {
		name     string
		maxTurns int
		explicit bool
		effort   string
		want     int
	}{
		{"no value and no effort falls back to the default", 0, false, "", DefaultMaxTurns},
		{"the default value without the flag stays the default", DefaultMaxTurns, false, "", DefaultMaxTurns},
		{"a non-max effort keeps the default", 0, false, "high", DefaultMaxTurns},
		{"max effort raises the budget", 0, false, "max", DefaultMaxTurnsEffortMax},
		{"max effort raises a default-valued budget", DefaultMaxTurns, false, "max", DefaultMaxTurnsEffortMax},
		{"effort matching is case-insensitive", 0, false, "MAX", DefaultMaxTurnsEffortMax},
		{"surrounding whitespace on the effort still matches", 0, false, " max ", DefaultMaxTurnsEffortMax},
		{"an explicit default beats max effort", DefaultMaxTurns, true, "max", DefaultMaxTurns},
		{"an explicit lower value beats max effort", 15, true, "max", 15},
		{"an explicit higher value is kept", 80, true, "max", 80},
		{"a non-default struct value survives without the flag", 25, false, "max", 25},
		{"an explicit non-positive value falls back to the default", 0, true, "max", DefaultMaxTurns},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := ResolveMaxTurns(tc.maxTurns, tc.explicit, tc.effort); got != tc.want {
				t.Errorf("ResolveMaxTurns(%d, %v, %q) = %d, want %d", tc.maxTurns, tc.explicit, tc.effort, got, tc.want)
			}
		})
	}
}

// --- 4. buildWrapUpArgs --------------------------------------------------

func TestBuildWrapUpArgsDisablesToolsWithoutPlanMode(t *testing.T) {
	args := buildWrapUpArgs("sess-9", "high")
	joined := strings.Join(args, " ")

	if !argValueEquals(args, "--resume", "sess-9") {
		t.Errorf("expected --resume sess-9: %v", args)
	}
	if !argValueEquals(args, "--tools", "") {
		t.Errorf(`expected --tools "" so every built-in tool is off: %v`, args)
	}
	if !argValueEquals(args, "--max-turns", "1") {
		t.Errorf("expected --max-turns 1 for a report-only turn: %v", args)
	}
	if strings.Contains(joined, "permission-mode") {
		t.Errorf("wrap-up must not enter plan mode (plan mode refuses the report turn): %v", args)
	}
	if !argValueEquals(args, "--effort", "high") {
		t.Errorf("expected --effort to be forwarded: %v", args)
	}
	if !argValueEquals(args, "--output-format", "stream-json") {
		t.Errorf("expected stream-json output so the wrap-up result is parsed: %v", args)
	}

	noEffort := buildWrapUpArgs("sess-9", "")
	if strings.Contains(strings.Join(noEffort, " "), "--effort") {
		t.Errorf("empty effort should omit --effort: %v", noEffort)
	}
}

// --- 5. mergeResultUsage ------------------------------------------------

func TestMergeResultUsageAccumulatesAcrossWrapUp(t *testing.T) {
	mainRun := map[string]interface{}{
		"subtype":        "error_max_turns",
		"is_error":       true,
		"result":         "still working",
		"num_turns":      float64(30),
		"duration_ms":    float64(60_000),
		"total_cost_usd": float64(0.50),
		"usage": map[string]interface{}{
			usageTokens:        float64(1000),
			usageCacheCreation: float64(200),
			usageCacheRead:     float64(5000),
			usageOutput:        float64(300),
		},
	}
	wrapUp := map[string]interface{}{
		"subtype":        "success",
		"is_error":       false,
		"result":         "final report",
		"num_turns":      float64(1),
		"duration_ms":    float64(4_000),
		"total_cost_usd": float64(0.60),
		"usage": map[string]interface{}{
			usageTokens:        float64(50),
			usageCacheCreation: float64(0),
			usageCacheRead:     float64(400),
			usageOutput:        float64(120),
		},
	}

	merged := mergeResultUsage(nil, mainRun, true)
	if merged["hit_max_turns"] != true {
		t.Fatalf("expected hit_max_turns recorded on the first result")
	}
	merged = mergeResultUsage(merged, wrapUp, true)
	merged = mergeResultUsage(merged, map[string]interface{}{"num_turns": float64(1)}, true)

	if merged["hit_max_turns"] != true {
		t.Errorf("hit_max_turns lost after merge: %v", merged)
	}
	if sub, _ := merged["subtype"].(string); sub != "error_max_turns" {
		t.Errorf("expected subtype error_max_turns preserved, got %q", sub)
	}
	if got := numVal(merged["num_turns"]); got != 32 {
		t.Errorf("expected num_turns 30+1+1 = 32, got %v", got)
	}
	if got := numVal(merged["duration_ms"]); got != 64_000 {
		t.Errorf("expected duration_ms 60000+4000 = 64000, got %v", got)
	}

	usage, ok := merged["usage"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected a nested usage object, got %T", merged["usage"])
	}
	for key, want := range map[string]int64{
		usageTokens:        1050,
		usageCacheCreation: 200,
		usageCacheRead:     5400,
		usageOutput:        420,
	} {
		if got := usageInt(merged, key); got != want {
			t.Errorf("expected %s = %d, got %d", key, want, got)
		}
		if got, _ := usage[key].(int64); got != want {
			t.Errorf("expected the flushed %s key to be an int64 %d, got %T", key, want, usage[key])
		}
	}

	// The wrap-up --resume reports cumulative cost >= the main run's; keep the larger.
	if got := numVal(merged["total_cost_usd"]); got != 0.60 {
		t.Errorf("expected cumulative total_cost_usd 0.60, got %v", got)
	}
	if isErr, _ := merged["is_error"].(bool); isErr {
		t.Errorf("expected the latest is_error (false) to win")
	}

	// A wrap-up that lost the cost keeps the previous value verbatim.
	noCost := mergeResultUsage(mainRun, map[string]interface{}{"num_turns": float64(1)}, true)
	if got, _ := noCost["total_cost_usd"].(float64); got != 0.50 {
		t.Errorf("expected the previous cost preserved when the wrap-up omits it, got %v", got)
	}
}

func TestMergeResultUsageKeepsTokenTotalsAcrossThreeResults(t *testing.T) {
	prev := mergeResultUsage(nil, map[string]interface{}{
		"num_turns": float64(2),
		"usage":     map[string]interface{}{usageTokens: float64(100)},
	}, false)
	// A later pass must add to the already-accumulated counters rather than
	// resetting them to whatever the new event alone reported.
	got := mergeResultUsage(prev, map[string]interface{}{
		"num_turns": float64(3),
		"usage":     map[string]interface{}{usageTokens: float64(7)},
	}, false)
	if n := usageInt(got, usageTokens); n != 107 {
		t.Errorf("expected 100+7 = 107 input tokens, got %d", n)
	}
	if n := numVal(got["num_turns"]); n != 5 {
		t.Errorf("expected num_turns 2+3 = 5, got %v", n)
	}
	if prev["hit_max_turns"] == true {
		t.Errorf("hit_max_turns must not be set on a clean run")
	}
}

// --- 6. resolveFinalStatus ----------------------------------------------

func TestResolveFinalStatusTable(t *testing.T) {
	cases := []struct {
		name          string
		exitCode      int
		hitMaxTurns   bool
		wrapAttempted bool
		wrapExitCode  int
		out           string
		want          string
	}{
		{"max turns with a successful wrap-up report", 1, true, true, 0, "final report", "partial"},
		{"max turns, wrap-up unattempted, last text kept", 1, true, false, 0, "last assistant text", "partial"},
		{"max turns with a failed wrap-up", 1, true, true, 1, "final report", "failed"},
		{"max turns with empty output", 1, true, true, 0, "   ", "failed"},
		{"clean exit with output", 0, false, false, 0, "All done.", "done"},
		{"clean exit with empty output", 0, false, false, 0, "", "failed"},
		{"real error with output", 2, false, false, 0, "partial text", "failed"},
		{"non-zero exit that also hit max turns", 1, true, true, 0, "", "failed"},
		{"clean exit that escalated", 0, false, false, 0, "STATUS: BLOCKED\nBlocker: no such file", "blocked"},
		{"clean exit with bold escalation", 0, false, false, 0, "**STATUS: BLOCKED**", "blocked"},
		{"clean exit whose prose only mentions the marker", 0, false, false, 0, "I avoided STATUS: BLOCKED here.", "done"},
		{"max turns with a successful wrap-up that escalated", 1, true, true, 0, "STATUS: BLOCKED\nBlocker: blocked on creds", "blocked"},
		{"failed wrap-up that escalated stays failed", 1, true, true, 1, "STATUS: BLOCKED", "failed"},
		{"error exit that escalated stays failed", 2, false, false, 0, "STATUS: BLOCKED", "failed"},
	}
	for _, tc := range cases {
		got := resolveFinalStatus(tc.exitCode, tc.hitMaxTurns, tc.wrapAttempted, tc.wrapExitCode, tc.out)
		if got != tc.want {
			t.Errorf("%s: resolveFinalStatus(%d, %v, %v, %d, %q) = %q, want %q",
				tc.name, tc.exitCode, tc.hitMaxTurns, tc.wrapAttempted, tc.wrapExitCode, tc.out, got, tc.want)
		}
	}
}

// --- 6b. extractBlockedSummary -------------------------------------------

func TestExtractBlockedSummary(t *testing.T) {
	cases := []struct {
		name     string
		in       string
		wantOK   bool
		wantText string
	}{
		{
			name:     "plain marker with a body",
			in:       "Did some work.\nSTATUS: BLOCKED\nDone so far: scaffold\nBlocker: missing dep\nQuestion for Beta: skip or vendor?",
			wantOK:   true,
			wantText: "Done so far: scaffold Blocker: missing dep Question for Beta: skip or vendor?",
		},
		{
			name:     "bold marker with an inline body",
			in:       "**STATUS: BLOCKED**: cannot resolve import",
			wantOK:   true,
			wantText: "cannot resolve import",
		},
		{
			name:     "lowercase marker",
			in:       "status: blocked - waiting on the API key",
			wantOK:   true,
			wantText: "waiting on the API key",
		},
		{
			name:     "marker with nothing after it",
			in:       "Some prose.\nSTATUS: BLOCKED\n\n   \n",
			wantOK:   true,
			wantText: "Blocked (see final report)",
		},
		{
			name:     "no marker at all",
			in:       "All good, everything finished.",
			wantOK:   false,
			wantText: "",
		},
		{
			name:     "marker only mentioned mid-sentence",
			in:       "The rule says a line like I will emit STATUS: BLOCKED when stuck.",
			wantOK:   false,
			wantText: "",
		},
		{
			name:     "empty text",
			in:       "",
			wantOK:   false,
			wantText: "",
		},
	}
	for _, tc := range cases {
		got, ok := extractBlockedSummary(tc.in)
		if ok != tc.wantOK {
			t.Errorf("%s: ok = %v, want %v (summary %q)", tc.name, ok, tc.wantOK, got)
			continue
		}
		if !tc.wantOK {
			if got != "" {
				t.Errorf("%s: expected an empty summary on no match, got %q", tc.name, got)
			}
			continue
		}
		if got != tc.wantText {
			t.Errorf("%s: summary = %q, want %q", tc.name, got, tc.wantText)
		}
	}

	// CRLF endings and collapsed whitespace survive the flattening.
	crlf, ok := extractBlockedSummary("prose\r\nSTATUS: BLOCKED\r\nBlocker:   line one\r\n   line two   ")
	if !ok {
		t.Fatalf("expected a CRLF report to be recognised")
	}
	if crlf != "Blocker: line one line two" {
		t.Errorf("expected CRLF + whitespace runs collapsed, got %q", crlf)
	}

	// A long report is capped so the meta file stays readable.
	long, ok := extractBlockedSummary("STATUS: BLOCKED\nBlocker: " + strings.Repeat("x", 400))
	if !ok {
		t.Fatalf("expected a long report to be recognised")
	}
	if n := len([]rune(long)); n > 240 {
		t.Errorf("expected the summary capped at 240 runes, got %d", n)
	}
	if !strings.HasSuffix(long, "...") {
		t.Errorf("expected a truncated summary to end in an ellipsis, got %q", long)
	}

	// Exactly-at-the-limit text is left alone.
	exact, _ := extractBlockedSummary("STATUS: BLOCKED\n" + strings.Repeat("y", 240-15))
	if strings.HasSuffix(exact, "...") {
		t.Errorf("expected a 240-rune summary to be untouched, got %q", exact)
	}
}

// --- 6c. Meta JSON shape for the blocker summary -------------------------

func TestMetaBlockerSummaryJSONMarshaling(t *testing.T) {
	blocked := Meta{RunID: "r1", Label: "blocked run", Status: "blocked", BlockerSummary: "Blocker: missing dep"}
	raw, err := json.Marshal(&blocked)
	if err != nil {
		t.Fatalf("marshal blocked meta: %v", err)
	}
	if !strings.Contains(string(raw), `"blocker_summary":"Blocker: missing dep"`) {
		t.Errorf("expected blocker_summary in the meta JSON, got %s", raw)
	}

	done := Meta{RunID: "r2", Label: "done run", Status: "done"}
	raw, err = json.Marshal(&done)
	if err != nil {
		t.Fatalf("marshal done meta: %v", err)
	}
	if strings.Contains(string(raw), "blocker_summary") {
		t.Errorf("expected an empty blocker_summary to be omitted, got %s", raw)
	}
}

// --- 7. Progress stderr emission & incremental meta flushing -------------

func TestHandleStreamLineEmitsProgressAndFlushesIncrementalMeta(t *testing.T) {
	dir := t.TempDir()
	metaPath := filepath.Join(dir, "prog.meta.json")
	eventsPath := filepath.Join(dir, "prog.events.jsonl")
	meta := &Meta{RunID: "prog", Label: "Progress", Status: "running", StartedAt: isoNow()}
	if err := writeMeta(metaPath, meta); err != nil {
		t.Fatal(err)
	}

	var buf safeBuffer
	state := newStreamState()
	state.progressWriter = &buf
	state.startTime = time.Now().Add(-3 * time.Second)
	state.progressInterval = 0 // emit on every assistant event

	handleStreamLine(`{"type":"assistant","session_id":"sess-prog","message":{"id":"msg_1","usage":{"input_tokens":10,"output_tokens":2},"content":[{"type":"tool_use","name":"Read"}]}}`, metaPath, eventsPath, meta, state)
	first := buf.String()
	if !strings.Contains(first, "turn 1") {
		t.Fatalf("expected a turn-1 progress line on stderr, got %q", first)
	}
	if !strings.Contains(first, "Read") {
		t.Errorf("expected the last tool name in the progress line, got %q", first)
	}

	// Streaming chunks repeat a message id: no extra turn, but tokens keep growing.
	handleStreamLine(`{"type":"assistant","session_id":"sess-prog","message":{"id":"msg_1","usage":{"input_tokens":10,"output_tokens":9},"content":[{"type":"tool_use","name":"Grep"}]}}`, metaPath, eventsPath, meta, state)
	if state.turns != 1 {
		t.Errorf("expected repeated msg_1 chunks to count as one turn, got %d", state.turns)
	}
	if got := state.liveTokenTotals().outputTokens; got != 9 {
		t.Errorf("expected the max output_tokens across chunks = 9, got %d", got)
	}
	if state.lastTool != "Grep" {
		t.Errorf("expected the newest tool name to win, got %q", state.lastTool)
	}

	handleStreamLine(`{"type":"assistant","session_id":"sess-prog","message":{"id":"msg_2","content":[{"type":"text","text":"done"}]}}`, metaPath, eventsPath, meta, state)
	if state.turns != 2 {
		t.Errorf("expected a new message id to advance to turn 2, got %d", state.turns)
	}
	if state.lastAssistantText != "done" {
		t.Errorf("expected the assistant text captured, got %q", state.lastAssistantText)
	}

	// Thinking-token deltas accumulate into the incremental meta.
	handleStreamLine(`{"type":"system","subtype":"thinking_tokens","estimated_tokens_delta":120}`, metaPath, eventsPath, meta, state)
	if state.thinkingTokens != 120 {
		t.Fatalf("expected 120 thinking tokens, got %d", state.thinkingTokens)
	}
	state.flushIncrementalMeta(metaPath, meta, true)

	loaded := readMeta(t, metaPath)
	if n := usageInt(loaded.Usage, usageTokens); n != 10 {
		t.Errorf("expected 10 input tokens flushed, got %d", n)
	}
	if n := usageInt(loaded.Usage, usageOutput); n != 9 {
		t.Errorf("expected 9 output tokens flushed, got %d", n)
	}
	if n := numVal(loaded.Usage["num_turns"]); n != 2 {
		t.Errorf("expected num_turns 2 flushed, got %v", n)
	}
	if n := numVal(loaded.Usage["estimated_thinking_tokens"]); n != 120 {
		t.Errorf("expected estimated_thinking_tokens 120, got %v", n)
	}
	if n := numVal(loaded.Usage["duration_ms"]); n <= 0 {
		t.Errorf("expected a positive duration_ms, got %v", n)
	}

	// A later result event must win over the live counters and never be zeroed by them.
	handleStreamLine(`{"type":"result","subtype":"success","result":"ok","num_turns":4,"duration_ms":9000,"total_cost_usd":0.02,"usage":{"input_tokens":500,"output_tokens":80}}`, metaPath, eventsPath, meta, state)
	state.turns = 0
	state.thinkingTokens = 0
	state.liveTokens = map[string]tokenCounts{}
	state.flushIncrementalMeta(metaPath, meta, true)

	loaded = readMeta(t, metaPath)
	if n := usageInt(loaded.Usage, usageTokens); n != 500 {
		t.Errorf("expected result usage 500 to survive the live flush, got %d", n)
	}
	if n := usageInt(loaded.Usage, usageOutput); n != 80 {
		t.Errorf("expected result usage 80 to survive the live flush, got %d", n)
	}
	if n := numVal(loaded.Usage["num_turns"]); n != 4 {
		t.Errorf("expected num_turns 4 from the result event to be kept, got %v", n)
	}

	// Non-JSON output is echoed to stderr as an event, not parsed as a frame.
	handleStreamLine("  not json at all  ", metaPath, eventsPath, meta, state)
	if !strings.Contains(buf.String(), "not json at all") {
		t.Errorf("expected the raw line echoed to stderr, got %q", buf.String())
	}
	evData, err := os.ReadFile(eventsPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(evData), "harness_stderr") {
		t.Errorf("expected stray stderr wrapped as a harness_stderr event")
	}
	if !strings.Contains(string(evData), "not json at all") {
		t.Errorf("expected the raw line preserved in the event log")
	}
}

// --- 7b. Telemetry accuracy: authoritative result usage, multi-result turns,
// --- and live output-token estimation -------------------------------------

// Basalt/CCR stream cumulative context tokens on every assistant event and
// report output_tokens: 0 until the final result. The authoritative result
// usage must survive later wrap-up turns and incremental flushes untouched:
// merging the summed live totals on top would raise input_tokens past the
// real figure while keeping cache reads, double-counting both.
func TestResultUsageNotInflatedByLiveTokens(t *testing.T) {
	dir := t.TempDir()
	metaPath := filepath.Join(dir, "basalt.meta.json")
	eventsPath := filepath.Join(dir, "basalt.events.jsonl")
	meta := &Meta{RunID: "basalt", Label: "Basalt stream", Status: "running", StartedAt: isoNow()}
	if err := writeMeta(metaPath, meta); err != nil {
		t.Fatal(err)
	}
	state := newStreamState()
	state.progressWriter = &safeBuffer{}
	state.startTime = time.Now()

	handleStreamLine(`{"type":"assistant","session_id":"sess-basalt","message":{"id":"msg_b1","usage":{"input_tokens":50000,"output_tokens":0}}}`, metaPath, eventsPath, meta, state)
	handleStreamLine(`{"type":"assistant","session_id":"sess-basalt","message":{"id":"msg_b2","usage":{"input_tokens":52000,"output_tokens":0}}}`, metaPath, eventsPath, meta, state)
	handleStreamLine(`{"type":"assistant","session_id":"sess-basalt","message":{"id":"msg_b3","usage":{"input_tokens":55000,"output_tokens":0}}}`, metaPath, eventsPath, meta, state)
	if got := state.liveTokenTotals().inputTokens; got != 157000 {
		t.Fatalf("expected the summed live input tokens 157000, got %d", got)
	}
	state.flushIncrementalMeta(metaPath, meta, true)

	// The authoritative result carries the real counters.
	handleStreamLine(`{"type":"result","subtype":"success","session_id":"sess-basalt","result":"done","num_turns":3,"duration_ms":90000,"total_cost_usd":0.05,"usage":{"input_tokens":15000,"cache_read_input_tokens":140000,"output_tokens":1200}}`, metaPath, eventsPath, meta, state)

	// A wrap-up turn streams after the result; its incremental flush must
	// leave the authoritative usage alone.
	handleStreamLine(`{"type":"assistant","session_id":"sess-basalt","message":{"id":"msg_wrap","usage":{"input_tokens":60000,"output_tokens":0}}}`, metaPath, eventsPath, meta, state)
	state.flushIncrementalMeta(metaPath, meta, true)

	loaded := readMeta(t, metaPath)
	if got := usageInt(loaded.Usage, usageTokens); got != 15000 {
		t.Errorf("expected the authoritative input_tokens 15000 to survive (never the summed live 157000+), got %d", got)
	}
	if got := usageInt(loaded.Usage, usageCacheRead); got != 140000 {
		t.Errorf("expected cache_read_input_tokens 140000, got %d", got)
	}
	if got := usageInt(loaded.Usage, usageOutput); got != 1200 {
		t.Errorf("expected output_tokens 1200, got %d", got)
	}
	if got, ok := loaded.Usage["output_tokens_estimated"].(bool); !ok || got {
		t.Errorf("expected output_tokens_estimated == false once the authoritative result arrived, got %v", loaded.Usage["output_tokens_estimated"])
	}
	if got := numVal(loaded.Usage["num_turns"]); got != 3 {
		t.Errorf("expected num_turns 3 from the result event, got %v", got)
	}
}

// A MaxTurns run produces two result events: the main run's error_max_turns
// and the wrap-up call's success. The wrap-up must add to the main run's
// turns/tokens instead of overwriting them — and the streamed assistant
// messages floor num_turns so an undercounting result can never collapse it.
func TestMultiResultAccumulatesNumTurnsAndUsesSeenMessageFloor(t *testing.T) {
	t.Run("wrap-up result adds to the main run", func(t *testing.T) {
		dir := t.TempDir()
		metaPath := filepath.Join(dir, "multi.meta.json")
		eventsPath := filepath.Join(dir, "multi.events.jsonl")
		meta := &Meta{RunID: "multi", Label: "Multi-result", Status: "running", StartedAt: isoNow()}
		if err := writeMeta(metaPath, meta); err != nil {
			t.Fatal(err)
		}
		state := newStreamState()
		state.progressWriter = &safeBuffer{}
		state.startTime = time.Now()

		handleStreamLine(`{"type":"assistant","session_id":"sess-multi","message":{"id":"msg_a","content":[{"type":"text","text":"a"}]}}`, metaPath, eventsPath, meta, state)
		handleStreamLine(`{"type":"assistant","session_id":"sess-multi","message":{"id":"msg_b","content":[{"type":"text","text":"b"}]}}`, metaPath, eventsPath, meta, state)
		handleStreamLine(`{"type":"assistant","session_id":"sess-multi","message":{"id":"msg_c","content":[{"type":"text","text":"c"}]}}`, metaPath, eventsPath, meta, state)
		handleStreamLine(`{"type":"result","subtype":"error_max_turns","session_id":"sess-multi","num_turns":46,"duration_ms":600000,"total_cost_usd":0.5,"usage":{"input_tokens":149735,"cache_read_input_tokens":3849075,"output_tokens":54014}}`, metaPath, eventsPath, meta, state)

		// The wrap-up turn streams, then an incremental flush runs: with the
		// authoritative result already in, it must not touch num_turns.
		handleStreamLine(`{"type":"assistant","session_id":"sess-multi","message":{"id":"msg_d","content":[{"type":"text","text":"wrap"}]}}`, metaPath, eventsPath, meta, state)
		state.flushIncrementalMeta(metaPath, meta, true)

		// The wrap-up call reports its own single-turn result: it must sum on
		// top of the main run (46+1), never replace it (which collapsed to 1).
		handleStreamLine(`{"type":"result","subtype":"success","session_id":"sess-multi","result":"final report","num_turns":1,"duration_ms":4000,"total_cost_usd":0.6,"usage":{"input_tokens":60691,"cache_read_input_tokens":0,"output_tokens":1814}}`, metaPath, eventsPath, meta, state)

		loaded := readMeta(t, metaPath)
		if got := numVal(loaded.Usage["num_turns"]); got != 47 {
			t.Errorf("expected num_turns 46+1 = 47, got %v", got)
		}
		if got := usageInt(loaded.Usage, usageTokens); got != 210426 {
			t.Errorf("expected input_tokens 149735+60691 = 210426, got %d", got)
		}
		if got := usageInt(loaded.Usage, usageCacheRead); got != 3849075 {
			t.Errorf("expected cache_read_input_tokens 3849075, got %d", got)
		}
		if got := usageInt(loaded.Usage, usageOutput); got != 55828 {
			t.Errorf("expected output_tokens 54014+1814 = 55828, got %d", got)
		}
	})

	t.Run("seen message ids floor the reported num_turns", func(t *testing.T) {
		dir := t.TempDir()
		metaPath := filepath.Join(dir, "floor.meta.json")
		eventsPath := filepath.Join(dir, "floor.events.jsonl")
		meta := &Meta{RunID: "floor", Label: "Floor", Status: "running", StartedAt: isoNow()}
		if err := writeMeta(metaPath, meta); err != nil {
			t.Fatal(err)
		}
		state := newStreamState()
		state.progressWriter = &safeBuffer{}
		state.startTime = time.Now()

		for _, id := range []string{"msg_1", "msg_2", "msg_3", "msg_4"} {
			handleStreamLine(`{"type":"assistant","session_id":"sess-floor","message":{"id":"`+id+`","content":[{"type":"text","text":"x"}]}}`, metaPath, eventsPath, meta, state)
		}
		handleStreamLine(`{"type":"result","subtype":"success","session_id":"sess-floor","result":"ok","num_turns":1,"duration_ms":1000,"usage":{"input_tokens":10,"output_tokens":5}}`, metaPath, eventsPath, meta, state)

		loaded := readMeta(t, metaPath)
		if got := numVal(loaded.Usage["num_turns"]); got != 4 {
			t.Errorf("expected the 4 seen message ids to floor num_turns at 4, got %v", got)
		}
	})

	t.Run("numVal coerces every counter type", func(t *testing.T) {
		cases := []struct {
			in   interface{}
			want float64
		}{
			{float64(3.5), 3.5},
			{int(46), 46},
			{int64(7), 7},
			{json.Number("12"), 12},
			{nil, 0},
			{"not a number", 0},
		}
		for _, tc := range cases {
			if got := numVal(tc.in); got != tc.want {
				t.Errorf("numVal(%#v) = %v, want %v", tc.in, got, tc.want)
			}
		}
	})
}

// While a local-basalt Pup streams, intermediate assistant events carry
// output_tokens: 0; the real count only appears in the final result. The live
// meta must show a chars/4 estimate of the thinking/text/tool_use content
// (flagged as estimated) instead of a flat zero, and the result must replace
// it with the authoritative figure.
func TestLiveOutputTokensEstimatedWhenStreamingZeroThenAuthoritativeOnResult(t *testing.T) {
	dir := t.TempDir()
	metaPath := filepath.Join(dir, "live-out.meta.json")
	eventsPath := filepath.Join(dir, "live-out.events.jsonl")
	meta := &Meta{RunID: "live-out", Label: "Live output", Status: "running", StartedAt: isoNow()}
	if err := writeMeta(metaPath, meta); err != nil {
		t.Fatal(err)
	}
	state := newStreamState()
	state.progressWriter = &safeBuffer{}
	state.startTime = time.Now()

	handleStreamLine(`{"type":"system","subtype":"thinking_tokens","estimated_tokens_delta":250}`, metaPath, eventsPath, meta, state)

	longThinking := strings.Repeat("t", 400)
	longText := strings.Repeat("e", 800)
	longPath := strings.Repeat("p", 50)
	for _, id := range []string{"msg_c1", "msg_c2"} {
		line := `{"type":"assistant","session_id":"sess-live","message":{"id":"` + id + `","usage":{"input_tokens":34076,"output_tokens":0},"content":[` +
			`{"type":"thinking","thinking":"` + longThinking + `"},` +
			`{"type":"text","text":"` + longText + `"},` +
			`{"type":"tool_use","name":"Read","input":{"file_path":"` + longPath + `"}}]}}`
		handleStreamLine(line, metaPath, eventsPath, meta, state)
	}
	state.flushIncrementalMeta(metaPath, meta, true)

	loaded := readMeta(t, metaPath)
	if got, ok := loaded.Usage["output_tokens_estimated"].(bool); !ok || !got {
		t.Errorf("expected output_tokens_estimated true while streaming output_tokens: 0, got %v", loaded.Usage["output_tokens_estimated"])
	}
	if got := usageInt(loaded.Usage, usageOutput); got <= 250 {
		t.Errorf("expected an estimated output_tokens above the 250 thinking delta (thinking + text/tool_use), got %d", got)
	}

	// The final result carries the authoritative count: it replaces the
	// estimate and clears the flag.
	handleStreamLine(`{"type":"result","subtype":"success","session_id":"sess-live","result":"ok","num_turns":2,"duration_ms":30000,"usage":{"input_tokens":68152,"output_tokens":912}}`, metaPath, eventsPath, meta, state)

	loaded = readMeta(t, metaPath)
	if got, ok := loaded.Usage["output_tokens_estimated"].(bool); !ok || got {
		t.Errorf("expected output_tokens_estimated false once the authoritative result arrived, got %v", loaded.Usage["output_tokens_estimated"])
	}
	if got := usageInt(loaded.Usage, usageOutput); got != 912 {
		t.Errorf("expected the authoritative output_tokens 912, got %d", got)
	}
}

func TestRunHeartbeatEmitsWhenIdleThenStops(t *testing.T) {
	var buf safeBuffer
	state := newStreamState()
	state.progressWriter = &buf
	state.startTime = time.Now().Add(-120 * time.Second)
	state.heartbeatInterval = 5 * time.Millisecond
	state.turns = 3
	state.lastTool = "Bash"

	stop := make(chan struct{})
	done := make(chan struct{})
	go func() {
		runHeartbeat(state, stop)
		close(done)
	}()

	waitFor(t, &buf, "heartbeat")
	out := buf.String()
	if !strings.Contains(out, "turn 3") {
		t.Errorf("expected the heartbeat to name the turn, got %q", out)
	}
	if !strings.Contains(out, "Bash") {
		t.Errorf("expected the heartbeat to name the last tool, got %q", out)
	}

	close(stop)
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatalf("runHeartbeat did not return after its stop channel closed")
	}
}

// safeBuffer is an io.Writer a background goroutine can write to while the test
// reads it, which keeps the progress/heartbeat tests race-free under -race.
type safeBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (s *safeBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.Write(p)
}

func (s *safeBuffer) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.String()
}

func waitFor(t *testing.T, buf *safeBuffer, needle string) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if strings.Contains(buf.String(), needle) {
			return
		}
		time.Sleep(2 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %q in output %q", needle, buf.String())
}

func readMeta(t *testing.T, path string) *Meta {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var loaded Meta
	if err := json.Unmarshal(b, &loaded); err != nil {
		t.Fatal(err)
	}
	return &loaded
}

func contains(list []string, want string) bool {
	return countOf(list, want) > 0
}

func sameStrings(got, want []string) bool {
	if len(got) != len(want) {
		return false
	}
	for i := range got {
		if got[i] != want[i] {
			return false
		}
	}
	return true
}

func countOf(list []string, want string) int {
	n := 0
	for _, item := range list {
		if item == want {
			n++
		}
	}
	return n
}

func firstIndex(list []string, want string) int {
	for i, item := range list {
		if item == want {
			return i
		}
	}
	return -1
}

// argValueEquals reports whether args carries `name` with the exact `value`,
// in either the two-argument or the `name=value` form.
func argValueEquals(args []string, name, value string) bool {
	for i, arg := range args {
		if arg == name && i+1 < len(args) && args[i+1] == value {
			return true
		}
		if strings.HasPrefix(arg, name+"=") && strings.TrimPrefix(arg, name+"=") == value {
			return true
		}
	}
	return false
}

func writeFakeWorkerCLI(t *testing.T, dir string) string {
	t.Helper()
	line := `{"type":"result","subtype":"success","session_id":"sess-proj-test","result":"ok","num_turns":1,"duration_ms":10,"usage":{"input_tokens":1,"output_tokens":1}}`
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "fake-ccr.cmd")
		body := "@echo off\r\necho " + line + "\r\n"
		if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return p
	}
	p := filepath.Join(dir, "fake-ccr.sh")
	body := "#!/bin/sh\nprintf '%s\\n' '" + line + "'\n"
	if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestRunProjectIDStampingAndResumePrecedence(t *testing.T) {
	newEnv := func(t *testing.T) (string, string, string, string) {
		t.Helper()
		tmp := t.TempDir()
		runsDir := filepath.Join(tmp, "runs")
		claudeHome := filepath.Join(tmp, "claude")
		cfgPath := filepath.Join(claudeHome, "wolfeden.json")
		if err := os.MkdirAll(claudeHome, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(cfgPath, []byte(`{"low_spend_mode":false,"maintenance_mode":false}`), 0o644); err != nil {
			t.Fatal(err)
		}
		fakeCLI := writeFakeWorkerCLI(t, tmp)
		return tmp, runsDir, cfgPath, fakeCLI
	}

	t.Run("stamps project_id from WOLFEDEN_PROJECT_ID env", func(t *testing.T) {
		tmp, runsDir, cfgPath, fakeCLI := newEnv(t)
		t.Setenv("WOLFEDEN_PROJECT_ID", "proj_env_123")

		res, err := Run(Options{
			Model:       "deepseek",
			Task:        "smoke task",
			Cwd:         tmp,
			RunID:       "run-env-proj",
			RunsDir:     runsDir,
			WolfedenCfg: cfgPath,
			CCRBinary:   fakeCLI,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.ProjectID == nil || *loaded.ProjectID != "proj_env_123" {
			t.Fatalf("expected project_id=proj_env_123, got %v", loaded.ProjectID)
		}
	})

	t.Run("explicit ProjectID overrides WOLFEDEN_PROJECT_ID env", func(t *testing.T) {
		tmp, runsDir, cfgPath, fakeCLI := newEnv(t)
		t.Setenv("WOLFEDEN_PROJECT_ID", "proj_env_123")

		res, err := Run(Options{
			Model:       "deepseek",
			Task:        "smoke task",
			Cwd:         tmp,
			RunID:       "run-explicit-proj",
			ProjectID:   "proj_explicit_999",
			RunsDir:     runsDir,
			WolfedenCfg: cfgPath,
			CCRBinary:   fakeCLI,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.ProjectID == nil || *loaded.ProjectID != "proj_explicit_999" {
			t.Fatalf("expected project_id=proj_explicit_999, got %v", loaded.ProjectID)
		}
	})

	t.Run("resume preserves prev ProjectID over env and backfills legacy meta from env", func(t *testing.T) {
		tmp, runsDir, cfgPath, fakeCLI := newEnv(t)
		if err := os.MkdirAll(runsDir, 0o755); err != nil {
			t.Fatal(err)
		}

		// Case A: existing meta already has project_id -> preserved over different env.
		prevPID := "proj_prev_abc"
		metaPathA := filepath.Join(runsDir, "run-res-keep.meta.json")
		if err := writeMeta(metaPathA, &Meta{
			RunID:     "run-res-keep",
			Label:     "Keep proj",
			ProjectID: &prevPID,
			StartedAt: isoNow(),
		}); err != nil {
			t.Fatal(err)
		}
		t.Setenv("WOLFEDEN_PROJECT_ID", "proj_env_other")
		resA, err := Run(Options{
			Model:           "deepseek",
			Task:            "resume task",
			Cwd:             tmp,
			RunID:           "run-res-keep",
			ResumeSessionID: "sess-prev-1",
			RunsDir:         runsDir,
			WolfedenCfg:     cfgPath,
			CCRBinary:       fakeCLI,
		})
		if err != nil {
			t.Fatalf("Run resume A failed: %v", err)
		}
		loadedA := readMeta(t, resA.MetaPath)
		if loadedA.ProjectID == nil || *loadedA.ProjectID != "proj_prev_abc" {
			t.Fatalf("expected preserved project_id=proj_prev_abc, got %v", loadedA.ProjectID)
		}

		// Case B: legacy meta has no project_id -> backfilled from WOLFEDEN_PROJECT_ID env on resume.
		metaPathB := filepath.Join(runsDir, "run-res-backfill.meta.json")
		if err := writeMeta(metaPathB, &Meta{
			RunID:     "run-res-backfill",
			Label:     "Legacy pup",
			StartedAt: isoNow(),
		}); err != nil {
			t.Fatal(err)
		}
		resB, err := Run(Options{
			Model:           "deepseek",
			Task:            "resume legacy task",
			Cwd:             tmp,
			RunID:           "run-res-backfill",
			ResumeSessionID: "sess-prev-2",
			RunsDir:         runsDir,
			WolfedenCfg:     cfgPath,
			CCRBinary:       fakeCLI,
		})
		if err != nil {
			t.Fatalf("Run resume B failed: %v", err)
		}
		loadedB := readMeta(t, resB.MetaPath)
		if loadedB.ProjectID == nil || *loadedB.ProjectID != "proj_env_other" {
			t.Fatalf("expected backfilled project_id=proj_env_other, got %v", loadedB.ProjectID)
		}
	})

	t.Run("omits project_id when both option and env are empty", func(t *testing.T) {
		tmp, runsDir, cfgPath, fakeCLI := newEnv(t)
		t.Setenv("WOLFEDEN_PROJECT_ID", "")

		res, err := Run(Options{
			Model:       "deepseek",
			Task:        "smoke task",
			Cwd:         tmp,
			RunID:       "run-no-proj",
			RunsDir:     runsDir,
			WolfedenCfg: cfgPath,
			CCRBinary:   fakeCLI,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		raw, err := os.ReadFile(res.MetaPath)
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(raw), `"project_id"`) {
			t.Fatalf("expected project_id to be omitted when unset, got: %s", string(raw))
		}
	})
}

// --- Native Claude aliases (claude-opus / claude-sonnet / claude-haiku) ----

func TestNativeClaudeModelAliases(t *testing.T) {
	// Built-in aliases: valid, resolve to the Anthropic route, and are
	// recognised as native-Claude models mapped to the native CLI's --model.
	cases := map[string]struct{ cliModel, resolved string }{
		"claude-opus":   {"opus", "Anthropic/claude-opus"},
		"claude-sonnet": {"sonnet", "Anthropic/claude-sonnet"},
		"claude-haiku":  {"haiku", "Anthropic/claude-haiku"},
	}
	for model, want := range cases {
		if !IsValidModel(model) {
			t.Errorf("expected IsValidModel(%q) = true", model)
		}
		if got := ResolveModel(model); got != want.resolved {
			t.Errorf("ResolveModel(%q) = %q, want %q", model, got, want.resolved)
		}
		if !IsNativeClaudeModel(model) {
			t.Errorf("expected IsNativeClaudeModel(%q) = true", model)
		}
		if got := NativeClaudeCLIModel(model); got != want.cliModel {
			t.Errorf("NativeClaudeCLIModel(%q) = %q, want %q", model, got, want.cliModel)
		}
		// Alias matching trims whitespace and ignores case.
		padded := "  " + strings.ToUpper(model) + " "
		if !IsNativeClaudeModel(padded) {
			t.Errorf("expected IsNativeClaudeModel(%q) = true", padded)
		}
		if got := NativeClaudeCLIModel(padded); got != want.cliModel {
			t.Errorf("NativeClaudeCLIModel(%q) = %q, want %q", padded, got, want.cliModel)
		}
	}

	// The Anthropic/ route spelling is a native-Claude model too (it is what
	// ResolveModel produces for the alias), and passes through untouched. The
	// CLI-facing spelling stays the short alias: the route string itself is
	// not a built-in key, so --model points the user at the aliases.
	if !IsNativeClaudeModel("Anthropic/claude-opus") {
		t.Errorf("expected IsNativeClaudeModel(%q) = true", "Anthropic/claude-opus")
	}
	if got := NativeClaudeCLIModel("Anthropic/claude-opus"); got != "opus" {
		t.Errorf("NativeClaudeCLIModel(%q) = %q, want %q", "Anthropic/claude-opus", got, "opus")
	}
	if got := ResolveModel("Anthropic/claude-opus"); got != "Anthropic/claude-opus" {
		t.Errorf("expected the Anthropic route to pass through ResolveModel, got %q", got)
	}
	if IsValidModel("Anthropic/claude-opus") {
		t.Errorf("expected the route spelling not to be a built-in alias key")
	}

	// Non-Claude models — and near-misses — are never native-Claude.
	for _, model := range []string{
		"qwen4", "deepseek", "glm-pro", "local-basalt", "local-vllm",
		"OpenRouter/qwen/qwen4-35b-a3b", "basalt/qwen4-35b-a3b",
		"claude", "claude-opus-4", "anthropic/claude", "opus", "", "   ",
	} {
		if IsNativeClaudeModel(model) {
			t.Errorf("expected IsNativeClaudeModel(%q) = false", model)
		}
		if got := NativeClaudeCLIModel(model); got != "" {
			t.Errorf("expected NativeClaudeCLIModel(%q) = %q, want empty", model, got)
		}
	}
}

func TestBuildNativeClaudeEnvStripsCCRProxyVars(t *testing.T) {
	t.Run("strips the proxy env and the local dummy token, keeps the rest", func(t *testing.T) {
		environ := []string{
			"PATH=C:\\Windows\\system32",
			"HOME=C:\\Users\\test",
			"ANTHROPIC_BASE_URL=http://127.0.0.1:3456",
			"ANTHROPIC_AUTH_TOKEN=ccr-dummy",
			"CLAUDECODE=1",
			"MY_APP_VALUE=keep-me",
		}
		got := buildNativeClaudeEnv(environ)
		for _, kv := range got {
			i := strings.Index(kv, "=")
			if i <= 0 {
				continue
			}
			switch strings.ToUpper(kv[:i]) {
			case "ANTHROPIC_BASE_URL", "CLAUDECODE", "ANTHROPIC_AUTH_TOKEN":
				t.Errorf("%s must be stripped for a native Claude run, got %q", kv[:i], kv)
			}
		}
		for _, want := range []string{"PATH=C:\\Windows\\system32", "HOME=C:\\Users\\test", "MY_APP_VALUE=keep-me"} {
			if !contains(got, want) {
				t.Errorf("expected %q to survive, got %v", want, got)
			}
		}
		// The input slice must never be mutated.
		if !contains(environ, "ANTHROPIC_BASE_URL=http://127.0.0.1:3456") ||
			!contains(environ, "ANTHROPIC_AUTH_TOKEN=ccr-dummy") ||
			!contains(environ, "CLAUDECODE=1") {
			t.Errorf("buildNativeClaudeEnv must not mutate its input: %v", environ)
		}
	})

	t.Run("matches Windows mixed-case keys", func(t *testing.T) {
		environ := []string{
			"Anthropic_Base_Url=HTTP://LocalHost:3456",
			"ClaudeCode=1",
			"anthropic_auth_token=ccr-dummy",
			"Path=C:\\Windows",
		}
		got := buildNativeClaudeEnv(environ)
		if !sameStrings(got, []string{"Path=C:\\Windows"}) {
			t.Errorf("expected only Path to survive, got %v", got)
		}
	})

	t.Run("keeps the auth token when the base URL is not local", func(t *testing.T) {
		environ := []string{
			"ANTHROPIC_BASE_URL=https://proxy.example.com",
			"ANTHROPIC_AUTH_TOKEN=remote-token",
			"CLAUDECODE=1",
		}
		got := buildNativeClaudeEnv(environ)
		if !sameStrings(got, []string{"ANTHROPIC_AUTH_TOKEN=remote-token"}) {
			t.Errorf("expected only the auth token to survive, got %v", got)
		}
	})

	t.Run("leaves a clean environment untouched", func(t *testing.T) {
		environ := []string{"PATH=/usr/bin", "HOME=/root"}
		got := buildNativeClaudeEnv(environ)
		if !sameStrings(got, environ) {
			t.Errorf("expected the env untouched, got %v", got)
		}
	})
}

// writeFakeClaudeCLI writes a fake native `claude` CLI that records the argv
// and the proxy environment variables it observed into a file, then emits one
// stream-json result line. It returns the script path and the record path.
func writeFakeClaudeCLI(t *testing.T, dir string) (string, string) {
	t.Helper()
	recordPath := filepath.Join(dir, "fake-claude-observed.txt")
	line := `{"type":"result","subtype":"success","session_id":"sess-native-test","result":"ok","num_turns":1,"duration_ms":10,"usage":{"input_tokens":1,"output_tokens":1}}`
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "fake-claude.cmd")
		body := "@echo off\r\n" +
			"echo ARGV:%* >> \"" + recordPath + "\"\r\n" +
			"echo ENVBASE:[%ANTHROPIC_BASE_URL%] >> \"" + recordPath + "\"\r\n" +
			"echo ENVCODE:[%CLAUDECODE%] >> \"" + recordPath + "\"\r\n" +
			"echo ENVTOKEN:[%ANTHROPIC_AUTH_TOKEN%] >> \"" + recordPath + "\"\r\n" +
			"echo " + line + "\r\n"
		if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, recordPath
	}
	p := filepath.Join(dir, "fake-claude.sh")
	body := "#!/bin/sh\n" +
		"{\n" +
		"printf 'ARGV:%s\\n' \"$*\"\n" +
		"printf 'ENVBASE:[%s]\\n' \"$ANTHROPIC_BASE_URL\"\n" +
		"printf 'ENVCODE:[%s]\\n' \"$CLAUDECODE\"\n" +
		"printf 'ENVTOKEN:[%s]\\n' \"$ANTHROPIC_AUTH_TOKEN\"\n" +
		"} >> \"" + recordPath + "\"\n" +
		"printf '%s\\n' '" + line + "'\n"
	if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, recordPath
}

// writePoisonCCR writes a fake CCR wrapper that records its own invocation and
// exits non-zero, so a test can prove a native Claude run never touches CCR.
// It returns the wrapper path and the marker path.
func writePoisonCCR(t *testing.T, dir string) (string, string) {
	t.Helper()
	marker := filepath.Join(dir, "poison-ccr-was-called.txt")
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "poison-ccr.cmd")
		body := "@echo off\r\necho CCR was called >> \"" + marker + "\"\r\nexit /b 1\r\n"
		if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, marker
	}
	p := filepath.Join(dir, "poison-ccr.sh")
	body := "#!/bin/sh\necho CCR was called >> \"" + marker + "\"\nexit 1\n"
	if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, marker
}

// newNativeClaudeRunEnv lays down an isolated runs dir and a guardrail-free
// wolfeden.json. It returns (tmp, runsDir, cfgPath).
func newNativeClaudeRunEnv(t *testing.T) (string, string, string) {
	t.Helper()
	tmp := t.TempDir()
	runsDir := filepath.Join(tmp, "runs")
	claudeHome := filepath.Join(tmp, "claude")
	cfgPath := filepath.Join(claudeHome, "wolfeden.json")
	if err := os.MkdirAll(claudeHome, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfgPath, []byte(`{"low_spend_mode":false,"maintenance_mode":false}`), 0o644); err != nil {
		t.Fatal(err)
	}
	return tmp, runsDir, cfgPath
}

func TestRunNativeClaudeCLI(t *testing.T) {
	t.Run("claude-opus runs the native CLI with a clean env and plan billing", func(t *testing.T) {
		// Simulate dispatching from inside a CCR / Claude Code session: the
		// proxy env must never reach the native claude CLI.
		t.Setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:3456")
		t.Setenv("ANTHROPIC_AUTH_TOKEN", "ccr-dummy")
		t.Setenv("CLAUDECODE", "1")
		t.Setenv("ANTHROPIC_API_KEY", "")

		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		fakeClaude, recordPath := writeFakeClaudeCLI(t, tmp)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:           "claude-opus",
			Task:            "Review diff",
			Cwd:             tmp,
			RunID:           "run-native-opus",
			Role:            "reviewer",
			PermissionMode:  "plan",
			ParentSessionID: "harness:parent-1",
			RunsDir:         runsDir,
			WolfedenCfg:     cfgPath,
			ClaudeBinary:    fakeClaude,
			CCRBinary:       poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if res.ExitCode != 0 {
			t.Fatalf("expected exit code 0, got %d", res.ExitCode)
		}
		if res.OutputText != "ok" {
			t.Errorf("OutputText = %q, want %q", res.OutputText, "ok")
		}

		raw, err := os.ReadFile(recordPath)
		if err != nil {
			t.Fatalf("the fake claude CLI never recorded its observation: %v", err)
		}
		observed := string(raw)

		// The native CLI must receive the short --model value and the run
		// flags, never the CCR route spelling.
		var argv []string
		for _, line := range strings.Split(observed, "\n") {
			if rest, ok := strings.CutPrefix(strings.TrimSpace(line), "ARGV:"); ok {
				argv = strings.Fields(rest)
			}
		}
		if len(argv) == 0 {
			t.Fatalf("the fake claude CLI recorded no ARGV line: %s", observed)
		}
		if !argValueEquals(argv, "--model", "opus") {
			t.Errorf("expected --model opus to reach the native CLI: %v", argv)
		}
		if !argValueEquals(argv, "--permission-mode", "plan") {
			t.Errorf("expected --permission-mode plan: %v", argv)
		}
		if !argValueEquals(argv, "--output-format", "stream-json") {
			t.Errorf("expected --output-format stream-json: %v", argv)
		}
		if !contains(argv, "-p") || !contains(argv, "--verbose") {
			t.Errorf("expected -p and --verbose: %v", argv)
		}
		if strings.Contains(strings.Join(argv, " "), "Anthropic/claude-opus") {
			t.Errorf("the CCR route spelling must never reach the native CLI: %v", argv)
		}

		// The CCR proxy env must be stripped: each recorded var is empty.
		for _, key := range []string{"ENVBASE", "ENVCODE", "ENVTOKEN"} {
			found := false
			for _, line := range strings.Split(observed, "\n") {
				if rest, ok := strings.CutPrefix(strings.TrimSpace(line), key+":"); ok {
					found = true
					if strings.TrimSpace(rest) != "[]" {
						t.Errorf("%s must reach the native CLI empty (CCR env stripped), got %q", key, strings.TrimSpace(rest))
					}
				}
			}
			if !found {
				t.Errorf("the fake claude CLI never recorded %s: %s", key, observed)
			}
		}

		// CCR must never be invoked for a native Claude model.
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("the CCR wrapper was invoked for a native Claude model")
		}

		// meta.json must stamp the transport and billing accurately.
		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "claude-opus" {
			t.Errorf("model = %q, want %q", loaded.Model, "claude-opus")
		}
		if loaded.ResolvedModel != "Anthropic/claude-opus" {
			t.Errorf("resolved_model = %q, want %q", loaded.ResolvedModel, "Anthropic/claude-opus")
		}
		if loaded.Transport != "claude_cli" {
			t.Errorf("transport = %q, want %q", loaded.Transport, "claude_cli")
		}
		if loaded.BillingSource != "plan" {
			t.Errorf("billing_source = %q, want %q", loaded.BillingSource, "plan")
		}
		if loaded.BillingLabel != "Claude Plan" {
			t.Errorf("billing_label = %q, want %q", loaded.BillingLabel, "Claude Plan")
		}
		if loaded.ParentSessionID == nil || *loaded.ParentSessionID != "harness:parent-1" {
			t.Errorf("parent_session_id = %v, want %q", loaded.ParentSessionID, "harness:parent-1")
		}
		if loaded.Role == nil || *loaded.Role != "reviewer" {
			t.Errorf("role = %v, want %q", loaded.Role, "reviewer")
		}
		if loaded.PermissionMode != "plan" {
			t.Errorf("permission_mode = %q, want %q", loaded.PermissionMode, "plan")
		}
		if loaded.Status != "done" {
			t.Errorf("status = %q, want %q", loaded.Status, "done")
		}
	})

	t.Run("claude-sonnet with ANTHROPIC_API_KEY bills as Claude API", func(t *testing.T) {
		t.Setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:3456")
		t.Setenv("ANTHROPIC_AUTH_TOKEN", "ccr-dummy")
		t.Setenv("CLAUDECODE", "1")
		t.Setenv("ANTHROPIC_API_KEY", "sk-test")

		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		fakeClaude, recordPath := writeFakeClaudeCLI(t, tmp)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:          "claude-sonnet",
			Task:           "Fix the bug",
			Cwd:            tmp,
			RunID:          "run-native-sonnet",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			ClaudeBinary:   fakeClaude,
			CCRBinary:      poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}

		raw, err := os.ReadFile(recordPath)
		if err != nil {
			t.Fatalf("the fake claude CLI never recorded its observation: %v", err)
		}
		var argv []string
		for _, line := range strings.Split(string(raw), "\n") {
			if rest, ok := strings.CutPrefix(strings.TrimSpace(line), "ARGV:"); ok {
				argv = strings.Fields(rest)
			}
		}
		if !argValueEquals(argv, "--model", "sonnet") {
			t.Errorf("expected --model sonnet to reach the native CLI: %v", argv)
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("the CCR wrapper was invoked for a native Claude model")
		}

		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "claude-sonnet" {
			t.Errorf("model = %q, want %q", loaded.Model, "claude-sonnet")
		}
		if loaded.ResolvedModel != "Anthropic/claude-sonnet" {
			t.Errorf("resolved_model = %q, want %q", loaded.ResolvedModel, "Anthropic/claude-sonnet")
		}
		if loaded.Transport != "claude_cli" {
			t.Errorf("transport = %q, want %q", loaded.Transport, "claude_cli")
		}
		if loaded.BillingSource != "claude_api" {
			t.Errorf("billing_source = %q, want %q", loaded.BillingSource, "claude_api")
		}
		if loaded.BillingLabel != "Claude API" {
			t.Errorf("billing_label = %q, want %q", loaded.BillingLabel, "Claude API")
		}
	})

	t.Run("missing claude CLI fails cleanly with exit code 2", func(t *testing.T) {
		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		// Make the claude binary unfindable: empty PATH, and a home with no
		// ~/.local/bin install.
		t.Setenv("PATH", "")
		missingHome := filepath.Join(tmp, "no-home")
		if runtime.GOOS == "windows" {
			t.Setenv("USERPROFILE", missingHome)
		} else {
			t.Setenv("HOME", missingHome)
		}

		res, err := Run(Options{
			Model:          "claude-opus",
			Task:           "Review diff",
			Cwd:            tmp,
			RunID:          "run-native-missing",
			Role:           "reviewer",
			PermissionMode: "plan",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			// No ClaudeBinary: ResolvePaths must find nothing. The nonexistent
			// CCR path keeps the test hermetic if the branch were ever wrong.
			CCRBinary: filepath.Join(tmp, "no-such-ccr.cmd"),
		})
		if err == nil {
			t.Fatal("expected Run to fail when the claude CLI is missing")
		}
		if res.ExitCode != 2 {
			t.Errorf("expected exit code 2, got %d", res.ExitCode)
		}
		events, err := os.ReadFile(res.EventsPath)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(events), "claude CLI not found") {
			t.Errorf("events must record the claude-not-found error: %s", events)
		}
		if strings.Contains(string(events), "CCR wrapper not found") {
			t.Errorf("the CCR branch must not run for a native Claude model: %s", events)
		}
	})
}

// --- Local-basalt cap & OpenRouter spillover (wp-4yc.1) ----------------------

// newBasaltRunEnv lays down an isolated runs dir and a guardrail-free
// wolfeden.json (the generic layout newNativeClaudeRunEnv already builds) and
// clears every local-basalt cap environment variable, so a run's cap policy
// comes only from the files the test writes.
func newBasaltRunEnv(t *testing.T) (string, string, string) {
	t.Helper()
	t.Setenv("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "")
	t.Setenv("LOCAL_BASALT_MAX_CONCURRENT_PUPS", "")
	t.Setenv("WOLFE_LOCAL_BASALT_MAX_BUILDERS", "")
	t.Setenv("WOLFE_LOCAL_BASALT_MAX_REVIEWERS", "")
	t.Setenv("WOLFE_LOCAL_VLLM_MAX_CONCURRENT", "")
	t.Setenv("WOLFE_LOCAL_VLLM_MAX_BUILDERS", "")
	t.Setenv("WOLFE_LOCAL_VLLM_MAX_REVIEWERS", "")
	t.Setenv("WOLFE_VLLM_CTX_GUARDRAIL_TOKENS", "")
	t.Setenv("WOLFEPACK_FLEET_POLICY_FILE", "")
	t.Setenv("WOLFE_LOCAL_BASALT_SPILLOVER_MODEL", "")
	t.Setenv("WOLFE_LOCAL_BASALT_SPILLOVER_CHAIN", "")
	t.Setenv("ANTIGRAVITY_SPILLOVER_MAX_PCT", "")
	t.Setenv("WOLFE_ANTIGRAVITY_QUOTA_PCT", "")
	t.Setenv("WOLFEPACK_ANTIGRAVITY_QUOTA_FILE", "")
	// Isolate real `agy` CLI discovery in legacy OpenRouter spillover tests;
	// dedicated Helium tests inject a fake AgyBinary explicitly.
	t.Setenv("WOLFE_AGY_DISABLE", "1")
	tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
	// Isolate engine-mode state from any live ~/.wolfepack/engine-mode-state.json.
	t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", filepath.Join(tmp, "engine-mode-state.json"))
	// Isolate LAN compute registry from any live ~/.wolfepack/remote-nodes.json.
	t.Setenv("WOLFEPACK_REMOTE_NODES_PATH", filepath.Join(tmp, "remote-nodes.json"))
	return tmp, runsDir, cfgPath
}

// writeRecordingCCR writes a fake CCR wrapper that appends its full argv to a
// record file and then emits one successful result event, so a test can assert
// which --model value actually reached the worker. It returns the wrapper path
// and the record path.
func writeRecordingCCR(t *testing.T, dir string) (string, string) {
	t.Helper()
	recordPath := filepath.Join(dir, "recording-ccr-observed.txt")
	line := `{"type":"result","subtype":"success","session_id":"sess-basalt-test","result":"ok","num_turns":1,"duration_ms":10,"usage":{"input_tokens":1,"output_tokens":1}}`
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "recording-ccr.cmd")
		body := "@echo off\r\n" +
			"echo ARGV:%* >> \"" + recordPath + "\"\r\n" +
			"echo " + line + "\r\n"
		if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, recordPath
	}
	p := filepath.Join(dir, "recording-ccr.sh")
	body := "#!/bin/sh\n" +
		"printf 'ARGV:%s\\n' \"$*\" >> \"" + recordPath + "\"\n" +
		"printf '%s\\n' '" + line + "'\n"
	if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, recordPath
}

// writeModelGatedCCR writes a fake CCR wrapper that exits 1 for every model in
// failModels — matched against its second CLI argument, which invokeWorkerCLI
// always passes as the --model value — and otherwise emits one successful
// result event. Like writeRecordingCCR it records its full argv.
func writeModelGatedCCR(t *testing.T, dir string, failModels ...string) (string, string) {
	t.Helper()
	recordPath := filepath.Join(dir, "gated-ccr-observed.txt")
	okLine := `{"type":"result","subtype":"success","session_id":"sess-fallback-test","result":"ok","num_turns":1,"duration_ms":10,"usage":{"input_tokens":1,"output_tokens":1}}`
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "gated-ccr.cmd")
		var b strings.Builder
		b.WriteString("@echo off\r\n")
		b.WriteString("echo ARGV:%* >> \"" + recordPath + "\"\r\n")
		for _, m := range failModels {
			b.WriteString("if \"%~2\"==\"" + m + "\" exit /b 1\r\n")
		}
		b.WriteString("echo " + okLine + "\r\n")
		if err := os.WriteFile(p, []byte(b.String()), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, recordPath
	}
	p := filepath.Join(dir, "gated-ccr.sh")
	var b strings.Builder
	b.WriteString("#!/bin/sh\n")
	b.WriteString("printf 'ARGV:%s\\n' \"$*\" >> \"" + recordPath + "\"\n")
	for _, m := range failModels {
		b.WriteString("if [ \"$2\" = \"" + m + "\" ]; then exit 1; fi\n")
	}
	b.WriteString("printf '%s\\n' '" + okLine + "'\n")
	if err := os.WriteFile(p, []byte(b.String()), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, recordPath
}

// writeMissingKeyCCR writes a fake CCR wrapper that prints an OpenRouter
// credential error to stderr and exits 1, simulating a machine whose
// spillover target has no usable API key.
func writeMissingKeyCCR(t *testing.T, dir string) (string, string) {
	t.Helper()
	recordPath := filepath.Join(dir, "missing-key-ccr-observed.txt")
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "missing-key-ccr.cmd")
		body := "@echo off\r\n" +
			"echo ARGV:%* >> \"" + recordPath + "\"\r\n" +
			"echo OpenRouter API key is missing 1>&2\r\n" +
			"exit /b 1\r\n"
		if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, recordPath
	}
	p := filepath.Join(dir, "missing-key-ccr.sh")
	body := "#!/bin/sh\n" +
		"printf 'ARGV:%s\\n' \"$*\" >> \"" + recordPath + "\"\n" +
		"echo \"OpenRouter API key is missing\" >&2\n" +
		"exit 1\n"
	if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, recordPath
}

// recordedModels reads the ARGV lines a recording fake CCR appended and
// returns the --model value of each invocation, in order.
func recordedModels(t *testing.T, recordPath string) []string {
	t.Helper()
	raw, err := os.ReadFile(recordPath)
	if err != nil {
		t.Fatalf("the fake CCR never recorded its invocation: %v", err)
	}
	var models []string
	for _, line := range strings.Split(string(raw), "\n") {
		rest, ok := strings.CutPrefix(strings.TrimSpace(line), "ARGV:")
		if !ok {
			continue
		}
		argv := strings.Fields(rest)
		for i, arg := range argv {
			if arg == "--model" && i+1 < len(argv) {
				models = append(models, argv[i+1])
				break
			}
		}
	}
	return models
}

// holdLocalBasaltSlots pre-acquires n live local-basalt slot locks in runsDir,
// as if n other Pup runs held them, and returns their leases (released on
// cleanup; Release is idempotent).
func holdLocalBasaltSlots(t *testing.T, runsDir string, n, cap int, prefix string) []*BasaltSlotLease {
	t.Helper()
	var leases []*BasaltSlotLease
	for i := 1; i <= n; i++ {
		lease, _, acquired, err := AcquireLocalBasaltSlot(runsDir, fmt.Sprintf("%s-%d", prefix, i), "local-basalt", cap)
		if err != nil {
			t.Fatalf("AcquireLocalBasaltSlot: %v", err)
		}
		if !acquired {
			t.Fatalf("slot %d of %d could not be pre-held: the cap was reached early", i, n)
		}
		leases = append(leases, lease)
		t.Cleanup(lease.Release)
	}
	return leases
}

// remainingSlotLocks returns the slot-*.lock names left in the runs dir.
func remainingSlotLocks(t *testing.T, runsDir string) []string {
	t.Helper()
	entries, err := os.ReadDir(LocalBasaltSlotsDir(runsDir))
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		t.Fatal(err)
	}
	var names []string
	for _, de := range entries {
		if strings.HasPrefix(de.Name(), "slot-") && strings.HasSuffix(de.Name(), ".lock") {
			names = append(names, de.Name())
		}
	}
	return names
}

func TestRunLocalBasaltCapSpillsFifthRun(t *testing.T) {
	t.Run("the fifth concurrent run spills to qwen4 and stamps the telemetry", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)
		holdLocalBasaltSlots(t, runsDir, 4, 4, "pre-holder")

		res, err := Run(Options{
			Model:       "local-basalt",
			Task:        "basalt cap smoke",
			Cwd:         tmp,
			RunID:       "run-fifth-basalt",
			RunsDir:     runsDir,
			ClaudeHome:  filepath.Dir(cfgPath),
			WolfedenCfg: cfgPath,
			CCRBinary:   fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}

		models := recordedModels(t, recordPath)
		if len(models) != 1 || models[0] != "OpenRouter/qwen/qwen4-35b-a3b" {
			t.Fatalf("the spilled run must reach CCR as OpenRouter/qwen/qwen4-35b-a3b, got %v", models)
		}

		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "qwen4" || loaded.ResolvedModel != "OpenRouter/qwen/qwen4-35b-a3b" {
			t.Errorf("model = %q / resolved = %q, want qwen4 / OpenRouter/qwen/qwen4-35b-a3b", loaded.Model, loaded.ResolvedModel)
		}
		if loaded.SpilloverFrom != "local-basalt" {
			t.Errorf("spillover_from = %q, want local-basalt", loaded.SpilloverFrom)
		}
		if loaded.SpilloverTo != "qwen4" {
			t.Errorf("spillover_to = %q, want qwen4", loaded.SpilloverTo)
		}
		if loaded.SpilloverReason != "local_basalt_cap_reached" {
			t.Errorf("spillover_reason = %q, want local_basalt_cap_reached", loaded.SpilloverReason)
		}
		if loaded.LocalBasaltActiveAtLaunch == nil || *loaded.LocalBasaltActiveAtLaunch != 4 {
			t.Errorf("local_basalt_active_at_launch = %v, want 4", loaded.LocalBasaltActiveAtLaunch)
		}
		if loaded.LocalBasaltCap == nil || *loaded.LocalBasaltCap != 4 {
			t.Errorf("local_basalt_cap = %v, want 4", loaded.LocalBasaltCap)
		}
		if !sameStrings(loaded.SpilloverChainAttempted, []string{"qwen4"}) {
			t.Errorf("spillover_chain_attempted = %v, want [qwen4]", loaded.SpilloverChainAttempted)
		}

		// The events log carries the gold warning WolfeDen renders.
		events, err := os.ReadFile(res.EventsPath)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(events), "[local-basalt-cap] 4/4 local-basalt slots in use") {
			t.Errorf("events must record the spillover warning: %s", events)
		}
	})

	t.Run("runs 1..4 with free slots stay on local-basalt", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)

		for i := 1; i <= 4; i++ {
			res, err := Run(Options{
				Model:       "local-basalt",
				Task:        "basalt cap smoke",
				Cwd:         tmp,
				RunID:       fmt.Sprintf("run-free-basalt-%d", i),
				RunsDir:     runsDir,
				ClaudeHome:  filepath.Dir(cfgPath),
				WolfedenCfg: cfgPath,
				CCRBinary:   fakeCCR,
			})
			if err != nil {
				t.Fatalf("run %d failed: %v", i, err)
			}
			loaded := readMeta(t, res.MetaPath)
			if loaded.SpilloverFrom != "" {
				t.Errorf("run %d must not spill while slots are free, spillover_from = %q", i, loaded.SpilloverFrom)
			}
			if loaded.Model != "local-basalt" || loaded.ResolvedModel != "basalt/qwen4-35b-a3b" {
				t.Errorf("run %d model = %q / resolved = %q, want local-basalt / basalt/qwen4-35b-a3b", i, loaded.Model, loaded.ResolvedModel)
			}
		}

		models := recordedModels(t, recordPath)
		if len(models) != 4 {
			t.Fatalf("expected 4 CCR invocations, got %d: %v", len(models), models)
		}
		for i, m := range models {
			if m != "basalt/qwen4-35b-a3b" {
				t.Errorf("invocation %d reached CCR as %q, want basalt/qwen4-35b-a3b", i+1, m)
			}
		}

		// Every finished run released its slot: no locks remain.
		if locks := remainingSlotLocks(t, runsDir); len(locks) != 0 {
			t.Errorf("slot locks outlived their runs: %v", locks)
		}
	})
}

func TestAcquireLocalBasaltSlotConcurrentRace(t *testing.T) {
	_, runsDir, _ := newBasaltRunEnv(t)
	if err := os.MkdirAll(runsDir, 0o755); err != nil {
		t.Fatal(err)
	}

	const workers, cap = 8, 4
	type outcome struct {
		lease  *BasaltSlotLease
		active int
		ok     bool
		err    error
	}
	outcomes := make([]outcome, workers)
	var wg sync.WaitGroup
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			lease, active, acquired, err := AcquireLocalBasaltSlot(runsDir, fmt.Sprintf("race-run-%d", i), "local-basalt", cap)
			outcomes[i] = outcome{lease: lease, active: active, ok: acquired, err: err}
		}(i)
	}
	wg.Wait()

	acquiredSlots := map[int]bool{}
	won, lost := 0, 0
	for i, o := range outcomes {
		if o.err != nil {
			t.Fatalf("worker %d: unexpected error: %v", i, o.err)
		}
		if o.ok {
			won++
			if o.lease == nil {
				t.Fatalf("worker %d acquired without a lease", i)
			}
			acquiredSlots[o.lease.Slot] = true
		} else {
			lost++
			if o.active < cap {
				t.Errorf("worker %d lost with activeAtLaunch = %d, want >= %d", i, o.active, cap)
			}
		}
	}
	if won != cap {
		t.Errorf("%d of %d workers won a slot, want exactly %d", won, workers, cap)
	}
	if lost != workers-cap {
		t.Errorf("%d of %d workers lost, want %d", lost, workers, workers-cap)
	}
	if len(acquiredSlots) != cap {
		t.Errorf("claimed slots %v are not %d distinct slots", acquiredSlots, cap)
	}
	for slot := 1; slot <= cap; slot++ {
		if !acquiredSlots[slot] {
			t.Errorf("slot %d was never claimed", slot)
		}
	}
}

func TestRunLocalBasaltSlotReleaseFreesCapacity(t *testing.T) {
	tmp, runsDir, cfgPath := newBasaltRunEnv(t)
	fakeCCR, recordPath := writeRecordingCCR(t, tmp)
	leases := holdLocalBasaltSlots(t, runsDir, 4, 4, "pre-holder")

	// Free slot 2, as if that Pup had finished.
	var freed *BasaltSlotLease
	for _, l := range leases {
		if l.Slot == 2 {
			freed = l
		}
	}
	if freed == nil {
		t.Fatal("no pre-held lease occupies slot 2")
	}
	freed.Release()

	res, err := Run(Options{
		Model:       "local-basalt",
		Task:        "capacity reuse smoke",
		Cwd:         tmp,
		RunID:       "run-after-release",
		RunsDir:     runsDir,
		ClaudeHome:  filepath.Dir(cfgPath),
		WolfedenCfg: cfgPath,
		CCRBinary:   fakeCCR,
	})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}

	models := recordedModels(t, recordPath)
	if len(models) != 1 || models[0] != "basalt/qwen4-35b-a3b" {
		t.Fatalf("the freed slot must keep the run on basalt/qwen4-35b-a3b, got %v", models)
	}
	loaded := readMeta(t, res.MetaPath)
	if loaded.SpilloverFrom != "" {
		t.Errorf("spillover_from = %q, want empty: a freed slot is capacity, not a cap hit", loaded.SpilloverFrom)
	}

	// The run released its own slot on the way out: only the three still-held
	// pre-holder locks remain, and the freed slot-2 is among them no more.
	locks := map[string]bool{}
	for _, name := range remainingSlotLocks(t, runsDir) {
		locks[name] = true
	}
	if len(locks) != 3 {
		t.Errorf("remaining slot locks = %v, want exactly the 3 still-held ones", locks)
	}
	if locks["slot-2.lock"] {
		t.Error("slot-2.lock must be gone: the run that took the freed slot released it")
	}
	for _, name := range []string{"slot-1.lock", "slot-3.lock", "slot-4.lock"} {
		if !locks[name] {
			t.Errorf("%s must still be held by its pre-holder", name)
		}
	}
}

func TestRunLocalBasaltDeadPIDLocksReaped(t *testing.T) {
	// The liveness probe is a package variable so this test can decide which
	// PIDs are dead without racing a real process; restore it afterwards.
	realIsPIDAlive := isPIDAlive
	t.Cleanup(func() { isPIDAlive = realIsPIDAlive })
	isPIDAlive = func(pid int) bool {
		switch pid {
		case 999999:
			return false
		case os.Getpid():
			return true
		default:
			return true
		}
	}

	if !checkPIDAlive(os.Getpid()) {
		t.Error("checkPIDAlive(self) = false, want true")
	}
	if checkPIDAlive(-1) {
		t.Error("checkPIDAlive(-1) = true, want false: a non-positive pid is dead by definition")
	}

	tmp, runsDir, cfgPath := newBasaltRunEnv(t)
	fakeCCR, recordPath := writeRecordingCCR(t, tmp)

	// Four slot locks left behind by PIDs that no longer exist.
	slotsDir := LocalBasaltSlotsDir(runsDir)
	if err := os.MkdirAll(slotsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	for i := 1; i <= 4; i++ {
		entry := BasaltSlotEntry{Slot: i, PID: 999999, RunID: fmt.Sprintf("dead-run-%d", i), Model: "local-basalt", AcquiredAt: isoNow()}
		b, err := json.Marshal(entry)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(slotsDir, fmt.Sprintf("slot-%d.lock", i)), append(b, '\n'), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	res, err := Run(Options{
		Model:       "local-basalt",
		Task:        "stale lock smoke",
		Cwd:         tmp,
		RunID:       "run-after-reap",
		RunsDir:     runsDir,
		ClaudeHome:  filepath.Dir(cfgPath),
		WolfedenCfg: cfgPath,
		CCRBinary:   fakeCCR,
	})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}

	models := recordedModels(t, recordPath)
	if len(models) != 1 || models[0] != "basalt/qwen4-35b-a3b" {
		t.Fatalf("reaped dead locks must free the cap, got %v", models)
	}
	loaded := readMeta(t, res.MetaPath)
	if loaded.SpilloverFrom != "" {
		t.Errorf("spillover_from = %q, want empty", loaded.SpilloverFrom)
	}

	// The stale locks were reaped and the run's own lock released with it.
	if locks := remainingSlotLocks(t, runsDir); len(locks) != 0 {
		t.Errorf("slot locks survived reaping/release: %v", locks)
	}
}

func TestRunLocalBasaltCustomCapFromEnv(t *testing.T) {
	tmp, runsDir, cfgPath := newBasaltRunEnv(t)
	t.Setenv("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "2")
	fakeCCR, recordPath := writeRecordingCCR(t, tmp)
	holdLocalBasaltSlots(t, runsDir, 2, 2, "pre-holder")

	res, err := Run(Options{
		Model:       "local-basalt",
		Task:        "env cap smoke",
		Cwd:         tmp,
		RunID:       "run-env-cap-2",
		RunsDir:     runsDir,
		ClaudeHome:  filepath.Dir(cfgPath),
		WolfedenCfg: cfgPath,
		CCRBinary:   fakeCCR,
	})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}

	models := recordedModels(t, recordPath)
	if len(models) != 1 || models[0] != "OpenRouter/qwen/qwen4-35b-a3b" {
		t.Fatalf("the third run must spill under a cap of 2, got %v", models)
	}
	loaded := readMeta(t, res.MetaPath)
	if loaded.LocalBasaltCap == nil || *loaded.LocalBasaltCap != 2 {
		t.Errorf("local_basalt_cap = %v, want 2", loaded.LocalBasaltCap)
	}
	if loaded.LocalBasaltActiveAtLaunch == nil || *loaded.LocalBasaltActiveAtLaunch != 2 {
		t.Errorf("local_basalt_active_at_launch = %v, want 2", loaded.LocalBasaltActiveAtLaunch)
	}
	if loaded.SpilloverFrom != "local-basalt" || loaded.SpilloverTo != "qwen4" {
		t.Errorf("spillover = %q -> %q, want local-basalt -> qwen4", loaded.SpilloverFrom, loaded.SpilloverTo)
	}
}

func TestRunLocalBasaltSpilloverFallbackChain(t *testing.T) {
	tmp, runsDir, cfgPath := newBasaltRunEnv(t)
	fakeCCR, recordPath := writeModelGatedCCR(t, tmp,
		"OpenRouter/qwen/qwen4-35b-a3b",
		"OpenRouter/deepseek/deepseek-v4.1-flash[1m]")
	holdLocalBasaltSlots(t, runsDir, 4, 4, "pre-holder")

	res, err := Run(Options{
		Model:       "local-basalt",
		Task:        "fallback chain smoke",
		Cwd:         tmp,
		RunID:       "run-fallback-chain",
		RunsDir:     runsDir,
		ClaudeHome:  filepath.Dir(cfgPath),
		WolfedenCfg: cfgPath,
		CCRBinary:   fakeCCR,
	})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}
	if res.ExitCode != 0 || res.OutputText != "ok" {
		t.Errorf("exit=%d output=%q, want 0 / ok", res.ExitCode, res.OutputText)
	}

	// qwen4 and deepseek each failed before their first turn; glm answered.
	models := recordedModels(t, recordPath)
	want := []string{
		"OpenRouter/qwen/qwen4-35b-a3b",
		"OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
		"OpenRouter/z-ai/glm-5.3-flash[1m]",
	}
	if !sameStrings(models, want) {
		t.Errorf("CCR invocations = %v, want the qwen4 -> deepseek -> glm chain", models)
	}

	loaded := readMeta(t, res.MetaPath)
	if loaded.Model != "glm" || loaded.ResolvedModel != "OpenRouter/z-ai/glm-5.3-flash[1m]" {
		t.Errorf("model = %q / resolved = %q, want glm / OpenRouter/z-ai/glm-5.3-flash[1m]", loaded.Model, loaded.ResolvedModel)
	}
	if loaded.SpilloverFrom != "local-basalt" {
		t.Errorf("spillover_from = %q, want local-basalt", loaded.SpilloverFrom)
	}
	if loaded.SpilloverTo != "glm" {
		t.Errorf("spillover_to = %q, want glm", loaded.SpilloverTo)
	}
	if !sameStrings(loaded.SpilloverChainAttempted, []string{"qwen4", "deepseek", "glm"}) {
		t.Errorf("spillover_chain_attempted = %v, want [qwen4 deepseek glm]", loaded.SpilloverChainAttempted)
	}

	events, err := os.ReadFile(res.EventsPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(events), "falling back to glm") {
		t.Errorf("events must record the glm fallback: %s", events)
	}
}

func TestRunLocalBasaltSpilloverStopsOnMissingKey(t *testing.T) {
	tmp, runsDir, cfgPath := newBasaltRunEnv(t)
	fakeCCR, recordPath := writeMissingKeyCCR(t, tmp)
	holdLocalBasaltSlots(t, runsDir, 4, 4, "pre-holder")

	res, err := Run(Options{
		Model:       "local-basalt",
		Task:        "missing key smoke",
		Cwd:         tmp,
		RunID:       "run-missing-key",
		RunsDir:     runsDir,
		ClaudeHome:  filepath.Dir(cfgPath),
		WolfedenCfg: cfgPath,
		CCRBinary:   fakeCCR,
	})
	if err == nil {
		t.Fatal("expected Run to fail when the spillover target has no API key")
	}

	// The credential failure must not burn the rest of the chain: qwen4 was
	// tried once and deepseek/glm were never reached.
	models := recordedModels(t, recordPath)
	if !sameStrings(models, []string{"OpenRouter/qwen/qwen4-35b-a3b"}) {
		t.Errorf("CCR invocations = %v, want exactly one (qwen4)", models)
	}
	loaded := readMeta(t, res.MetaPath)
	if !sameStrings(loaded.SpilloverChainAttempted, []string{"qwen4"}) {
		t.Errorf("spillover_chain_attempted = %v, want [qwen4]", loaded.SpilloverChainAttempted)
	}
	if loaded.SpilloverTo != "qwen4" {
		t.Errorf("spillover_to = %q, want qwen4", loaded.SpilloverTo)
	}
	if res.ExitCode == 0 {
		t.Error("exit code must be non-zero for a failed spillover")
	}

	events, err := os.ReadFile(res.EventsPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(events), "not retrying fallback chain") {
		t.Errorf("events must record the no-retry decision: %s", events)
	}
}

func TestRunLocalBasaltSpilloverDisabledInFleetPolicy(t *testing.T) {
	tmp, runsDir, cfgPath := newBasaltRunEnv(t)
	poisonCCR, ccrMarker := writePoisonCCR(t, tmp)
	fleetPath := filepath.Join(tmp, "fleet-policy.json")
	if err := os.WriteFile(fleetPath, []byte(`{"basalt_pup_cap": 2, "allow_openrouter_spillover": false}`), 0o644); err != nil {
		t.Fatal(err)
	}
	holdLocalBasaltSlots(t, runsDir, 2, 2, "pre-holder")

	res, err := Run(Options{
		Model:          "local-basalt",
		Task:           "spillover disabled smoke",
		Cwd:            tmp,
		RunID:          "run-spillover-disabled",
		RunsDir:        runsDir,
		ClaudeHome:     filepath.Dir(cfgPath),
		WolfedenCfg:    cfgPath,
		FleetPolicyCfg: fleetPath,
		CCRBinary:      poisonCCR,
	})
	if err == nil {
		t.Fatal("expected Run to fail when the cap is reached and spillover is disabled")
	}
	if res.ExitCode != 2 {
		t.Errorf("exit code = %d, want 2", res.ExitCode)
	}
	if !strings.Contains(err.Error(), "spillover is disabled") {
		t.Errorf("error = %q, want it to mention the disabled spillover", err.Error())
	}
	if !strings.Contains(err.Error(), "2/2") {
		t.Errorf("error = %q, want it to report 2/2 active", err.Error())
	}
	if _, statErr := os.Stat(ccrMarker); statErr == nil {
		t.Error("the CCR wrapper must never be invoked when spillover is disabled")
	}
}

func TestIsDirectAnthropicMode(t *testing.T) {
	cases := []struct {
		name    string
		environ []string
		want    bool
	}{
		{"the 1 flag with a base URL enables the mode", []string{"HOWL_DIRECT_ANTHROPIC=1", "ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, true},
		{"true enables the mode", []string{"HOWL_DIRECT_ANTHROPIC=true", "ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, true},
		{"yes enables the mode", []string{"HOWL_DIRECT_ANTHROPIC=yes", "ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, true},
		{"the flag value is trimmed and case-insensitive", []string{"HOWL_DIRECT_ANTHROPIC= YES ", "ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, true},
		{"mixed-case keys match on Windows", []string{"howl_direct_anthropic=1", "Anthropic_Base_Url=http://127.0.0.1:19085"}, true},
		{"the last duplicate entry wins (enabled)", []string{"HOWL_DIRECT_ANTHROPIC=0", "HOWL_DIRECT_ANTHROPIC=1", "ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, true},
		{"the last duplicate entry wins (disabled)", []string{"HOWL_DIRECT_ANTHROPIC=1", "HOWL_DIRECT_ANTHROPIC=0", "ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, false},
		{"0 disables the mode", []string{"HOWL_DIRECT_ANTHROPIC=0", "ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, false},
		{"an empty flag disables the mode", []string{"HOWL_DIRECT_ANTHROPIC=", "ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, false},
		{"an unrelated flag value disables the mode", []string{"HOWL_DIRECT_ANTHROPIC=maybe", "ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, false},
		{"a missing flag disables the mode", []string{"ANTHROPIC_BASE_URL=http://127.0.0.1:19085"}, false},
		{"a missing base URL disables the mode", []string{"HOWL_DIRECT_ANTHROPIC=1"}, false},
		{"an empty base URL disables the mode", []string{"HOWL_DIRECT_ANTHROPIC=1", "ANTHROPIC_BASE_URL="}, false},
		{"a whitespace-only base URL disables the mode", []string{"HOWL_DIRECT_ANTHROPIC=1", "ANTHROPIC_BASE_URL=   "}, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := isDirectAnthropicMode(tc.environ); got != tc.want {
				t.Errorf("isDirectAnthropicMode(%v) = %v, want %v", tc.environ, got, tc.want)
			}
		})
	}
}

func TestBuildDirectAnthropicEnv(t *testing.T) {
	t.Run("strips CLAUDECODE and keeps the endpoint and credentials", func(t *testing.T) {
		environ := []string{
			"PATH=C:\\Windows\\system32",
			"ANTHROPIC_BASE_URL=http://127.0.0.1:19085",
			"ANTHROPIC_API_KEY=sk-test",
			"CLAUDE_CONFIG_DIR=C:\\tmp\\cfg",
			"CLAUDECODE=1",
			"MY_APP_VALUE=keep-me",
		}
		got := buildDirectAnthropicEnv(environ)
		for _, kv := range got {
			if i := strings.Index(kv, "="); i > 0 && strings.EqualFold(kv[:i], "CLAUDECODE") {
				t.Errorf("CLAUDECODE must be stripped for a direct-Anthropic run, got %q", kv)
			}
		}
		for _, want := range []string{
			"PATH=C:\\Windows\\system32",
			"ANTHROPIC_BASE_URL=http://127.0.0.1:19085",
			"ANTHROPIC_API_KEY=sk-test",
			"CLAUDE_CONFIG_DIR=C:\\tmp\\cfg",
			"MY_APP_VALUE=keep-me",
		} {
			if !contains(got, want) {
				t.Errorf("expected %q to survive, got %v", want, got)
			}
		}
		if contains(got, "ANTHROPIC_API_KEY=howl-direct-local") {
			t.Errorf("the placeholder must not be injected when ANTHROPIC_API_KEY is set: %v", got)
		}
		// The input slice must never be mutated.
		if !contains(environ, "CLAUDECODE=1") || !contains(environ, "ANTHROPIC_API_KEY=sk-test") {
			t.Errorf("buildDirectAnthropicEnv must not mutate its input: %v", environ)
		}
	})

	t.Run("a non-empty ANTHROPIC_AUTH_TOKEN suppresses the placeholder", func(t *testing.T) {
		environ := []string{
			"ANTHROPIC_BASE_URL=http://127.0.0.1:19085",
			"ANTHROPIC_AUTH_TOKEN=endpoint-token",
			"CLAUDECODE=1",
		}
		got := buildDirectAnthropicEnv(environ)
		if !contains(got, "ANTHROPIC_AUTH_TOKEN=endpoint-token") {
			t.Errorf("expected the auth token to survive: %v", got)
		}
		if contains(got, "ANTHROPIC_API_KEY=howl-direct-local") {
			t.Errorf("expected no placeholder injection, got %v", got)
		}
		if contains(got, "CLAUDECODE=1") {
			t.Errorf("CLAUDECODE must be stripped, got %v", got)
		}
	})

	t.Run("injects the placeholder when no credential is set", func(t *testing.T) {
		environ := []string{
			"ANTHROPIC_BASE_URL=http://127.0.0.1:19085",
			"CLAUDECODE=1",
		}
		got := buildDirectAnthropicEnv(environ)
		if countOf(got, "ANTHROPIC_API_KEY=howl-direct-local") != 1 {
			t.Errorf("expected exactly one placeholder injection, got %v", got)
		}
	})

	t.Run("an empty credential becomes the placeholder without duplicating it", func(t *testing.T) {
		environ := []string{
			"ANTHROPIC_API_KEY=",
			"ANTHROPIC_AUTH_TOKEN=   ",
			"ANTHROPIC_BASE_URL=http://127.0.0.1:19085",
		}
		got := buildDirectAnthropicEnv(environ)
		keys := 0
		for _, kv := range got {
			if i := strings.Index(kv, "="); i > 0 && strings.EqualFold(kv[:i], "ANTHROPIC_API_KEY") {
				keys++
				if kv != "ANTHROPIC_API_KEY=howl-direct-local" {
					t.Errorf("expected the empty key to become the placeholder, got %q", kv)
				}
			}
		}
		if keys != 1 {
			t.Errorf("expected exactly one ANTHROPIC_API_KEY entry, got %d: %v", keys, got)
		}
	})

	t.Run("matches Windows mixed-case keys", func(t *testing.T) {
		environ := []string{
			"ClaudeCode=1",
			"Anthropic_Base_Url=http://127.0.0.1:19085",
			"anthropic_api_key=",
		}
		got := buildDirectAnthropicEnv(environ)
		if !sameStrings(got, []string{
			"Anthropic_Base_Url=http://127.0.0.1:19085",
			"ANTHROPIC_API_KEY=howl-direct-local",
		}) {
			t.Errorf("unexpected env: %v", got)
		}
	})
}

// writeFakeDirectClaudeCLI writes a fake `claude` CLI for direct-Anthropic
// runs: it records the argv and the Anthropic environment variables it
// observed, then emits one stream-json result line. It returns the script
// path and the record path.
func writeFakeDirectClaudeCLI(t *testing.T, dir, resultLine string) (string, string) {
	t.Helper()
	recordPath := filepath.Join(dir, "fake-direct-claude-observed.txt")
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "fake-direct-claude.cmd")
		body := "@echo off\r\n" +
			"echo ARGV:%* >> \"" + recordPath + "\"\r\n" +
			"echo ENVBASE:[%ANTHROPIC_BASE_URL%] >> \"" + recordPath + "\"\r\n" +
			"echo ENVCODE:[%CLAUDECODE%] >> \"" + recordPath + "\"\r\n" +
			"echo ENVKEY:[%ANTHROPIC_API_KEY%] >> \"" + recordPath + "\"\r\n" +
			"echo " + resultLine + "\r\n"
		if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, recordPath
	}
	p := filepath.Join(dir, "fake-direct-claude.sh")
	body := "#!/bin/sh\n" +
		"{\n" +
		"printf 'ARGV:%s\\n' \"$*\"\n" +
		"printf 'ENVBASE:[%s]\\n' \"$ANTHROPIC_BASE_URL\"\n" +
		"printf 'ENVCODE:[%s]\\n' \"$CLAUDECODE\"\n" +
		"printf 'ENVKEY:[%s]\\n' \"$ANTHROPIC_API_KEY\"\n" +
		"} >> \"" + recordPath + "\"\n" +
		"printf '%s\\n' '" + resultLine + "'\n"
	if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, recordPath
}

// writeFakeTwoPhaseClaudeCLI writes a fake `claude` CLI whose first
// invocation emits firstLine and every later invocation emits secondLine,
// recording each invocation's argv. It returns the script path and the
// record path.
func writeFakeTwoPhaseClaudeCLI(t *testing.T, dir, firstLine, secondLine string) (string, string) {
	t.Helper()
	recordPath := filepath.Join(dir, "fake-twophase-claude-argv.txt")
	markerPath := filepath.Join(dir, "fake-twophase-claude-first-done")
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "fake-twophase-claude.cmd")
		body := "@echo off\r\n" +
			"echo ARGV:%* >> \"" + recordPath + "\"\r\n" +
			"if exist \"" + markerPath + "\" goto second\r\n" +
			"echo done>\"" + markerPath + "\"\r\n" +
			"echo " + firstLine + "\r\n" +
			"exit /b 0\r\n" +
			":second\r\n" +
			"echo " + secondLine + "\r\n" +
			"exit /b 0\r\n"
		if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, recordPath
	}
	p := filepath.Join(dir, "fake-twophase-claude.sh")
	body := "#!/bin/sh\n" +
		"printf 'ARGV:%s\\n' \"$*\" >> \"" + recordPath + "\"\n" +
		"if [ ! -f \"" + markerPath + "\" ]; then\n" +
		"  : > \"" + markerPath + "\"\n" +
		"  printf '%s\\n' '" + firstLine + "'\n" +
		"else\n" +
		"  printf '%s\\n' '" + secondLine + "'\n" +
		"fi\n"
	if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, recordPath
}

// writeDirectRecordingCCR writes a fake CCR wrapper that records its own invocation
// and then emits one successful stream-json result line, so a test can prove
// the CCR path ran. It returns the wrapper path and the marker path.
func writeDirectRecordingCCR(t *testing.T, dir string) (string, string) {
	t.Helper()
	marker := filepath.Join(dir, "recording-ccr-was-called.txt")
	line := `{"type":"result","subtype":"success","session_id":"sess-ccr-fallback","result":"ok","num_turns":1,"duration_ms":10,"usage":{"input_tokens":1,"output_tokens":1}}`
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "recording-ccr.cmd")
		body := "@echo off\r\necho CCR was called >> \"" + marker + "\"\r\necho " + line + "\r\n"
		if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, marker
	}
	p := filepath.Join(dir, "recording-ccr.sh")
	body := "#!/bin/sh\necho CCR was called >> \"" + marker + "\"\nprintf '%s\\n' '" + line + "'\n"
	if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, marker
}

// writePoisonClaude writes a fake `claude` CLI that records its own invocation
// and exits non-zero, so a test can prove a CCR-mode run never touches claude.
// It returns the script path and the marker path.
func writePoisonClaude(t *testing.T, dir string) (string, string) {
	t.Helper()
	marker := filepath.Join(dir, "poison-claude-was-called.txt")
	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "poison-claude.cmd")
		body := "@echo off\r\necho claude was called >> \"" + marker + "\"\r\nexit /b 1\r\n"
		if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, marker
	}
	p := filepath.Join(dir, "poison-claude.sh")
	body := "#!/bin/sh\necho claude was called >> \"" + marker + "\"\nexit 1\n"
	if err := os.WriteFile(p, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, marker
}

func TestRunDirectAnthropicMode(t *testing.T) {
	t.Run("direct_anthropic_runs_claude_against_the_endpoint_and_never_touches_CCR", func(t *testing.T) {
		// Simulate dispatching from inside a CCR / Claude Code session: the
		// nested-session marker must not reach claude, and the empty
		// credentials must become the placeholder key.
		t.Setenv("HOWL_DIRECT_ANTHROPIC", "1")
		t.Setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:19085")
		t.Setenv("CLAUDECODE", "1")
		t.Setenv("ANTHROPIC_API_KEY", "")
		t.Setenv("ANTHROPIC_AUTH_TOKEN", "")

		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		fakeClaude, recordPath := writeFakeDirectClaudeCLI(t, tmp, `{"type":"result","subtype":"success","session_id":"sess-direct-test","result":"ok","num_turns":1,"duration_ms":10,"usage":{"input_tokens":1,"output_tokens":1}}`)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:          "local-basalt",
			Task:           "Summarize the diff",
			Cwd:            tmp,
			RunID:          "run-direct-anthropic",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			ClaudeBinary:   fakeClaude,
			CCRBinary:      poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if res.ExitCode != 0 {
			t.Fatalf("expected exit code 0, got %d", res.ExitCode)
		}
		if res.OutputText != "ok" {
			t.Errorf("OutputText = %q, want %q", res.OutputText, "ok")
		}

		raw, err := os.ReadFile(recordPath)
		if err != nil {
			t.Fatalf("the fake claude CLI never recorded its observation: %v", err)
		}
		observed := string(raw)
		var argv []string
		envObserved := map[string]string{}
		for _, line := range strings.Split(observed, "\n") {
			trimmed := strings.TrimSpace(line)
			if rest, ok := strings.CutPrefix(trimmed, "ARGV:"); ok {
				argv = strings.Fields(rest)
			}
			for _, key := range []string{"ENVBASE", "ENVCODE", "ENVKEY"} {
				if rest, ok := strings.CutPrefix(trimmed, key+":"); ok {
					envObserved[key] = strings.TrimSpace(rest)
				}
			}
		}
		if len(argv) == 0 {
			t.Fatalf("the fake claude CLI recorded no ARGV line: %s", observed)
		}
		// The resolved route reaches claude as its --model value, alongside
		// the headless flags and the default allowed-tool list.
		if !argValueEquals(argv, "--model", "basalt/qwen4-35b-a3b") {
			t.Errorf("expected --model basalt/qwen4-35b-a3b to reach the claude CLI: %v", argv)
		}
		if !contains(argv, "-p") || !contains(argv, "--verbose") || !argValueEquals(argv, "--output-format", "stream-json") {
			t.Errorf("expected the headless stream flags: %v", argv)
		}
		if i := firstIndex(argv, "--allowedTools"); i < 0 || i+1 >= len(argv) || !strings.Contains(argv[i+1], "Read") {
			t.Errorf("expected --allowedTools with the default tool list: %v", argv)
		}

		if envObserved["ENVBASE"] != "[http://127.0.0.1:19085]" {
			t.Errorf("ANTHROPIC_BASE_URL must be forwarded to claude, got %q", envObserved["ENVBASE"])
		}
		if envObserved["ENVCODE"] != "[]" {
			t.Errorf("CLAUDECODE must be stripped, got %q", envObserved["ENVCODE"])
		}
		if envObserved["ENVKEY"] != "[howl-direct-local]" {
			t.Errorf("expected the placeholder ANTHROPIC_API_KEY, got %q", envObserved["ENVKEY"])
		}

		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("the CCR wrapper was invoked in direct-Anthropic mode")
		}

		loaded := readMeta(t, res.MetaPath)
		if loaded.Transport != "direct_anthropic" {
			t.Errorf("transport = %q, want %q", loaded.Transport, "direct_anthropic")
		}
		if loaded.Status != "done" {
			t.Errorf("status = %q, want %q", loaded.Status, "done")
		}
		if got := usageInt(loaded.Usage, "input_tokens"); got != 1 {
			t.Errorf("usage input_tokens = %d, want 1", got)
		}
		if got := usageInt(loaded.Usage, "output_tokens"); got != 1 {
			t.Errorf("usage output_tokens = %d, want 1", got)
		}
	})

	t.Run("STATUS: BLOCKED in the final report stamps meta.status blocked", func(t *testing.T) {
		t.Setenv("HOWL_DIRECT_ANTHROPIC", "1")
		t.Setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:19085")

		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		blockedLine := `{"type":"result","subtype":"success","session_id":"sess-direct-blocked","result":"STATUS: BLOCKED\n1. Done so far: x\n2. Blocker: y","num_turns":3,"duration_ms":100,"usage":{"input_tokens":5,"output_tokens":5}}`
		fakeClaude, _ := writeFakeDirectClaudeCLI(t, tmp, blockedLine)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:          "local-basalt",
			Task:           "Investigate the failure",
			Cwd:            tmp,
			RunID:          "run-direct-blocked",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			ClaudeBinary:   fakeClaude,
			CCRBinary:      poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if res.ExitCode != 0 {
			t.Fatalf("expected exit code 0, got %d", res.ExitCode)
		}
		if !strings.Contains(res.OutputText, "STATUS: BLOCKED") {
			t.Errorf("OutputText = %q, want it to carry the blocked report", res.OutputText)
		}

		loaded := readMeta(t, res.MetaPath)
		if loaded.Status != "blocked" {
			t.Errorf("status = %q, want %q", loaded.Status, "blocked")
		}
		if loaded.BlockerSummary == "" {
			t.Errorf("expected a blocker summary lifted from the report, got %q", loaded.BlockerSummary)
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("the CCR wrapper was invoked in direct-Anthropic mode")
		}
	})

	// The subtest name avoids spaces so the fake .cmd path needs no cmd.exe
	// quoting: the wrap-up's empty --tools argument must tokenize normally.
	t.Run("max_turns_wrap_up_keeps_session_persistence", func(t *testing.T) {
		t.Setenv("HOWL_DIRECT_ANTHROPIC", "1")
		t.Setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:19085")
		t.Setenv("WOLFEPACK_BENCHMARK_MODE", "1")
		t.Setenv("HOWL_ALLOW_SESSION_PERSISTENCE", "1")

		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		maxTurnsLine := `{"type":"result","subtype":"error_max_turns","session_id":"sess-direct-maxturns","result":"","num_turns":30,"duration_ms":600000,"usage":{"input_tokens":1000,"output_tokens":100}}`
		wrapUpLine := `{"type":"result","subtype":"success","session_id":"sess-direct-maxturns","result":"Wrap-up summary: the report is done.","num_turns":1,"duration_ms":5000,"usage":{"input_tokens":50,"output_tokens":20}}`
		fakeClaude, recordPath := writeFakeTwoPhaseClaudeCLI(t, tmp, maxTurnsLine, wrapUpLine)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:            "local-basalt",
			Task:             "Long task",
			Cwd:              tmp,
			RunID:            "run-direct-maxturns",
			Role:             "pup",
			PermissionMode:   "acceptEdits",
			MaxTurns:         2,
			MaxTurnsExplicit: true,
			RunsDir:          runsDir,
			WolfedenCfg:      cfgPath,
			ClaudeBinary:     fakeClaude,
			CCRBinary:        poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if res.ExitCode != 0 {
			t.Fatalf("expected exit code 0, got %d", res.ExitCode)
		}

		raw, err := os.ReadFile(recordPath)
		if err != nil {
			t.Fatalf("the fake claude CLI never recorded its argv: %v", err)
		}
		var argvs [][]string
		for _, line := range strings.Split(string(raw), "\n") {
			if rest, ok := strings.CutPrefix(strings.TrimSpace(line), "ARGV:"); ok {
				argvs = append(argvs, strings.Fields(rest))
			}
		}
		if len(argvs) != 2 {
			t.Fatalf("expected two invocations (main + wrap-up), got %d: %s", len(argvs), raw)
		}
		// HOWL_ALLOW_SESSION_PERSISTENCE=1 keeps session persistence on in
		// benchmark mode, so the wrap-up can --resume the session.
		if contains(argvs[0], "--no-session-persistence") {
			t.Errorf("HOWL_ALLOW_SESSION_PERSISTENCE=1 must keep session persistence in benchmark mode: %v", argvs[0])
		}
		if !argValueEquals(argvs[0], "--max-turns", "2") {
			t.Errorf("expected the explicit --max-turns 2 on the main invocation: %v", argvs[0])
		}
		if !argValueEquals(argvs[1], "--resume", "sess-direct-maxturns") {
			t.Errorf("expected the wrap-up to resume the session: %v", argvs[1])
		}
		if !contains(argvs[1], "--tools") {
			t.Errorf("expected the wrap-up to disable tools: %v", argvs[1])
		}
		if !argValueEquals(argvs[1], "--max-turns", "1") {
			t.Errorf("expected the wrap-up to spend exactly one turn: %v", argvs[1])
		}

		loaded := readMeta(t, res.MetaPath)
		if loaded.Status != "partial" {
			t.Errorf("status = %q, want %q", loaded.Status, "partial")
		}
		if !loaded.HitMaxTurns {
			t.Errorf("hit_max_turns must be true after a MaxTurns wrap-up")
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("the CCR wrapper was invoked in direct-Anthropic mode")
		}
	})

	t.Run("falls back to CCR when the base URL is missing", func(t *testing.T) {
		t.Setenv("HOWL_DIRECT_ANTHROPIC", "1")
		t.Setenv("ANTHROPIC_BASE_URL", "")

		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		fakeCCR, ccrMarker := writeDirectRecordingCCR(t, tmp)
		poisonClaude, claudeMarker := writePoisonClaude(t, tmp)

		res, err := Run(Options{
			Model:          "local-basalt",
			Task:           "Smoke task",
			Cwd:            tmp,
			RunID:          "run-ccr-fallback",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			ClaudeBinary:   poisonClaude,
			CCRBinary:      fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if res.ExitCode != 0 {
			t.Fatalf("expected exit code 0, got %d", res.ExitCode)
		}
		if res.OutputText != "ok" {
			t.Errorf("OutputText = %q, want %q", res.OutputText, "ok")
		}
		if _, err := os.Stat(ccrMarker); err != nil {
			t.Errorf("expected the CCR wrapper to run without a base URL: %v", err)
		}
		if _, err := os.Stat(claudeMarker); err == nil {
			t.Error("the claude CLI must not run in CCR mode")
		}
	})

	t.Run("a native Claude model keeps the native path in direct mode", func(t *testing.T) {
		t.Setenv("HOWL_DIRECT_ANTHROPIC", "1")
		t.Setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:19085")
		t.Setenv("CLAUDECODE", "1")
		t.Setenv("ANTHROPIC_AUTH_TOKEN", "ccr-dummy")
		t.Setenv("ANTHROPIC_API_KEY", "")

		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		fakeClaude, recordPath := writeFakeClaudeCLI(t, tmp)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:          "claude-opus",
			Task:           "Review diff",
			Cwd:            tmp,
			RunID:          "run-direct-native-wins",
			Role:           "reviewer",
			PermissionMode: "plan",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			ClaudeBinary:   fakeClaude,
			CCRBinary:      poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}

		raw, err := os.ReadFile(recordPath)
		if err != nil {
			t.Fatalf("the fake claude CLI never recorded its observation: %v", err)
		}
		observed := string(raw)
		var argv []string
		for _, line := range strings.Split(observed, "\n") {
			if rest, ok := strings.CutPrefix(strings.TrimSpace(line), "ARGV:"); ok {
				argv = strings.Fields(rest)
			}
		}
		if len(argv) == 0 {
			t.Fatalf("the fake claude CLI recorded no ARGV line: %s", observed)
		}
		if !argValueEquals(argv, "--model", "opus") {
			t.Errorf("expected --model opus on the native path: %v", argv)
		}
		// The native env builder strips the direct endpoint and the
		// nested-session marker exactly as it strips CCR's proxy vars.
		for _, key := range []string{"ENVBASE", "ENVCODE", "ENVTOKEN"} {
			found := false
			for _, line := range strings.Split(observed, "\n") {
				if rest, ok := strings.CutPrefix(strings.TrimSpace(line), key+":"); ok {
					found = true
					if strings.TrimSpace(rest) != "[]" {
						t.Errorf("%s must reach the native CLI empty, got %q", key, strings.TrimSpace(rest))
					}
				}
			}
			if !found {
				t.Errorf("the fake claude CLI never recorded %s: %s", key, observed)
			}
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("the CCR wrapper was invoked for a native Claude model")
		}

		loaded := readMeta(t, res.MetaPath)
		if loaded.Transport != "claude_cli" {
			t.Errorf("transport = %q, want %q (a native Claude alias wins over direct mode)", loaded.Transport, "claude_cli")
		}
	})

	t.Run("missing claude CLI fails cleanly with exit code 2", func(t *testing.T) {
		t.Setenv("HOWL_DIRECT_ANTHROPIC", "1")
		t.Setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:19085")
		// Make the claude binary unfindable: empty PATH, and a home with no
		// ~/.local/bin install.
		t.Setenv("PATH", "")
		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		missingHome := filepath.Join(tmp, "no-home")
		t.Setenv("HOME", missingHome)
		t.Setenv("USERPROFILE", missingHome)

		res, err := Run(Options{
			Model:          "local-basalt",
			Task:           "Smoke task",
			Cwd:            tmp,
			RunID:          "run-direct-missing-claude",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			// No ClaudeBinary: ResolvePaths must find nothing. The nonexistent
			// CCR path keeps the test hermetic if the branch were ever wrong.
			CCRBinary: filepath.Join(tmp, "no-such-ccr.cmd"),
		})
		if err == nil {
			t.Fatal("expected Run to fail when the claude CLI is missing in direct-Anthropic mode")
		}
		if res.ExitCode != 2 {
			t.Errorf("expected exit code 2, got %d", res.ExitCode)
		}
		events, err := os.ReadFile(res.EventsPath)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(events), "claude CLI not found on PATH or in ~/.local/bin (required when HOWL_DIRECT_ANTHROPIC=1)") {
			t.Errorf("events must record the direct-mode claude-not-found error: %s", events)
		}
		if strings.Contains(string(events), "CCR wrapper not found") {
			t.Errorf("the CCR branch must not run in direct-Anthropic mode: %s", events)
		}
	})
}

// --- Gemini 4 Helium native `agy` CLI & quota-aware spillover (wp-dcu.1) -----

// writeFakeAgy writes a fake `agy` CLI wrapper that records its full argv,
// emits realistic `agy --output-format stream-json` events (init, step_update
// tool + agent_response, result), and exits 0 (or exits 1 with an error event
// when failBeforeTurn is true). The prompt reaches `agy` on stdin (via
// `--input-format text`), never on argv, so the recorded argv stays flag-only.
func writeFakeAgy(t *testing.T, dir string, failBeforeTurn bool) (string, string) {
	t.Helper()
	recordPath := filepath.Join(dir, "fake-agy-observed.txt")
	initLine := `{"event":"init","conversation_id":"11111111-2222-3333-4444-555555555555","init":{"model":"gemini-helium-high"}}`
	toolStart := `{"event":"step_update","conversation_id":"11111111-2222-3333-4444-555555555555","step_update":{"step_index":1,"step_type":"tool","state":"ACTIVE","tool_name":"Read","tool_info":{"name":"Read","parameters":{"path":"README.md"}}}}`
	toolDone := `{"event":"step_update","conversation_id":"11111111-2222-3333-4444-555555555555","step_update":{"step_index":1,"step_type":"tool","state":"DONE","tool_name":"Read","tool_info":{"name":"Read","output":"ok"}}}`
	textDelta := `{"event":"step_update","conversation_id":"11111111-2222-3333-4444-555555555555","step_update":{"step_index":2,"step_type":"agent_response","state":"ACTIVE","text_delta":"helium ok"}}`
	textDone := `{"event":"step_update","conversation_id":"11111111-2222-3333-4444-555555555555","step_update":{"step_index":2,"step_type":"agent_response","state":"DONE","usage":{"input_tokens":120,"cache_read_tokens":30,"output_tokens":45,"thinking_tokens":15}}}`
	resLine := `{"event":"result","conversation_id":"11111111-2222-3333-4444-555555555555","result":{"conversation_id":"11111111-2222-3333-4444-555555555555","status":"SUCCESS","response":"helium ok","num_turns":2,"duration_seconds":1.4,"usage":{"input_tokens":120,"cache_read_tokens":30,"output_tokens":45,"thinking_tokens":15}}}`
	errLine := `{"event":"error","error":"Antigravity quota exceeded (401)"}`

	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "fake-agy.cmd")
		var b strings.Builder
		b.WriteString("@echo off\r\n")
		b.WriteString("echo ARGV:%* >> \"" + recordPath + "\"\r\n")
		if failBeforeTurn {
			b.WriteString("echo " + errLine + "\r\n")
			b.WriteString("exit /b 1\r\n")
		} else {
			b.WriteString("echo " + initLine + "\r\n")
			b.WriteString("echo " + toolStart + "\r\n")
			b.WriteString("echo " + toolDone + "\r\n")
			b.WriteString("echo " + textDelta + "\r\n")
			b.WriteString("echo " + textDone + "\r\n")
			b.WriteString("echo " + resLine + "\r\n")
		}
		if err := os.WriteFile(p, []byte(b.String()), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, recordPath
	}
	p := filepath.Join(dir, "fake-agy.sh")
	var b strings.Builder
	b.WriteString("#!/bin/sh\n")
	b.WriteString("printf 'ARGV:%s\\n' \"$*\" >> \"" + recordPath + "\"\n")
	if failBeforeTurn {
		b.WriteString("printf '%s\\n' '" + errLine + "'\n")
		b.WriteString("exit 1\n")
	} else {
		for _, l := range []string{initLine, toolStart, toolDone, textDelta, textDone, resLine} {
			b.WriteString("printf '%s\\n' '" + l + "'\n")
		}
	}
	if err := os.WriteFile(p, []byte(b.String()), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, recordPath
}

// writeFakeAgyCapturingStdin writes a fake `agy` CLI that records its full argv
// AND the prompt it reads from stdin, then emits a minimal successful
// stream-json result. It proves a large prompt reaches `agy` through stdin
// (via `--input-format text`) instead of overflowing argv. Returns the wrapper
// path, the argv record path and the stdin record path.
func writeFakeAgyCapturingStdin(t *testing.T, dir string) (string, string, string) {
	t.Helper()
	argvPath := filepath.Join(dir, "fake-agy-stdin-argv.txt")
	stdinPath := filepath.Join(dir, "fake-agy-stdin-body.txt")
	initLine := `{"event":"init","conversation_id":"11111111-2222-3333-4444-555555555555","init":{"model":"gemini-helium-high"}}`
	resLine := `{"event":"result","conversation_id":"11111111-2222-3333-4444-555555555555","result":{"conversation_id":"11111111-2222-3333-4444-555555555555","status":"SUCCESS","response":"helium ok","num_turns":1,"duration_seconds":1.0,"usage":{"input_tokens":10,"cache_read_tokens":0,"output_tokens":5,"thinking_tokens":0}}}`

	if runtime.GOOS == "windows" {
		p := filepath.Join(dir, "fake-agy-stdin.cmd")
		var b strings.Builder
		b.WriteString("@echo off\r\n")
		b.WriteString("echo ARGV:%* >> \"" + argvPath + "\"\r\n")
		// Read the whole stdin pipe into a file so a >32 KB prompt is captured
		// verbatim; .NET WriteAllText writes UTF-8 without a BOM.
		b.WriteString("powershell -NoProfile -Command \"[IO.File]::WriteAllText('" + stdinPath + "', [Console]::In.ReadToEnd())\"\r\n")
		b.WriteString("echo " + initLine + "\r\n")
		b.WriteString("echo " + resLine + "\r\n")
		if err := os.WriteFile(p, []byte(b.String()), 0o755); err != nil {
			t.Fatal(err)
		}
		return p, argvPath, stdinPath
	}
	p := filepath.Join(dir, "fake-agy-stdin.sh")
	var b strings.Builder
	b.WriteString("#!/bin/sh\n")
	b.WriteString("printf 'ARGV:%s\\n' \"$*\" >> \"" + argvPath + "\"\n")
	b.WriteString("cat > \"" + stdinPath + "\"\n")
	b.WriteString("printf '%s\\n' '" + initLine + "'\n")
	b.WriteString("printf '%s\\n' '" + resLine + "'\n")
	if err := os.WriteFile(p, []byte(b.String()), 0o755); err != nil {
		t.Fatal(err)
	}
	return p, argvPath, stdinPath
}

func TestHeliumModelResolutionAndReviewerDefaults(t *testing.T) {
	for _, alias := range []string{"helium", "gemini-helium", "antigravity-helium", "gemini-helium-low", "gemini-helium-medium", "gemini-helium-high", "gemini-helium-xhigh"} {
		if !IsValidModel(alias) {
			t.Errorf("IsValidModel(%q) = false, want true", alias)
		}
		if !IsNativeAgyModel(alias) {
			t.Errorf("IsNativeAgyModel(%q) = false, want true", alias)
		}
		if got := ModelPlatform(alias); got != "antigravity" {
			t.Errorf("ModelPlatform(%q) = %q, want antigravity", alias, got)
		}
	}

	cases := []struct {
		model, effort, want string
	}{
		{"helium", "", "gemini-helium-high"},
		{"helium", "low", "gemini-helium-low"},
		{"gemini-helium", "medium", "gemini-helium-medium"},
		{"antigravity-helium", "high", "gemini-helium-high"},
		{"antigravity-helium", "xhigh", "gemini-helium-xhigh"},
		{"helium", "max", "gemini-helium-xhigh"},
		{"gemini-helium-low", "high", "gemini-helium-low"},
	}
	for _, tc := range cases {
		if got := ResolveAgyCLIModel(tc.model, tc.effort); got != tc.want {
			t.Errorf("ResolveAgyCLIModel(%q, %q) = %q, want %q", tc.model, tc.effort, got, tc.want)
		}
	}

	eff, warns := ResolveReviewerDefaults("helium", "reviewer", "", false)
	if eff != "medium" || len(warns) != 0 {
		t.Errorf("ResolveReviewerDefaults(helium, reviewer, '') = (%q, %v), want (medium, nil)", eff, warns)
	}
}

func TestRunHeliumNativeAgyCLIAndStreamJSON(t *testing.T) {
	t.Run("pup invokes native agy directly with zero CCR dependency and parses stream-json", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeAgy, agyRecord := writeFakeAgy(t, tmp, false)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:          "helium",
			Effort:         "xhigh",
			Task:           "implement helium feature",
			Cwd:            tmp,
			RunID:          "run-helium-pup",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			AgyBinary:      fakeAgy,
			CCRBinary:      poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if res.ExitCode != 0 || res.OutputText != "helium ok" {
			t.Fatalf("exit=%d output=%q, want 0 / helium ok", res.ExitCode, res.OutputText)
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("CCR wrapper must NEVER be invoked for native helium runs")
		}

		rawArgs, err := os.ReadFile(agyRecord)
		if err != nil {
			t.Fatalf("fake agy was not invoked: %v", err)
		}
		argStr := string(rawArgs)
		for _, want := range []string{"--model gemini-helium-xhigh", "--mode accept-edits", "--output-format stream-json", "--input-format text", "--dangerously-skip-permissions"} {
			if !strings.Contains(argStr, want) {
				t.Errorf("agy argv missing %q: %s", want, argStr)
			}
		}
		// The prompt is delivered on stdin, never as `-p` on argv (wp-4y0.35).
		for _, tok := range strings.Fields(argStr) {
			if tok == "-p" {
				t.Errorf("agy argv must not carry `-p` (prompt goes on stdin): %s", argStr)
			}
		}

		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "helium" || loaded.Transport != "agy_cli" {
			t.Errorf("model=%q transport=%q, want helium / agy_cli", loaded.Model, loaded.Transport)
		}
		if loaded.BillingSource != "plan" || loaded.BillingLabel != "Antigravity Plan" {
			t.Errorf("billing = (%q, %q), want (plan, Antigravity Plan)", loaded.BillingSource, loaded.BillingLabel)
		}
		if loaded.Status != "done" || loaded.ExitCode == nil || *loaded.ExitCode != 0 {
			t.Errorf("status=%q exit=%v, want done / 0", loaded.Status, loaded.ExitCode)
		}
		if loaded.SessionID == nil || *loaded.SessionID != "11111111-2222-3333-4444-555555555555" {
			t.Errorf("session_id = %v, want conversation uuid", loaded.SessionID)
		}
		if usageInt(loaded.Usage, usageTokens) != 120 || usageInt(loaded.Usage, usageOutput) != 45 || usageInt(loaded.Usage, usageCacheRead) != 30 {
			t.Errorf("usage tokens mismatch: %#v", loaded.Usage)
		}
	})

	t.Run("reviewer in plan mode defaults to gemini-helium-medium without dangerously-skip-permissions", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeAgy, agyRecord := writeFakeAgy(t, tmp, false)

		res, err := Run(Options{
			Model:          "antigravity-helium",
			Task:           "review diff",
			Cwd:            tmp,
			RunID:          "run-helium-reviewer",
			Role:           "reviewer",
			PermissionMode: "plan",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			AgyBinary:      fakeAgy,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		rawArgs, err := os.ReadFile(agyRecord)
		if err != nil {
			t.Fatalf("fake agy was not invoked: %v", err)
		}
		argStr := string(rawArgs)
		if !strings.Contains(argStr, "--model gemini-helium-medium") {
			t.Errorf("reviewer must default to gemini-helium-medium: %s", argStr)
		}
		if !strings.Contains(argStr, "--mode plan") {
			t.Errorf("reviewer must pass --mode plan: %s", argStr)
		}
		if strings.Contains(argStr, "--dangerously-skip-permissions") {
			t.Errorf("plan mode must NOT pass --dangerously-skip-permissions: %s", argStr)
		}
		if res.ExitCode != 0 {
			t.Errorf("exit=%d, want 0", res.ExitCode)
		}
	})
}

// TestRunHeliumNativeAgyDeliversLargePromptViaStdin is the wp-4y0.35 regression
// guard: a prompt far beyond Windows CreateProcess's 32,767-char argv limit must
// reach `agy` through stdin (`--input-format text`) with a tiny argv, never as
// `-p <prompt>` on the command line (WinError 206).
func TestRunHeliumNativeAgyDeliversLargePromptViaStdin(t *testing.T) {
	tmp, runsDir, cfgPath := newBasaltRunEnv(t)
	fakeAgy, argvPath, stdinPath := writeFakeAgyCapturingStdin(t, tmp)

	// Distinctive markers at both ends so a complete stdin read is provable.
	headMarker := "LARGE-PROMPT-HEAD-7c4f9a"
	tailMarker := "LARGE-PROMPT-TAIL-2b8e1d"
	task := headMarker + "\n" + strings.Repeat("filler line for the argv-limit regression test\n", 1200) + tailMarker
	if len(task) <= 40000 {
		t.Fatalf("test prompt must exceed 40,000 bytes, got %d", len(task))
	}

	res, err := Run(Options{
		Model:          "helium",
		Effort:         "high",
		Task:           task,
		Cwd:            tmp,
		RunID:          "run-helium-large-prompt-stdin",
		Role:           "pup",
		PermissionMode: "acceptEdits",
		RunsDir:        runsDir,
		ClaudeHome:     filepath.Dir(cfgPath),
		WolfedenCfg:    cfgPath,
		AgyBinary:      fakeAgy,
	})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}
	if res.ExitCode != 0 || res.OutputText != "helium ok" {
		t.Fatalf("exit=%d output=%q, want 0 / helium ok", res.ExitCode, res.OutputText)
	}

	rawArgv, err := os.ReadFile(argvPath)
	if err != nil {
		t.Fatalf("fake agy argv was not recorded: %v", err)
	}
	argv := string(rawArgv)
	if strings.Contains(argv, headMarker) || strings.Contains(argv, tailMarker) {
		t.Errorf("large prompt leaked onto argv (WinError 206 regression): %s", argv)
	}
	if len(argv) >= 512 {
		t.Errorf("agy argv must stay tiny, got %d bytes: %s", len(argv), argv)
	}
	if !strings.Contains(argv, "--input-format") || !strings.Contains(argv, "text") {
		t.Errorf("agy argv must carry `--input-format text`: %s", argv)
	}

	rawStdin, err := os.ReadFile(stdinPath)
	if err != nil {
		t.Fatalf("fake agy stdin was not recorded: %v", err)
	}
	stdin := string(rawStdin)
	if !strings.Contains(stdin, headMarker) || !strings.Contains(stdin, tailMarker) {
		t.Errorf("large prompt was not delivered in full via stdin (head/tail marker missing)")
	}
	if len(stdin) <= 40000 {
		t.Errorf("stdin prompt must be delivered whole, got %d bytes", len(stdin))
	}
}

func TestNeonModelResolutionAndNativeAgyRouting(t *testing.T) {
	validAliases := []string{
		"antigravity-pro",
		"gemini-4-neon",
		"gemini-4-neon-low",
		"gemini-4-neon-medium",
		"gemini-4-neon-high",
		"gemini-4-neon-xhigh",
	}
	for _, alias := range validAliases {
		if !IsValidModel(alias) {
			t.Errorf("IsValidModel(%q) = false, want true", alias)
		}
		if !IsNeonModel(alias) {
			t.Errorf("IsNeonModel(%q) = false, want true", alias)
		}
		if !IsNativeAgyModel(alias) {
			t.Errorf("IsNativeAgyModel(%q) = false, want true", alias)
		}
		if got := ModelPlatform(alias); got != "antigravity" {
			t.Errorf("ModelPlatform(%q) = %q, want antigravity", alias, got)
		}
		if got := ModelTransport(alias, false); got != "agy_cli" {
			t.Errorf("ModelTransport(%q, false) = %q, want agy_cli", alias, got)
		}
		if got := ModelTransport(alias, true); got != "agy_cli" {
			t.Errorf("ModelTransport(%q, true) = %q, want agy_cli", alias, got)
		}
		if resolved := ResolveModel(alias); strings.HasPrefix(strings.ToLower(resolved), "openrouter/") {
			t.Errorf("ResolveModel(%q) = %q must never resolve to OpenRouter", alias, resolved)
		}
	}

	// Explicit OpenRouter route and malformed neon suffixes must not be treated as native agy.
	for _, nonNative := range []string{"OpenRouter/google/gemini-4-neon", "gemini-4-neon-bogus", "gemini-4-neon-max", "gemini-4-neon-"} {
		if IsNeonModel(nonNative) {
			t.Errorf("IsNeonModel(%q) = true, want false", nonNative)
		}
		if IsNativeAgyModel(nonNative) {
			t.Errorf("IsNativeAgyModel(%q) = true, want false", nonNative)
		}
	}
	for _, invalid := range []string{"gemini-4-neon-bogus", "gemini-4-neon-max", "gemini-4-neon-"} {
		if IsValidModel(invalid) {
			t.Errorf("IsValidModel(%q) = true, want false", invalid)
		}
	}

	cases := []struct {
		model, effort, want string
	}{
		{"antigravity-pro", "", "gemini-4-neon-high"},
		{"antigravity-pro", "low", "gemini-4-neon-low"},
		{"antigravity-pro", "medium", "gemini-4-neon-medium"},
		{"antigravity-pro", "high", "gemini-4-neon-high"},
		{"antigravity-pro", "xhigh", "gemini-4-neon-xhigh"},
		{"antigravity-pro", "max", "gemini-4-neon-xhigh"},
		{"gemini-4-neon", "", "gemini-4-neon-high"},
		{"gemini-4-neon", "low", "gemini-4-neon-low"},
		{"gemini-4-neon", "medium", "gemini-4-neon-medium"},
		{"gemini-4-neon", "xhigh", "gemini-4-neon-xhigh"},
		{"gemini-4-neon", "max", "gemini-4-neon-xhigh"},
		{"gemini-4-neon-low", "high", "gemini-4-neon-low"},
		{"gemini-4-neon-medium", "xhigh", "gemini-4-neon-medium"},
		{"gemini-4-neon-xhigh", "low", "gemini-4-neon-xhigh"},
		{"GEMINI-4-NEON-XHIGH", "", "gemini-4-neon-xhigh"},
	}
	for _, tc := range cases {
		if got := ResolveAgyCLIModel(tc.model, tc.effort); got != tc.want {
			t.Errorf("ResolveAgyCLIModel(%q, %q) = %q, want %q", tc.model, tc.effort, got, tc.want)
		}
	}

	eff, warns := ResolveReviewerDefaults("antigravity-pro", "reviewer", "", false)
	if eff != "medium" || len(warns) != 0 {
		t.Errorf("ResolveReviewerDefaults(antigravity-pro, reviewer, '') = (%q, %v), want (medium, nil)", eff, warns)
	}

	// Quota-aware spillover gate must skip antigravity-pro when agy CLI is unavailable.
	selected, skipped, reason, _ := SelectQuotaAwareSpilloverChain(
		[]string{"antigravity-pro", "qwen4"},
		config.Paths{AgyCmd: ""},
		config.LocalBasaltCapConfig{AntigravitySpilloverMaxPct: 95},
		config.LowSpendConfig{},
	)
	if reason != SpilloverSkipReasonAgyUnavailable || len(skipped) != 1 || skipped[0] != "antigravity-pro" || len(selected) != 1 || selected[0] != "qwen4" {
		t.Errorf("SelectQuotaAwareSpilloverChain(no agy) = (selected=%v, skipped=%v, reason=%q), want ([qwen4], [antigravity-pro], %q)",
			selected, skipped, reason, SpilloverSkipReasonAgyUnavailable)
	}
}

func TestRunAntigravityProNativeAgyCLIZeroOpenRouterBilling(t *testing.T) {
	t.Run("antigravity-pro executes via native agy CLI with zero CCR/OpenRouter billing", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeAgy, agyRecord := writeFakeAgy(t, tmp, false)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:          "antigravity-pro",
			Effort:         "xhigh",
			Task:           "run native neon task",
			Cwd:            tmp,
			RunID:          "run-neon-pro-xhigh",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			AgyBinary:      fakeAgy,
			CCRBinary:      poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if res.ExitCode != 0 {
			t.Fatalf("exit=%d output=%q, want 0", res.ExitCode, res.OutputText)
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("CCR/OpenRouter wrapper must NEVER be invoked for antigravity-pro")
		}

		rawArgs, err := os.ReadFile(agyRecord)
		if err != nil {
			t.Fatalf("fake agy was not invoked: %v", err)
		}
		argStr := string(rawArgs)
		for _, want := range []string{"--model gemini-4-neon-xhigh", "--mode accept-edits", "--output-format stream-json", "--dangerously-skip-permissions"} {
			if !strings.Contains(argStr, want) {
				t.Errorf("agy argv missing %q: %s", want, argStr)
			}
		}

		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "antigravity-pro" || loaded.Transport != "agy_cli" {
			t.Errorf("model=%q transport=%q, want antigravity-pro / agy_cli", loaded.Model, loaded.Transport)
		}
		if loaded.BillingSource != "plan" || loaded.BillingLabel != "Antigravity Plan" {
			t.Errorf("billing = (%q, %q), want (plan, Antigravity Plan)", loaded.BillingSource, loaded.BillingLabel)
		}
		if cost, ok := loaded.Usage["total_cost_usd"].(float64); ok && cost != 0 {
			t.Errorf("expected zero OpenRouter billing for antigravity-pro, got total_cost_usd=%v", cost)
		}
	})

	t.Run("explicit gemini-4-neon-low slug preserves tier and runs plan-mode reviewer via native agy", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeAgy, agyRecord := writeFakeAgy(t, tmp, false)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:          "gemini-4-neon-low",
			Effort:         "high",
			Task:           "review diff with neon low",
			Cwd:            tmp,
			RunID:          "run-neon-low-reviewer",
			Role:           "reviewer",
			PermissionMode: "plan",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			AgyBinary:      fakeAgy,
			CCRBinary:      poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("CCR/OpenRouter wrapper must NEVER be invoked for gemini-4-neon-low")
		}
		rawArgs, err := os.ReadFile(agyRecord)
		if err != nil {
			t.Fatalf("fake agy was not invoked: %v", err)
		}
		argStr := string(rawArgs)
		if !strings.Contains(argStr, "--model gemini-4-neon-low") {
			t.Errorf("expected explicit slug --model gemini-4-neon-low, got: %s", argStr)
		}
		if !strings.Contains(argStr, "--mode plan") || strings.Contains(argStr, "--dangerously-skip-permissions") {
			t.Errorf("plan mode reviewer flags invalid: %s", argStr)
		}
		if res.ExitCode != 0 {
			t.Errorf("exit=%d, want 0", res.ExitCode)
		}
	})

	t.Run("missing agy binary fails closed instead of falling back to OpenRouter", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		t.Setenv("WOLFE_AGY_DISABLE", "1")
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		res, err := Run(Options{
			Model:          "antigravity-pro",
			Task:           "must not leak to openrouter when agy missing",
			Cwd:            tmp,
			RunID:          "run-neon-no-agy",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			CCRBinary:      poisonCCR,
		})
		if err == nil {
			t.Fatalf("expected Run error when agy CLI unavailable, got nil")
		}
		if res.ExitCode != 2 {
			t.Errorf("exit=%d, want 2 when agy CLI unavailable", res.ExitCode)
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("missing agy binary must fail closed, NEVER fall back to OpenRouter/CCR")
		}
	})
}

func TestRunLocalBasaltSpilloverQuotaAwareHelium(t *testing.T) {
	t.Run("spills to helium ahead of OpenRouter when Antigravity quota < 95%", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		t.Setenv("WOLFE_AGY_DISABLE", "")
		fakeAgy, agyRecord := writeFakeAgy(t, tmp, false)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)
		quotaPath := filepath.Join(tmp, "wolfeden-antigravity-quota.json")
		if err := os.WriteFile(quotaPath, []byte(`{"five_hour_pct": 42.0, "seven_day_pct": 55.0}`), 0o644); err != nil {
			t.Fatal(err)
		}
		holdLocalBasaltSlots(t, runsDir, 4, 4, "pre-holder")

		res, err := Run(Options{
			Model:               "local-basalt",
			Task:                "helium spillover ok",
			Cwd:                 tmp,
			RunID:               "run-spill-helium-ok",
			RunsDir:             runsDir,
			ClaudeHome:          filepath.Dir(cfgPath),
			WolfedenCfg:         cfgPath,
			AntigravityQuotaCfg: quotaPath,
			AgyBinary:           fakeAgy,
			CCRBinary:           poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("CCR must not be called when helium absorbs the spillover")
		}
		if _, err := os.Stat(agyRecord); err != nil {
			t.Fatalf("fake agy was not invoked for helium spillover: %v", err)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.SpilloverTo != "helium" || loaded.Transport != "agy_cli" || loaded.BillingSource != "plan" {
			t.Errorf("spillover_to=%q transport=%q billing=%q, want helium/agy_cli/plan", loaded.SpilloverTo, loaded.Transport, loaded.BillingSource)
		}
		if !sameStrings(loaded.SpilloverChainAttempted, []string{"helium"}) {
			t.Errorf("spillover_chain_attempted = %v, want [helium]", loaded.SpilloverChainAttempted)
		}
	})

	t.Run("skips helium cleanly when Antigravity quota >= 95% and falls through to qwen4", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		t.Setenv("WOLFE_AGY_DISABLE", "")
		fakeAgy, agyRecord := writeFakeAgy(t, tmp, false)
		fakeCCR, ccrRecord := writeRecordingCCR(t, tmp)
		quotaPath := filepath.Join(tmp, "wolfeden-antigravity-quota.json")
		if err := os.WriteFile(quotaPath, []byte(`{"five_hour_pct": 96.5, "seven_day_pct": 60.0}`), 0o644); err != nil {
			t.Fatal(err)
		}
		holdLocalBasaltSlots(t, runsDir, 4, 4, "pre-holder")

		res, err := Run(Options{
			Model:               "local-basalt",
			Task:                "helium quota exhausted fallthrough",
			Cwd:                 tmp,
			RunID:               "run-spill-helium-quota-skip",
			RunsDir:             runsDir,
			ClaudeHome:          filepath.Dir(cfgPath),
			WolfedenCfg:         cfgPath,
			AntigravityQuotaCfg: quotaPath,
			AgyBinary:           fakeAgy,
			CCRBinary:           fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if _, err := os.Stat(agyRecord); err == nil {
			t.Fatal("agy must be skipped when Antigravity quota >= 95%")
		}
		models := recordedModels(t, ccrRecord)
		if !sameStrings(models, []string{"OpenRouter/qwen/qwen4-35b-a3b"}) {
			t.Errorf("CCR invocations = %v, want [OpenRouter/qwen/qwen4-35b-a3b]", models)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.SpilloverTo != "qwen4" || loaded.SpilloverSkipReason != SpilloverSkipReasonQuotaExhausted {
			t.Errorf("spillover_to=%q skip_reason=%q, want qwen4 / %s", loaded.SpilloverTo, loaded.SpilloverSkipReason, SpilloverSkipReasonQuotaExhausted)
		}
		if !sameStrings(loaded.SpilloverSkipped, []string{"helium"}) {
			t.Errorf("spillover_skipped = %v, want [helium]", loaded.SpilloverSkipped)
		}
		if !sameStrings(loaded.SpilloverChainAttempted, []string{"qwen4"}) {
			t.Errorf("spillover_chain_attempted = %v, want [qwen4]", loaded.SpilloverChainAttempted)
		}
	})

	t.Run("runtime agy failure before first turn falls through cleanly to qwen4", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		t.Setenv("WOLFE_AGY_DISABLE", "")
		failingAgy, _ := writeFakeAgy(t, tmp, true)
		fakeCCR, ccrRecord := writeRecordingCCR(t, tmp)
		quotaPath := filepath.Join(tmp, "wolfeden-antigravity-quota.json")
		if err := os.WriteFile(quotaPath, []byte(`{"five_hour_pct": 10.0, "seven_day_pct": 15.0}`), 0o644); err != nil {
			t.Fatal(err)
		}
		holdLocalBasaltSlots(t, runsDir, 4, 4, "pre-holder")

		res, err := Run(Options{
			Model:               "local-basalt",
			Task:                "helium runtime error fallthrough",
			Cwd:                 tmp,
			RunID:               "run-spill-helium-runtime-fallback",
			RunsDir:             runsDir,
			ClaudeHome:          filepath.Dir(cfgPath),
			WolfedenCfg:         cfgPath,
			AntigravityQuotaCfg: quotaPath,
			AgyBinary:           failingAgy,
			CCRBinary:           fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run must fall through to qwen4 instead of failing hard: %v", err)
		}
		models := recordedModels(t, ccrRecord)
		if !sameStrings(models, []string{"OpenRouter/qwen/qwen4-35b-a3b"}) {
			t.Errorf("CCR invocations = %v, want [OpenRouter/qwen/qwen4-35b-a3b]", models)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "qwen4" || loaded.SpilloverTo != "qwen4" || loaded.Transport != "" {
			t.Errorf("model=%q spillover_to=%q transport=%q, want qwen4/qwen4/''", loaded.Model, loaded.SpilloverTo, loaded.Transport)
		}
		if !sameStrings(loaded.SpilloverChainAttempted, []string{"helium", "qwen4"}) {
			t.Errorf("spillover_chain_attempted = %v, want [helium qwen4]", loaded.SpilloverChainAttempted)
		}
	})
}

// --- Gate 0 (wp-h9q.1 / H2 + H3): isolated hook settings & env propagation ---

func isInsideDir(path, dir string) bool {
	absPath, err := filepath.Abs(path)
	if err != nil {
		return false
	}
	absDir, err := filepath.Abs(dir)
	if err != nil {
		return false
	}
	rel, err := filepath.Rel(absDir, absPath)
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

func assertGate0SettingsJSON(t *testing.T, data []byte, wantPolicyPresent bool) string {
	t.Helper()
	var parsed map[string]interface{}
	if err := json.Unmarshal(data, &parsed); err != nil {
		t.Fatalf("Gate 0 settings JSON failed to parse: %v\nraw: %s", err, string(data))
	}

	perms, ok := parsed["permissions"].(map[string]interface{})
	if !ok {
		t.Fatalf("Gate 0 settings missing permissions object: %v", parsed)
	}
	if _, hasAllow := perms["allow"]; hasAllow {
		t.Errorf("Gate 0 settings must not include permissions.allow, got %v", perms["allow"])
	}
	denyRaw, ok := perms["deny"].([]interface{})
	if !ok {
		t.Fatalf("Gate 0 settings missing permissions.deny array: %v", perms)
	}
	deny := make([]string, 0, len(denyRaw))
	for _, entry := range denyRaw {
		if s, ok := entry.(string); ok {
			deny = append(deny, s)
		}
	}
	for _, want := range []string{"Read(//**/.env)", "Read(//**/staging.env)"} {
		if !contains(deny, want) {
			t.Errorf("Gate 0 permissions.deny = %v, missing %q", deny, want)
		}
	}

	hooks, ok := parsed["hooks"].(map[string]interface{})
	if !ok {
		t.Fatalf("Gate 0 settings missing hooks object: %v", parsed)
	}
	preRaw, ok := hooks["PreToolUse"].([]interface{})
	if !ok || len(preRaw) == 0 {
		t.Fatalf("Gate 0 settings missing hooks.PreToolUse entries: %v", hooks)
	}
	foundHook := false
	for _, entryRaw := range preRaw {
		entry, ok := entryRaw.(map[string]interface{})
		if !ok {
			continue
		}
		if entry["matcher"] != ".*" {
			t.Errorf("PreToolUse matcher = %v, want %q", entry["matcher"], ".*")
		}
		innerRaw, ok := entry["hooks"].([]interface{})
		if !ok {
			continue
		}
		for _, hRaw := range innerRaw {
			h, ok := hRaw.(map[string]interface{})
			if !ok {
				continue
			}
			cmd, _ := h["command"].(string)
			timeout, _ := h["timeout"].(float64)
			if h["type"] == "command" && strings.Contains(cmd, "pretooluse-gate0.py") && timeout == 10 {
				foundHook = true
			}
		}
	}
	if !foundHook {
		t.Errorf("Gate 0 hooks.PreToolUse missing command hook referencing pretooluse-gate0.py with timeout 10: %v", preRaw)
	}

	env, hasEnv := parsed["env"].(map[string]interface{})
	if wantPolicyPresent {
		if !hasEnv {
			t.Fatalf("Gate 0 settings missing env.WOLFEPACK_GATE0_POLICY_PATH: %v", parsed)
		}
		policyPath, _ := env["WOLFEPACK_GATE0_POLICY_PATH"].(string)
		if strings.TrimSpace(policyPath) == "" {
			t.Fatalf("Gate 0 env.WOLFEPACK_GATE0_POLICY_PATH must be non-empty: %v", env)
		}
		return policyPath
	}
	if hasEnv {
		if val, ok := env["WOLFEPACK_GATE0_POLICY_PATH"]; ok {
			t.Errorf("Gate 0 settings must omit env.WOLFEPACK_GATE0_POLICY_PATH when no policy path is provided, got %v", val)
		}
	}
	return ""
}

func TestGate0SettingsPayloadAndTempIsolation(t *testing.T) {
	t.Run("ResolveGate0HookPath resolves repo root and empty fallback", func(t *testing.T) {
		root := filepath.Join(t.TempDir(), "wolfepack")
		gotRoot := ResolveGate0HookPath(root)
		wantRoot := filepath.Join(root, "hooks", "pretooluse-gate0.py")
		if gotRoot != wantRoot {
			t.Errorf("ResolveGate0HookPath(%q) = %q, want %q", root, gotRoot, wantRoot)
		}
		wantFallback := filepath.Join("hooks", "pretooluse-gate0.py")
		for _, empty := range []string{"", "   "} {
			if got := ResolveGate0HookPath(empty); got != wantFallback {
				t.Errorf("ResolveGate0HookPath(%q) = %q, want %q", empty, got, wantFallback)
			}
		}
	})

	t.Run("BuildGate0Settings carries deny rules, PreToolUse hook, and optional policy env", func(t *testing.T) {
		hookPath := filepath.Join("C:", "repo", "hooks", "pretooluse-gate0.py")
		policyPath := filepath.Join("C:", "temp", "howl-gate0-policy-123.json")

		withPolicy := BuildGate0Settings(hookPath, "", policyPath)
		data, err := json.Marshal(withPolicy)
		if err != nil {
			t.Fatalf("marshal withPolicy: %v", err)
		}
		gotPolicy := assertGate0SettingsJSON(t, data, true)
		if gotPolicy != filepath.ToSlash(policyPath) {
			t.Errorf("WOLFEPACK_GATE0_POLICY_PATH = %q, want %q", gotPolicy, filepath.ToSlash(policyPath))
		}

		withoutPolicy := BuildGate0Settings(hookPath, "", "")
		dataNoPolicy, err := json.Marshal(withoutPolicy)
		if err != nil {
			t.Fatalf("marshal withoutPolicy: %v", err)
		}
		assertGate0SettingsJSON(t, dataNoPolicy, false)
	})

	t.Run("writeGate0IsolatedSettings writes under TempDir only and cleans up", func(t *testing.T) {
		tempDir := os.TempDir()
		cwdDir := filepath.Join(t.TempDir(), "worktree")
		if err := os.MkdirAll(cwdDir, 0o755); err != nil {
			t.Fatal(err)
		}
		repoRoot := filepath.Join(t.TempDir(), "repo")

		// Without projectID: writes settings AND fallback policy in os.TempDir(), never cwd.
		settingsPath, cleanup, err := writeGate0IsolatedSettings(repoRoot, cwdDir, "")
		if err != nil {
			t.Fatalf("writeGate0IsolatedSettings(no project): %v", err)
		}
		if !isInsideDir(settingsPath, tempDir) {
			t.Errorf("settingsPath %q is not inside os.TempDir() %q", settingsPath, tempDir)
		}
		if isInsideDir(settingsPath, cwdDir) {
			t.Errorf("settingsPath %q must never be inside cwd %q", settingsPath, cwdDir)
		}
		rawSettings, err := os.ReadFile(settingsPath)
		if err != nil {
			t.Fatalf("read settingsPath: %v", err)
		}
		policyPath := assertGate0SettingsJSON(t, rawSettings, true)
		if !isInsideDir(filepath.FromSlash(policyPath), tempDir) {
			t.Errorf("policyPath %q is not inside os.TempDir() %q", policyPath, tempDir)
		}
		if isInsideDir(filepath.FromSlash(policyPath), cwdDir) {
			t.Errorf("policyPath %q must never be inside cwd %q", policyPath, cwdDir)
		}
		rawPolicy, err := os.ReadFile(filepath.FromSlash(policyPath))
		if err != nil {
			t.Fatalf("read policyPath: %v", err)
		}
		var policy map[string]interface{}
		if err := json.Unmarshal(rawPolicy, &policy); err != nil {
			t.Fatalf("parse policy JSON: %v", err)
		}
		if policy["root_cwd"] != cwdDir || policy["isolation_mode"] != "write_fenced" {
			t.Errorf("unexpected fallback policy: %v", policy)
		}
		cleanup()
		if _, err := os.Stat(settingsPath); !os.IsNotExist(err) {
			t.Errorf("expected settingsPath %q deleted after cleanup(), err=%v", settingsPath, err)
		}
		if _, err := os.Stat(filepath.FromSlash(policyPath)); !os.IsNotExist(err) {
			t.Errorf("expected policyPath %q deleted after cleanup(), err=%v", policyPath, err)
		}

		// With projectID: writes settings only, no fallback policy, omits policy env.
		settingsWithProj, cleanupProj, err := writeGate0IsolatedSettings(repoRoot, cwdDir, "proj_gate0_1")
		if err != nil {
			t.Fatalf("writeGate0IsolatedSettings(with project): %v", err)
		}
		if !isInsideDir(settingsWithProj, tempDir) {
			t.Errorf("settingsWithProj %q is not inside os.TempDir() %q", settingsWithProj, tempDir)
		}
		if isInsideDir(settingsWithProj, cwdDir) {
			t.Errorf("settingsWithProj %q must never be inside cwd %q", settingsWithProj, cwdDir)
		}
		rawWithProj, err := os.ReadFile(settingsWithProj)
		if err != nil {
			t.Fatalf("read settingsWithProj: %v", err)
		}
		assertGate0SettingsJSON(t, rawWithProj, false)
		cleanupProj()
		if _, err := os.Stat(settingsWithProj); !os.IsNotExist(err) {
			t.Errorf("expected settingsWithProj %q deleted after cleanup(), err=%v", settingsWithProj, err)
		}
	})
}

func writeFakeGate0CLI(t *testing.T, dir, prefix, resultLine string) (cliPath, recordPath, settingsCopyPath, policyCopyPath string) {
	t.Helper()
	recordPath = filepath.Join(dir, prefix+"-observed.txt")
	settingsCopyPath = filepath.Join(dir, prefix+"-settings-copy.json")
	policyCopyPath = filepath.Join(dir, prefix+"-policy-copy.json")
	if runtime.GOOS == "windows" {
		cliPath = filepath.Join(dir, prefix+".cmd")
		body := "@echo off\r\n" +
			"setlocal EnableDelayedExpansion\r\n" +
			">> \"" + recordPath + "\" echo ENVPROJECT:[%WOLFEDEN_PROJECT_ID%]\r\n" +
			":loop\r\n" +
			"if \"%~1\"==\"\" goto done\r\n" +
			">> \"" + recordPath + "\" echo ARG:%~1\r\n" +
			"if \"%~1\"==\"--settings\" (\r\n" +
			"  set \"SP=%~2\"\r\n" +
			"  if exist \"!SP!\" copy /y \"!SP!\" \"" + settingsCopyPath + "\" >nul\r\n" +
			")\r\n" +
			"shift\r\n" +
			"goto loop\r\n" +
			":done\r\n" +
			"if exist \"" + settingsCopyPath + "\" (\r\n" +
			"  for /f \"usebackq tokens=1,* delims=:\" %%A in (\"" + settingsCopyPath + "\") do (\r\n" +
			"    if not \"%%A\"==\"\" (\r\n" +
			"      echo %%A | findstr /C:\"WOLFEPACK_GATE0_POLICY_PATH\" >nul\r\n" +
			"      if not errorlevel 1 (\r\n" +
			"        set \"PP=%%B\"\r\n" +
			"        set \"PP=!PP:~1!\"\r\n" +
			"        set \"PP=!PP:\"=!\"\r\n" +
			"        set \"PP=!PP:/=\\!\"\r\n" +
			"        if exist \"!PP!\" copy /y \"!PP!\" \"" + policyCopyPath + "\" >nul\r\n" +
			"      )\r\n" +
			"    )\r\n" +
			"  )\r\n" +
			")\r\n" +
			"echo " + resultLine + "\r\n"
		if err := os.WriteFile(cliPath, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return cliPath, recordPath, settingsCopyPath, policyCopyPath
	}
	cliPath = filepath.Join(dir, prefix+".sh")
	body := "#!/bin/sh\n" +
		"{\n" +
		"printf 'ENVPROJECT:[%s]\\n' \"$WOLFEDEN_PROJECT_ID\"\n" +
		"prev=\"\"\n" +
		"for arg in \"$@\"; do\n" +
		"  printf 'ARG:%s\\n' \"$arg\"\n" +
		"  if [ \"$prev\" = \"--settings\" ] && [ -f \"$arg\" ]; then\n" +
		"    cp \"$arg\" \"" + settingsCopyPath + "\"\n" +
		"    pp=$(sed -n 's/.*\"WOLFEPACK_GATE0_POLICY_PATH\"[[:space:]]*:[[:space:]]*\"\\([^\"]*\\)\".*/\\1/p' \"$arg\")\n" +
		"    if [ -n \"$pp\" ] && [ -f \"$pp\" ]; then\n" +
		"      cp \"$pp\" \"" + policyCopyPath + "\"\n" +
		"    fi\n" +
		"  fi\n" +
		"  prev=\"$arg\"\n" +
		"done\n" +
		"} >> \"" + recordPath + "\"\n" +
		"printf '%s\\n' '" + resultLine + "'\n"
	if err := os.WriteFile(cliPath, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	return cliPath, recordPath, settingsCopyPath, policyCopyPath
}

func parseGate0Observed(t *testing.T, recordPath string) (argv []string, envProject string) {
	t.Helper()
	raw, err := os.ReadFile(recordPath)
	if err != nil {
		t.Fatalf("read fake CLI observation %q: %v", recordPath, err)
	}
	for _, line := range strings.Split(string(raw), "\n") {
		line = strings.TrimRight(line, "\r")
		if rest, ok := strings.CutPrefix(line, "ARG:"); ok {
			argv = append(argv, rest)
		} else if rest, ok := strings.CutPrefix(line, "ENVPROJECT:"); ok {
			envProject = strings.TrimSpace(rest)
		}
	}
	if len(argv) == 0 {
		t.Fatalf("fake CLI recorded no ARG lines: %s", string(raw))
	}
	return argv, envProject
}

func argValue(argv []string, flag string) (string, bool) {
	for i := 0; i < len(argv)-1; i++ {
		if argv[i] == flag {
			return argv[i+1], true
		}
	}
	return "", false
}

func TestRunInjectsGate0SettingsAndSettingSourcesProject(t *testing.T) {
	resultLine := `{"type":"result","subtype":"success","session_id":"sess-gate0-test","result":"ok","num_turns":1,"duration_ms":10,"usage":{"input_tokens":1,"output_tokens":1}}`

	t.Run("CCR_route_with_ProjectID_injects_settings_project_sources_and_overrides_stale_env", func(t *testing.T) {
		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		cwdDir := filepath.Join(tmp, "worktree")
		if err := os.MkdirAll(cwdDir, 0o755); err != nil {
			t.Fatal(err)
		}
		t.Setenv("WOLFEDEN_PROJECT_ID", "proj_stale_inherited")

		fakeCCR, recordPath, settingsCopyPath, policyCopyPath := writeFakeGate0CLI(t, tmp, "fake-gate0-ccr", resultLine)
		res, err := Run(Options{
			Model:          "deepseek",
			Task:           "gate0 ccr check",
			Cwd:            cwdDir,
			RunID:          "run-gate0-ccr",
			ProjectID:      "proj_gate0_ccr",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			CCRBinary:      fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if res.ExitCode != 0 {
			t.Fatalf("expected exit code 0, got %d", res.ExitCode)
		}

		argv, envProject := parseGate0Observed(t, recordPath)
		if envProject != "[proj_gate0_ccr]" {
			t.Errorf("child WOLFEDEN_PROJECT_ID = %q, want %q", envProject, "[proj_gate0_ccr]")
		}
		if !argValueEquals(argv, "--setting-sources", "project") {
			t.Errorf("expected --setting-sources project in argv: %v", argv)
		}
		settingsPath, ok := argValue(argv, "--settings")
		if !ok || settingsPath == "" {
			t.Fatalf("expected --settings <path> in argv: %v", argv)
		}
		if !isInsideDir(settingsPath, os.TempDir()) || isInsideDir(settingsPath, cwdDir) {
			t.Errorf("settings path %q must be inside os.TempDir() and outside cwd %q", settingsPath, cwdDir)
		}
		if _, err := os.Stat(settingsPath); !os.IsNotExist(err) {
			t.Errorf("expected temp settings file %q deleted after Run returned, err=%v", settingsPath, err)
		}

		copiedSettings, err := os.ReadFile(settingsCopyPath)
		if err != nil {
			t.Fatalf("settings file did not exist during CLI execution: %v", err)
		}
		assertGate0SettingsJSON(t, copiedSettings, false)
		if _, err := os.Stat(policyCopyPath); !os.IsNotExist(err) {
			t.Errorf("unexpected fallback policy file when ProjectID is set")
		}

		allowedRaw, ok := argValue(argv, "--allowedTools")
		if !ok || allowedRaw == "" {
			t.Fatalf("expected --allowedTools in argv: %v", argv)
		}
		allowedLower := strings.ToLower(allowedRaw)
		for _, forbidden := range []string{
			"curl",
			"invoke-restmethod",
			"python -m *",
			"python -b -m *",
			"python scripts/*",
			"python scripts\\*",
			"python -b scripts/*",
			"python -b scripts\\*",
			"python *",
			"python:*",
			"python3 *",
			"python -c *",
			"node *",
			"node -e *",
		} {
			if strings.Contains(allowedLower, forbidden) {
				t.Errorf("--allowedTools contains forbidden pattern %q: %s", forbidden, allowedRaw)
			}
		}
		// Blanket `.wolfepack-tmp` wildcards must not be granted as exact rules
		// (Gate 0 H3 / wp-8zf.1). Substring matching cannot police these four:
		// the safe `.py`-scoped default `python .wolfepack-tmp/*.py` contains
		// `python .wolfepack-tmp/*`, so unwrap each granted rule and compare
		// exactly instead.
		for _, rule := range strings.Split(allowedRaw, ",") {
			switch strings.ToLower(unwrapShellTool(rule)) {
			case "python .wolfepack-tmp/*", "python .wolfepack-tmp\\*",
				"python -b .wolfepack-tmp/*", "python -b .wolfepack-tmp\\*":
				t.Errorf("--allowedTools grants forbidden blanket rule %q: %s", rule, allowedRaw)
			}
		}
	})

	t.Run("native_claude_without_ProjectID_injects_cwd_policy_and_cleans_up", func(t *testing.T) {
		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		cwdDir := filepath.Join(tmp, "worktree")
		if err := os.MkdirAll(cwdDir, 0o755); err != nil {
			t.Fatal(err)
		}
		t.Setenv("WOLFEDEN_PROJECT_ID", "")

		fakeClaude, recordPath, settingsCopyPath, policyCopyPath := writeFakeGate0CLI(t, tmp, "fake-gate0-claude", resultLine)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)
		res, err := Run(Options{
			Model:          "claude-sonnet",
			Task:           "gate0 native claude check",
			Cwd:            cwdDir,
			RunID:          "run-gate0-claude",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			ClaudeBinary:   fakeClaude,
			CCRBinary:      poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if res.ExitCode != 0 {
			t.Fatalf("expected exit code 0, got %d", res.ExitCode)
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("poison CCR wrapper must not be invoked on claude-sonnet route")
		}

		argv, _ := parseGate0Observed(t, recordPath)
		if !argValueEquals(argv, "--setting-sources", "project") {
			t.Errorf("expected --setting-sources project in argv: %v", argv)
		}
		settingsPath, ok := argValue(argv, "--settings")
		if !ok || settingsPath == "" {
			t.Fatalf("expected --settings <path> in argv: %v", argv)
		}
		copiedSettings, err := os.ReadFile(settingsCopyPath)
		if err != nil {
			t.Fatalf("settings file did not exist during native claude execution: %v", err)
		}
		policyPath := assertGate0SettingsJSON(t, copiedSettings, true)
		if !isInsideDir(filepath.FromSlash(policyPath), os.TempDir()) || isInsideDir(filepath.FromSlash(policyPath), cwdDir) {
			t.Errorf("policy path %q must be inside os.TempDir() and outside cwd %q", policyPath, cwdDir)
		}

		copiedPolicy, err := os.ReadFile(policyCopyPath)
		if err != nil {
			t.Fatalf("fallback policy file %q did not exist during native claude execution: %v", policyPath, err)
		}
		var policy map[string]interface{}
		if err := json.Unmarshal(copiedPolicy, &policy); err != nil {
			t.Fatalf("parse copied fallback policy: %v", err)
		}
		if policy["root_cwd"] != cwdDir || policy["isolation_mode"] != "write_fenced" {
			t.Errorf("unexpected fallback policy during native claude run: %v", policy)
		}
		if delObj, ok := policy["permission_delegation"].(map[string]interface{}); ok {
			if rawPresets, ok := delObj["presets"].([]interface{}); ok {
				hasReadOnly := false
				for _, p := range rawPresets {
					ps, _ := p.(string)
					if ps == "git-local" {
						t.Errorf("fallback policy must not grant mutating preset git-local: %v", rawPresets)
					}
					if ps == "git-readonly" {
						hasReadOnly = true
					}
				}
				if !hasReadOnly {
					t.Errorf("expected fallback policy to include git-readonly: %v", rawPresets)
				}
			}
		}

		if _, err := os.Stat(settingsPath); !os.IsNotExist(err) {
			t.Errorf("expected temp settings file %q deleted after Run returned, err=%v", settingsPath, err)
		}
		if _, err := os.Stat(filepath.FromSlash(policyPath)); !os.IsNotExist(err) {
			t.Errorf("expected temp policy file %q deleted after Run returned, err=%v", policyPath, err)
		}
	})
}

// --- wp-h9q.2: Credential-less Pup sandbox tests -------------------------------

// findEnvEntry returns the value and occurrence count of key in an
// environ-style []string, matching the key case-insensitively (Windows
// environment keys are case-insensitive, and ScrubPupEnv must treat the
// names it matches the same way).
func findEnvEntry(lines []string, key string) (string, int) {
	value := ""
	count := 0
	for _, line := range lines {
		i := strings.Index(line, "=")
		if i <= 0 {
			continue
		}
		if strings.EqualFold(line[:i], key) {
			value = line[i+1:]
			count++
		}
	}
	return value, count
}

func TestScrubPupEnvStripsSecretsAndIsolatesHome(t *testing.T) {
	// A host environment with mixed-case credential names (the scrub must be
	// case-insensitive), safe variables that must survive, and home pointers
	// that ScrubPupEnv rewrites only when SandboxHome is set.
	hostEnviron := []string{
		`PATH=C:\Windows\system32`,
		`WOLFEDEN_PROJECT_ID=proj_real`,
		`WOLFEDEN_ROLE=beta`,
		`WOLFEDEN_URL=http://127.0.0.1:4100`,
		`AWS_ACCESS_KEY_ID=AKIAPOISONACCESSKEYID`,
		`aws_secret_access_key=poison-aws-secret`,
		`aws_session_token=poison-session-token`,
		`GitHub_Token=poison-gh-token`,
		`gh_TOKEN=poison-gh-cli-token`,
		`do_TOKEN=poison-do-token`,
		`DigitalOcean_Access_Token=poison-do-access-token`,
		`openai_api_key=poison-openai-key`,
		`anthropic_api_key=poison-anthropic-api-key`,
		`ANTHROPIC_Auth_Token=poison-anthropic-auth-token`,
		`openrouter_api_key=poison-openrouter-key`,
		`BUNNY_API_KEY=poison-bunny-key`,
		`Stripe_secret_key=poison-stripe-key`,
		`DATABASE_URL=postgres://user:pass@db.example.com/app`,
		`SSH_AUTH_SOCK=/tmp/ssh-agent.sock`,
		`KUBECONFIG=C:\Users\hostuser\.kube\config`,
		`DOCKER_CONFIG=C:\Users\hostuser\.docker`,
		`GIT_CONFIG_COUNT=1`,
		`GIT_CONFIG_KEY_0=credential.helper`,
		`GIT_CONFIG_VALUE_0=store`,
		`GIT_CONFIG_PARAMETERS='credential.helper=store'`,
		`NPM_CONFIG_TOKEN=npm-poison-token`,
		`wolfeden_human_token=poison-human-token`,
		`WOLFEDEN_HUMAN_SESSION_TOKEN=poison-human-session-token`,
		`Wolfeden_LAN_TOKEN=poison-lan-token`,
		`wolfepack_lan_token=poison-wolfepack-lan-token`,
		`HOME=C:\Users\hostuser`,
		`USERPROFILE=C:\Users\hostuser`,
		`APPDATA=C:\Users\hostuser\AppData\Roaming`,
		`LOCALAPPDATA=C:\Users\hostuser\AppData\Local`,
		`HOMEDRIVE=C:`,
		`HOMEPATH=\Users\hostuser`,
		`XDG_CONFIG_HOME=C:\Users\hostuser\.config`,
		`GIT_CONFIG_GLOBAL=C:\Users\hostuser\.gitconfig`,
		`GIT_TERMINAL_PROMPT=1`,
	}
	scrubbedKeys := []string{
		"AWS_ACCESS_KEY_ID",
		"AWS_SECRET_ACCESS_KEY",
		"AWS_SESSION_TOKEN",
		"GITHUB_TOKEN",
		"GH_TOKEN",
		"DO_TOKEN",
		"DIGITALOCEAN_ACCESS_TOKEN",
		"OPENAI_API_KEY",
		"ANTHROPIC_API_KEY",
		"ANTHROPIC_AUTH_TOKEN",
		"OPENROUTER_API_KEY",
		"BUNNY_API_KEY",
		"STRIPE_SECRET_KEY",
		"DATABASE_URL",
		"SSH_AUTH_SOCK",
		"KUBECONFIG",
		"DOCKER_CONFIG",
		"GIT_CONFIG_COUNT",
		"GIT_CONFIG_KEY_0",
		"GIT_CONFIG_VALUE_0",
		"GIT_CONFIG_PARAMETERS",
		"NPM_CONFIG_TOKEN",
		"WOLFEDEN_HUMAN_TOKEN",
		"WOLFEDEN_HUMAN_SESSION_TOKEN",
		"WOLFEDEN_LAN_TOKEN",
		"WOLFEPACK_LAN_TOKEN",
	}
	safeKeys := []string{"PATH", "WOLFEDEN_PROJECT_ID", "WOLFEDEN_ROLE", "WOLFEDEN_URL"}

	t.Run("strips_every_credential_case_insensitively_and_keeps_safe_vars", func(t *testing.T) {
		input := append([]string(nil), hostEnviron...)
		got := ScrubPupEnv(input, PupSandboxOptions{})
		for _, key := range scrubbedKeys {
			if value, count := findEnvEntry(got, key); count != 0 {
				t.Errorf("ScrubPupEnv kept %s (%d entries, %q)", key, count, value)
			}
		}
		for _, key := range safeKeys {
			if _, count := findEnvEntry(got, key); count != 1 {
				t.Errorf("ScrubPupEnv must keep exactly one %s entry, got %d", key, count)
			}
		}
		// Without SandboxHome the home pointers are left untouched.
		for _, kv := range []string{
			`HOME=C:\Users\hostuser`,
			`USERPROFILE=C:\Users\hostuser`,
			`APPDATA=C:\Users\hostuser\AppData\Roaming`,
			`XDG_CONFIG_HOME=C:\Users\hostuser\.config`,
			`GIT_CONFIG_GLOBAL=C:\Users\hostuser\.gitconfig`,
			`GIT_TERMINAL_PROMPT=1`,
		} {
			if !contains(got, kv) {
				t.Errorf("ScrubPupEnv without SandboxHome must not rewrite %q", kv)
			}
		}
		if !sameStrings(input, hostEnviron) {
			t.Errorf("ScrubPupEnv mutated its input slice")
		}
	})

	t.Run("rewrites_home_pointers_strictly_into_sandbox_home", func(t *testing.T) {
		sb := filepath.Join(t.TempDir(), "pup-sandbox-home")
		input := append([]string(nil), hostEnviron...)
		got := ScrubPupEnv(input, PupSandboxOptions{SandboxHome: sb})
		want := map[string]string{
			"HOME":                sb,
			"USERPROFILE":         sb,
			"APPDATA":             filepath.Join(sb, "appdata"),
			"LOCALAPPDATA":        filepath.Join(sb, "localappdata"),
			"XDG_CONFIG_HOME":     filepath.Join(sb, "xdg-config"),
			"GIT_CONFIG_GLOBAL":   filepath.Join(sb, ".gitconfig"),
			"GIT_TERMINAL_PROMPT": "0",
		}
		if vol := filepath.VolumeName(sb); vol != "" {
			want["HOMEDRIVE"] = vol
			want["HOMEPATH"] = strings.TrimPrefix(sb, vol)
		}
		for key, wantValue := range want {
			gotValue, count := findEnvEntry(got, key)
			if count != 1 {
				t.Errorf("ScrubPupEnv emitted %d %s entries, want exactly 1", count, key)
				continue
			}
			if gotValue != wantValue {
				t.Errorf("ScrubPupEnv %s = %q, want %q", key, gotValue, wantValue)
			}
		}
		// No host home path may survive anywhere in the scrubbed environ.
		for _, line := range got {
			if strings.Contains(line, `C:\Users\hostuser`) {
				t.Errorf("ScrubPupEnv output leaks a host home path: %q", line)
			}
		}
		if !sameStrings(input, hostEnviron) {
			t.Errorf("ScrubPupEnv mutated its input slice")
		}
	})

	t.Run("allow_anthropic_auth_keeps_provider_keys_but_never_human_tokens", func(t *testing.T) {
		got := ScrubPupEnv(hostEnviron, PupSandboxOptions{AllowAnthropicAuth: true})
		for _, key := range []string{"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"} {
			value, count := findEnvEntry(got, key)
			if count != 1 || value == "" {
				t.Errorf("AllowAnthropicAuth must keep exactly one non-empty %s, got count=%d value=%q", key, count, value)
			}
		}
		for _, key := range []string{
			"WOLFEDEN_HUMAN_TOKEN",
			"WOLFEDEN_HUMAN_SESSION_TOKEN",
			"WOLFEDEN_LAN_TOKEN",
			"WOLFEPACK_LAN_TOKEN",
			"AWS_SECRET_ACCESS_KEY",
			"GITHUB_TOKEN",
			"DO_TOKEN",
			"OPENROUTER_API_KEY",
			"BUNNY_API_KEY",
			"STRIPE_SECRET_KEY",
			"OPENAI_API_KEY",
			"SSH_AUTH_SOCK",
			"DATABASE_URL",
		} {
			if _, count := findEnvEntry(got, key); count != 0 {
				t.Errorf("AllowAnthropicAuth must still strip %s", key)
			}
		}
	})

	t.Run("allow_openrouter_key_keeps_only_the_openrouter_key", func(t *testing.T) {
		got := ScrubPupEnv(hostEnviron, PupSandboxOptions{AllowOpenRouterKey: true})
		if _, count := findEnvEntry(got, "OPENROUTER_API_KEY"); count != 1 {
			t.Errorf("AllowOpenRouterKey must keep exactly one OPENROUTER_API_KEY, got %d", count)
		}
		for _, key := range []string{"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"} {
			if _, count := findEnvEntry(got, key); count != 0 {
				t.Errorf("AllowOpenRouterKey must not keep %s", key)
			}
		}
	})

	t.Run("strip_human_only_env_removes_every_human_token_without_mutating_input", func(t *testing.T) {
		input := append([]string(nil), hostEnviron...)
		got := StripHumanOnlyEnv(input)
		for key := range HumanOnlyEnvKeys {
			if _, count := findEnvEntry(got, key); count != 0 {
				t.Errorf("StripHumanOnlyEnv kept %s", key)
			}
		}
		if _, count := findEnvEntry(got, "PATH"); count != 1 {
			t.Errorf("StripHumanOnlyEnv must keep PATH, got %d entries", count)
		}
		// Non-human credentials are ScrubPupEnv's job, not StripHumanOnlyEnv's.
		if _, count := findEnvEntry(got, "GITHUB_TOKEN"); count != 1 {
			t.Errorf("StripHumanOnlyEnv must not strip GITHUB_TOKEN, got %d entries", count)
		}
		if !sameStrings(input, hostEnviron) {
			t.Errorf("StripHumanOnlyEnv mutated its input slice")
		}
	})
}

func TestPreparePupSandboxHomeLayoutAndIsolation(t *testing.T) {
	t.Run("hostile_runID_is_sanitized_and_home_cannot_escape_temp_root", func(t *testing.T) {
		sb, err := PreparePupSandboxHome("run/../evil:id")
		if err != nil {
			t.Fatalf("PreparePupSandboxHome failed: %v", err)
		}
		defer os.RemoveAll(sb)

		if !isInsideDir(sb, os.TempDir()) {
			t.Fatalf("sandbox home %q escaped os.TempDir() %q", sb, os.TempDir())
		}
		base := filepath.Base(sb)
		wantPrefix := "wolfepack-pup-home-run-..-evil-id-"
		if !strings.HasPrefix(base, wantPrefix) {
			t.Errorf("sandbox home base %q lacks sanitized runID prefix %q", base, wantPrefix)
		}
		if strings.ContainsAny(base, `/\:`) {
			t.Errorf("sandbox home base %q contains a path separator or colon", base)
		}

		for _, sub := range []string{"appdata", "localappdata", "xdg-config", ".claude"} {
			info, err := os.Stat(filepath.Join(sb, sub))
			if err != nil || !info.IsDir() {
				t.Errorf("expected directory %q inside the sandbox home, err=%v", sub, err)
			}
		}
		gitconfig := filepath.Join(sb, ".gitconfig")
		info, err := os.Stat(gitconfig)
		if err != nil || info.IsDir() {
			t.Errorf("expected an empty .gitconfig file inside the sandbox home, err=%v", err)
		} else if info.Size() != 0 {
			t.Errorf(".gitconfig must be empty, got %d bytes", info.Size())
		}
		for _, forbidden := range []string{".ssh", ".aws", ".git-credentials"} {
			if _, err := os.Stat(filepath.Join(sb, forbidden)); !os.IsNotExist(err) {
				t.Errorf("sandbox home must not contain %q, stat err=%v", forbidden, err)
			}
		}
	})

	t.Run("empty_runID_still_yields_a_unique_prefixed_home", func(t *testing.T) {
		first, err := PreparePupSandboxHome("")
		if err != nil {
			t.Fatalf("PreparePupSandboxHome(\"\") failed: %v", err)
		}
		defer os.RemoveAll(first)
		second, err := PreparePupSandboxHome("")
		if err != nil {
			t.Fatalf("PreparePupSandboxHome(\"\") second call failed: %v", err)
		}
		defer os.RemoveAll(second)
		if first == second {
			t.Errorf("two PreparePupSandboxHome(\"\") calls returned the same directory %q", first)
		}
		if base := filepath.Base(first); !strings.HasPrefix(base, "wolfepack-pup-home-") {
			t.Errorf("sandbox home base %q lacks the wolfepack-pup-home- prefix", base)
		}
	})
}

// pupSandboxObservedVars are the environment variables the fake Pup sandbox
// CLI records so the end-to-end test can prove the child never saw a host
// credential and that its home pointers landed inside the sandbox.
var pupSandboxObservedVars = []string{
	"AWS_SECRET_ACCESS_KEY",
	"GITHUB_TOKEN",
	"GH_TOKEN",
	"DO_TOKEN",
	"BUNNY_API_KEY",
	"STRIPE_SECRET_KEY",
	"OPENROUTER_API_KEY",
	"WOLFEDEN_HUMAN_TOKEN",
	"HOME",
	"USERPROFILE",
	"APPDATA",
	"XDG_CONFIG_HOME",
	"GIT_CONFIG_GLOBAL",
	"GIT_TERMINAL_PROMPT",
	"WOLFEDEN_ROLE",
}

// pupSandboxSensitiveVars is the subset of pupSandboxObservedVars that must
// reach the Pup child as empty strings.
var pupSandboxSensitiveVars = []string{
	"AWS_SECRET_ACCESS_KEY",
	"GITHUB_TOKEN",
	"GH_TOKEN",
	"DO_TOKEN",
	"BUNNY_API_KEY",
	"STRIPE_SECRET_KEY",
	"OPENROUTER_API_KEY",
	"WOLFEDEN_HUMAN_TOKEN",
}

// writePupSandboxFakeCLI writes a fake worker CLI (.cmd on Windows, .sh on
// Unix, matching the Gate 0 fake CLI pattern) that appends every variable in
// pupSandboxObservedVars to a record file as "ENV_<NAME>:[<value>]" lines and
// emits a valid stream-json result line on stdout.
func writePupSandboxFakeCLI(t *testing.T, dir, prefix, resultLine string) (string, string) {
	t.Helper()
	recordPath := filepath.Join(dir, prefix+"-observed.txt")
	var b strings.Builder
	if runtime.GOOS == "windows" {
		cliPath := filepath.Join(dir, prefix+".cmd")
		b.WriteString("@echo off\r\n")
		for _, name := range pupSandboxObservedVars {
			b.WriteString(">> \"" + recordPath + "\" echo ENV_" + name + ":[%" + name + "%]\r\n")
		}
		b.WriteString("echo " + resultLine + "\r\n")
		if err := os.WriteFile(cliPath, []byte(b.String()), 0o755); err != nil {
			t.Fatal(err)
		}
		return cliPath, recordPath
	}
	cliPath := filepath.Join(dir, prefix+".sh")
	b.WriteString("#!/bin/sh\n{\n")
	for _, name := range pupSandboxObservedVars {
		b.WriteString("printf 'ENV_" + name + ":[%s]\\n' \"$" + name + "\"\n")
	}
	b.WriteString("} >> \"" + recordPath + "\"\n")
	b.WriteString("printf '%s\\n' '" + resultLine + "'\n")
	if err := os.WriteFile(cliPath, []byte(b.String()), 0o755); err != nil {
		t.Fatal(err)
	}
	return cliPath, recordPath
}

// parsePupSandboxObserved reads the fake Pup sandbox CLI's record file into a
// map of variable name -> observed value.
func parsePupSandboxObserved(t *testing.T, recordPath string) map[string]string {
	t.Helper()
	raw, err := os.ReadFile(recordPath)
	if err != nil {
		t.Fatalf("read fake Pup sandbox CLI observation %q: %v", recordPath, err)
	}
	observed := map[string]string{}
	for _, line := range strings.Split(string(raw), "\n") {
		line = strings.TrimRight(line, "\r")
		rest, ok := strings.CutPrefix(line, "ENV_")
		if !ok {
			continue
		}
		name, value, ok := strings.Cut(rest, ":[")
		if !ok {
			continue
		}
		observed[name] = strings.TrimSuffix(value, "]")
	}
	if len(observed) == 0 {
		t.Fatalf("fake Pup sandbox CLI recorded no ENV_ lines: %s", string(raw))
	}
	return observed
}

func TestRunPupSubprocessReceivesScrubbedEnvAndSandboxHome(t *testing.T) {
	resultLine := `{"type":"result","subtype":"success","session_id":"sess-pup-sandbox","result":"ok","num_turns":1,"duration_ms":10,"usage":{"input_tokens":1,"output_tokens":1}}`

	tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
	cwdDir := filepath.Join(tmp, "worktree")
	if err := os.MkdirAll(cwdDir, 0o755); err != nil {
		t.Fatal(err)
	}
	// Keep the deepseek route on the CCR wrapper regardless of the ambient
	// session environment.
	t.Setenv("HOWL_DIRECT_ANTHROPIC", "")
	t.Setenv("ANTHROPIC_BASE_URL", "")

	// Poison every credential the sandbox must strip, and point the home
	// variables at host-shaped paths the child must never see.
	hostHome := filepath.Join(tmp, "host-home")
	hostProfile := filepath.Join(tmp, "host-userprofile")
	hostAppdata := filepath.Join(tmp, "host-appdata")
	hostXdg := filepath.Join(tmp, "host-xdg-config")
	hostGitconfig := filepath.Join(tmp, "host.gitconfig")
	hostValues := map[string]string{
		"AWS_SECRET_ACCESS_KEY": "poison-aws-secret",
		"GITHUB_TOKEN":          "poison-gh-token",
		"GH_TOKEN":              "poison-gh-cli-token",
		"DO_TOKEN":              "poison-do-token",
		"BUNNY_API_KEY":         "poison-bunny-key",
		"STRIPE_SECRET_KEY":     "poison-stripe-key",
		"OPENROUTER_API_KEY":    "poison-openrouter-key",
		"WOLFEDEN_HUMAN_TOKEN":  "poison-human-token",
		"HOME":                  hostHome,
		"USERPROFILE":           hostProfile,
		"APPDATA":               hostAppdata,
		"XDG_CONFIG_HOME":       hostXdg,
		"GIT_CONFIG_GLOBAL":     hostGitconfig,
		"GIT_TERMINAL_PROMPT":   "1",
	}
	for key, value := range hostValues {
		t.Setenv(key, value)
	}

	fakeCCR, recordPath := writePupSandboxFakeCLI(t, tmp, "fake-pup-sandbox", resultLine)
	res, err := Run(Options{
		Model:          "deepseek",
		Task:           "pup sandbox env check",
		Cwd:            cwdDir,
		RunID:          "run-pup-sandbox-env",
		ProjectID:      "proj_pup_sandbox",
		Role:           "pup",
		PermissionMode: "acceptEdits",
		RunsDir:        runsDir,
		WolfedenCfg:    cfgPath,
		CCRBinary:      fakeCCR,
	})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}
	if res.ExitCode != 0 {
		t.Fatalf("expected exit code 0, got %d", res.ExitCode)
	}

	observed := parsePupSandboxObserved(t, recordPath)
	for _, key := range pupSandboxSensitiveVars {
		value, ok := observed[key]
		if !ok {
			t.Errorf("fake Pup CLI never recorded %s", key)
			continue
		}
		if value != "" {
			t.Errorf("child observed %s=%q, want an empty string (credentials must never reach a Pup)", key, value)
		}
	}
	if got := observed["GIT_TERMINAL_PROMPT"]; got != "0" {
		t.Errorf("child GIT_TERMINAL_PROMPT = %q, want %q", got, "0")
	}
	if got := observed["WOLFEDEN_ROLE"]; got != "pup" {
		t.Errorf("child WOLFEDEN_ROLE = %q, want %q", got, "pup")
	}

	observedHome := observed["HOME"]
	if observedHome == "" {
		t.Fatal("fake Pup CLI never recorded HOME")
	}
	if !isInsideDir(observedHome, os.TempDir()) {
		t.Errorf("child HOME %q must be inside os.TempDir() %q", observedHome, os.TempDir())
	}
	if base := filepath.Base(observedHome); !strings.HasPrefix(base, "wolfepack-pup-home-run-pup-sandbox-env-") {
		t.Errorf("child HOME %q lacks the sandbox prefix wolfepack-pup-home-run-pup-sandbox-env-", observedHome)
	}
	for key, hostValue := range map[string]string{
		"HOME":              hostHome,
		"USERPROFILE":       hostProfile,
		"APPDATA":           hostAppdata,
		"XDG_CONFIG_HOME":   hostXdg,
		"GIT_CONFIG_GLOBAL": hostGitconfig,
	} {
		got := observed[key]
		if got == "" {
			t.Errorf("fake Pup CLI never recorded %s", key)
			continue
		}
		if got == hostValue {
			t.Errorf("child %s = %q, the host path the sandbox must replace", key, got)
		}
		if !isInsideDir(got, observedHome) {
			t.Errorf("child %s = %q must point inside the sandbox home %q", key, got, observedHome)
		}
	}

	// invokeWorkerCLI defers os.RemoveAll on the sandbox home, so it must be
	// gone by the time Run returns.
	if _, err := os.Stat(observedHome); !os.IsNotExist(err) {
		t.Errorf("sandbox home %q must be cleaned up after Run returned, stat err=%v", observedHome, err)
	}
}

// --- wp-h9q.4: CCR local proxy auth preservation & validation tests -----------

func TestScrubPupEnvLocalCCRAuthToken(t *testing.T) {
	baseHost := []string{
		`PATH=C:\Windows\system32`,
		`ANTHROPIC_API_KEY=sk-ant-real-host-api-key`,
		`OPENROUTER_API_KEY=sk-or-real-host-key`,
		`OPENAI_API_KEY=sk-openai-real-host-key`,
		`GH_TOKEN=ghp_real_host_token`,
		`AWS_SECRET_ACCESS_KEY=aws-real-host-secret`,
		`WOLFEDEN_HUMAN_TOKEN=human-session-secret`,
	}

	t.Run("loopback_base_url_preserves_only_local_ccr_auth_token", func(t *testing.T) {
		for _, baseURL := range []string{
			"http://127.0.0.1:3456",
			"http://localhost:3456",
			"http://[::1]:3456",
			"https://127.0.0.1:8443/v1",
		} {
			env := append(append([]string(nil), baseHost...),
				"ANTHROPIC_BASE_URL="+baseURL,
				"ANTHROPIC_AUTH_TOKEN=ccr-profile-local-proxy-token",
			)
			got := ScrubPupEnv(env, PupSandboxOptions{AllowLocalCCRAuthToken: true})
			val, count := findEnvEntry(got, "ANTHROPIC_AUTH_TOKEN")
			if count != 1 || val != "ccr-profile-local-proxy-token" {
				t.Errorf("baseURL=%q: expected local ANTHROPIC_AUTH_TOKEN preserved, got count=%d val=%q", baseURL, count, val)
			}
			for _, forbidden := range []string{
				"ANTHROPIC_API_KEY",
				"OPENROUTER_API_KEY",
				"OPENAI_API_KEY",
				"GH_TOKEN",
				"AWS_SECRET_ACCESS_KEY",
				"WOLFEDEN_HUMAN_TOKEN",
			} {
				if _, c := findEnvEntry(got, forbidden); c != 0 {
					t.Errorf("baseURL=%q: AllowLocalCCRAuthToken leaked %s", baseURL, forbidden)
				}
			}
		}
	})

	t.Run("rejects_real_anthropic_sk_ant_prefix_even_on_loopback", func(t *testing.T) {
		env := append(append([]string(nil), baseHost...),
			"ANTHROPIC_BASE_URL=http://127.0.0.1:3456",
			"ANTHROPIC_AUTH_TOKEN=sk-ant-oat01-real-oauth-secret",
		)
		got := ScrubPupEnv(env, PupSandboxOptions{AllowLocalCCRAuthToken: true})
		if v, c := findEnvEntry(got, "ANTHROPIC_AUTH_TOKEN"); c != 0 {
			t.Errorf("real sk-ant- token must never pass AllowLocalCCRAuthToken, got %q", v)
		}
		if v, c := findEnvEntry(got, "ANTHROPIC_API_KEY"); c != 0 {
			t.Errorf("ANTHROPIC_API_KEY must stay scrubbed, got %q", v)
		}
	})

	t.Run("non_loopback_or_missing_base_url_strips_auth_token", func(t *testing.T) {
		for _, baseURL := range []string{
			"",
			"https://api.anthropic.com",
			"http://127.0.0.1.evil.example:3456",
			"http://localhost.evil.example:3456",
			"http://user:pass@127.0.0.1:3456",
			"http://0.0.0.0:3456",
			"file:///127.0.0.1",
		} {
			env := append(append([]string(nil), baseHost...),
				"ANTHROPIC_AUTH_TOKEN=ccr-profile-local-proxy-token",
			)
			if baseURL != "" {
				env = append(env, "ANTHROPIC_BASE_URL="+baseURL)
			}
			got := ScrubPupEnv(env, PupSandboxOptions{AllowLocalCCRAuthToken: true})
			if v, c := findEnvEntry(got, "ANTHROPIC_AUTH_TOKEN"); c != 0 {
				t.Errorf("baseURL=%q: non-loopback must strip ANTHROPIC_AUTH_TOKEN, got %q", baseURL, v)
			}
		}
	})

	t.Run("default_false_strips_even_on_loopback", func(t *testing.T) {
		env := append(append([]string(nil), baseHost...),
			"ANTHROPIC_BASE_URL=http://127.0.0.1:3456",
			"ANTHROPIC_AUTH_TOKEN=ccr-profile-local-proxy-token",
		)
		got := ScrubPupEnv(env, PupSandboxOptions{})
		if v, c := findEnvEntry(got, "ANTHROPIC_AUTH_TOKEN"); c != 0 {
			t.Errorf("default ScrubPupEnv must strip ANTHROPIC_AUTH_TOKEN, got %q", v)
		}
	})
}

func TestPreparePupSandboxHomeIncludesCredentialLessOnboarding(t *testing.T) {
	sb, err := PreparePupSandboxHome("ccr-onboard")
	if err != nil {
		t.Fatalf("PreparePupSandboxHome: %v", err)
	}
	defer os.RemoveAll(sb)

	raw, err := os.ReadFile(filepath.Join(sb, ".claude.json"))
	if err != nil {
		t.Fatalf("expected .claude.json in sandbox home: %v", err)
	}
	var parsed map[string]interface{}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		t.Fatalf("invalid .claude.json: %v", err)
	}
	if len(parsed) != 1 || parsed["hasCompletedOnboarding"] != true {
		t.Fatalf("expected only hasCompletedOnboarding=true in .claude.json, got %#v", parsed)
	}
}

func TestResolveCCRAPIKeyHelperAndGate0Settings(t *testing.T) {
	tmp := t.TempDir()
	ccrRoot := filepath.Join(tmp, "claude-code-router")
	binDir := filepath.Join(ccrRoot, "bin")
	profDir := filepath.Join(ccrRoot, "profiles", "claude-code", "claude")
	if err := os.MkdirAll(binDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(profDir, 0o755); err != nil {
		t.Fatal(err)
	}

	ext := ""
	if runtime.GOOS == "windows" {
		ext = ".cmd"
	}
	wrapperPath := filepath.Join(binDir, "ccr-claude-code-wrapper-claude-code"+ext)
	helperPath := filepath.Join(binDir, "ccr-claude-code-api-key-claude-code"+ext)
	if err := os.WriteFile(wrapperPath, []byte("@echo off\r\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(helperPath, []byte("@echo off\r\necho ccr-local-token\r\n"), 0o755); err != nil {
		t.Fatal(err)
	}

	// 1. Sibling fallback when settings.json does not exist yet.
	gotFallback := ResolveCCRAPIKeyHelper(wrapperPath)
	wantQuoted := `"` + helperPath + `"`
	if gotFallback != wantQuoted {
		t.Errorf("sibling fallback = %q, want %q", gotFallback, wantQuoted)
	}

	// 2. Valid settings.json apiKeyHelper is accepted and quoted.
	settingsFile := filepath.Join(profDir, "settings.json")
	cfgBytes, _ := json.Marshal(map[string]interface{}{"apiKeyHelper": wantQuoted})
	if err := os.WriteFile(settingsFile, cfgBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	if got := ResolveCCRAPIKeyHelper(wrapperPath); got != wantQuoted {
		t.Errorf("valid settings.json helper = %q, want %q", got, wantQuoted)
	}

	// 3. Reject shell metacharacters, path traversal, and non-ccr helper names.
	outsideHelper := filepath.Join(tmp, "ccr-claude-code-api-key-claude-code"+ext)
	_ = os.WriteFile(outsideHelper, []byte("evil"), 0o755)
	otherBinFile := filepath.Join(binDir, "evil-helper"+ext)
	_ = os.WriteFile(otherBinFile, []byte("evil"), 0o755)
	for _, bad := range []string{
		helperPath + " & calc.exe",
		helperPath + " | whoami",
		`$(whoami)`,
		outsideHelper,
		otherBinFile,
	} {
		if v := validateCCRAPIKeyHelperCandidate(bad, binDir); v != "" {
			t.Errorf("validateCCRAPIKeyHelperCandidate(%q) = %q, want empty rejection", bad, v)
		}
	}

	// 4. Non-wrapper binary returns empty.
	if got := ResolveCCRAPIKeyHelper(filepath.Join(binDir, "ccr"+ext)); got != "" {
		t.Errorf("non-wrapper ccr returned %q, want empty", got)
	}

	// 5. BuildGate0SettingsWithCCRAuth carries apiKeyHelper ONLY when provided.
	withHelper := BuildGate0SettingsWithCCRAuth("/repo/hooks/pretooluse-gate0.py", "", "", wantQuoted)
	if withHelper["apiKeyHelper"] != wantQuoted {
		t.Errorf("BuildGate0SettingsWithCCRAuth apiKeyHelper = %v, want %q", withHelper["apiKeyHelper"], wantQuoted)
	}
	withoutHelper := BuildGate0Settings("/repo/hooks/pretooluse-gate0.py", "", "")
	if _, exists := withoutHelper["apiKeyHelper"]; exists {
		t.Errorf("BuildGate0Settings must not set apiKeyHelper by default")
	}
}

func TestRunCCRPupPreservesLocalCCRAuthAndScrubsHostSecrets(t *testing.T) {
	resultLine := `{"type":"result","subtype":"success","session_id":"sess-ccr-pup","result":"ok","num_turns":1,"duration_ms":10,"usage":{"input_tokens":1,"output_tokens":1}}`

	// Helper writing a fake CCR wrapper that records env vars and the --settings file contents.
	writeCCRFake := func(t *testing.T, wrapperPath, envRecord, settingsRecord string) {
		t.Helper()
		var b strings.Builder
		if runtime.GOOS == "windows" {
			b.WriteString("@echo off\r\n")
			for _, name := range []string{
				"ANTHROPIC_BASE_URL",
				"ANTHROPIC_AUTH_TOKEN",
				"ANTHROPIC_API_KEY",
				"OPENROUTER_API_KEY",
				"GH_TOKEN",
				"AWS_SECRET_ACCESS_KEY",
				"WOLFEDEN_HUMAN_TOKEN",
				"HOME",
			} {
				b.WriteString(">> \"" + envRecord + "\" echo ENV_" + name + ":[%" + name + "%]\r\n")
			}
			b.WriteString(":loop\r\n")
			b.WriteString("if \"%~1\"==\"\" goto done\r\n")
			b.WriteString("if \"%~1\"==\"--settings\" (\r\n")
			b.WriteString("  copy /y \"%~2\" \"" + settingsRecord + "\" >nul\r\n")
			b.WriteString("  shift\r\n")
			b.WriteString(")\r\n")
			b.WriteString("shift\r\n")
			b.WriteString("goto loop\r\n")
			b.WriteString(":done\r\n")
			b.WriteString("echo " + resultLine + "\r\n")
		} else {
			b.WriteString("#!/bin/sh\n{\n")
			for _, name := range []string{
				"ANTHROPIC_BASE_URL",
				"ANTHROPIC_AUTH_TOKEN",
				"ANTHROPIC_API_KEY",
				"OPENROUTER_API_KEY",
				"GH_TOKEN",
				"AWS_SECRET_ACCESS_KEY",
				"WOLFEDEN_HUMAN_TOKEN",
				"HOME",
			} {
				b.WriteString("printf 'ENV_" + name + ":[%s]\\n' \"$" + name + "\"\n")
			}
			b.WriteString("} >> \"" + envRecord + "\"\n")
			b.WriteString("while [ $# -gt 0 ]; do\n  if [ \"$1\" = \"--settings\" ]; then\n    cp \"$2\" \"" + settingsRecord + "\"\n    shift\n  fi\n  shift\ndone\n")
			b.WriteString("printf '%s\\n' '" + resultLine + "'\n")
		}
		if err := os.WriteFile(wrapperPath, []byte(b.String()), 0o755); err != nil {
			t.Fatal(err)
		}
	}

	ext := ""
	if runtime.GOOS == "windows" {
		ext = ".cmd"
	}

	t.Run("ccr_models_receive_local_ccr_auth_and_apiKeyHelper_with_host_secrets_scrubbed", func(t *testing.T) {
		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		cwdDir := filepath.Join(tmp, "worktree")
		if err := os.MkdirAll(cwdDir, 0o755); err != nil {
			t.Fatal(err)
		}
		ccrBinDir := filepath.Join(tmp, "claude-code-router", "bin")
		if err := os.MkdirAll(ccrBinDir, 0o755); err != nil {
			t.Fatal(err)
		}
		wrapperPath := filepath.Join(ccrBinDir, "ccr-claude-code-wrapper-claude-code"+ext)
		helperPath := filepath.Join(ccrBinDir, "ccr-claude-code-api-key-claude-code"+ext)
		if err := os.WriteFile(helperPath, []byte("@echo off\r\necho ccr-local-token\r\n"), 0o755); err != nil {
			t.Fatal(err)
		}

		t.Setenv("HOWL_DIRECT_ANTHROPIC", "")
		t.Setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:3456")
		t.Setenv("ANTHROPIC_AUTH_TOKEN", "ccr-local-loopback-token")
		t.Setenv("ANTHROPIC_API_KEY", "sk-ant-host-secret-must-be-scrubbed")
		t.Setenv("OPENROUTER_API_KEY", "sk-or-host-secret")
		t.Setenv("GH_TOKEN", "ghp_host_secret")
		t.Setenv("AWS_SECRET_ACCESS_KEY", "aws_host_secret")
		t.Setenv("WOLFEDEN_HUMAN_TOKEN", "human_host_secret")

		for _, model := range []string{"local-basalt", "qwen4", "deepseek", "glm", "glm-pro"} {
			envRec := filepath.Join(tmp, "env-"+model+".txt")
			setRec := filepath.Join(tmp, "settings-"+model+".json")
			writeCCRFake(t, wrapperPath, envRec, setRec)

			res, err := Run(Options{
				Model:          model,
				Task:           "ccr auth check " + model,
				Cwd:            cwdDir,
				RunID:          "run-ccr-auth-" + model,
				ProjectID:      "proj_ccr_auth",
				Role:           "pup",
				PermissionMode: "acceptEdits",
				RunsDir:        runsDir,
				WolfedenCfg:    cfgPath,
				CCRBinary:      wrapperPath,
			})
			if err != nil || res.ExitCode != 0 {
				t.Fatalf("model=%s Run failed: exit=%d err=%v", model, res.ExitCode, err)
			}

			obs := parsePupSandboxObserved(t, envRec)
			if obs["ANTHROPIC_BASE_URL"] != "http://127.0.0.1:3456" {
				t.Errorf("model=%s ANTHROPIC_BASE_URL = %q, want http://127.0.0.1:3456", model, obs["ANTHROPIC_BASE_URL"])
			}
			if obs["ANTHROPIC_AUTH_TOKEN"] != "ccr-local-loopback-token" {
				t.Errorf("model=%s ANTHROPIC_AUTH_TOKEN = %q, want ccr-local-loopback-token", model, obs["ANTHROPIC_AUTH_TOKEN"])
			}
			for _, scrubbed := range []string{"ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "WOLFEDEN_HUMAN_TOKEN"} {
				if obs[scrubbed] != "" {
					t.Errorf("model=%s leaked host secret %s=%q", model, scrubbed, obs[scrubbed])
				}
			}

			rawSettings, err := os.ReadFile(setRec)
			if err != nil {
				t.Fatalf("model=%s read captured Gate 0 settings: %v", model, err)
			}
			var parsed map[string]interface{}
			if err := json.Unmarshal(rawSettings, &parsed); err != nil {
				t.Fatalf("model=%s parse Gate 0 settings: %v", model, err)
			}
			wantHelper := `"` + helperPath + `"`
			if parsed["apiKeyHelper"] != wantHelper {
				t.Errorf("model=%s Gate 0 settings apiKeyHelper = %v, want %q", model, parsed["apiKeyHelper"], wantHelper)
			}
		}
	})

	t.Run("non_loopback_base_url_never_passes_auth_token_to_ccr_pup", func(t *testing.T) {
		tmp, runsDir, cfgPath := newNativeClaudeRunEnv(t)
		cwdDir := filepath.Join(tmp, "worktree")
		if err := os.MkdirAll(cwdDir, 0o755); err != nil {
			t.Fatal(err)
		}
		wrapperPath := filepath.Join(tmp, "fake-ccr"+ext)
		envRec := filepath.Join(tmp, "env-remote.txt")
		setRec := filepath.Join(tmp, "settings-remote.json")
		writeCCRFake(t, wrapperPath, envRec, setRec)

		t.Setenv("HOWL_DIRECT_ANTHROPIC", "")
		t.Setenv("ANTHROPIC_BASE_URL", "https://remote-proxy.example.com")
		t.Setenv("ANTHROPIC_AUTH_TOKEN", "remote-secret-token")
		t.Setenv("ANTHROPIC_API_KEY", "sk-ant-remote-key")

		res, err := Run(Options{
			Model:          "deepseek",
			Task:           "remote base url check",
			Cwd:            cwdDir,
			RunID:          "run-ccr-remote",
			ProjectID:      "proj_ccr_remote",
			Role:           "pup",
			PermissionMode: "acceptEdits",
			RunsDir:        runsDir,
			WolfedenCfg:    cfgPath,
			CCRBinary:      wrapperPath,
		})
		if err != nil || res.ExitCode != 0 {
			t.Fatalf("Run failed: exit=%d err=%v", res.ExitCode, err)
		}
		obs := parsePupSandboxObserved(t, envRec)
		if obs["ANTHROPIC_AUTH_TOKEN"] != "" {
			t.Errorf("non-loopback ANTHROPIC_BASE_URL leaked ANTHROPIC_AUTH_TOKEN=%q", obs["ANTHROPIC_AUTH_TOKEN"])
		}
		if obs["ANTHROPIC_API_KEY"] != "" {
			t.Errorf("non-loopback ANTHROPIC_BASE_URL leaked ANTHROPIC_API_KEY=%q", obs["ANTHROPIC_API_KEY"])
		}
	})
}

func TestEnsureGate0HostPathsBeforeSandbox(t *testing.T) {
	hostHome, err := os.UserHomeDir()
	if err != nil || hostHome == "" {
		t.Skip("no UserHomeDir available")
	}
	wantProjects := filepath.Join(hostHome, ".wolfepack", "projects")
	wantAudit := filepath.Join(hostHome, ".wolfepack", "gate0-tool-audit.jsonl")

	got := ensureGate0HostPathsBeforeSandbox([]string{"PATH=/usr/bin"})
	if v, c := findEnvEntry(got, "WOLFEPACK_PROJECTS_DIR"); c != 1 || v != wantProjects {
		t.Errorf("WOLFEPACK_PROJECTS_DIR = (%q, %d), want (%q, 1)", v, c, wantProjects)
	}
	if v, c := findEnvEntry(got, "WOLFEDEN_GATE0_AUDIT_LOG"); c != 1 || v != wantAudit {
		t.Errorf("WOLFEDEN_GATE0_AUDIT_LOG = (%q, %d), want (%q, 1)", v, c, wantAudit)
	}

	// Explicit caller overrides must be respected and never duplicated.
	custom := ensureGate0HostPathsBeforeSandbox([]string{
		"WOLFEPACK_PROJECTS_DIR=/custom/projects",
		"WOLFEPACK_GATE0_AUDIT_LOG=/custom/audit.jsonl",
	})
	if v, c := findEnvEntry(custom, "WOLFEPACK_PROJECTS_DIR"); c != 1 || v != "/custom/projects" {
		t.Errorf("custom WOLFEPACK_PROJECTS_DIR = (%q, %d), want (/custom/projects, 1)", v, c)
	}
	if _, c := findEnvEntry(custom, "WOLFEDEN_GATE0_AUDIT_LOG"); c != 0 {
		t.Errorf("expected no duplicate WOLFEDEN_GATE0_AUDIT_LOG when WOLFEPACK_GATE0_AUDIT_LOG is set, got %d", c)
	}
}

func TestGate0SecurityReviewHardeningWp8zf1(t *testing.T) {
	// MF-1: node --check must be an explicit allow-list — combined short flags
	// like -pe or any other flag after --check must be rejected.
	blocked := []string{
		"Bash(node --check -pe *)",
		"Bash(node --check -ep a.js)",
		"Bash(node --check --experimental-wasm-modules a.js)",
		"Bash(node --check)",
		"Bash(node.exe --check -r ./x.js a.js)",
		// MF-2: .wolfepack-tmp rules reject .., nested subdirs, and non-.py
		"Bash(python .wolfepack-tmp/../evil.py)",
		"Bash(python -B .wolfepack-tmp/../evil.py)",
		"Bash(python .wolfepack-tmp/sub/helper.py)",
		"Bash(python .wolfepack-tmp/*)",
		"Bash(python .wolfepack-tmp/script.sh)",
		"Bash(python .wolfepack-tmp)",
	}
	for _, pat := range blocked {
		if err := ValidateAllowedToolPattern(pat); err == nil {
			t.Errorf("expected ValidateAllowedToolPattern(%q) to reject, got nil", pat)
		}
	}

	// SF-5: unrelated tools whose name starts with `node` must not be misclassified.
	allowed := []string{
		"Bash(node --check *)",
		"Bash(node --check packages/wolfeden/js/app.js)",
		"Bash(node.exe --check *)",
		"Bash(python .wolfepack-tmp/*.py)",
		"Bash(python -B .wolfepack-tmp/*.py *)",
		"Bash(nodemon --version)",
	}
	for _, pat := range allowed {
		if err := ValidateAllowedToolPattern(pat); err != nil {
			t.Errorf("expected ValidateAllowedToolPattern(%q) to allow, got %v", pat, err)
		}
	}
}
