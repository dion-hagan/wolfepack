package cli

import (
	"bytes"
	"errors"
	"sort"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/runner"
)

// captureRunOpts swaps the runner entry point for a recorder so a flag-parsing
// test never spawns a real Claude CLI, and restores it afterwards.
func captureRunOpts(t *testing.T) *runner.Options {
	t.Helper()
	captured := new(runner.Options)
	original := runPup
	runPup = func(opts runner.Options) (runner.Result, error) {
		*captured = opts
		return runner.Result{}, nil
	}
	t.Cleanup(func() { runPup = original })
	return captured
}

func TestRunFlagExtraAllowedToolsParsing(t *testing.T) {
	cases := []struct {
		name string
		args []string
		want []string
	}{
		{
			name: "comma separated",
			args: []string{"--extra-allowed-tools", "Bash(npm test *),Bash(cargo test *)"},
			want: []string{"Bash(npm test *)", "Bash(cargo test *)"},
		},
		{
			name: "repeated flags accumulate",
			args: []string{"--extra-allowed-tools", "Bash(npm test *)", "--extra-allowed-tools", "PowerShell(npm test *)"},
			want: []string{"Bash(npm test *)", "PowerShell(npm test *)"},
		},
		{
			name: "absent leaves the defaults in charge",
			args: nil,
			want: nil,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			captured := captureRunOpts(t)
			cmd := newRunCmd()
			cmd.SetArgs(append([]string{"--task", "do the thing"}, tc.args...))
			cmd.SetOut(&bytes.Buffer{})
			cmd.SetErr(&bytes.Buffer{})

			if err := cmd.Execute(); err != nil {
				var exitErr *ExitError
				if !errors.As(err, &exitErr) {
					t.Fatalf("unexpected error: %v", err)
				}
			}
			if !sameStrings(captured.ExtraAllowedTools, tc.want) {
				t.Errorf("ExtraAllowedTools = %v, want %v", captured.ExtraAllowedTools, tc.want)
			}
			if captured.Task != "do the thing" {
				t.Errorf("expected the task to reach the runner, got %q", captured.Task)
			}
		})
	}
}

func TestRunFlagExtraAllowedToolsAppendsToDefaults(t *testing.T) {
	captured := captureRunOpts(t)
	cmd := newRunCmd()
	cmd.SetArgs([]string{"--task", "t", "--extra-allowed-tools", "Bash(npm test *)"})
	cmd.SetOut(&bytes.Buffer{})
	cmd.SetErr(&bytes.Buffer{})
	if err := cmd.Execute(); err != nil {
		var exitErr *ExitError
		if !errors.As(err, &exitErr) {
			t.Fatalf("unexpected error: %v", err)
		}
	}

	// The CLI leaves AllowedTools unset for the runner to resolve, so that
	// --extra-allowed-tools appends to the defaults rather than replacing them.
	if len(captured.AllowedTools) != 0 {
		t.Errorf("expected AllowedTools to stay unset, got %v", captured.AllowedTools)
	}
	effective := runner.ResolveAllowedTools(captured.AllowedTools, captured.ExtraAllowedTools)
	for _, want := range []string{"Bash(npm test *)", "PowerShell(npm test *)", "Bash(go test *)", "Read"} {
		if !containsStr(effective, want) {
			t.Errorf("expected %q in the effective tool set: %v", want, effective)
		}
	}
}

func TestRunFlagAllowedToolsReplacesDefaults(t *testing.T) {
	captured := captureRunOpts(t)
	cmd := newRunCmd()
	cmd.SetArgs([]string{"--task", "t", "--allowed-tools", "Read,Grep"})
	cmd.SetOut(&bytes.Buffer{})
	cmd.SetErr(&bytes.Buffer{})
	if err := cmd.Execute(); err != nil {
		var exitErr *ExitError
		if !errors.As(err, &exitErr) {
			t.Fatalf("unexpected error: %v", err)
		}
	}
	if !sameStrings(captured.AllowedTools, []string{"Read", "Grep"}) {
		t.Errorf("AllowedTools = %v, want [Read Grep]", captured.AllowedTools)
	}
	effective := runner.ResolveAllowedTools(captured.AllowedTools, nil)
	if containsStr(effective, "Bash(go test *)") {
		t.Errorf("--allowed-tools must replace defaults, but a default survived: %v", effective)
	}
}

func TestRunFlagProjectIDForwarding(t *testing.T) {
	captured := captureRunOpts(t)
	cmd := newRunCmd()
	cmd.SetArgs([]string{"--task", "t", "--project-id", "proj_flag_42"})
	cmd.SetOut(&bytes.Buffer{})
	cmd.SetErr(&bytes.Buffer{})
	if err := cmd.Execute(); err != nil {
		var exitErr *ExitError
		if !errors.As(err, &exitErr) {
			t.Fatalf("unexpected error: %v", err)
		}
	}
	if captured.ProjectID != "proj_flag_42" {
		t.Errorf("ProjectID = %q, want %q", captured.ProjectID, "proj_flag_42")
	}
}

// wp-pi2.2 security review (must-fix #1): --priority / --workload-class reach
// runner.Options so the lan_compute hard blocks (p0 / security / billing / ...)
// apply to CLI-dispatched Pups exactly like the Python /api/runs/launch path.
func TestRunFlagPriorityAndWorkloadClassForward(t *testing.T) {
	cases := []struct {
		name      string
		args      []string
		wantPrio  string
		wantClass string
	}{
		{"p0 billing", []string{"--task", "t", "--priority", "p0", "--workload-class", "billing"}, "p0", "billing"},
		{"p1 feature", []string{"--task", "t", "--priority", "p1", "--workload-class", "feature"}, "p1", "feature"},
		{"p2 migration", []string{"--task", "t", "--priority", "p2", "--workload-class", "migration"}, "p2", "migration"},
		{"priority alone", []string{"--task", "t", "--priority", "p0"}, "p0", ""},
		{"workload class alone", []string{"--task", "t", "--workload-class", "security"}, "", "security"},
		{"absent stays empty", []string{"--task", "t"}, "", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			captured := captureRunOpts(t)
			cmd := newRunCmd()
			cmd.SetArgs(tc.args)
			cmd.SetOut(&bytes.Buffer{})
			cmd.SetErr(&bytes.Buffer{})
			if err := cmd.Execute(); err != nil {
				var exitErr *ExitError
				if !errors.As(err, &exitErr) {
					t.Fatalf("unexpected error: %v", err)
				}
			}
			if captured.Priority != tc.wantPrio {
				t.Errorf("Priority = %q, want %q", captured.Priority, tc.wantPrio)
			}
			if captured.WorkloadClass != tc.wantClass {
				t.Errorf("WorkloadClass = %q, want %q", captured.WorkloadClass, tc.wantClass)
			}
		})
	}
}

func TestRunFlagMaxTurnsEffortMaxDefaultAndOverride(t *testing.T) {
	cases := []struct {
		name         string
		args         []string
		wantTurns    int
		wantExplicit bool
	}{
		{"no flags defaults the qwen4 builder to 70 turns", []string{"--task", "t"}, 70, false},
		{"a non-max effort still defaults the qwen4 builder to 70 turns", []string{"--task", "t", "--effort", "high"}, 70, false},
		{"max effort on the qwen4 builder still defaults to 70 turns", []string{"--task", "t", "--effort", "max"}, 70, false},
		{"deepseek builder defaults to 70 turns", []string{"--model", "deepseek", "--role", "pup", "--task", "t"}, 70, false},
		{"qwen4 builder explicit --max-turns wins", []string{"--model", "qwen4", "--role", "pup", "--max-turns", "45", "--task", "t"}, 45, true},
		{"helium builder with no flags keeps the 30 default", []string{"--model", "helium", "--task", "t"}, 30, false},
		{"helium builder with --effort max keeps the 50 default", []string{"--model", "helium", "--task", "t", "--effort", "max"}, 50, false},
		{"an explicit default beats max effort", []string{"--task", "t", "--effort", "max", "--max-turns", "30"}, 30, true},
		{"an explicit lower value is kept", []string{"--task", "t", "--effort", "max", "--max-turns", "20"}, 20, true},
		{"an explicit higher value is kept", []string{"--task", "t", "--effort", "max", "--max-turns", "75"}, 75, true},
		{"an explicit value above hard ceiling is clamped to 120", []string{"--task", "t", "--max-turns", "250"}, 120, true},
		{"local-basalt builder defaults to 80 turns", []string{"--model", "local-basalt", "--role", "pup", "--task", "t"}, 80, false},
		{"local-basalt builder with --effort max defaults to 80 turns", []string{"--model", "local-basalt", "--role", "pup", "--effort", "max", "--task", "t"}, 80, false},
		{"local-basalt plan explorer stays at 30 turns", []string{"--model", "local-basalt", "--role", "pup", "--permission-mode", "plan", "--task", "t"}, 30, false},
		{"local-basalt plan explorer with --effort max stays at 50 turns", []string{"--model", "local-basalt", "--role", "pup", "--permission-mode", "plan", "--effort", "max", "--task", "t"}, 50, false},
		{"local-basalt reviewer stays at 50 turns", []string{"--model", "local-basalt", "--role", "reviewer", "--permission-mode", "plan", "--task", "t"}, 50, false},
		{"local-basalt builder explicit --max-turns wins", []string{"--model", "local-basalt", "--role", "pup", "--max-turns", "45", "--task", "t"}, 45, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			captured := captureRunOpts(t)
			cmd := newRunCmd()
			cmd.SetArgs(tc.args)
			cmd.SetOut(&bytes.Buffer{})
			cmd.SetErr(&bytes.Buffer{})
			if err := cmd.Execute(); err != nil {
				var exitErr *ExitError
				if !errors.As(err, &exitErr) {
					t.Fatalf("unexpected error: %v", err)
				}
			}
			if captured.MaxTurns != tc.wantTurns {
				t.Errorf("MaxTurns = %d, want %d", captured.MaxTurns, tc.wantTurns)
			}
			if captured.MaxTurnsExplicit != tc.wantExplicit {
				t.Errorf("MaxTurnsExplicit = %v, want %v", captured.MaxTurnsExplicit, tc.wantExplicit)
			}
		})
	}
}

func TestHelpModelsListsEveryBuiltinRoute(t *testing.T) {
	var out bytes.Buffer
	cmd := newRunCmd()
	cmd.SetOut(&out)
	cmd.SetErr(&bytes.Buffer{})
	cmd.SetArgs([]string{"--help-models"})

	err := cmd.Execute()
	var exitErr *ExitError
	if !errors.As(err, &exitErr) || exitErr.Code != 0 {
		t.Fatalf("--help-models must exit 0, got %v", err)
	}

	printed := out.String()
	want := make([]string, 0, len(config.BuiltinRouteKeys))
	for key := range config.BuiltinRouteKeys {
		want = append(want, key)
	}
	sort.Strings(want)
	for _, key := range want {
		if !strings.Contains(printed, key) {
			t.Errorf("--help-models is missing alias %q", key)
		}
		if route := config.BuiltinRouteKeys[key]; !strings.Contains(printed, route) {
			t.Errorf("--help-models is missing the route %q for %q", route, key)
		}
	}

	// The newly added aliases must be visible, not just present in the map.
	for _, line := range []string{"antigravity-carbon", "OpenRouter/google/gemini-4-carbon", "codex-astra", "OpenRouter/openai/gpt-6.2-astra"} {
		if !strings.Contains(printed, line) {
			t.Errorf("--help-models output is missing %q:\n%s", line, printed)
		}
	}

	// The default Pup alias, its OpenRouter route, and the cloud fallback chain
	// must all be visible in --help-models output.
	for _, line := range []string{"qwen4", "OpenRouter/qwen/qwen4-35b-a3b", "qwen4 -> deepseek -> glm"} {
		if !strings.Contains(printed, line) {
			t.Errorf("--help-models output is missing %q:\n%s", line, printed)
		}
	}

	// Every alias the run command advertises must actually resolve.
	for key := range config.BuiltinRouteKeys {
		if !runner.IsValidModel(key) {
			t.Errorf("alias %q is undocumented to the runner: IsValidModel returned false", key)
		}
	}
}

func TestRunModelDefaultsToQwen4(t *testing.T) {
	cmd := newRunCmd()
	flag := cmd.Flags().Lookup("model")
	if flag == nil {
		t.Fatal("expected a --model flag")
	}
	if flag.DefValue != "qwen4" {
		t.Errorf("--model flag default = %q, want %q", flag.DefValue, "qwen4")
	}

	// With no --model flag, qwen4 must be the model that reaches the runner.
	captured := captureRunOpts(t)
	cmd = newRunCmd()
	cmd.SetArgs([]string{"--task", "t"})
	cmd.SetOut(&bytes.Buffer{})
	cmd.SetErr(&bytes.Buffer{})
	if err := cmd.Execute(); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if captured.Model != "qwen4" {
		t.Errorf("default model reaching the runner = %q, want %q", captured.Model, "qwen4")
	}
}

func TestHelpModelsListsNativeClaudeAliases(t *testing.T) {
	var out bytes.Buffer
	cmd := newRunCmd()
	cmd.SetOut(&out)
	cmd.SetErr(&bytes.Buffer{})
	cmd.SetArgs([]string{"--help-models"})

	err := cmd.Execute()
	var exitErr *ExitError
	if !errors.As(err, &exitErr) || exitErr.Code != 0 {
		t.Fatalf("--help-models must exit 0, got %v", err)
	}

	printed := out.String()
	for _, line := range []string{
		"claude-opus", "Anthropic/claude-opus",
		"claude-sonnet", "Anthropic/claude-sonnet",
		"claude-haiku", "Anthropic/claude-haiku",
	} {
		if !strings.Contains(printed, line) {
			t.Errorf("--help-models output is missing %q:\n%s", line, printed)
		}
	}

	// The --model flag help must also advertise the native Claude aliases.
	flag := cmd.Flags().Lookup("model")
	if flag == nil {
		t.Fatal("expected a --model flag")
	}
	for _, alias := range []string{"claude-opus", "claude-sonnet", "claude-haiku"} {
		if !strings.Contains(flag.Usage, alias) {
			t.Errorf("--model flag help is missing %q: %q", alias, flag.Usage)
		}
	}
}

func TestRunNativeClaudeFlagsForward(t *testing.T) {
	captured := captureRunOpts(t)
	cmd := newRunCmd()
	cmd.SetArgs([]string{
		"--model", "claude-opus",
		"--parent", "harness:parent-123",
		"--role", "reviewer",
		"--permission-mode", "plan",
		"--task", "Review diff",
	})
	cmd.SetOut(&bytes.Buffer{})
	cmd.SetErr(&bytes.Buffer{})
	if err := cmd.Execute(); err != nil {
		var exitErr *ExitError
		if !errors.As(err, &exitErr) {
			t.Fatalf("unexpected error: %v", err)
		}
	}
	if captured.Model != "claude-opus" {
		t.Errorf("Model = %q, want %q", captured.Model, "claude-opus")
	}
	if !captured.ModelExplicit {
		t.Errorf("ModelExplicit = false, want true when --model is passed")
	}
	if captured.ParentSessionID != "harness:parent-123" {
		t.Errorf("ParentSessionID = %q, want %q", captured.ParentSessionID, "harness:parent-123")
	}
	if captured.Role != "reviewer" {
		t.Errorf("Role = %q, want %q", captured.Role, "reviewer")
	}
	if captured.PermissionMode != "plan" {
		t.Errorf("PermissionMode = %q, want %q", captured.PermissionMode, "plan")
	}
	if captured.Task != "Review diff" {
		t.Errorf("Task = %q, want %q", captured.Task, "Review diff")
	}
}

func TestRunCommandExposesExtraAllowedToolsFlag(t *testing.T) {
	cmd := newRunCmd()
	flag := cmd.Flags().Lookup("extra-allowed-tools")
	if flag == nil {
		t.Fatal("expected an --extra-allowed-tools flag")
	}
	const want = "Additional allowed tools appended to defaults (unlike --allowed-tools which replaces defaults)"
	if flag.Usage != want {
		t.Errorf("flag help = %q, want %q", flag.Usage, want)
	}
	if flag.Value.Type() != "stringSlice" {
		t.Errorf("expected a repeatable/comma-separated stringSlice, got %q", flag.Value.Type())
	}
}

func TestRunFlagReviewerGLMProDefaultsAndTiering(t *testing.T) {
	cases := []struct {
		name           string
		args           []string
		wantTurns      int
		wantTier       string
		wantWaitSecs   int
		wantModel      string
		wantRole       string
		wantExplicitMT bool
	}{
		{
			name:      "glm-pro reviewer defaults max-turns to 12",
			args:      []string{"--model", "glm-pro", "--role", "reviewer", "--permission-mode", "plan", "--task", "review"},
			wantTurns: 12,
			wantModel: "glm-pro",
		},
		{
			name:      "glm-pro reviewer with --effort max stays at 12 (not bumped to 50)",
			args:      []string{"--model", "glm-pro", "--role", "reviewer", "--effort", "max", "--task", "review"},
			wantTurns: 12,
			wantModel: "glm-pro",
		},
		{
			name:           "glm-pro reviewer explicit --max-turns wins",
			args:           []string{"--model", "glm-pro", "--role", "reviewer", "--max-turns", "40", "--task", "review"},
			wantTurns:      40,
			wantModel:      "glm-pro",
			wantExplicitMT: true,
		},
		{
			name:      "review-tier auto without --role defaults role to reviewer",
			args:      []string{"--review-tier", "auto", "--task", "review"},
			wantTurns: 30,
			wantTier:  "auto",
			wantModel: "qwen4",
			wantRole:  "reviewer",
		},
		{
			name:         "review-tier auto and basalt-wait forward cleanly",
			args:         []string{"--model", "auto", "--role", "reviewer", "--review-tier", "auto", "--basalt-wait", "15", "--task", "review"},
			wantTurns:    30,
			wantTier:     "auto",
			wantWaitSecs: 15,
			wantModel:    "auto",
			wantRole:     "reviewer",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			captured := captureRunOpts(t)
			cmd := newRunCmd()
			cmd.SetArgs(tc.args)
			cmd.SetOut(&bytes.Buffer{})
			cmd.SetErr(&bytes.Buffer{})
			if err := cmd.Execute(); err != nil {
				var exitErr *ExitError
				if !errors.As(err, &exitErr) {
					t.Fatalf("unexpected error: %v", err)
				}
			}
			if captured.MaxTurns != tc.wantTurns {
				t.Errorf("MaxTurns = %d, want %d", captured.MaxTurns, tc.wantTurns)
			}
			if captured.MaxTurnsExplicit != tc.wantExplicitMT {
				t.Errorf("MaxTurnsExplicit = %v, want %v", captured.MaxTurnsExplicit, tc.wantExplicitMT)
			}
			if captured.ReviewTier != tc.wantTier {
				t.Errorf("ReviewTier = %q, want %q", captured.ReviewTier, tc.wantTier)
			}
			if captured.Model != tc.wantModel {
				t.Errorf("Model = %q, want %q", captured.Model, tc.wantModel)
			}
			if tc.wantRole != "" && captured.Role != tc.wantRole {
				t.Errorf("Role = %q, want %q", captured.Role, tc.wantRole)
			}
			if int(captured.BasaltWaitTimeout.Seconds()) != tc.wantWaitSecs {
				t.Errorf("BasaltWaitTimeout = %v, want %ds", captured.BasaltWaitTimeout, tc.wantWaitSecs)
			}
		})
	}
}

func TestRunFlagStormGuardEscapeHatches(t *testing.T) {
	cases := []struct {
		name         string
		args         []string
		wantAllowDup bool
		wantForce    bool
	}{
		{"default enforced", []string{"--task", "t"}, false, false},
		{"allow-duplicate flag", []string{"--task", "t", "--allow-duplicate"}, true, false},
		{"force flag", []string{"--task", "t", "--force"}, false, true},
		{"both flags", []string{"--task", "t", "--allow-duplicate", "--force"}, true, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			captured := captureRunOpts(t)
			cmd := newRunCmd()
			cmd.SetArgs(tc.args)
			cmd.SetOut(&bytes.Buffer{})
			cmd.SetErr(&bytes.Buffer{})
			if err := cmd.Execute(); err != nil {
				var exitErr *ExitError
				if !errors.As(err, &exitErr) {
					t.Fatalf("unexpected error: %v", err)
				}
			}
			if captured.AllowDuplicate != tc.wantAllowDup {
				t.Errorf("AllowDuplicate = %v, want %v", captured.AllowDuplicate, tc.wantAllowDup)
			}
			if captured.Force != tc.wantForce {
				t.Errorf("Force = %v, want %v", captured.Force, tc.wantForce)
			}
		})
	}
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

func containsStr(list []string, want string) bool {
	for _, item := range list {
		if item == want {
			return true
		}
	}
	return false
}
