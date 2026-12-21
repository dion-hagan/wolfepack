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

		// Cloud Builders & local-vllm (64k ctx) stay on 30 / 50.
		{"qwen4 builder empty effort stays 30", DefaultMaxTurns, false, "", "pup", "qwen4", "acceptEdits", DefaultMaxTurns},
		{"qwen4 builder max effort stays 50", DefaultMaxTurns, false, "max", "pup", "qwen4", "acceptEdits", DefaultMaxTurnsEffortMax},
		{"deepseek builder empty effort stays 30", DefaultMaxTurns, false, "", "pup", "deepseek", "acceptEdits", DefaultMaxTurns},
		{"glm builder max effort stays 50", DefaultMaxTurns, false, "max", "pup", "glm", "acceptEdits", DefaultMaxTurnsEffortMax},
		{"helium builder empty effort stays 30", DefaultMaxTurns, false, "", "pup", "helium", "acceptEdits", DefaultMaxTurns},
		{"local-vllm builder empty effort stays 30", DefaultMaxTurns, false, "", "pup", "local-vllm", "acceptEdits", DefaultMaxTurns},
		{"local-vllm builder max effort stays 50", DefaultMaxTurns, false, "max", "pup", "local-vllm", "acceptEdits", DefaultMaxTurnsEffortMax},

		// glm-pro Reviewer stays at 25 even if caller passed 80 non-explicitly.
		{"glm-pro reviewer stays 25", DefaultMaxTurns, false, "medium", "reviewer", "glm-pro", "plan", DefaultReviewerGLMProMaxTurns},
		{"glm-pro reviewer drops auto 80 to 25", DefaultBasaltBuilderMaxTurns, false, "max", "reviewer", "glm-pro", "plan", DefaultReviewerGLMProMaxTurns},

		// Spillover / engine-flip downgrade: non-explicit 80 drops back when model leaves local-basalt.
		{"spilled to qwen4 empty effort drops 80 to 30", DefaultBasaltBuilderMaxTurns, false, "", "pup", "qwen4", "acceptEdits", DefaultMaxTurns},
		{"spilled to qwen4 max effort drops 80 to 50", DefaultBasaltBuilderMaxTurns, false, "max", "pup", "qwen4", "acceptEdits", DefaultMaxTurnsEffortMax},
		{"flipped to local-vllm max effort drops 80 to 50", DefaultBasaltBuilderMaxTurns, false, "max", "pup", "local-vllm", "acceptEdits", DefaultMaxTurnsEffortMax},

		// Explicit overrides always win, clamped to hard safety ceiling (120).
		{"local-basalt explicit 45 wins", 45, true, "max", "pup", "local-basalt", "acceptEdits", 45},
		{"local-basalt explicit 30 beats auto 80", 30, true, "max", "pup", "local-basalt", "acceptEdits", 30},
		{"local-basalt explicit 110 allowed under ceiling", 110, true, "max", "pup", "local-basalt", "acceptEdits", 110},
		{"local-basalt explicit 120 exact ceiling", MaxTurnsHardCeiling, true, "max", "pup", "local-basalt", "acceptEdits", MaxTurnsHardCeiling},
		{"local-basalt explicit 250 clamped to 120", 250, true, "max", "pup", "local-basalt", "acceptEdits", MaxTurnsHardCeiling},
		{"cloud explicit 999 clamped to 120", 999, true, "max", "pup", "qwen4", "acceptEdits", MaxTurnsHardCeiling},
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

	t.Run("local-basalt builder spilled over to cloud drops max-turns from 80 to cloud default", func(t *testing.T) {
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
		if !strings.Contains(string(argsRaw), "--max-turns 30") {
			t.Errorf("spilled cloud builder should drop back to --max-turns 30, got: %s", string(argsRaw))
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "qwen4" || loaded.MaxTurns != DefaultMaxTurns {
			t.Errorf("meta model=%q max_turns=%d, want qwen4 / %d", loaded.Model, loaded.MaxTurns, DefaultMaxTurns)
		}
	})
}
