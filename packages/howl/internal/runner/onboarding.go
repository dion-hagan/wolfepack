package runner

import (
	"fmt"
	"os/exec"
	"runtime"
	"strings"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)

// TransportContract describes the mandatory WolfePack invariants every runner
// transport must satisfy before a model using it can be onboarded.
type TransportContract struct {
	ID                        string
	StandingRulesTarget       string
	InheritsHeadlessGuardrail bool
	NoFlashHideWindow         bool
	EnforcesPermissionMode    bool
	EnforcesCapAndGuardrails  bool
}

// TransportContracts is the canonical registry of runner transports and the
// invariants enforced for each one. Newly added transports must register here
// and pass the parameterized onboarding gate in onboarding_test.go.
var TransportContracts = map[string]TransportContract{
	"agy_cli": {
		ID:                        "agy_cli",
		StandingRulesTarget:       "~/.gemini/config/plugins/wolfepack/rules/AGENTS.md",
		InheritsHeadlessGuardrail: true,
		NoFlashHideWindow:         true,
		EnforcesPermissionMode:    true,
		EnforcesCapAndGuardrails:  true,
	},
	"claude_cli": {
		ID:                        "claude_cli",
		StandingRulesTarget:       "~/.claude/rules/wolfepack-standing-rules.md",
		InheritsHeadlessGuardrail: true,
		NoFlashHideWindow:         true,
		EnforcesPermissionMode:    true,
		EnforcesCapAndGuardrails:  true,
	},
	"direct_anthropic": {
		ID:                        "direct_anthropic",
		StandingRulesTarget:       "~/.claude/rules/wolfepack-standing-rules.md",
		InheritsHeadlessGuardrail: true,
		NoFlashHideWindow:         true,
		EnforcesPermissionMode:    true,
		EnforcesCapAndGuardrails:  true,
	},
	"lan_compute": {
		ID:                        "lan_compute",
		StandingRulesTarget:       "~/.claude/rules/wolfepack-standing-rules.md",
		InheritsHeadlessGuardrail: true,
		NoFlashHideWindow:         true,
		EnforcesPermissionMode:    true,
		EnforcesCapAndGuardrails:  true,
	},
	"ccr": {
		ID:                        "ccr",
		StandingRulesTarget:       "~/.claude/rules/wolfepack-standing-rules.md",
		InheritsHeadlessGuardrail: true,
		NoFlashHideWindow:         true,
		EnforcesPermissionMode:    true,
		EnforcesCapAndGuardrails:  true,
	},
}

// ModelTransport returns the canonical howl runner transport key for model
// ("agy_cli", "claude_cli", or "ccr"). When directAnthropic is true, non-native
// routes execute via "direct_anthropic" instead of "ccr".
func ModelTransport(model string, directAnthropic bool) string {
	resolved := ResolveModel(model)
	if IsNativeAgyModel(model) || IsNativeAgyModel(resolved) {
		return "agy_cli"
	}
	if IsNativeClaudeModel(model) || IsNativeClaudeModel(resolved) {
		return "claude_cli"
	}
	if IsLANM4Model(model) || IsLANM4Model(resolved) {
		return "lan_compute"
	}
	if directAnthropic {
		return "direct_anthropic"
	}
	return "ccr"
}

// ValidateModelOnboarding verifies that model satisfies WolfePack's shared
// onboarding contract (valid route, recognized platform, registered transport
// with standing rules, headless guardrail, no-flash wrapper, and permission
// mode enforcement).
func ValidateModelOnboarding(model string) error {
	if !IsValidModel(model) {
		return fmt.Errorf("model %q is not accepted by IsValidModel", model)
	}
	resolved := strings.TrimSpace(ResolveModel(model))
	if resolved == "" {
		return fmt.Errorf("model %q resolved to an empty route", model)
	}
	plat := ModelPlatform(model)
	if plat == "" {
		return fmt.Errorf("model %q has no ModelPlatform mapping", model)
	}
	transport := ModelTransport(model, false)
	contract, ok := TransportContracts[transport]
	if !ok {
		return fmt.Errorf("model %q maps to unregistered transport %q", model, transport)
	}
	if strings.TrimSpace(contract.StandingRulesTarget) == "" {
		return fmt.Errorf("transport %q missing StandingRulesTarget", transport)
	}
	if !contract.InheritsHeadlessGuardrail {
		return fmt.Errorf("transport %q does not inherit headless guardrail", transport)
	}
	if !contract.NoFlashHideWindow {
		return fmt.Errorf("transport %q does not enforce Windows no-flash HideWindow", transport)
	}
	if !contract.EnforcesPermissionMode {
		return fmt.Errorf("transport %q does not enforce permission_mode", transport)
	}
	if !contract.EnforcesCapAndGuardrails {
		return fmt.Errorf("transport %q does not enforce cap/low-spend guardrails", transport)
	}
	// Native agy models must resolve to an explicit gemini-helium-* or gemini-4-neon-* slug.
	if transport == "agy_cli" {
		if slug := ResolveAgyCLIModel(model, "high"); !isQualifiedAgySlug(slug) {
			return fmt.Errorf("native agy model %q resolved to unexpected agy slug %q", model, slug)
		}
	}
	// Native Claude models must resolve to an explicit CLI alias (opus/sonnet/haiku).
	if transport == "claude_cli" {
		if cli := NativeClaudeCLIModel(model); cli == "" {
			return fmt.Errorf("native claude model %q missing NativeClaudeCLIModel mapping", model)
		}
	}
	// Built-in route keys must map cleanly to a known platform key.
	if _, builtin := config.BuiltinRouteKeys[model]; builtin {
		switch plat {
		case "claude", "antigravity", "codex", "openrouter", "local-basalt", "local-vllm", "lan-m4":
		default:
			return fmt.Errorf("builtin model %q mapped to unknown platform %q", model, plat)
		}
	}
	return nil
}

// buildWorkerCmd constructs the worker CLI exec.Cmd for any howl transport
// (native agy, native claude, direct-Anthropic, or CCR) and applies Windows
// no-flash console hiding unconditionally. On Windows, `.cmd` / `.bat` wrappers
// run via `cmd.exe /d /c` so AutoRun registry entries never fire or flash.
func buildWorkerCmd(binPath string, fullArgs []string, nativeAgy, nativeClaude, directAnthropic bool) *exec.Cmd {
	var cmd *exec.Cmd
	if runtime.GOOS == "windows" {
		lower := strings.ToLower(binPath)
		if strings.HasSuffix(lower, ".cmd") || ((nativeClaude || directAnthropic || nativeAgy) && strings.HasSuffix(lower, ".bat")) {
			cmd = exec.Command("cmd.exe", append([]string{"/d", "/c", binPath}, fullArgs...)...)
		} else {
			cmd = exec.Command(binPath, fullArgs...)
		}
	} else {
		cmd = exec.Command(binPath, fullArgs...)
	}
	procutil.HideWindow(cmd)
	return cmd
}
