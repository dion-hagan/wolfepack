package setupcmd

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"path/filepath"
	"strings"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/doctor"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

// installableDepTools lists external binary tools that InstallMissingDependencies may install.
// Virtual/meta checks like gh_auth and howl itself are intentionally excluded.
var installableDepTools = map[string]bool{
	"git":    true,
	"gh":     true,
	"python": true,
	"node":   true,
	"claude": true,
	"bd":     true,
	"ccr":    true,
	"go":     true,
}

// WalkthroughStepResult records the outcome of one guided interactive setup step.
type WalkthroughStepResult struct {
	Name      string `json:"name"` // gh_auth, claude_auth, provider_auth, bd_init, ccr_setup
	Label     string `json:"label"`
	Command   string `json:"command,omitempty"`
	VerifyCmd string `json:"verify_cmd,omitempty"`
	Status    string `json:"status"` // ok, verified, skipped, failed, would_run
	Attempts  int    `json:"attempts,omitempty"`
	Detail    string `json:"detail"`
}

// InstallMissingDependencies resolves and installs (or previews) missing external
// dependencies in prerequisite-first order using the host OS's package managers.
// It returns the per-tool results and whether at least one tool was installed.
func InstallMissingDependencies(
	ctx context.Context,
	t *theme.Theme,
	opts Options,
	env installer.HostEnv,
	rep doctor.Report,
	reader *bufio.Reader,
	out io.Writer,
) ([]installer.DepInstallResult, bool) {
	if opts.NoInstall {
		return nil, false
	}
	if out == nil {
		out = io.Discard
	}

	requiredMap := make(map[string]bool)
	var missingNames []string
	seen := make(map[string]bool)
	for _, tc := range rep.Tools {
		if tc.OK || !installableDepTools[tc.Name] || seen[tc.Name] {
			continue
		}
		seen[tc.Name] = true
		requiredMap[tc.Name] = tc.Required
		missingNames = append(missingNames, tc.Name)
	}
	if len(missingNames) == 0 {
		return nil, false
	}

	sorted := installer.SortToolsForInstall(missingNames)
	if !opts.Agent {
		managers := installer.DetectPackageManagers(env)
		mgrLabel := "(none detected)"
		if len(managers) > 0 {
			mgrLabel = strings.Join(managers, ", ")
		}
		fmt.Fprintln(out)
		fmt.Fprintln(out, t.Amber.Render("Act 3b // Missing dependencies (package managers: "+mgrLabel+")"))
	}

	var results []installer.DepInstallResult
	anyInstalled := false
	for _, name := range sorted {
		// Resolve dynamically inside the loop so a freshly installed prereq
		// (e.g., node -> npm) unlocks dependent tools immediately.
		plan := installer.ResolveToolPlan(env, name)
		isRequired := requiredMap[name]

		if opts.DryRun || opts.Demo {
			res := installer.ExecuteInstallPlan(ctx, env, plan, true)
			if !opts.Agent {
				kind := "pending"
				if res.Status == "unavailable" {
					kind = "warn"
				}
				fmt.Fprintln(out, "  "+t.Badge(kind, fmt.Sprintf("%-26s %s", plan.Label, t.Muted.Render(res.Status+" — "+res.Detail))))
			}
			results = append(results, res)
			continue
		}

		if !plan.CanExecute() {
			res := installer.ExecuteInstallPlan(ctx, env, plan, false)
			if !opts.Agent {
				fmt.Fprintln(out, "  "+t.Badge("warn", fmt.Sprintf("%-26s %s", plan.Label, t.Muted.Render(res.Status+" — "+res.Detail))))
			}
			results = append(results, res)
			continue
		}

		if !opts.AutoInstall {
			var prompt string
			if isRequired {
				prompt = fmt.Sprintf("  %s Install %s via %s (`%s`)? [Y/n]: ", t.Amber.Render("?"), plan.Label, plan.Manager, plan.InstallCmd)
			} else {
				prompt = fmt.Sprintf("  %s Install optional %s via %s (`%s`)? [y/N]: ", t.Amber.Render("?"), plan.Label, plan.Manager, plan.InstallCmd)
			}
			fmt.Fprint(out, prompt)
			if !readYNPrompt(reader, isRequired) {
				res := installer.DepInstallResult{
					Tool:       plan.Tool,
					Label:      plan.Label,
					Manager:    plan.Manager,
					InstallCmd: plan.InstallCmd,
					Status:     "skipped",
					Detail:     "skipped by user",
				}
				if !opts.Agent {
					fmt.Fprintln(out, "  "+t.Badge("optional", fmt.Sprintf("%-26s %s", plan.Label, t.Muted.Render("skipped by user"))))
				}
				results = append(results, res)
				continue
			}
		}

		res := installer.ExecuteInstallPlan(ctx, env, plan, false)
		if res.Status == "installed" {
			anyInstalled = true
		}
		if !opts.Agent {
			kind := "warn"
			msg := res.Status + " — " + res.Detail
			if res.Status == "installed" {
				kind = "ok"
				if res.PathRefreshed {
					msg += " (PATH refreshed from Windows Registry)"
				}
			}
			fmt.Fprintln(out, "  "+t.Badge(kind, fmt.Sprintf("%-26s %s", plan.Label, t.Muted.Render(msg))))
		}
		results = append(results, res)
	}

	return results, anyInstalled
}

type guidedStepSpec struct {
	name       string
	label      string
	command    string
	verifyCmd  string
	dir        string
	bin        string
	args       []string
	defaultRun bool
	preRunNote string
	verifyFn   func(ctx context.Context) (bool, string)
}

const maxGuidedStepAttempts = 10

// RunInteractiveWalkthrough guides the user through post-install authentication
// and initialization steps (gh auth, claude auth, bd init, optional CCR setup)
// with explicit [Run] / [Skip] / [Retry] confirmation and verification.
func RunInteractiveWalkthrough(
	ctx context.Context,
	t *theme.Theme,
	opts Options,
	paths config.Paths,
	projDir string,
	rep doctor.Report,
	reader *bufio.Reader,
	out io.Writer,
) []WalkthroughStepResult {
	if out == nil {
		out = io.Discard
	}
	fmt.Fprintln(out)
	fmt.Fprintln(out, t.Amber.Render("Act 5 // Guided sign-in & initialization walkthrough..."))

	verify := opts.verifyRunner()
	results := make([]WalkthroughStepResult, 0, 4)

	// 1. gh_auth — GitHub CLI sign-in
	if toolOK(rep, "gh_auth") {
		res := WalkthroughStepResult{
			Name:      "gh_auth",
			Label:     "GitHub CLI Sign-In",
			Command:   "gh auth login",
			VerifyCmd: "gh auth status",
			Status:    "ok",
			Detail:    "already logged in",
		}
		fmt.Fprintln(out, "  "+t.Badge("ok", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
	} else if !toolOK(rep, "gh") {
		res := WalkthroughStepResult{
			Name:      "gh_auth",
			Label:     "GitHub CLI Sign-In",
			Command:   "gh auth login",
			VerifyCmd: "gh auth status",
			Status:    "skipped",
			Detail:    "gh CLI not installed; install gh first",
		}
		fmt.Fprintln(out, "  "+t.Badge("optional", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
	} else {
		results = append(results, runGuidedStep(ctx, t, opts, reader, out, guidedStepSpec{
			name:       "gh_auth",
			label:      "GitHub CLI Sign-In",
			command:    "gh auth login",
			verifyCmd:  "gh auth status",
			bin:        "gh",
			args:       []string{"auth", "login"},
			defaultRun: true,
			verifyFn: func(vctx context.Context) (bool, string) {
				return verify(vctx, "", "gh", []string{"auth", "status"})
			},
		}))
	}

	// 2. claude_auth — Claude Code sign-in. Optional unless Claude is the
	// selected/configured primary provider (wp-4y0.70): a Neon/Codex machine
	// gets its own provider status instead, and setup stays complete.
	selected := selectedPrimaryProvider(paths, opts)
	if !claudeIsPrimaryProvider(selected) {
		res := WalkthroughStepResult{
			Name:      "claude_auth",
			Label:     "Claude Code Sign-In",
			Command:   "claude auth login",
			VerifyCmd: "claude auth status",
			Status:    "skipped",
			Detail:    fmt.Sprintf("optional: primary provider is '%s'; sign in with Claude only if you also use Claude Code", selected),
		}
		fmt.Fprintln(out, "  "+t.Badge("optional", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
		results = append(results, providerStatusStep(t, out, rep, selected))
	} else if !toolOK(rep, "claude") {
		res := WalkthroughStepResult{
			Name:      "claude_auth",
			Label:     "Claude Code Sign-In",
			Command:   "claude auth login",
			VerifyCmd: "claude auth status",
			Status:    "skipped",
			Detail:    "claude CLI not installed; install claude first",
		}
		fmt.Fprintln(out, "  "+t.Badge("optional", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
	} else if !opts.DryRun && verifyOK(verify, ctx, "", "claude", []string{"auth", "status"}) {
		res := WalkthroughStepResult{
			Name:      "claude_auth",
			Label:     "Claude Code Sign-In",
			Command:   "claude auth login",
			VerifyCmd: "claude auth status",
			Status:    "ok",
			Detail:    "already authenticated",
		}
		fmt.Fprintln(out, "  "+t.Badge("ok", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
	} else {
		results = append(results, runGuidedStep(ctx, t, opts, reader, out, guidedStepSpec{
			name:       "claude_auth",
			label:      "Claude Code Sign-In",
			command:    "claude auth login",
			verifyCmd:  "claude auth status",
			bin:        "claude",
			args:       []string{"auth", "login"},
			defaultRun: true,
			verifyFn: func(vctx context.Context) (bool, string) {
				return verify(vctx, "", "claude", []string{"auth", "status"})
			},
		}))
	}

	// 3. bd_init — Beads task graph init
	targetDir := ""
	if projDir != "" && (isDir(projDir) || opts.VerifyRunner != nil) {
		targetDir = projDir
	} else {
		targetDir = paths.RepoRoot
	}
	switch {
	case rep.BeadsInitialized || (targetDir != "" && isDir(filepath.Join(targetDir, ".beads"))):
		res := WalkthroughStepResult{
			Name:      "bd_init",
			Label:     "Beads Task Graph Init",
			Command:   "bd init",
			VerifyCmd: "bd status",
			Status:    "ok",
			Detail:    ".beads already initialized",
		}
		fmt.Fprintln(out, "  "+t.Badge("ok", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
	case !toolOK(rep, "bd"):
		res := WalkthroughStepResult{
			Name:      "bd_init",
			Label:     "Beads Task Graph Init",
			Command:   "bd init",
			VerifyCmd: "bd status",
			Status:    "skipped",
			Detail:    "bd CLI not installed (optional)",
		}
		fmt.Fprintln(out, "  "+t.Badge("optional", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
	case targetDir == "":
		res := WalkthroughStepResult{
			Name:      "bd_init",
			Label:     "Beads Task Graph Init",
			Command:   "bd init",
			VerifyCmd: "bd status",
			Status:    "skipped",
			Detail:    "no project directory selected",
		}
		fmt.Fprintln(out, "  "+t.Badge("optional", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
	default:
		bdDir := targetDir
		results = append(results, runGuidedStep(ctx, t, opts, reader, out, guidedStepSpec{
			name:       "bd_init",
			label:      "Beads Task Graph Init",
			command:    "bd init",
			verifyCmd:  "bd status",
			dir:        bdDir,
			bin:        "bd",
			args:       []string{"init"},
			defaultRun: true,
			verifyFn: func(vctx context.Context) (bool, string) {
				if opts.VerifyRunner != nil {
					return opts.VerifyRunner(vctx, bdDir, "bd", []string{"status"})
				}
				if isDir(filepath.Join(bdDir, ".beads")) {
					return true, ".beads initialized"
				}
				return false, ".beads directory not found in " + bdDir
			},
		}))
	}

	// 4. ccr_setup — Optional CCR / OpenRouter setup
	ccrConfigPath := filepath.Join(paths.HomeDir, ".claude-code-router", "config.json")
	ccrInstalled := rep.CCRFounds || toolOK(rep, "ccr")
	switch {
	case ccrInstalled && fileExists(ccrConfigPath):
		res := WalkthroughStepResult{
			Name:      "ccr_setup",
			Label:     "CCR / OpenRouter Setup",
			Command:   "ccr ui",
			VerifyCmd: "~/.claude-code-router/config.json",
			Status:    "ok",
			Detail:    "CCR config detected",
		}
		fmt.Fprintln(out, "  "+t.Badge("ok", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
	case !ccrInstalled:
		fmt.Fprintln(out, "  "+t.Muted.Render("tip: install CCR for OpenRouter/vLLM Pups: npm install -g @musistudio/claude-code-router"))
		res := WalkthroughStepResult{
			Name:      "ccr_setup",
			Label:     "CCR / OpenRouter Setup",
			Command:   "ccr ui",
			VerifyCmd: "~/.claude-code-router/config.json",
			Status:    "skipped",
			Detail:    "ccr not installed (optional for OpenRouter/vLLM Pups)",
		}
		fmt.Fprintln(out, "  "+t.Badge("optional", fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
		results = append(results, res)
	default:
		results = append(results, runGuidedStep(ctx, t, opts, reader, out, guidedStepSpec{
			name:       "ccr_setup",
			label:      "CCR / OpenRouter Setup",
			command:    "ccr ui",
			verifyCmd:  "~/.claude-code-router/config.json",
			bin:        "ccr",
			args:       []string{"ui"},
			defaultRun: false,
			preRunNote: "Create an isolated 'Open Router' profile in CCR (never modify 'System default').",
			verifyFn: func(vctx context.Context) (bool, string) {
				if opts.VerifyRunner != nil {
					return opts.VerifyRunner(vctx, "", "ccr", []string{"status"})
				}
				if fileExists(ccrConfigPath) {
					return true, "CCR config detected"
				}
				return false, ccrConfigPath + " not found"
			},
		}))
	}

	return results
}

// providerStatusStep surfaces the selected non-Claude provider's install and
// sign-in evidence as an informational step (wp-4y0.70). It never prompts and
// never marks setup incomplete: a missing provider CLI is a hint, not a failure.
func providerStatusStep(t *theme.Theme, out io.Writer, rep doctor.Report, selected string) WalkthroughStepResult {
	res := WalkthroughStepResult{
		Name:  "provider_auth",
		Label: "Provider Sign-In Status",
	}
	source, hint := providerSignInEvidence(selected, rep)
	if source != "" {
		res.Status = "ok"
		res.Detail = fmt.Sprintf("%s detected for '%s'; %s", source, selected, hint)
	} else {
		res.Status = "skipped"
		res.Detail = fmt.Sprintf("no '%s' provider evidence yet; install it and sign in before launching packs on %s (Claude stays optional until then)", selected, selected)
	}
	badge := "optional"
	if res.Status == "ok" {
		badge = "ok"
	}
	fmt.Fprintln(out, "  "+t.Badge(badge, fmt.Sprintf("%-28s %s", res.Label, t.Muted.Render(res.Detail))))
	return res
}

func runGuidedStep(
	ctx context.Context,
	t *theme.Theme,
	opts Options,
	reader *bufio.Reader,
	out io.Writer,
	spec guidedStepSpec,
) WalkthroughStepResult {
	res := WalkthroughStepResult{
		Name:      spec.name,
		Label:     spec.label,
		Command:   spec.command,
		VerifyCmd: spec.verifyCmd,
	}
	if opts.DryRun {
		res.Status = "would_run"
		res.Detail = "would run: " + spec.command
		fmt.Fprintln(out, "  "+t.Badge("pending", fmt.Sprintf("%-28s %s", spec.label, t.Muted.Render(res.Detail))))
		return res
	}

	runner := opts.interactiveRunner()
	lastErr := ""
	for res.Attempts < maxGuidedStepAttempts {
		if res.Attempts == 0 {
			hint := "[r/S]"
			if spec.defaultRun {
				hint = "[R/s]"
			}
			fmt.Fprintf(out, "  %s Run %s (`%s`)? [R]un / [S]kip %s: ", t.Amber.Render("?"), spec.label, spec.command, hint)
			if readWalkthroughChoice(reader, spec.defaultRun) == "skip" {
				res.Status = "skipped"
				res.Detail = "skipped by user"
				fmt.Fprintln(out, "  "+t.Badge("optional", fmt.Sprintf("%-28s %s", spec.label, t.Muted.Render(res.Detail))))
				return res
			}
		} else {
			fmt.Fprintf(out, "  %s %s did not complete (%s). [R]etry / [S]kip [r/S]: ", t.Amber.Render("?"), spec.label, lastErr)
			if readWalkthroughChoice(reader, false) == "skip" {
				res.Status = "failed"
				res.Detail = fmt.Sprintf("skipped after %d failed attempt(s): %s", res.Attempts, lastErr)
				fmt.Fprintln(out, "  "+t.Badge("warn", fmt.Sprintf("%-28s %s", spec.label, t.Muted.Render(res.Detail))))
				return res
			}
		}

		res.Attempts++
		if spec.preRunNote != "" {
			fmt.Fprintln(out, "     "+t.Gold.Render("note: "+spec.preRunNote))
		}
		if err := runner(ctx, spec.dir, spec.bin, spec.args, opts.stdin(), opts.stdout(), opts.stderr()); err != nil {
			lastErr = err.Error()
			fmt.Fprintln(out, "  "+t.Badge("warn", fmt.Sprintf("%-28s %s", spec.label, t.Muted.Render("command failed: "+lastErr))))
			continue
		}

		ok, detail := spec.verifyFn(ctx)
		if ok {
			if strings.TrimSpace(detail) == "" {
				detail = "verified"
			}
			res.Status = "verified"
			res.Detail = detail
			fmt.Fprintln(out, "  "+t.Badge("ok", fmt.Sprintf("%-28s %s", spec.label, t.Muted.Render("verified — "+detail))))
			return res
		}

		if strings.TrimSpace(detail) == "" {
			detail = spec.verifyCmd + " returned false"
		}
		lastErr = "verification failed: " + detail
		fmt.Fprintln(out, "  "+t.Badge("warn", fmt.Sprintf("%-28s %s", spec.label, t.Muted.Render(lastErr))))
	}

	res.Status = "failed"
	res.Detail = fmt.Sprintf("max attempts (%d) reached: %s", maxGuidedStepAttempts, lastErr)
	fmt.Fprintln(out, "  "+t.Badge("warn", fmt.Sprintf("%-28s %s", spec.label, t.Muted.Render(res.Detail))))
	return res
}

func toolOK(rep doctor.Report, name string) bool {
	for _, tc := range rep.Tools {
		if tc.Name == name {
			return tc.OK
		}
	}
	return false
}

func verifyOK(verify func(ctx context.Context, dir, bin string, args []string) (bool, string), ctx context.Context, dir, bin string, args []string) bool {
	ok, _ := verify(ctx, dir, bin, args)
	return ok
}

func readYNPrompt(reader *bufio.Reader, defaultYes bool) bool {
	if reader == nil {
		return false
	}
	line, err := reader.ReadString('\n')
	ans := strings.ToLower(strings.TrimSpace(line))
	if ans == "" {
		if err != nil {
			return false
		}
		return defaultYes
	}
	switch ans {
	case "y", "yes":
		return true
	case "n", "no":
		return false
	default:
		return false
	}
}

func readWalkthroughChoice(reader *bufio.Reader, defaultRun bool) string {
	if reader == nil {
		return "skip"
	}
	line, err := reader.ReadString('\n')
	ans := strings.ToLower(strings.TrimSpace(line))
	if ans == "" {
		if err != nil {
			return "skip"
		}
		if defaultRun {
			return "run"
		}
		return "skip"
	}
	switch ans {
	case "r", "run", "retry", "y", "yes":
		return "run"
	case "s", "skip", "n", "no":
		return "skip"
	default:
		return "skip"
	}
}
