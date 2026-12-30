package setupcmd

// wp-4y0.70 provider-agnostic defaults: detection priority, Claude-primary
// gating, and agent-mode readiness demotion. Every test is hermetic: PATH,
// the home dir and the WOLFE_AGY_* overrides are redirected with t.Setenv so
// the machine's real provider installs never leak into the result.

import (
	"bufio"
	"context"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/doctor"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

// hermeticProviderEnv redirects every evidence source detectDefaultProvider
// reads (PATH, home dir, agy overrides, LOCALAPPDATA) into temp dirs and
// disables the machine's real agy. Returns (paths, env, binDir); binDir is
// the (empty) directory that is now the whole PATH.
func hermeticProviderEnv(t *testing.T) (config.Paths, bootstrapEnv, string) {
	t.Helper()
	home := t.TempDir()
	binDir := filepath.Join(t.TempDir(), "bin")
	if err := os.MkdirAll(binDir, 0o755); err != nil {
		t.Fatalf("mkdir binDir: %v", err)
	}
	t.Setenv("HOME", home)
	t.Setenv("USERPROFILE", home)
	t.Setenv("LOCALAPPDATA", filepath.Join(home, "AppData", "Local"))
	t.Setenv("PATH", binDir)
	t.Setenv("WOLFE_AGY_DISABLE", "1")
	t.Setenv("WOLFE_AGY_BIN", "")
	paths := config.Paths{HomeDir: home, ClaudeHome: filepath.Join(home, ".claude")}
	return paths, bootstrapEnv{}, binDir
}

// fakeBin creates an empty file that LookPathSimple/FindAgyBinary accept as
// an installed binary (they stat, never exec, it).
func fakeBin(t *testing.T, dir, name string) string {
	t.Helper()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", dir, err)
	}
	p := filepath.Join(dir, name)
	if err := os.WriteFile(p, []byte(""), 0o644); err != nil {
		t.Fatalf("write fake bin %s: %v", p, err)
	}
	return p
}

func TestDetectDefaultProvider(t *testing.T) {
	theme.DisableColor()
	cases := []struct {
		name  string
		setup func(t *testing.T, paths config.Paths, binDir string)
		want  string
	}{
		{
			name:  "nothing detected stays neutral",
			setup: func(t *testing.T, paths config.Paths, binDir string) {},
			want:  "",
		},
		{
			name: "agy binary wins over codex and claude",
			setup: func(t *testing.T, paths config.Paths, binDir string) {
				t.Setenv("WOLFE_AGY_DISABLE", "")
				t.Setenv("WOLFE_AGY_BIN", fakeBin(t, binDir, "agy"))
				fakeBin(t, binDir, "codex")
				fakeBin(t, binDir, "claude")
			},
			want: "neon",
		},
		{
			name: "agy on PATH wins over everything else",
			setup: func(t *testing.T, paths config.Paths, binDir string) {
				t.Setenv("WOLFE_AGY_DISABLE", "")
				fakeBin(t, binDir, "agy")
				fakeBin(t, binDir, "codex")
				fakeBin(t, binDir, "claude")
			},
			want: "neon",
		},
		{
			name: "~/.gemini config dir means neon",
			setup: func(t *testing.T, paths config.Paths, binDir string) {
				if err := os.MkdirAll(filepath.Join(paths.HomeDir, ".gemini"), 0o755); err != nil {
					t.Fatal(err)
				}
			},
			want: "neon",
		},
		{
			name: "codex binary on PATH",
			setup: func(t *testing.T, paths config.Paths, binDir string) {
				fakeBin(t, binDir, "codex")
			},
			want: "codex",
		},
		{
			name: "codex wins over claude binary",
			setup: func(t *testing.T, paths config.Paths, binDir string) {
				fakeBin(t, binDir, "codex")
				fakeBin(t, binDir, "claude")
			},
			want: "codex",
		},
		{
			name: "~/.codex config dir means codex",
			setup: func(t *testing.T, paths config.Paths, binDir string) {
				if err := os.MkdirAll(filepath.Join(paths.HomeDir, ".codex"), 0o755); err != nil {
					t.Fatal(err)
				}
			},
			want: "codex",
		},
		{
			name: "claude binary on PATH",
			setup: func(t *testing.T, paths config.Paths, binDir string) {
				fakeBin(t, binDir, "claude")
			},
			want: "claude",
		},
		{
			name: "claude binary in ~/.local/bin",
			setup: func(t *testing.T, paths config.Paths, binDir string) {
				fakeBin(t, filepath.Join(paths.HomeDir, ".local", "bin"), "claude")
			},
			want: "claude",
		},
		{
			name: "claude config artifacts mean claude",
			setup: func(t *testing.T, paths config.Paths, binDir string) {
				if err := os.MkdirAll(paths.ClaudeHome, 0o755); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join(paths.ClaudeHome, "settings.json"), []byte("{}"), 0o644); err != nil {
					t.Fatal(err)
				}
			},
			want: "claude",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			paths, env, binDir := hermeticProviderEnv(t)
			tc.setup(t, paths, binDir)
			if got := detectDefaultProvider(paths, env); got != tc.want {
				t.Fatalf("detectDefaultProvider = %q, want %q", got, tc.want)
			}
		})
	}
}

func TestClaudeIsPrimaryProvider(t *testing.T) {
	for _, sel := range []string{"", "claude", "CLAUDE", "  claude ", "hybrid", "anthropic"} {
		if !claudeIsPrimaryProvider(sel) {
			t.Errorf("claudeIsPrimaryProvider(%q) = false, want true", sel)
		}
	}
	for _, sel := range []string{"neon", "codex", "openrouter", "agy", "  neon "} {
		if claudeIsPrimaryProvider(sel) {
			t.Errorf("claudeIsPrimaryProvider(%q) = true, want false", sel)
		}
	}
}

func TestSelectedPrimaryProvider(t *testing.T) {
	home := t.TempDir()
	cfgPath := filepath.Join(home, "wolfeden-profiles.json")
	paths := config.Paths{HomeDir: home, ProfilesCfg: cfgPath}
	writeCfg := func(t *testing.T, body string) {
		t.Helper()
		if body == "" {
			if err := os.Remove(cfgPath); err != nil && !os.IsNotExist(err) {
				t.Fatal(err)
			}
			return
		}
		if err := os.WriteFile(cfgPath, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	cases := []struct {
		name string
		opts Options
		cfg  string
		want string
	}{
		{"nothing selected", Options{}, "", ""},
		{"default provider flag wins", Options{DefaultProvider: "codex"}, `{"active_profile_id":"neon"}`, "codex"},
		{"add claude keeps claude primary", Options{AddProvider: "claude"}, `{"active_profile_id":"neon"}`, "claude"},
		{"profiles active profile used", Options{}, `{"active_profile_id":"NEON"}`, "neon"},
		{"blank active falls through to add-provider", Options{AddProvider: "codex"}, `{"active_profile_id":"  "}`, "codex"},
		{"add provider without profiles", Options{AddProvider: "codex"}, "", "codex"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			writeCfg(t, tc.cfg)
			if got := selectedPrimaryProvider(paths, tc.opts); got != tc.want {
				t.Fatalf("selectedPrimaryProvider = %q, want %q", got, tc.want)
			}
		})
	}
}

func TestDemoteClaudeRequirementIfOtherProvider(t *testing.T) {
	base := func() doctor.Report {
		return doctor.Report{
			Tools: []doctor.ToolCheck{
				{Name: "claude", Label: "Claude Code CLI", OK: false, Required: true, Detail: "not installed"},
				{Name: "gh", Label: "GitHub CLI (gh)", OK: true, Required: true},
			},
			MissingRequiredCount: 1,
		}
	}
	claudeCheck := func(rep doctor.Report) doctor.ToolCheck {
		for _, tc := range rep.Tools {
			if tc.Name == "claude" {
				return tc
			}
		}
		return doctor.ToolCheck{}
	}

	t.Run("neon selection demotes claude", func(t *testing.T) {
		rep := base()
		demoteClaudeRequirementIfOtherProvider(&rep, "neon")
		tc := claudeCheck(rep)
		if tc.Required {
			t.Fatalf("claude must be optional for a neon-primary machine: %+v", tc)
		}
		if rep.MissingRequiredCount != 0 {
			t.Fatalf("MissingRequiredCount = %d, want 0", rep.MissingRequiredCount)
		}
		if !strings.Contains(tc.Detail, "optional: primary provider is 'neon'") {
			t.Fatalf("detail = %q", tc.Detail)
		}
	})

	t.Run("codex selection demotes claude", func(t *testing.T) {
		rep := base()
		demoteClaudeRequirementIfOtherProvider(&rep, "codex")
		if claudeCheck(rep).Required || rep.MissingRequiredCount != 0 {
			t.Fatalf("claude not demoted for codex: %+v count=%d", claudeCheck(rep), rep.MissingRequiredCount)
		}
	})

	t.Run("claude selection keeps the requirement", func(t *testing.T) {
		rep := base()
		demoteClaudeRequirementIfOtherProvider(&rep, "claude")
		if !claudeCheck(rep).Required || rep.MissingRequiredCount != 1 {
			t.Fatalf("claude requirement changed: %+v count=%d", claudeCheck(rep), rep.MissingRequiredCount)
		}
	})

	t.Run("empty selection keeps the requirement", func(t *testing.T) {
		rep := base()
		demoteClaudeRequirementIfOtherProvider(&rep, "")
		if !claudeCheck(rep).Required || rep.MissingRequiredCount != 1 {
			t.Fatalf("claude requirement changed for empty selection: %+v count=%d", claudeCheck(rep), rep.MissingRequiredCount)
		}
	})

	t.Run("healthy claude keeps its detail untouched", func(t *testing.T) {
		rep := base()
		rep.Tools[0].OK = true
		rep.Tools[0].Detail = "authenticated"
		rep.MissingRequiredCount = 0
		demoteClaudeRequirementIfOtherProvider(&rep, "neon")
		tc := claudeCheck(rep)
		if tc.Required || tc.Detail != "authenticated" || rep.MissingRequiredCount != 0 {
			t.Fatalf("healthy claude demotion wrong: %+v count=%d", tc, rep.MissingRequiredCount)
		}
	})

	t.Run("nil report is a no-op", func(t *testing.T) {
		demoteClaudeRequirementIfOtherProvider(nil, "neon")
	})
}

func TestAgentModeReadinessForNonClaudeProvider(t *testing.T) {
	theme.DisableColor()
	repo := writeBootstrapRepo(t)
	mockDoc := func(paths config.Paths) doctor.Report {
		return doctor.Report{
			Tools: []doctor.ToolCheck{
				{Name: "gh", Label: "GitHub CLI (gh)", OK: true, Required: true},
				{Name: "gh_auth", Label: "GitHub Auth", OK: true, Required: true},
				{Name: "claude", Label: "Claude Code CLI", OK: false, Required: true, Detail: "not installed"},
			},
			CCRFounds:            true,
			ProfilesCfgExists:    false,
			MissingRequiredCount: 1,
		}
	}
	run := func(t *testing.T, sel string) (AgentOutput, int) {
		t.Helper()
		home := filepath.Join(t.TempDir(), "home")
		out, code, err := Run(Options{
			Agent:           true,
			DryRun:          true,
			RepoRoot:        repo,
			HomeDir:         home,
			DefaultProvider: sel,
			DoctorRunner:    mockDoc,
		}, "1.0.0")
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		return out, code
	}
	claudeCheck := func(rep doctor.Report) doctor.ToolCheck {
		for _, tc := range rep.Tools {
			if tc.Name == "claude" {
				return tc
			}
		}
		return doctor.ToolCheck{}
	}

	t.Run("neon demotes claude and reports ready", func(t *testing.T) {
		out, code := run(t, "neon")
		tc := claudeCheck(out.Doctor)
		if tc.Required {
			t.Fatalf("claude must be optional for --default-provider neon: %+v", tc)
		}
		if out.Doctor.MissingRequiredCount != 0 {
			t.Fatalf("MissingRequiredCount = %d, want 0", out.Doctor.MissingRequiredCount)
		}
		if len(out.UserActionsRequired) != 0 {
			t.Fatalf("UserActionsRequired = %v, want empty", out.UserActionsRequired)
		}
		if !out.Ready || code != 0 {
			t.Fatalf("expected ready neon setup, got Ready=%v code=%d", out.Ready, code)
		}
	})

	t.Run("claude keeps claude required", func(t *testing.T) {
		out, code := run(t, "claude")
		tc := claudeCheck(out.Doctor)
		if !tc.Required {
			t.Fatalf("claude must stay required for --default-provider claude: %+v", tc)
		}
		found := false
		for _, act := range out.UserActionsRequired {
			if strings.Contains(act, "Claude Code CLI") {
				found = true
			}
		}
		if !found {
			t.Fatalf("expected a Claude user action, got %v", out.UserActionsRequired)
		}
		if out.Ready || code != 2 {
			t.Fatalf("expected not-ready claude-missing setup, got Ready=%v code=%d", out.Ready, code)
		}
	})
}

func TestWalkthroughClaudeAuthOptionalForNonClaudeProvider(t *testing.T) {
	theme.DisableColor()
	th := theme.New(false)
	home := t.TempDir()
	proj := filepath.Join(t.TempDir(), "proj")
	if err := os.MkdirAll(proj, 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", home)
	t.Setenv("USERPROFILE", home)
	t.Setenv("LOCALAPPDATA", filepath.Join(home, "AppData", "Local"))

	profiles := filepath.Join(home, ".claude", "wolfeden-profiles.json")
	if err := os.MkdirAll(filepath.Dir(profiles), 0o755); err != nil {
		t.Fatal(err)
	}
	rep := doctor.Report{
		CCRFounds: true,
		Tools: []doctor.ToolCheck{
			{Name: "gh", OK: true, Required: true},
			{Name: "gh_auth", OK: true, Required: true},
			{Name: "claude", OK: true, Required: true},
			{Name: "bd", OK: true, Required: false},
			{Name: "ccr", OK: true, Required: false},
		},
		BeadsInitialized: true,
	}
	// CCR config present so the ccr step resolves without prompting.
	ccrCfg := filepath.Join(home, ".claude-code-router", "config.json")
	if err := os.MkdirAll(filepath.Dir(ccrCfg), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(ccrCfg, []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}

	runWalk := func(t *testing.T, active string, ranCmds *[]string) []WalkthroughStepResult {
		t.Helper()
		if err := os.WriteFile(profiles, []byte(`{"active_profile_id":"`+active+`"}`), 0o644); err != nil {
			t.Fatal(err)
		}
		paths := config.Paths{HomeDir: home, RepoRoot: proj, ProfilesCfg: profiles}
		opts := Options{
			InteractiveRunner: func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
				*ranCmds = append(*ranCmds, bin+" "+strings.Join(args, " "))
				return nil
			},
			VerifyRunner: func(ctx context.Context, dir, bin string, args []string) (bool, string) {
				return true, "ok"
			},
		}
		return RunInteractiveWalkthrough(context.Background(), th, opts, paths, proj, rep, bufio.NewReader(strings.NewReader("")), io.Discard)
	}

	t.Run("neon with agy evidence", func(t *testing.T) {
		binDir := filepath.Join(t.TempDir(), "bin")
		if err := os.MkdirAll(binDir, 0o755); err != nil {
			t.Fatal(err)
		}
		fakeBin(t, binDir, "agy")
		t.Setenv("PATH", binDir)
		t.Setenv("WOLFE_AGY_DISABLE", "")
		t.Setenv("WOLFE_AGY_BIN", "")

		var ranCmds []string
		res := runWalk(t, "neon", &ranCmds)
		ca, ok := walkByName(res, "claude_auth")
		if !ok || ca.Status != "skipped" || !strings.Contains(ca.Detail, "optional: primary provider is 'neon'") {
			t.Fatalf("expected claude_auth skipped-optional for neon, got ok=%v %+v", ok, ca)
		}
		pa, ok := walkByName(res, "provider_auth")
		if !ok || pa.Status != "ok" || !strings.Contains(pa.Detail, "agy CLI") {
			t.Fatalf("expected provider_auth ok with agy evidence, got ok=%v %+v", ok, pa)
		}
		for _, c := range ranCmds {
			if strings.HasPrefix(c, "claude ") {
				t.Fatalf("claude command must not run for a neon-primary machine: %s", c)
			}
		}
		if gh, _ := walkByName(res, "gh_auth"); gh.Status != "ok" {
			t.Fatalf("gh_auth unchanged, expected ok, got %+v", gh)
		}
	})

	t.Run("codex without evidence is a hint, not a failure", func(t *testing.T) {
		binDir := filepath.Join(t.TempDir(), "bin")
		if err := os.MkdirAll(binDir, 0o755); err != nil {
			t.Fatal(err)
		}
		t.Setenv("PATH", binDir)

		var ranCmds []string
		res := runWalk(t, "codex", &ranCmds)
		ca, ok := walkByName(res, "claude_auth")
		if !ok || ca.Status != "skipped" || !strings.Contains(ca.Detail, "optional: primary provider is 'codex'") {
			t.Fatalf("expected claude_auth skipped-optional for codex, got ok=%v %+v", ok, ca)
		}
		pa, ok := walkByName(res, "provider_auth")
		if !ok || pa.Status != "skipped" || !strings.Contains(pa.Detail, "no 'codex' provider evidence") {
			t.Fatalf("expected provider_auth skipped hint, got ok=%v %+v", ok, pa)
		}
	})
}
