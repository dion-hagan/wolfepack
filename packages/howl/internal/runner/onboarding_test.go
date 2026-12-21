package runner

import (
	"runtime"
	"sort"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

func TestAllRegisteredModelsSatisfyOnboardingGate(t *testing.T) {
	if len(config.BuiltinRouteKeys) == 0 {
		t.Fatal("config.BuiltinRouteKeys is empty")
	}
	keys := make([]string, 0, len(config.BuiltinRouteKeys))
	for k := range config.BuiltinRouteKeys {
		keys = append(keys, k)
	}
	sort.Strings(keys)

	for _, model := range keys {
		model := model
		t.Run(model, func(t *testing.T) {
			if err := ValidateModelOnboarding(model); err != nil {
				t.Fatalf("ValidateModelOnboarding(%q) failed: %v", model, err)
			}

			// Guardrail gate: every model must respect Maintenance Mode without --force-model.
			if _, err := ApplyScopedGuardrails(model, "acceptEdits", "pup", "feature", true, false, config.LowSpendConfig{
				LowSpend:    true,
				Maintenance: true,
				Scope:       "global",
			}); err == nil {
				t.Errorf("model %q bypassed Maintenance Mode guardrail", model)
			}

			// Guardrail gate: every model must pass ApplyScopedGuardrails cleanly under normal mode.
			dec, err := ApplyScopedGuardrails(model, "acceptEdits", "pup", "feature", true, false, config.LowSpendConfig{})
			if err != nil {
				t.Fatalf("ApplyScopedGuardrails(%q) failed in normal mode: %v", model, err)
			}
			if strings.TrimSpace(dec.ResolvedModel) == "" {
				t.Errorf("ApplyScopedGuardrails(%q) returned empty ResolvedModel", model)
			}

			// Headless guardrail prompt injection applies uniformly regardless of model/transport.
			injected := applyHeadlessGuardrail("do task", "acceptEdits", "")
			if !strings.Contains(injected, "HEADLESS PUP GUARDRAIL") {
				t.Errorf("applyHeadlessGuardrail missing guardrail hint for %q", model)
			}
			if planPrompt := applyHeadlessGuardrail("review", "plan", ""); strings.Contains(planPrompt, "HEADLESS PUP GUARDRAIL") {
				t.Errorf("plan mode should not prepend write-tool guardrail hint for %q", model)
			}

			// Direct-Anthropic transport mapping must also map to a registered contract.
			directTransport := ModelTransport(model, true)
			if _, ok := TransportContracts[directTransport]; !ok {
				t.Errorf("ModelTransport(%q, true) = %q missing from TransportContracts", model, directTransport)
			}
		})
	}
}

func TestAgyPermissionModeGateNeverAutoApprovesRestrictedModes(t *testing.T) {
	for _, perm := range []string{"plan", "manual", "default", "PLAN", "Default"} {
		args := buildAgyCLIArgs("gemini-helium-high", perm, "", "hello")
		joined := strings.Join(args, " ")
		if strings.Contains(joined, "--dangerously-skip-permissions") {
			t.Errorf("buildAgyCLIArgs(perm=%q) must NOT pass --dangerously-skip-permissions: %v", perm, args)
		}
	}
	for _, perm := range []string{"acceptEdits", "auto"} {
		args := buildAgyCLIArgs("gemini-helium-high", perm, "", "hello")
		joined := strings.Join(args, " ")
		if !strings.Contains(joined, "--dangerously-skip-permissions") {
			t.Errorf("buildAgyCLIArgs(perm=%q) expected --dangerously-skip-permissions: %v", perm, args)
		}
	}
}

func TestBuildWorkerCmdWrapsCmdAndBatWithDisableAutoRunOnWindows(t *testing.T) {
	cmd := buildWorkerCmd(`C:\tools\fake-agy.cmd`, []string{"--model", "gemini-helium-high"}, true, false, false)
	if runtime.GOOS == "windows" {
		if len(cmd.Args) < 4 || !strings.EqualFold(cmd.Args[0], "cmd.exe") || cmd.Args[1] != "/d" || cmd.Args[2] != "/c" {
			t.Fatalf("Windows .cmd wrapper must run via cmd.exe /d /c, got args=%v", cmd.Args)
		}
	} else {
		if len(cmd.Args) == 0 || cmd.Args[0] != `C:\tools\fake-agy.cmd` {
			t.Fatalf("POSIX buildWorkerCmd unexpected args=%v", cmd.Args)
		}
	}
}
