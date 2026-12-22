package runner

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestResolveRunMaxTurnsWithModeBasaltBuilderVsCloudAndReviewer(t *testing.T) {
	cases := []struct {
		name     string
		maxTurns int
		explicit bool
		effort   string
		role     string
		model    string
		permMode string
		want     int
	}{
		// local-basalt Builder Pups default to 80 regardless of effort.
		{"local-basalt pup acceptEdits empty effort", DefaultMaxTurns, false, "", "pup", "local-basalt", "acceptEdits", DefaultBasaltBuilderMaxTurns},
		{"local-basalt pup acceptEdits max effort", DefaultMaxTurns, false, "max", "pup", "local-basalt", "acceptEdits", DefaultBasaltBuilderMaxTurns},
		{"local-basalt pup acceptEdits high effort", DefaultMaxTurns, false, "high", "pup", "local-basalt", "acceptEdits", DefaultBasaltBuilderMaxTurns},
		{"local-basalt worker default mode", DefaultMaxTurns, false, "", "worker", "local-basalt", "default", DefaultBasaltBuilderMaxTurns},
		{"basalt/ route pup", DefaultMaxTurns, false, "max", "pup", "basalt/qwen4-35b-a3b", "acceptEdits", DefaultBasaltBuilderMaxTurns},
		{"bare nvfp4 quant pup", DefaultMaxTurns, false, "", "", "Qwen4-35B-A3B-NVFP4", "acceptEdits", DefaultBasaltBuilderMaxTurns},
		{"local-basalt upgrades non-explicit 50 to 80", DefaultMaxTurnsEffortMax, false, "max", "pup", "local-basalt", "acceptEdits", DefaultBasaltBuilderMaxTurns},

		// local-basalt Reviewer, lead seats, & plan-mode Explorer keep tighter budgets.
		{"local-basalt reviewer max effort stays 50", DefaultMaxTurns, false, "max", "reviewer", "local-basalt", "plan", DefaultMaxTurnsEffortMax},
		{"local-basalt reviewer empty effort stays 30", DefaultMaxTurns, false, "", "reviewer", "local-basalt", "plan", DefaultMaxTurns},
		{"local-basalt beta seat empty effort stays 30", DefaultMaxTurns, false, "", "beta", "local-basalt", "acceptEdits", DefaultMaxTurns},
		{"local-basalt alpha seat max effort stays 50", DefaultMaxTurns, false, "max", "alpha", "local-basalt", "acceptEdits", DefaultMaxTurnsEffortMax},
		{"local-basalt plan explorer empty effort stays 30", DefaultMaxTurns, false, "", "pup", "local-basalt", "plan", DefaultMaxTurns},
		{"local-basalt plan explorer max effort stays 50", DefaultMaxTurns, false, "max", "pup", "local-basalt", "plan", DefaultMaxTurnsEffortMax},

		// OpenRouter Cloud Flash Builders (qwen4/deepseek/glm, 128k-262k ctx)
		// default to 70 regardless of effort, so Basalt spillover never starves.
		{"qwen4 builder empty effort gets 70", DefaultMaxTurns, false, "", "pup", "qwen4", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"qwen4 builder max effort still gets 70", DefaultMaxTurns, false, "max", "pup", "qwen4", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"qwen4 builder 50 budget upgrades to 70", DefaultMaxTurnsEffortMax, false, "max", "pup", "qwen4", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"qwen4 builder zero budget gets 70", 0, false, "", "pup", "qwen4", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"qwen4 builder empty role gets 70", DefaultMaxTurns, false, "", "", "qwen4", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"deepseek worker default perm mode gets 70", DefaultMaxTurns, false, "", "worker", "deepseek", "default", DefaultCloudFlashBuilderMaxTurns},
		{"glm builder max effort still gets 70", DefaultMaxTurns, false, "max", "pup", "glm", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"qwen4 route spelling builder gets 70", DefaultMaxTurns, false, "", "pup", "openrouter/qwen/qwen4-35b-a3b", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"deepseek [1m] mixed-case route builder gets 70", DefaultMaxTurns, false, "", "pup", "OpenRouter/deepseek/deepseek-v4.1-flash[1m]", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"glm [1m] route builder gets 70", DefaultMaxTurns, false, "", "pup", "openrouter/z-ai/glm-5.3-flash[1m]", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},

		// Cloud Flash non-builders keep the tight budgets: plan explorers,
		// reviewers, lead seats, glm-pro/frontier models, local-vllm & helium.
		{"qwen4 plan explorer empty effort stays 30", DefaultMaxTurns, false, "", "pup", "qwen4", "plan", DefaultMaxTurns},
		{"qwen4 plan explorer max effort stays 50", DefaultMaxTurnsEffortMax, false, "max", "pup", "qwen4", "plan", DefaultMaxTurnsEffortMax},
		{"qwen4 reviewer stays 30", DefaultMaxTurns, false, "", "reviewer", "qwen4", "plan", DefaultMaxTurns},
		{"qwen4 beta seat stays 30", DefaultMaxTurns, false, "", "beta", "qwen4", "acceptEdits", DefaultMaxTurns},
		{"glm-pro alias pup stays 30", DefaultMaxTurns, false, "", "pup", "glm-pro", "acceptEdits", DefaultMaxTurns},
		{"glm-5.4 route pup stays 30", DefaultMaxTurns, false, "", "pup", "openrouter/z-ai/glm-5.4", "acceptEdits", DefaultMaxTurns},
		{"helium builder empty effort stays 30", DefaultMaxTurns, false, "", "pup", "helium", "acceptEdits", DefaultMaxTurns},
		{"local-vllm builder empty effort stays 30", DefaultMaxTurns, false, "", "pup", "local-vllm", "acceptEdits", DefaultMaxTurns},
		{"local-vllm builder max effort stays 50", DefaultMaxTurns, false, "max", "pup", "local-vllm", "acceptEdits", DefaultMaxTurnsEffortMax},

		// glm-pro Reviewer stays at 12 even if caller passed 80 or 70 non-explicitly.
		{"glm-pro reviewer stays 12", DefaultMaxTurns, false, "medium", "reviewer", "glm-pro", "plan", DefaultReviewerGLMProMaxTurns},
		{"glm-pro reviewer drops auto 80 to 12", DefaultBasaltBuilderMaxTurns, false, "max", "reviewer", "glm-pro", "plan", DefaultReviewerGLMProMaxTurns},
		{"glm-pro reviewer drops auto 70 to 12", DefaultCloudFlashBuilderMaxTurns, false, "max", "reviewer", "glm-pro", "plan", DefaultReviewerGLMProMaxTurns},

		// Spillover / engine-flip: non-explicit 80 lands on the Cloud Flash 70
		// default for qwen4/deepseek/glm and drops back for every other model.
		{"spilled to qwen4 empty effort lands 80 on 70", DefaultBasaltBuilderMaxTurns, false, "", "pup", "qwen4", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"spilled to qwen4 max effort lands 80 on 70", DefaultBasaltBuilderMaxTurns, false, "max", "pup", "qwen4", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"spilled to deepseek high effort lands 80 on 70", DefaultBasaltBuilderMaxTurns, false, "high", "pup", "deepseek", "acceptEdits", DefaultCloudFlashBuilderMaxTurns},
		{"flipped to local-vllm max effort drops 80 to 50", DefaultBasaltBuilderMaxTurns, false, "max", "pup", "local-vllm", "acceptEdits", DefaultMaxTurnsEffortMax},
		{"spilled from cloud flash to helium drops auto 70 to 30", DefaultCloudFlashBuilderMaxTurns, false, "", "pup", "helium", "acceptEdits", DefaultMaxTurns},
		{"spilled from cloud flash to local-vllm drops auto 70 to 30", DefaultCloudFlashBuilderMaxTurns, false, "", "pup", "local-vllm", "acceptEdits", DefaultMaxTurns},

		// Explicit overrides always win, clamped to hard safety ceiling (120).
		{"local-basalt explicit 45 wins", 45, true, "max", "pup", "local-basalt", "acceptEdits", 45},
		{"local-basalt explicit 30 beats auto 80", 30, true, "max", "pup", "local-basalt", "acceptEdits", 30},
		{"local-basalt explicit 110 allowed under ceiling", 110, true, "max", "pup", "local-basalt", "acceptEdits", 110},
		{"local-basalt explicit 120 exact ceiling", MaxTurnsHardCeiling, true, "max", "pup", "local-basalt", "acceptEdits", MaxTurnsHardCeiling},
		{"local-basalt explicit 250 clamped to 120", 250, true, "max", "pup", "local-basalt", "acceptEdits", MaxTurnsHardCeiling},
		{"cloud explicit 999 clamped to 120", 999, true, "max", "pup", "qwen4", "acceptEdits", MaxTurnsHardCeiling},
		{"cloud flash explicit 60 wins", 60, true, "", "pup", "qwen4", "acceptEdits", 60},
		{"qwen4 non-explicit 65 preserved", 65, false, "", "pup", "qwen4", "acceptEdits", 65},
		{"explicit non-positive falls back to 30", 0, true, "max", "pup", "local-basalt", "acceptEdits", DefaultMaxTurns},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := ResolveRunMaxTurnsWithMode(tc.maxTurns, tc.explicit, tc.effort, tc.role, tc.model, tc.permMode)
			if got != tc.want {
				t.Errorf("ResolveRunMaxTurnsWithMode(%d, %v, %q, %q, %q, %q) = %d, want %d",
					tc.maxTurns, tc.explicit, tc.effort, tc.role, tc.model, tc.permMode, got, tc.want)
			}
		})
	}
}

func TestIsCloudFlashModelAndBuilderRun(t *testing.T) {
	modelCases := []struct {
		model string
		want  bool
	}{
		{"qwen4", true},
		{"deepseek", true},
		{"glm", true},
		{"  qwen4  ", true},
		{"QWEN4", true},
		{"openrouter/qwen/qwen4-35b-a3b", true},
		{"openrouter/deepseek/deepseek-v4.1-flash", true},
		{"openrouter/z-ai/glm-5.3-flash", true},
		{"OpenRouter/deepseek/deepseek-v4.1-flash[1m]", true},
		{"openrouter/z-ai/glm-5.3-flash[1m]", true},
		// glm-pro, GLM-5.4 and every other platform stay out of the Cloud Flash pack.
		{"glm-pro", false},
		{"openrouter/z-ai/glm-5.4", false},
		{"openrouter/z-ai/glm-5.4[1m]", false},
		{"local-basalt", false},
		{"basalt/qwen4-35b-a3b", false},
		{"qwen4-35b-a3b-nvfp4", false},
		{"local-vllm", false},
		{"helium", false},
		{"", false},
	}
	for _, tc := range modelCases {
		if got := IsCloudFlashModel(tc.model); got != tc.want {
			t.Errorf("IsCloudFlashModel(%q) = %v, want %v", tc.model, got, tc.want)
		}
	}

	runCases := []struct {
		name     string
		role     string
		model    string
		permMode string
		want     bool
	}{
		{"pup on qwen4 acceptEdits", "pup", "qwen4", "acceptEdits", true},
		{"empty role counts as builder pup", "", "deepseek", "", true},
		{"worker on glm default mode", "worker", "glm", "default", true},
		{"plan explorer stays out", "pup", "qwen4", "plan", false},
		{"reviewer stays out", "reviewer", "qwen4", "plan", false},
		{"alpha seat stays out", "alpha", "qwen4", "acceptEdits", false},
		{"beta seat stays out", "beta", "deepseek", "acceptEdits", false},
		{"wolfe seat stays out", "wolfe", "glm", "acceptEdits", false},
		{"manager seat stays out", "manager", "qwen4", "acceptEdits", false},
		{"den_lead seat stays out", "den_lead", "deepseek", "acceptEdits", false},
		{"glm-pro pup stays out", "pup", "glm-pro", "acceptEdits", false},
		{"basalt builder is not cloud flash", "pup", "local-basalt", "acceptEdits", false},
		{"helium builder stays out", "pup", "helium", "acceptEdits", false},
	}
	for _, tc := range runCases {
		if got := IsCloudFlashBuilderRun(tc.role, tc.model, tc.permMode); got != tc.want {
			t.Errorf("%s: IsCloudFlashBuilderRun(%q, %q, %q) = %v, want %v", tc.name, tc.role, tc.model, tc.permMode, got, tc.want)
		}
	}
}

func TestResolveBuilderEffortDefaults(t *testing.T) {
	cases := []struct {
		name     string
		model    string
		role     string
		effort   string
		permMode string
		want     string
	}{
		// $0 local-basalt builders keep the "max" effort parity anchor.
		{"basalt builder empty effort gets max", "local-basalt", "pup", "", "acceptEdits", "max"},
		{"basalt route empty role gets max", "basalt/qwen4-35b-a3b", "", "", "default", "max"},
		// Cloud Flash builders get "high" first-class parity.
		{"qwen4 builder empty effort gets high", "qwen4", "pup", "", "acceptEdits", "high"},
		{"deepseek builder empty effort gets high", "deepseek", "pup", "", "acceptEdits", "high"},
		{"glm worker empty perm mode gets high", "glm", "worker", "", "", "high"},
		{"qwen4 route spelling gets high", "openrouter/qwen/qwen4-35b-a3b", "pup", "", "acceptEdits", "high"},
		{"glm [1m] route gets high", "openrouter/z-ai/glm-5.3-flash[1m]", "pup", "", "acceptEdits", "high"},
		// Explicit effort is never overridden.
		{"qwen4 explicit low preserved", "qwen4", "pup", "low", "acceptEdits", "low"},
		{"qwen4 explicit max preserved", "qwen4", "pup", "max", "acceptEdits", "max"},
		{"basalt explicit high preserved", "local-basalt", "pup", "high", "acceptEdits", "high"},
		// Non-builder seats and plan explorers are untouched.
		{"qwen4 plan explorer untouched", "OpenRouter/deepseek/deepseek-v4.1-flash[1m]", "pup", "", "plan", ""},
		{"basalt plan explorer untouched", "local-basalt", "pup", "", "plan", ""},
		{"qwen4 reviewer untouched", "qwen4", "reviewer", "", "plan", ""},
		{"glm-pro reviewer untouched", "glm-pro", "reviewer", "", "plan", ""},
		{"basalt alpha seat untouched", "local-basalt", "alpha", "", "acceptEdits", ""},
		{"qwen4 beta seat untouched", "qwen4", "beta", "", "acceptEdits", ""},
		{"qwen4 wolfe seat untouched", "qwen4", "wolfe", "", "acceptEdits", ""},
		// Other platforms keep the empty effort so CLI defaults still apply.
		{"glm-pro pup untouched", "glm-pro", "pup", "", "acceptEdits", ""},
		{"helium builder untouched", "helium", "pup", "", "acceptEdits", ""},
		{"local-vllm builder untouched", "local-vllm", "pup", "", "acceptEdits", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := ResolveBuilderEffortDefaults(tc.model, tc.role, tc.effort, tc.permMode); got != tc.want {
				t.Errorf("ResolveBuilderEffortDefaults(%q, %q, %q, %q) = %q, want %q",
					tc.model, tc.role, tc.effort, tc.permMode, got, tc.want)
			}
		})
	}
}

func TestApplyTurnBudgetPacingHint(t *testing.T) {
	const body = "Implement helper."

	fresh := ApplyTurnBudgetPacingHint(body, "acceptEdits", "pup", "", 80)
	if !strings.Contains(fresh, "[TURN-BUDGET PACING (max 80 turns):") {
		t.Fatalf("expected pacing hint with max 80 turns, got: %q", fresh)
	}
	if !strings.Contains(fresh, "STATUS: BLOCKED") {
		t.Errorf("pacing hint must preserve 2-try STATUS: BLOCKED rule: %q", fresh)
	}
	if !strings.HasSuffix(fresh, body) {
		t.Errorf("pacing hint must be prepended before body: %q", fresh)
	}

	// Idempotent when called twice.
	if again := ApplyTurnBudgetPacingHint(fresh, "acceptEdits", "pup", "", 80); again != fresh {
		t.Errorf("expected idempotent pacing hint injection")
	}

	// Skipped for plan mode, reviewers, lead seats, resumed runs, and non-positive budgets.
	if got := ApplyTurnBudgetPacingHint(body, "plan", "pup", "", 80); got != body {
		t.Errorf("expected no pacing hint in plan mode, got %q", got)
	}
	for _, nonBuilderRole := range []string{"reviewer", "alpha", "beta", "wolfe", "manager", "den_lead"} {
		if got := ApplyTurnBudgetPacingHint(body, "acceptEdits", nonBuilderRole, "", 80); got != body {
			t.Errorf("expected no pacing hint for role=%q, got %q", nonBuilderRole, got)
		}
	}
	if got := ApplyTurnBudgetPacingHint(body, "acceptEdits", "pup", "sess-1", 80); got != body {
		t.Errorf("expected no pacing hint on resume, got %q", got)
	}
	if got := ApplyTurnBudgetPacingHint(body, "acceptEdits", "pup", "", 0); got != body {
		t.Errorf("expected no pacing hint for zero budget, got %q", got)
	}
}

func TestRunLocalBasaltBuilderPasses80TurnsAndDropsOnSpillover(t *testing.T) {
	writeArgRecordingCCR := func(t *testing.T, dir string) (string, string) {
		t.Helper()
		argsFile := filepath.Join(dir, "ccr-args.txt")
		var scriptPath, body string
		if runtime.GOOS == "windows" {
			scriptPath = filepath.Join(dir, "fake-ccr-mt.cmd")
			body = "@echo off\r\n" +
				"echo %*>>\"" + argsFile + "\"\r\n" +
				"echo {\"type\":\"result\",\"subtype\":\"success\",\"result\":\"build ok\"}\r\n"
		} else {
			scriptPath = filepath.Join(dir, "fake-ccr-mt.sh")
			body = "#!/bin/sh\n" +
				"echo \"$*\" >> \"" + argsFile + "\"\n" +
				"echo '{\"type\":\"result\",\"subtype\":\"success\",\"result\":\"build ok\"}'\n"
		}
		if err := os.WriteFile(scriptPath, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return scriptPath, argsFile
	}

	t.Run("local-basalt builder gets --max-turns 80, records meta.max_turns, and injects pacing hint", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, argsFile := writeArgRecordingCCR(t, tmp)

		res, err := Run(Options{
			Model:          "local-basalt",
			ModelExplicit:  true,
			Role:           "pup",
			PermissionMode: "acceptEdits",
			Effort:         "max",
			Task:           "Edit foo.go and run tests",
			Cwd:            tmp,
			RunID:          "run-basalt-builder-80",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			CCRBinary:      fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}

		argsRaw, err := os.ReadFile(argsFile)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(argsRaw), "--max-turns 80") {
			t.Errorf("CLI args missing --max-turns 80: %s", string(argsRaw))
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.MaxTurns != DefaultBasaltBuilderMaxTurns {
			t.Errorf("meta.max_turns = %d, want %d", loaded.MaxTurns, DefaultBasaltBuilderMaxTurns)
		}
		evRaw, err := os.ReadFile(res.EventsPath)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(evRaw), "TURN-BUDGET PACING (max 80 turns)") {
			t.Errorf("events missing pacing hint: %s", string(evRaw))
		}
	})

	t.Run("local-basalt builder spilled over to cloud flash lands on 70 turns and high effort", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, argsFile := writeArgRecordingCCR(t, tmp)
		fleetPath := filepath.Join(tmp, "fleet-policy.json")
		if err := os.WriteFile(fleetPath, []byte(`{"max_basalt_builders": 1, "builder_spillover_policy": "spillover", "local_basalt_spillover_chain": ["qwen4"]}`), 0o644); err != nil {
			t.Fatal(err)
		}

		hold, serr := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
			RunsDir:     runsDir,
			RunID:       "held-builder-1",
			Model:       "local-basalt",
			Role:        "pup",
			TotalCap:    4,
			BuilderCap:  1,
			ReviewerCap: 2,
		})
		if serr != nil || !hold.Acquired {
			t.Fatalf("failed to hold builder slot: %+v err=%v", hold, serr)
		}
		defer hold.Lease.Release()

		res, err := Run(Options{
			Model:            "local-basalt",
			ModelExplicit:    true,
			Role:             "pup",
			PermissionMode:   "acceptEdits",
			Effort:           "",
			MaxTurns:         DefaultBasaltBuilderMaxTurns, // simulates CLI pre-resolution
			MaxTurnsExplicit: false,
			Task:             "Spilled builder task",
			Cwd:              tmp,
			RunID:            "run-basalt-builder-spilled",
			RunsDir:          runsDir,
			ClaudeHome:       filepath.Dir(cfgPath),
			WolfedenCfg:      cfgPath,
			FleetPolicyCfg:   fleetPath,
			CCRBinary:        fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}

		argsRaw, err := os.ReadFile(argsFile)
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(argsRaw), "--max-turns 70") {
			t.Errorf("spilled cloud flash builder should land on --max-turns 70, got: %s", string(argsRaw))
		}
		if !strings.Contains(string(argsRaw), "--effort high") {
			t.Errorf("spilled cloud flash builder should run --effort high, got: %s", string(argsRaw))
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "qwen4" || loaded.MaxTurns != DefaultCloudFlashBuilderMaxTurns {
			t.Errorf("meta model=%q max_turns=%d, want qwen4 / %d", loaded.Model, loaded.MaxTurns, DefaultCloudFlashBuilderMaxTurns)
		}
		if loaded.Effort == nil || *loaded.Effort != "high" {
			t.Errorf("meta effort = %v, want high", loaded.Effort)
		}
	})
}
