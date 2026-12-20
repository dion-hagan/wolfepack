package runner

import (
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

func TestResolveReviewerDefaultsAndMaxTurns(t *testing.T) {
	t.Run("glm-pro reviewer defaults empty effort to medium and max-turns to 25", func(t *testing.T) {
		for _, model := range []string{"glm-pro", "OpenRouter/z-ai/glm-5.4"} {
			eff, warns := ResolveReviewerDefaults(model, "reviewer", "", false)
			if eff != "medium" {
				t.Errorf("%s: effort = %q, want medium", model, eff)
			}
			if len(warns) != 0 {
				t.Errorf("%s: unexpected warnings: %v", model, warns)
			}
			turns := ResolveRunMaxTurns(DefaultMaxTurns, false, eff, "reviewer", model)
			if turns != 25 {
				t.Errorf("%s: maxTurns = %d, want 25", model, turns)
			}
			// Even if caller passed 50 (non-explicit), glm-pro reviewer drops to 25.
			turns50 := ResolveRunMaxTurns(DefaultMaxTurnsEffortMax, false, "max", "reviewer", model)
			if turns50 != 25 {
				t.Errorf("%s: non-explicit 50 maxTurns = %d, want 25", model, turns50)
			}
			// Explicit --max-turns wins.
			turnsExp := ResolveRunMaxTurns(40, true, eff, "reviewer", model)
			if turnsExp != 40 {
				t.Errorf("%s: explicit maxTurns = %d, want 40", model, turnsExp)
			}
		}
	})

	t.Run("glm-pro reviewer clamps max to medium with warning unless forceModel", func(t *testing.T) {
		eff, warns := ResolveReviewerDefaults("glm-pro", "reviewer", "max", false)
		if eff != "medium" {
			t.Errorf("effort = %q, want medium", eff)
		}
		if len(warns) != 1 || !strings.Contains(warns[0], "Clamped --effort max -> medium") {
			t.Errorf("warnings = %v, want clamp warning", warns)
		}

		// --force-model bypasses the clamp.
		effForced, warnsForced := ResolveReviewerDefaults("glm-pro", "reviewer", "max", true)
		if effForced != "max" || len(warnsForced) != 0 {
			t.Errorf("forced = (%q, %v), want (max, nil)", effForced, warnsForced)
		}

		// Explicit --effort high is allowed for deep security audits.
		effHigh, warnsHigh := ResolveReviewerDefaults("glm-pro", "reviewer", "high", false)
		if effHigh != "high" || len(warnsHigh) != 0 {
			t.Errorf("high = (%q, %v), want (high, nil)", effHigh, warnsHigh)
		}
	})

	t.Run("local-basalt reviewer preserves max effort default and 50 turns", func(t *testing.T) {
		eff, warns := ResolveReviewerDefaults("local-basalt", "reviewer", "", false)
		if eff != "max" || len(warns) != 0 {
			t.Errorf("local-basalt reviewer = (%q, %v), want (max, nil)", eff, warns)
		}
		turns := ResolveRunMaxTurns(DefaultMaxTurns, false, eff, "reviewer", "local-basalt")
		if turns != 50 {
			t.Errorf("local-basalt reviewer maxTurns = %d, want 50", turns)
		}
	})

	t.Run("non-reviewer roles keep existing behavior", func(t *testing.T) {
		eff, warns := ResolveReviewerDefaults("glm-pro", "pup", "max", false)
		if eff != "max" || len(warns) != 0 {
			t.Errorf("pup on glm-pro = (%q, %v), want (max, nil)", eff, warns)
		}
		turns := ResolveRunMaxTurns(DefaultMaxTurns, false, "max", "pup", "glm-pro")
		if turns != 50 {
			t.Errorf("pup max effort turns = %d, want 50", turns)
		}
	})
}

func TestSelectReviewerRouteTiering(t *testing.T) {
	capCfg := config.LocalBasaltCapConfig{
		MaxConcurrent: 4,
		MaxBuilders:   2,
		MaxReviewers:  2,
	}

	withMockDiff := func(t *testing.T, stats ReviewDiffStats) {
		t.Helper()
		orig := inspectReviewDiff
		inspectReviewDiff = func(cwd string) ReviewDiffStats { return stats }
		t.Cleanup(func() { inspectReviewDiff = orig })
	}

	t.Run("routine small diff routes to local-basalt even with reviewer-brief checklist boilerplate", func(t *testing.T) {
		_, runsDir, _ := newBasaltRunEnv(t)
		withMockDiff(t, ReviewDiffStats{
			Files:        []string{"docs/author-guide.md", "packages/howl/internal/theme/theme.go"},
			AddedLines:   80,
			DeletedLines: 20,
			Source:       "working_tree",
		})

		// Multi-line brief boilerplate routinely mentions secrets/security/migrations
		// in checklist bullets; only the label & first heading/line plus real git diff
		// paths should trigger deep routing.
		briefWithBoilerplate := "# Brief 4: Docs & copy check\n\n" +
			"Checklist:\n" +
			"- Verify no secrets or .env leaks.\n" +
			"- Flag any security or migration regressions.\n"

		got := SelectReviewerRoute(Options{
			Model:      "auto",
			Role:       "reviewer",
			Label:      "P2 docs and theme polish",
			ReviewTier: "auto",
		}, runsDir, capCfg, briefWithBoilerplate)
		if got.Model != "local-basalt" || got.ReviewTier != "routine" {
			t.Fatalf("got = %+v, want local-basalt / routine", got)
		}
		if !strings.HasPrefix(got.ReviewRouteReason, "routine_diff_basalt_free:") {
			t.Errorf("reason = %q, want routine_diff_basalt_free:*", got.ReviewRouteReason)
		}
	})

	t.Run("routine diff falls back to glm-pro when Basalt reviewer slots are full", func(t *testing.T) {
		_, runsDir, _ := newBasaltRunEnv(t)
		for i := 1; i <= 2; i++ {
			o, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
				RunsDir: runsDir, RunID: "busy-rev-" + string(rune('0'+i)), Model: "local-basalt", Role: "reviewer",
				TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
			})
			if err != nil || !o.Acquired {
				t.Fatalf("pre-hold rev %d failed: %+v %v", i, o, err)
			}
			t.Cleanup(o.Lease.Release)
		}
		withMockDiff(t, ReviewDiffStats{
			Files:      []string{"README.md"},
			AddedLines: 10,
			Source:     "working_tree",
		})

		got := SelectReviewerRoute(Options{
			Model: "auto", Role: "reviewer", Label: "P3 README typo",
		}, runsDir, capCfg, "Review typo fix")
		if got.Model != "glm-pro" || got.ReviewTier != "deep" {
			t.Fatalf("got = %+v, want glm-pro / deep", got)
		}
		if got.ReviewRouteReason != "routine_diff_basalt_reviewer_slots_full" {
			t.Errorf("reason = %q, want routine_diff_basalt_reviewer_slots_full", got.ReviewRouteReason)
		}
	})

	t.Run("high-risk paths, sizes, binary diffs and P0/P1 keywords route to deep glm-pro", func(t *testing.T) {
		_, runsDir, _ := newBasaltRunEnv(t)
		cases := []struct {
			name       string
			label      string
			task       string
			diff       ReviewDiffStats
			wantReason string
		}{
			{
				name:       "P1 label keyword",
				label:      "Review P1 bead wp-4yc.7",
				diff:       ReviewDiffStats{Files: []string{"README.md"}, AddedLines: 5},
				wantReason: "high_risk_keyword:p1",
			},
			{
				name:       "security task keyword",
				task:       "Audit security boundary for token handling",
				diff:       ReviewDiffStats{Files: []string{"README.md"}, AddedLines: 5},
				wantReason: "high_risk_keyword:security",
			},
			{
				name:       "more than 3 files",
				diff:       ReviewDiffStats{Files: []string{"a.txt", "b.txt", "c.txt", "d.txt"}, AddedLines: 20},
				wantReason: "diff_files_exceeds_3:4",
			},
			{
				name:       "more than 250 LOC",
				diff:       ReviewDiffStats{Files: []string{"a.go"}, AddedLines: 180, DeletedLines: 80},
				wantReason: "diff_loc_exceeds_250:260",
			},
			{
				name:       "auth path",
				diff:       ReviewDiffStats{Files: []string{"pkg/auth/session.go"}, AddedLines: 15},
				wantReason: "high_risk_path:pkg/auth/session.go",
			},
			{
				name:       "migration path",
				diff:       ReviewDiffStats{Files: []string{"migrations/0042_add_idx.sql"}, AddedLines: 10},
				wantReason: "high_risk_path:migrations/0042_add_idx.sql",
			},
			{
				name:       "core runner.go path",
				diff:       ReviewDiffStats{Files: []string{"packages/howl/internal/runner/runner.go"}, AddedLines: 12},
				wantReason: "high_risk_path:packages/howl/internal/runner/runner.go",
			},
			{
				name:       "binary diff",
				diff:       ReviewDiffStats{Files: []string{"assets/logo.png"}, HasBinary: true},
				wantReason: "binary_diff",
			},
			{
				name:       "empty diff",
				diff:       ReviewDiffStats{Files: nil},
				wantReason: "no_git_diff_detected",
			},
		}

		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				withMockDiff(t, tc.diff)
				got := SelectReviewerRoute(Options{
					Model: "auto", Role: "reviewer", Label: tc.label, ReviewTier: "auto",
				}, runsDir, capCfg, tc.task)
				if got.Model != "glm-pro" || got.ReviewTier != "deep" {
					t.Fatalf("got = %+v, want glm-pro / deep", got)
				}
				if got.ReviewRouteReason != tc.wantReason {
					t.Errorf("reason = %q, want %q", got.ReviewRouteReason, tc.wantReason)
				}
			})
		}
	})
}

func TestRunSmartReviewerRoutingAndArgVerification(t *testing.T) {
	// Write a tiny recording CCR stub that dumps all CLI args so we can assert
	// exact --model, --effort, and --max-turns forwarded to the worker CLI.
	writeArgRecordingCCR := func(t *testing.T, dir string) (string, string) {
		t.Helper()
		argsFile := filepath.Join(dir, "ccr-args.txt")
		var scriptPath, body string
		if runtime.GOOS == "windows" {
			scriptPath = filepath.Join(dir, "fake-ccr-args.cmd")
			body = "@echo off\r\n" +
				"echo %*>>\"" + argsFile + "\"\r\n" +
				"echo {\"type\":\"result\",\"subtype\":\"success\",\"result\":\"review ok\"}\r\n"
		} else {
			scriptPath = filepath.Join(dir, "fake-ccr-args.sh")
			body = "#!/bin/sh\n" +
				"echo \"$*\" >> \"" + argsFile + "\"\n" +
				"echo '{\"type\":\"result\",\"subtype\":\"success\",\"result\":\"review ok\"}'\n"
		}
		if err := os.WriteFile(scriptPath, []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
		return scriptPath, argsFile
	}

	t.Run("glm-pro reviewer clamps max->medium and passes --max-turns 25", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, argsFile := writeArgRecordingCCR(t, tmp)

		res, err := Run(Options{
			Model:          "glm-pro",
			ModelExplicit:  true,
			Role:           "reviewer",
			PermissionMode: "plan",
			Effort:         "max",
			Task:           "Review changes",
			Cwd:            tmp,
			RunID:          "run-glm-pro-clamp",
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
		argsStr := string(argsRaw)
		if !strings.Contains(argsStr, "--effort medium") {
			t.Errorf("CLI args missing --effort medium: %s", argsStr)
		}
		if !strings.Contains(argsStr, "--max-turns 25") {
			t.Errorf("CLI args missing --max-turns 25: %s", argsStr)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.Effort == nil || *loaded.Effort != "medium" {
			t.Errorf("meta.effort = %v, want medium", loaded.Effort)
		}
		if loaded.ReviewTier != "deep" || loaded.ReviewRouteReason != "explicit_model_glm_pro" {
			t.Errorf("meta review telemetry = (%q, %q), want (deep, explicit_model_glm_pro)", loaded.ReviewTier, loaded.ReviewRouteReason)
		}
		events, _ := os.ReadFile(res.EventsPath)
		if !strings.Contains(string(events), "Clamped --effort max") {
			t.Errorf("events missing clamp warning: %s", events)
		}
	})

	t.Run("auto reviewer routes real small git diff to local-basalt --effort max", func(t *testing.T) {
		if _, err := exec.LookPath("git"); err != nil {
			t.Skip("git not on PATH")
		}
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		repoDir := filepath.Join(tmp, "repo")
		if err := os.MkdirAll(repoDir, 0o755); err != nil {
			t.Fatal(err)
		}
		runGit := func(args ...string) {
			t.Helper()
			cmd := exec.Command("git", append([]string{"-C", repoDir}, args...)...)
			if out, err := cmd.CombinedOutput(); err != nil {
				t.Fatalf("git %v failed: %v\n%s", args, err, out)
			}
		}
		runGit("init")
		runGit("config", "user.email", "test@example.com")
		runGit("config", "user.name", "Test")
		if err := os.WriteFile(filepath.Join(repoDir, "notes.md"), []byte("line1\n"), 0o644); err != nil {
			t.Fatal(err)
		}
		runGit("add", "notes.md")
		runGit("commit", "-m", "init")
		if err := os.WriteFile(filepath.Join(repoDir, "notes.md"), []byte("line1\nline2\nline3\n"), 0o644); err != nil {
			t.Fatal(err)
		}

		fakeCCR, argsFile := writeArgRecordingCCR(t, tmp)
		res, err := Run(Options{
			Model:          "auto",
			Role:           "reviewer",
			ReviewTier:     "auto",
			PermissionMode: "plan",
			Label:          "P3 docs typo check",
			Task:           "Review notes.md tweak",
			Cwd:            repoDir,
			RunID:          "run-auto-routine",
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
		argsStr := string(argsRaw)
		if !strings.Contains(argsStr, "basalt/qwen4-35b-a3b") {
			t.Errorf("CLI args missing basalt route: %s", argsStr)
		}
		if !strings.Contains(argsStr, "--effort max") {
			t.Errorf("CLI args missing --effort max: %s", argsStr)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "local-basalt" {
			t.Errorf("meta.model = %q, want local-basalt", loaded.Model)
		}
		if loaded.ReviewTier != "routine" || !strings.HasPrefix(loaded.ReviewRouteReason, "routine_diff_basalt_free:") {
			t.Errorf("meta review telemetry = (%q, %q), want (routine, routine_diff_basalt_free:*)", loaded.ReviewTier, loaded.ReviewRouteReason)
		}
	})
}
