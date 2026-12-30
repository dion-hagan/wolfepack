package setupcmd

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/den"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/doctor"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/hardware"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

// Options controls `howl setup`.
type Options struct {
	Agent           bool
	DryRun          bool
	Demo            bool
	Check           bool
	Glossary        bool
	Recommend       bool
	SkipInstall     bool
	AutoInstall     bool
	NoInstall       bool
	DefaultProvider string
	AddProvider     string
	DefaultCwd      string
	Channel         string
	Workload        string
	PreferredCloud  string
	WeeklyBudget    float64
	RepoRoot        string
	ClaudeHome      string
	// Optional isolation / override knobs for hermetic boots and tests. Zero
	// values keep the historical real-user behaviour.
	HomeDir      string // isolated home: every bootstrap write stays inside it
	GeminiConfig string // Antigravity config dir (default ~/.gemini/config)
	CodexHome    string // Codex home dir (default ~/.codex when present)
	WolfepackDir string // WolfePack state dir (default <home>/.wolfepack)
	MemoryDir    string // bounded memory dir (default <WolfepackDir>/memory)
	HowlBin      string // howl binary install target (default paths.HowlInstallBin)

	// Optional I/O and runner hooks for hermetic testing (nil uses real OS defaults).
	Stdin             io.Reader
	Stdout            io.Writer
	Stderr            io.Writer
	HostEnv           *installer.HostEnv
	InteractiveRunner func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error
	VerifyRunner      func(ctx context.Context, dir, bin string, args []string) (bool, string)
	DoctorRunner      func(paths config.Paths) doctor.Report
}

func (o Options) stdin() io.Reader {
	if o.Stdin != nil {
		return o.Stdin
	}
	return os.Stdin
}

func (o Options) stdout() io.Writer {
	if o.Stdout != nil {
		return o.Stdout
	}
	return os.Stdout
}

func (o Options) stderr() io.Writer {
	if o.Stderr != nil {
		return o.Stderr
	}
	return os.Stderr
}

func (o Options) hostEnv() installer.HostEnv {
	if o.HostEnv != nil {
		return *o.HostEnv
	}
	return installer.DefaultHostEnv()
}

func (o Options) runDoctor(paths config.Paths) doctor.Report {
	var rep doctor.Report
	if o.DoctorRunner != nil {
		rep = o.DoctorRunner(paths)
	} else {
		rep = doctor.Run(paths)
	}
	if o.HostEnv != nil {
		doctor.EnrichToolPlans(&rep, *o.HostEnv)
	}
	return rep
}

func (o Options) interactiveRunner() func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
	if o.InteractiveRunner != nil {
		return o.InteractiveRunner
	}
	return defaultInteractiveRunner
}

func (o Options) verifyRunner() func(ctx context.Context, dir, bin string, args []string) (bool, string) {
	if o.VerifyRunner != nil {
		return o.VerifyRunner
	}
	return defaultVerifyRunner
}

func defaultInteractiveRunner(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
	cmd := exec.CommandContext(ctx, bin, args...)
	cmd.Dir = dir
	cmd.Stdin = stdin
	cmd.Stdout = stdout
	cmd.Stderr = stderr
	return cmd.Run()
}

func defaultVerifyRunner(ctx context.Context, dir, bin string, args []string) (bool, string) {
	vctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	cmd := exec.CommandContext(vctx, bin, args...)
	cmd.Dir = dir
	procutil.HideWindow(cmd)
	var out bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &out
	err := cmd.Run()
	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	first := ""
	for _, ln := range lines {
		ln = strings.TrimSpace(ln)
		if ln != "" {
			first = ln
			break
		}
	}
	return err == nil, first
}

// AgentOutput is the structured machine-readable response for `howl setup --agent`.
type AgentOutput struct {
	Mode                string                       `json:"mode"`
	DryRun              bool                         `json:"dry_run"`
	Ready               bool                         `json:"ready"`
	HowlVersion         string                       `json:"howl_version,omitempty"`
	Doctor              doctor.Report                `json:"environment"`
	PackageManagers     []string                     `json:"package_managers,omitempty"`
	RecommendedPack     hardware.PackRecommendation  `json:"recommended_pack"`
	StepsApplied        []string                     `json:"steps_applied"`
	DependencyInstalls  []installer.DepInstallResult `json:"dependency_installs,omitempty"`
	WalkthroughSteps    []WalkthroughStepResult      `json:"walkthrough_steps,omitempty"`
	BootstrapSteps      []BootstrapStep              `json:"bootstrap_steps,omitempty"`
	InstallActions      []installer.ItemAction       `json:"install_actions,omitempty"`
	UserActionsRequired []string                     `json:"user_actions_required"`
}

// BootstrapStep records one item of the unified first-run bootstrap checklist.
type BootstrapStep struct {
	Name   string `json:"name"`
	Status string `json:"status"` // ok, installed, updated, skipped, would_install, would_update, missing, warning
	Detail string `json:"detail"`
	Hint   string `json:"hint,omitempty"`
}

// GlossaryLines prints cozy plain-English Jargon Decoder cards.
func RenderGlossary(t *theme.Theme) string {
	card1 := t.Box("JARGON DECODER #1: ALPHA, BETA, PUPS & WORKTREES", []string{
		t.Bold.Render("Alpha (Wolfe):") + " Top-level lead (Opus/Fable). Sets strategy, writes",
		"  tight briefs, reviews diffs, and merges green PRs.",
		"",
		t.Bold.Render("Beta:") + " Domain manager holding a feature area's backlog cleanly.",
		"",
		t.Bold.Render("Pup:") + " Fast bounded builder running via `howl run` on Qwen4",
		"  (OpenRouter Qwen4-35B-A3B), DeepSeek, GLM-5.4, Codex, Gemini, or",
		"  $0 local Qwen4 (no Alpha quota burn!).",
		"",
		t.Bold.Render("Worktree:") + " Parallel folder of the same git repo so 3 Pups edit",
		"  3 branches at once without touching each other's files.",
	}, theme.ColorCyan)

	card2 := t.Box("JARGON DECODER #2: WOLFEDEN, HOWL, CCR & GUARDRAILS", []string{
		t.Bold.Render("howl:") + " Cross-platform WolfePack CLI for Windows, macOS & Linux.",
		"  Replaces OS-specific scripts (`howl run`, `howl den`, `howl setup`).",
		"",
		t.Bold.Render("WolfeDen:") + " Warm fireside dashboard at http://127.0.0.1:4100 to watch",
		"  Alpha, Beta, Pup, and Antigravity threads live + compare savings.",
		"",
		t.Bold.Render("CCR:") + " Local translator on :3456 letting Pups speak OpenRouter/vLLM",
		"  while leaving your native Claude subscription completely untouched.",
		"",
		t.Bold.Render("Low-Spend Mode:") + " Quota guard at 95%/100% — Alpha stays sole Opus gate,",
		"  Builders use Qwen4 -> DeepSeek -> GLM (2-try cap), Reviewers use",
		"  GLM-5.4 plan mode.",
	}, theme.ColorEmerald)

	return card1 + "\n\n" + card2 + "\n"
}

// Run executes `howl setup` in agent, check, glossary, recommend, demo, or interactive cozy mode.
func Run(opts Options, howlVer string) (AgentOutput, int, error) {
	if opts.AutoInstall && opts.NoInstall {
		return AgentOutput{}, 1, fmt.Errorf("cannot combine --auto-install and --no-install")
	}
	paths, err := config.ResolvePaths(opts.RepoRoot, opts.ClaudeHome)
	if err != nil {
		return AgentOutput{}, 1, err
	}
	paths, env := resolveBootstrapEnv(paths, opts)
	t := theme.Default()

	if opts.Glossary {
		fmt.Println(t.Banner("Jargon Decoder & Pack Playbook"))
		fmt.Println(RenderGlossary(t))
		return AgentOutput{Mode: "glossary", Ready: true}, 0, nil
	}

	if opts.Check {
		rep := doctor.Run(paths)
		fmt.Println(doctor.Render(t, rep))
		return AgentOutput{Mode: "check", Ready: rep.MissingRequiredCount == 0, Doctor: rep}, 0, nil
	}

	hw := hardware.Detect()
	rec := hardware.Recommend(hw, opts.Workload, opts.PreferredCloud, opts.WeeklyBudget)
	if opts.Recommend {
		lines := []string{
			fmt.Sprintf("  %s", t.Bold.Render(rec.Headline)),
			fmt.Sprintf("  %s", t.Muted.Render(rec.Summary)),
			"---",
			fmt.Sprintf("  Alpha    : %s", rec.Slots["alpha"]),
			fmt.Sprintf("  Beta     : %s", rec.Slots["beta"]),
			fmt.Sprintf("  Pup      : %s", rec.Slots["pup"]),
			fmt.Sprintf("  Reviewer : %s", rec.Slots["reviewer"]),
			fmt.Sprintf("  Scout    : %s", rec.Slots["scout"]),
			"---",
			fmt.Sprintf("  Est. Weekly Cloud Cost : %s", t.Emerald.Render(rec.EstimatedCost)),
		}
		fmt.Println(t.Box("SMART PACK ADVISOR", lines, theme.ColorGold))
		return AgentOutput{Mode: "recommend", Ready: true, RecommendedPack: rec}, 0, nil
	}

	// Agent-native mode: apply automated steps cleanly and emit structured JSON.
	if opts.Agent {
		rep := opts.runDoctor(paths)
		out := AgentOutput{
			Mode:            "agent",
			DryRun:          opts.DryRun,
			HowlVersion:     howlVer,
			Doctor:          rep,
			PackageManagers: rep.PackageManagers,
			RecommendedPack: rec,
			StepsApplied:    []string{},
		}

		if opts.AutoInstall && !opts.NoInstall {
			depResults, anyInstalled := InstallMissingDependencies(context.Background(), t, opts, opts.hostEnv(), rep, nil, io.Discard)
			out.DependencyInstalls = depResults
			for _, r := range depResults {
				out.StepsApplied = append(out.StepsApplied, fmt.Sprintf("dep %s: %s — %s", r.Tool, r.Status, r.Detail))
			}
			if anyInstalled && !opts.DryRun {
				if opts.HostEnv == nil {
					paths.CCRCmd = config.FindCCRBinary()
					paths.ClaudeCmd = config.FindClaudeBinary()
				}
				rep = opts.runDoctor(paths)
				out.Doctor = rep
				out.PackageManagers = rep.PackageManagers
			}
		}

		if !opts.SkipInstall {
			bootSteps, instActions, err := runBootstrap(paths, env, opts)
			if err != nil {
				return out, 1, err
			}
			out.BootstrapSteps = bootSteps
			out.InstallActions = instActions
			for _, s := range bootSteps {
				out.StepsApplied = append(out.StepsApplied, fmt.Sprintf("bootstrap %s: %s — %s", s.Name, s.Status, s.Detail))
			}
		}

		if opts.DefaultCwd != "" {
			if msg, err := saveDefaultCwd(paths, opts.DefaultCwd, opts.DryRun); err == nil {
				out.StepsApplied = append(out.StepsApplied, msg)
			}
		} else if !rep.WolfedenCfgExists {
			if msg, err := saveDefaultCwd(paths, config.DetectDefaultProjectsDir(paths), opts.DryRun); err == nil {
				out.StepsApplied = append(out.StepsApplied, msg)
			}
		}
		if opts.DefaultProvider != "" {
			if msg, err := configureProvider(paths, opts.DefaultProvider, false, opts.DryRun); err == nil {
				out.StepsApplied = append(out.StepsApplied, msg)
			}
		} else if opts.AddProvider != "" {
			if msg, err := configureProvider(paths, opts.AddProvider, true, opts.DryRun); err == nil {
				out.StepsApplied = append(out.StepsApplied, msg)
			}
		} else if !rep.ProfilesCfgExists {
			if msg, err := configureProvider(paths, detectDefaultProvider(paths, env), false, opts.DryRun); err == nil {
				out.StepsApplied = append(out.StepsApplied, msg)
			}
		}
		if opts.Channel != "" {
			if msg, err := saveChannel(paths, opts.Channel, opts.DryRun); err == nil {
				out.StepsApplied = append(out.StepsApplied, msg)
			}
		}

		// Re-run doctor if changes were written.
		if !opts.DryRun {
			rep = opts.runDoctor(paths)
			out.Doctor = rep
			out.PackageManagers = rep.PackageManagers
		}
		demoteClaudeRequirementIfOtherProvider(&rep, selectedPrimaryProvider(paths, opts)) // wp-4y0.70: Claude stays required only while it is the primary provider
		out.Doctor = rep
		out.UserActionsRequired = computeUserActions(paths, rep)
		out.Ready = len(out.UserActionsRequired) == 0 && rep.MissingRequiredCount == 0
		if out.Ready {
			return out, 0, nil
		}
		return out, 2, nil
	}

	// Interactive or --demo warm cozy walkthrough!
	return runCozyWalkthrough(t, paths, env, opts, hw, rec)
}

func runCozyWalkthrough(t *theme.Theme, paths config.Paths, env bootstrapEnv, opts Options, hw hardware.Specs, rec hardware.PackRecommendation) (AgentOutput, int, error) {
	out := opts.stdout()
	errOut := opts.stderr()
	reader := bufio.NewReader(opts.stdin())

	// Act 1: Welcome
	fmt.Fprintln(out, t.Banner("Let's cozy up WolfePack & WolfeDen on this machine"))
	fmt.Fprintln(out, t.Box("ACT 1 // WELCOME TO THE DEN", []string{
		"Normally, chatting with an AI is like texting one busy engineer.",
		"WolfePack sets up a cozy crew: Alpha leads & merges, Betas own",
		"domain areas, and cheap/local Pups execute loops via `howl run`.",
		"",
		"Hooks & starter presets merge into ~/.claude/settings.json —",
		"your own keys are never clobbered. Safe & idempotent.",
	}, theme.ColorAmber))
	fmt.Fprintln(out)

	// Act 2: Architecture & Jargon
	fmt.Fprintln(out, t.Box("ACT 2 // HOW THE PACK FITS TOGETHER", []string{
		"  [YOU] --> Alpha (Wolfe / Opus) -- plans, reviews, merges",
		"               |--> Betas (Domain leads)",
		"               +--> Pups (`howl run` -> Qwen4 (OpenRouter) / DeepSeek / GLM-5.4)",
		"                      \\-> Live threads in WolfeDen (http://127.0.0.1:4100)",
	}, theme.ColorCyan))
	fmt.Fprintln(out)

	// Act 3: Preflight + Smart Pack Advisor
	rep := opts.runDoctor(paths)
	fmt.Fprintln(out, doctor.Render(t, rep))
	fmt.Fprintln(out, t.Box("ACT 3 // SMART PACK RECOMMENDATION", []string{
		fmt.Sprintf("  Detected Hardware : %s (%d CPU cores)", hw.GPUName, hw.CPUCores),
		fmt.Sprintf("  Recommended Pack  : %s", t.Bold.Render(rec.Headline)),
		fmt.Sprintf("  Alpha             : %s", rec.Slots["alpha"]),
		fmt.Sprintf("  Pup               : %s", rec.Slots["pup"]),
		fmt.Sprintf("  Reviewer          : %s", rec.Slots["reviewer"]),
		fmt.Sprintf("  Scout             : %s", rec.Slots["scout"]),
	}, theme.ColorGold))
	fmt.Fprintln(out)

	var steps []string
	var depResults []installer.DepInstallResult
	if !opts.NoInstall {
		var anyInstalled bool
		depResults, anyInstalled = InstallMissingDependencies(context.Background(), t, opts, opts.hostEnv(), rep, reader, out)
		for _, r := range depResults {
			steps = append(steps, fmt.Sprintf("dep %s: %s — %s", r.Tool, r.Status, r.Detail))
		}
		if anyInstalled && !opts.DryRun {
			if opts.HostEnv == nil {
				paths.CCRCmd = config.FindCCRBinary()
				paths.ClaudeCmd = config.FindClaudeBinary()
			}
			rep = opts.runDoctor(paths)
		}
	}

	// Act 4: Workspace & Provider preferences
	projDir := opts.DefaultCwd
	if projDir == "" {
		projDir = config.DetectDefaultProjectsDir(paths)
	}
	if !opts.Demo {
		fmt.Fprintf(out, "%s Default projects directory [%s]: ", t.Amber.Render("?"), projDir)
		if line, err := reader.ReadString('\n'); err == nil && strings.TrimSpace(line) != "" {
			projDir = strings.TrimSpace(line)
		}
	}
	if msg, err := saveDefaultCwd(paths, projDir, opts.DryRun); err == nil {
		steps = append(steps, msg)
		fmt.Fprintln(out, "  "+t.Badge("ok", msg))
	}

	prov := opts.DefaultProvider
	addOnly := false
	if opts.AddProvider != "" {
		prov = opts.AddProvider
		addOnly = true
	} else if prov == "" && !opts.Demo {
		// Provider-agnostic default (wp-4y0.70): offer the detected provider,
		// never a blind "claude". Enter with no evidence leaves the choice open.
		detected := detectDefaultProvider(paths, env)
		defaultLabel := "none yet"
		if detected != "" {
			defaultLabel = detected
		}
		fmt.Fprintf(out, "%s Primary pack ecosystem (claude / neon / codex / hybrid) [%s]: ", t.Amber.Render("?"), defaultLabel)
		if line, err := reader.ReadString('\n'); err == nil && strings.TrimSpace(line) != "" {
			prov = strings.TrimSpace(line)
		} else {
			prov = detected
		}
	} else if prov == "" {
		prov = detectDefaultProvider(paths, env)
	}
	if msg, err := configureProvider(paths, prov, addOnly, opts.DryRun); err == nil {
		steps = append(steps, msg)
		fmt.Fprintln(out, "  "+t.Badge("ok", msg))
	}

	ch := opts.Channel
	if ch == "" && !opts.Demo {
		fmt.Fprintf(out, "%s Update channel (stable / beta / latest) [stable]: ", t.Amber.Render("?"))
		if line, err := reader.ReadString('\n'); err == nil && strings.TrimSpace(line) != "" {
			ch = strings.TrimSpace(line)
		} else {
			ch = "stable"
		}
	}
	if ch != "" {
		if msg, err := saveChannel(paths, ch, opts.DryRun); err == nil {
			steps = append(steps, msg)
		}
	}

	// Act 5: Unified first-run bootstrap (skills, checks, hooks, presets, memory)
	var bootSteps []BootstrapStep
	if !opts.SkipInstall {
		fmt.Fprintln(out)
		fmt.Fprintln(out, t.Amber.Render("Act 4 // First-run bootstrap: skills, hooks, presets & checks..."))
		boot, _, err := runBootstrap(paths, env, opts)
		if err != nil {
			return AgentOutput{}, 1, err
		}
		bootSteps = boot
		for _, s := range boot {
			kind := "ok"
			switch s.Status {
			case "would_install", "would_update":
				kind = "pending"
			case "missing", "warning":
				kind = "warn"
			case "skipped":
				kind = "optional"
			}
			fmt.Fprintln(out, "  "+t.Badge(kind, fmt.Sprintf("%-34s %s", s.Name, t.Muted.Render(s.Status+" — "+s.Detail))))
			if s.Hint != "" {
				fmt.Fprintln(out, "     "+t.Gold.Render("hint: "+s.Hint))
			}
			steps = append(steps, fmt.Sprintf("bootstrap %s: %s — %s", s.Name, s.Status, s.Detail))
		}
	}

	// Act 5b: Guided interactive sign-in & initialization walkthrough
	var walkResults []WalkthroughStepResult
	if !opts.Demo {
		walkResults = RunInteractiveWalkthrough(context.Background(), t, opts, paths, projDir, rep, reader, out)
		for _, w := range walkResults {
			steps = append(steps, fmt.Sprintf("walkthrough %s: %s — %s", w.Name, w.Status, w.Detail))
		}
		if !opts.DryRun {
			rep = opts.runDoctor(paths)
		}
	}

	// Act 6: Finish & Offer WolfeDen
	// Provider-agnostic readiness (wp-4y0.70): Claude stays required only while
	// it is the selected primary provider.
	demoteClaudeRequirementIfOtherProvider(&rep, prov)
	actions := computeUserActions(paths, rep)
	fmt.Fprintln(out)
	summaryLines := []string{
		fmt.Sprintf("  %s `howl doctor`   — check your pack & live services anytime", t.Cyan.Render("1.")),
		fmt.Sprintf("  %s `howl den open` — launch WolfeDen UI at http://127.0.0.1:4100", t.Cyan.Render("2.")),
		fmt.Sprintf("  %s `howl run`      — dispatch a cheap/local Pup across any OS", t.Cyan.Render("3.")),
	}
	if len(actions) > 0 {
		summaryLines = append(summaryLines, "---", t.Gold.Render("Remaining human steps:"))
		for _, act := range actions {
			summaryLines = append(summaryLines, "  • "+act)
		}
	} else {
		summaryLines = append(summaryLines, "---", t.Emerald.Render("Everything looks ready to roll!"))
	}
	fmt.Fprintln(out, t.Box("SETUP COMPLETE // BY THE FIRESIDE", summaryLines, theme.ColorEmerald))

	if !opts.Demo && !opts.DryRun {
		fmt.Fprintf(out, "\n%s Launch WolfeDen UI now (`howl den open`)? [Y/n]: ", t.Amber.Render("?"))
		if line, err := reader.ReadString('\n'); err == nil {
			ans := strings.ToLower(strings.TrimSpace(line))
			if ans == "" || ans == "y" || ans == "yes" {
				if _, err := den.Open(paths, "127.0.0.1", config.DefaultPort, projDir); err != nil {
					fmt.Fprintln(errOut, t.Gold.Render("Note: "+err.Error()))
				}
			}
		}
	}

	return AgentOutput{
		Mode:                "interactive",
		DryRun:              opts.DryRun,
		Ready:               len(actions) == 0,
		Doctor:              rep,
		PackageManagers:     rep.PackageManagers,
		RecommendedPack:     rec,
		StepsApplied:        steps,
		DependencyInstalls:  depResults,
		WalkthroughSteps:    walkResults,
		BootstrapSteps:      bootSteps,
		UserActionsRequired: actions,
	}, 0, nil
}

func saveDefaultCwd(paths config.Paths, dir string, dryRun bool) (string, error) {
	clean := filepath.Clean(dir)
	if dryRun {
		return fmt.Sprintf("would save default_cwd=%s -> %s", clean, paths.WolfedenCfg), nil
	}
	raw, _ := config.LoadWolfedenRaw(paths.WolfedenCfg)
	raw["default_cwd"] = clean
	if err := config.SaveWolfedenRaw(paths.WolfedenCfg, raw); err != nil {
		return "", err
	}
	return fmt.Sprintf("saved default_cwd=%s -> %s", clean, paths.WolfedenCfg), nil
}

func saveChannel(paths config.Paths, channel string, dryRun bool) (string, error) {
	ch := strings.ToLower(strings.TrimSpace(channel))
	if dryRun {
		return fmt.Sprintf("would save update_channel=%s -> %s", ch, paths.WolfedenCfg), nil
	}
	raw, _ := config.LoadWolfedenRaw(paths.WolfedenCfg)
	raw["update_channel"] = ch
	if err := config.SaveWolfedenRaw(paths.WolfedenCfg, raw); err != nil {
		return "", err
	}
	return fmt.Sprintf("saved update_channel=%s", ch), nil
}

func configureProvider(paths config.Paths, provider string, addOnly, dryRun bool) (string, error) {
	prov := strings.ToLower(strings.TrimSpace(provider))
	ok := false
	for _, p := range config.SupportedProviders {
		if p == prov {
			ok = true
			break
		}
	}
	if !ok {
		return "", fmt.Errorf("unsupported provider %q", provider)
	}
	raw := map[string]interface{}{}
	if b, err := os.ReadFile(paths.ProfilesCfg); err == nil {
		_ = json.Unmarshal(b, &raw)
	}
	raw["version"] = 1
	enabled := []string{}
	if existing, ok := raw["enabled_providers"].([]interface{}); ok {
		for _, v := range existing {
			if s, ok := v.(string); ok && s != "" {
				enabled = append(enabled, s)
			}
		}
	}
	has := func(k string) bool {
		for _, e := range enabled {
			if e == k {
				return true
			}
		}
		return false
	}
	if !addOnly {
		raw["active_profile_id"] = prov
		if prov == "neon" || prov == "codex" {
			raw["view_mode"] = "isolated"
		} else {
			raw["view_mode"] = "all"
		}
	}
	if !has("claude") {
		enabled = append([]string{"claude"}, enabled...)
	}
	if !has(prov) {
		enabled = append(enabled, prov)
	}
	raw["enabled_providers"] = enabled

	if dryRun {
		return fmt.Sprintf("would configure provider '%s' -> %s", prov, paths.ProfilesCfg), nil
	}
	if err := config.SaveWolfedenRaw(paths.ProfilesCfg, raw); err != nil {
		return "", err
	}
	return fmt.Sprintf("configured provider '%s' -> %s", prov, paths.ProfilesCfg), nil
}

// detectDefaultProvider guesses the machine's primary pack provider without
// prompting (wp-4y0.70). It never assumes Claude: priority is agy -> codex ->
// claude, and Claude wins only as the sole evidence. Evidence is an installed
// CLI (PATH / standard dirs) or a provider config dir, with Claude requiring
// Claude-specific artifacts under its home. Returns "" when nothing is
// detected so callers stay neutral instead of writing a blind "claude".
func detectDefaultProvider(paths config.Paths, env bootstrapEnv) string {
	home, _ := os.UserHomeDir()
	geminiDir := env.geminiConfig
	if geminiDir != "" {
		geminiDir = filepath.Dir(geminiDir)
	} else if home != "" {
		geminiDir = filepath.Join(home, ".gemini")
	}
	codexDir := env.codexHome
	if codexDir == "" && !env.isolated && home != "" {
		codexDir = filepath.Join(home, ".codex")
	}
	if config.FindAgyBinary() != "" || (geminiDir != "" && isDir(geminiDir)) {
		return "neon"
	}
	if config.LookPathSimple("codex") != "" || (codexDir != "" && isDir(codexDir)) {
		return "codex"
	}
	if config.FindClaudeBinary() != "" || hasClaudeConfigEvidence(paths.ClaudeHome) {
		return "claude"
	}
	return ""
}

// hasClaudeConfigEvidence reports Claude-specific artifacts under the Claude
// home (credentials, settings.json, or a projects/ dir).
func hasClaudeConfigEvidence(claudeHome string) bool {
	if claudeHome == "" {
		return false
	}
	if fileExists(filepath.Join(claudeHome, ".credentials.json")) || fileExists(filepath.Join(claudeHome, "settings.json")) {
		return true
	}
	return isDir(filepath.Join(claudeHome, "projects"))
}

// selectedPrimaryProvider resolves which primary provider this machine
// settled on (wp-4y0.70), in priority order: an explicit --default-provider;
// --add-provider claude (adding Claude explicitly keeps its sign-in step);
// the profiles config's active_profile_id; then any other --add-provider.
// "" means nothing selected — Claude stays the implicit default.
func selectedPrimaryProvider(paths config.Paths, opts Options) string {
	if s := strings.ToLower(strings.TrimSpace(opts.DefaultProvider)); s != "" {
		return s
	}
	if s := strings.ToLower(strings.TrimSpace(opts.AddProvider)); s == "claude" {
		return s
	}
	if b, err := os.ReadFile(paths.ProfilesCfg); err == nil {
		raw := map[string]interface{}{}
		if json.Unmarshal(b, &raw) == nil {
			if s, ok := raw["active_profile_id"].(string); ok {
				if s = strings.ToLower(strings.TrimSpace(s)); s != "" {
					return s
				}
			}
		}
	}
	if s := strings.ToLower(strings.TrimSpace(opts.AddProvider)); s != "" {
		return s
	}
	return ""
}

// claudeIsPrimaryProvider reports whether the selection keeps Claude as a
// primary provider. An empty selection (nothing configured or detected),
// "claude", "hybrid" and Claude aliases keep Claude required; a neon/codex/
// openrouter selection makes it optional (wp-4y0.70).
func claudeIsPrimaryProvider(selected string) bool {
	switch strings.ToLower(strings.TrimSpace(selected)) {
	case "", "claude", "hybrid", "anthropic":
		return true
	default:
		return false
	}
}

// demoteClaudeRequirementIfOtherProvider marks the doctor's Claude CLI check
// optional when the selected primary provider is not Claude, so a Neon/Codex
// machine reports setup as ready instead of incomplete (wp-4y0.70). Claude
// remains fully supported: selecting it (or nothing) keeps it required.
func demoteClaudeRequirementIfOtherProvider(rep *doctor.Report, selected string) {
	if rep == nil || claudeIsPrimaryProvider(selected) {
		return
	}
	for i := range rep.Tools {
		tc := &rep.Tools[i]
		if tc.Name != "claude" || !tc.Required {
			continue
		}
		tc.Required = false
		if !tc.OK {
			if rep.MissingRequiredCount > 0 {
				rep.MissingRequiredCount--
			}
			tc.Detail = fmt.Sprintf("%s (optional: primary provider is '%s')", tc.Detail, selected)
		}
	}
}

// providerSignInEvidence reports install/sign-in evidence for the selected
// non-Claude provider (wp-4y0.70): a short source label and the sign-in hint,
// or ("", "") when the machine shows no evidence for it.
func providerSignInEvidence(selected string, rep doctor.Report) (string, string) {
	home, _ := os.UserHomeDir()
	switch selected {
	case "neon":
		switch {
		case config.FindAgyBinary() != "":
			return "agy CLI", "run `agy` once to sign in before the first Neon pack launch"
		case rep.AntigravityDetected:
			return "Antigravity", "run `agy` once to sign in before the first Neon pack launch"
		case home != "" && isDir(filepath.Join(home, ".gemini")):
			return "~/.gemini", "run `agy` once to sign in before the first Neon pack launch"
		}
	case "codex":
		switch {
		case config.LookPathSimple("codex") != "":
			return "codex CLI", "run `codex login` before launching Codex packs"
		case home != "" && isDir(filepath.Join(home, ".codex")):
			return "~/.codex", "run `codex login` before launching Codex packs"
		}
	}
	return "", ""
}

var placeholderRe = regexp.MustCompile(`<[A-Z0-9_]+>`)

func computeUserActions(paths config.Paths, rep doctor.Report) []string {
	var actions []string
	for _, tc := range rep.Tools {
		if tc.Required && !tc.OK {
			actions = append(actions, fmt.Sprintf("Complete %s (%s)", tc.Label, tc.Detail))
		}
	}
	if !rep.CCRFounds {
		actions = append(actions, "Configure Claude Code Router (CCR) with an OpenRouter profile for Pups")
	}
	cfgPath := filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml")
	if b, err := os.ReadFile(cfgPath); err == nil {
		if placeholderRe.Match(b) {
			actions = append(actions, fmt.Sprintf("Replace <PLACEHOLDER> values in %s", cfgPath))
		}
	}
	return actions
}

// ---------------------------------------------------------------------------
// Unified first-run bootstrap
// ---------------------------------------------------------------------------

// bootstrapEnv holds the resolved isolation targets for the first-run
// bootstrap so every write lands where the caller asked for it.
type bootstrapEnv struct {
	home         string
	claudeHome   string
	geminiConfig string
	codexHome    string
	wolfepackDir string
	memoryDir    string
	howlBin      string
	isolated     bool // opts.HomeDir was set: every write stays inside home
}

// resolveBootstrapEnv applies the isolation/override knobs from Options and
// returns the (possibly rewritten) Paths plus the resolved bootstrap env.
//
//   - opts.HomeDir set: full isolation — Claude home, gemini/codex homes,
//     wolfepack dir, memory dir and the howl install bin all resolve inside
//     the given home, and Paths is rewritten to match.
//   - opts.ClaudeHome set without HomeDir (e.g. test dry-runs): the Claude
//     home stays as resolved, the wolfepack/memory dirs sit next to it, and
//     the howl bin moves next to it so the live howl.exe is never touched.
//     Gemini/Codex homes stay empty unless explicitly passed.
//   - otherwise: real-user invocation — env vars then home defaults.
func resolveBootstrapEnv(paths config.Paths, opts Options) (config.Paths, bootstrapEnv) {
	binName := howlBinName()

	if strings.TrimSpace(opts.HomeDir) != "" {
		home := opts.HomeDir
		claudeHome := strings.TrimSpace(opts.ClaudeHome)
		if claudeHome == "" {
			claudeHome = filepath.Join(home, ".claude")
		}
		gemini := strings.TrimSpace(opts.GeminiConfig)
		if gemini == "" {
			gemini = filepath.Join(home, ".gemini", "config")
		}
		codex := strings.TrimSpace(opts.CodexHome)
		if codex == "" {
			if cand := filepath.Join(home, ".codex"); isDir(cand) {
				codex = cand
			}
		}
		wolfepack := strings.TrimSpace(opts.WolfepackDir)
		if wolfepack == "" {
			wolfepack = filepath.Join(home, ".wolfepack")
		}
		memory := strings.TrimSpace(opts.MemoryDir)
		if memory == "" {
			memory = filepath.Join(wolfepack, "memory")
		}
		howlBin := strings.TrimSpace(opts.HowlBin)
		if howlBin == "" {
			howlBin = filepath.Join(home, ".local", "bin", binName)
		}

		// Keep every Paths entry the bootstrap touches inside `home`.
		paths.HomeDir = home
		paths.ClaudeHome = claudeHome
		paths.WolfedenCfg = filepath.Join(claudeHome, "wolfeden.json")
		paths.ProfilesCfg = filepath.Join(claudeHome, "wolfeden-profiles.json")
		paths.HowlInstallBin = howlBin

		return paths, bootstrapEnv{
			home:         home,
			claudeHome:   claudeHome,
			geminiConfig: gemini,
			codexHome:    codex,
			wolfepackDir: wolfepack,
			memoryDir:    memory,
			howlBin:      howlBin,
			isolated:     true,
		}
	}

	if strings.TrimSpace(opts.ClaudeHome) != "" {
		// Partial isolation: keep the resolved Claude home, but park the
		// wolfepack dir, memory dir and howl bin next to it — never the real
		// ~/.wolfepack, and never the live howl.exe.
		claudeHome := paths.ClaudeHome
		parent := filepath.Dir(claudeHome)
		wolfepack := strings.TrimSpace(opts.WolfepackDir)
		if wolfepack == "" {
			wolfepack = filepath.Join(parent, ".wolfepack")
		}
		memory := strings.TrimSpace(opts.MemoryDir)
		if memory == "" {
			memory = filepath.Join(wolfepack, "memory")
		}
		howlBin := strings.TrimSpace(opts.HowlBin)
		if howlBin == "" {
			howlBin = filepath.Join(parent, "bin", binName)
		}
		paths.HowlInstallBin = howlBin

		return paths, bootstrapEnv{
			home:         paths.HomeDir,
			claudeHome:   claudeHome,
			geminiConfig: strings.TrimSpace(opts.GeminiConfig),
			codexHome:    strings.TrimSpace(opts.CodexHome),
			wolfepackDir: wolfepack,
			memoryDir:    memory,
			howlBin:      howlBin,
		}
	}

	// Normal real-user invocation.
	gemini := strings.TrimSpace(opts.GeminiConfig)
	if gemini == "" {
		gemini = strings.TrimSpace(os.Getenv("GEMINI_CONFIG_DIR"))
	}
	if gemini == "" {
		gemini = filepath.Join(paths.HomeDir, ".gemini", "config")
	}
	codex := strings.TrimSpace(opts.CodexHome)
	if codex == "" {
		codex = strings.TrimSpace(os.Getenv("CODEX_HOME"))
	}
	if codex == "" {
		if cand := filepath.Join(paths.HomeDir, ".codex"); isDir(cand) {
			codex = cand
		}
	}
	wolfepack := strings.TrimSpace(opts.WolfepackDir)
	if wolfepack == "" {
		wolfepack = filepath.Join(paths.HomeDir, ".wolfepack")
	}
	memory := strings.TrimSpace(opts.MemoryDir)
	if memory == "" {
		memory = strings.TrimSpace(os.Getenv("WOLFEPACK_MEMORY_DIR"))
	}
	if memory == "" {
		memory = filepath.Join(wolfepack, "memory")
	}
	howlBin := strings.TrimSpace(opts.HowlBin)
	if howlBin == "" {
		howlBin = paths.HowlInstallBin
	}

	return paths, bootstrapEnv{
		home:         paths.HomeDir,
		claudeHome:   paths.ClaudeHome,
		geminiConfig: gemini,
		codexHome:    codex,
		wolfepackDir: wolfepack,
		memoryDir:    memory,
		howlBin:      howlBin,
	}
}

// runBootstrap executes the unified 6-step first-run checklist:
// howl_binary, beads_cli, skills_sync, hooks_install,
// starter_den_lead_and_permissions, memory_sync. Only a hard installer
// failure propagates; every other step is non-fatal.
func runBootstrap(paths config.Paths, env bootstrapEnv, opts Options) ([]BootstrapStep, []installer.ItemAction, error) {
	var steps []BootstrapStep
	var actions []installer.ItemAction

	steps = append(steps, stepHowlBinary(paths, env))
	steps = append(steps, stepBeadsCLI(paths))

	skillsStep, instActions, err := stepSkillsSync(paths, env, opts)
	if err != nil {
		return steps, actions, err
	}
	steps = append(steps, skillsStep)
	actions = instActions

	steps = append(steps, stepHooksInstall(paths, opts))
	steps = append(steps, stepStarterDefaults(paths, env, opts))
	steps = append(steps, stepMemorySync(paths, env, opts))
	return steps, actions, nil
}

// stepHowlBinary inspects PATH, the install bin, and the repo build dir for
// the howl CLI. Purely informational: the installer step owns the copy.
func stepHowlBinary(paths config.Paths, env bootstrapEnv) BootstrapStep {
	step := BootstrapStep{Name: "howl_binary"}
	binName := howlBinName()

	found, source := "", ""
	if p := config.LookPathSimple("howl"); p != "" {
		found, source = p, "PATH"
	} else if fileExists(env.howlBin) {
		found, source = env.howlBin, "install dir"
	} else if paths.RepoRoot != "" {
		if repoBin := filepath.Join(paths.RepoRoot, "packages", "howl", "bin", binName); fileExists(repoBin) {
			found, source = repoBin, "repo build"
		}
	}
	if found != "" {
		step.Status = "ok"
		step.Detail = fmt.Sprintf("howl found at %s (%s)", found, source)
		return step
	}

	step.Status = "missing"
	step.Detail = "howl binary not found on PATH, in the install dir, or in the repo build dir"
	if config.LookPathSimple("go") != "" {
		step.Hint = fmt.Sprintf("Go is on PATH: build it with `go build -o %s ./cmd/howl` inside packages/howl", binName)
	} else {
		step.Hint = "install the Go toolchain (or a released howl binary), then build packages/howl via scripts/build-howl"
	}
	return step
}

// stepBeadsCLI detects the Beads CLI (bd) and an initialized .beads/ store.
func stepBeadsCLI(paths config.Paths) BootstrapStep {
	step := BootstrapStep{Name: "beads_cli"}
	bdPath := config.LookPathSimple("bd")

	beadsDir := ""
	for _, base := range []string{config.DetectDefaultProjectsDir(paths), paths.RepoRoot} {
		if base == "" {
			continue
		}
		if cand := filepath.Join(base, ".beads"); isDir(cand) {
			beadsDir = cand
			break
		}
	}

	switch {
	case bdPath != "" && beadsDir != "":
		step.Status = "ok"
		step.Detail = fmt.Sprintf("bd at %s; .beads initialized at %s", bdPath, beadsDir)
	case bdPath != "":
		step.Status = "warning"
		step.Detail = "bd found, but no .beads/ in the default projects dir or repo root"
		step.Hint = "run 'bd init' in your project repo for WolfeDen Tasks"
	default:
		step.Status = "missing"
		step.Detail = "Beads CLI (bd) not found on PATH"
		step.Hint = "install Beads (bd) and run 'bd init' in your project repo for WolfeDen Tasks"
	}
	return step
}

// stepSkillsSync runs the safe installer (rules, skills, config, howl bin)
// and then fans skills out across providers via scripts/sync-skills.py when
// it is present. A sync-skills failure is a non-fatal warning.
func stepSkillsSync(paths config.Paths, env bootstrapEnv, opts Options) (BootstrapStep, []installer.ItemAction, error) {
	step := BootstrapStep{Name: "skills_sync"}
	if paths.RepoRoot == "" {
		step.Status = "skipped"
		step.Detail = "repo root not found; pass --repo <path to a wolfepack checkout>"
		return step, nil, nil
	}

	instRep, err := installer.Run(installer.Options{
		SrcRepo:      paths.RepoRoot,
		ClaudeHome:   paths.ClaudeHome,
		GeminiConfig: env.geminiConfig,
		CodexHome:    env.codexHome,
		HowlBin:      env.howlBin,
		DryRun:       opts.DryRun,
		InstallBin:   true,
	})
	if err != nil {
		return step, nil, err
	}
	changed, wouldChange := false, false
	for _, a := range instRep.Actions {
		switch a.Status {
		case "installed", "updated":
			changed = true
		case "would_install", "would_update":
			wouldChange = true
		}
	}
	step.Detail = fmt.Sprintf("installer: %d item(s) checked", len(instRep.Actions))

	scriptSummary := ""
	scriptFailed := false
	script := filepath.Join(paths.RepoRoot, "scripts", "sync-skills.py")
	py := findPython()
	switch {
	case !fileExists(script):
		scriptSummary = "sync-skills.py not present; fan-out skipped"
	case py == "":
		scriptSummary = "Python 3 not found on PATH; fan-out skipped"
		step.Hint = "install Python 3 to sync skills across Claude, Antigravity and Codex"
	default:
		targets := "claude"
		if env.geminiConfig != "" {
			targets += ",antigravity"
		}
		if env.codexHome != "" {
			targets += ",codex"
		}
		args := []string{script, "--repo", paths.RepoRoot, "--claude-home", paths.ClaudeHome, "--targets", targets}
		if env.geminiConfig != "" {
			args = append(args, "--gemini-config", env.geminiConfig)
		}
		if env.codexHome != "" {
			args = append(args, "--codex-home", env.codexHome)
		}
		if opts.DryRun {
			args = append(args, "--dry-run")
		}
		args = append(args, "--json")
		out, ok := runPythonScript(py, args, nil)
		if ok {
			scriptSummary = "sync-skills.py: ok"
		} else {
			scriptSummary = "sync-skills.py failed: " + truncateOutput(out, 160)
			scriptFailed = true
		}
	}
	step.Detail += "; " + scriptSummary

	switch {
	case scriptFailed:
		step.Status = "warning"
	case opts.DryRun && wouldChange:
		step.Status = "would_install"
	case !opts.DryRun && changed:
		step.Status = "installed"
	default:
		step.Status = "ok"
	}
	return step, instRep.Actions, nil
}

// hookSpec describes one shipped hook to stage and register.
type hookSpec struct {
	srcRel  string // repo-relative source path
	dstName string // scripts/ basename; also the dedupe key in settings.json
	event   string // settings.json hooks event
	matcher string // "" = no matcher group key (UserPromptSubmit style)
}

func hookSpecs() []hookSpec {
	specs := []hookSpec{
		{filepath.Join("packages", "wolfeden", "spend-guard-hook.py"), "wolfeden-spend-guard.py", "UserPromptSubmit", ""},
		{filepath.Join("hooks", "project-fence-hook.py"), "project-fence-hook.py", "PreToolUse", "Edit|Write|MultiEdit|NotebookEdit|Read|Glob|Grep|Bash"},
	}
	if runtime.GOOS == "windows" {
		specs = append(specs, hookSpec{filepath.Join("hooks", "block-python-stdin.py"), "block-python-stdin.py", "PreToolUse", "Bash"})
	}
	return specs
}

// stepHooksInstall stages shipped hooks into <ClaudeHome>/scripts and merges
// their registrations into settings.json. Idempotent (dedupe by script
// basename), non-destructive (existing user hooks survive), and it refuses
// to touch a settings.json it cannot parse.
func stepHooksInstall(paths config.Paths, opts Options) BootstrapStep {
	step := BootstrapStep{Name: "hooks_install"}
	settingsPath := filepath.Join(paths.ClaudeHome, "settings.json")

	if paths.RepoRoot == "" {
		step.Status = "skipped"
		step.Detail = "repo root not found; hook sources unavailable"
		return step
	}
	var available []hookSpec
	for _, spec := range hookSpecs() {
		if fileExists(filepath.Join(paths.RepoRoot, spec.srcRel)) {
			available = append(available, spec)
		}
	}
	if len(available) == 0 {
		step.Status = "skipped"
		step.Detail = "no hook sources found in repo (spend-guard, project-fence, block-python-stdin)"
		return step
	}

	st := loadSettings(settingsPath)
	if st.corrupt {
		step.Status = "warning"
		step.Detail = fmt.Sprintf("existing %s is not valid JSON; left untouched (hooks not registered)", settingsPath)
		step.Hint = "fix the JSON in settings.json, then re-run howl setup"
		return step
	}
	hooksMap, _ := st.raw["hooks"].(map[string]interface{})
	if _, exists := st.raw["hooks"]; exists && hooksMap == nil {
		step.Status = "warning"
		step.Detail = fmt.Sprintf("unexpected 'hooks' format in %s; left untouched", settingsPath)
		return step
	}
	if hooksMap == nil {
		hooksMap = map[string]interface{}{}
	}

	copied, registered := 0, 0
	for _, spec := range available {
		src := filepath.Join(paths.RepoRoot, spec.srcRel)
		dst := filepath.Join(paths.ClaudeHome, "scripts", spec.dstName)
		same, err := sameFileBytes(src, dst)
		if err != nil {
			step.Status = "warning"
			step.Detail = "could not compare hook scripts: " + err.Error()
			return step
		}
		if !same {
			if !opts.DryRun {
				if err := copyFileBytes(src, dst); err != nil {
					step.Status = "warning"
					step.Detail = "could not stage hook script " + spec.dstName + ": " + err.Error()
					return step
				}
			}
			copied++
		}
		if !hookCommandExists(hooksMap, spec.event, spec.dstName) {
			appendHookGroup(hooksMap, spec.event, spec.matcher, hookCommand(dst), 5)
			registered++
		}
	}

	if registered > 0 {
		st.raw["hooks"] = hooksMap
		if !opts.DryRun {
			if err := saveSettings(settingsPath, st.raw); err != nil {
				step.Status = "warning"
				step.Detail = "hooks staged but settings.json could not be saved: " + err.Error()
				return step
			}
		}
	}

	switch {
	case opts.DryRun && (copied > 0 || registered > 0):
		step.Status = "would_install"
		step.Detail = fmt.Sprintf("would stage %d hook script(s) and register %d in settings.json", copied, registered)
	case !opts.DryRun && (copied > 0 || registered > 0):
		step.Status = "installed"
		step.Detail = fmt.Sprintf("staged %d hook script(s) into scripts/; registered %d in settings.json", copied, registered)
	default:
		step.Status = "ok"
		step.Detail = fmt.Sprintf("%d hook(s) already staged & registered; left alone", len(available))
	}
	return step
}

// stepStarterDefaults seeds the Den Lead config and the starter safe
// headless permissions. An existing den-lead.json or an existing
// settings.json "permissions" block is never touched.
func stepStarterDefaults(paths config.Paths, env bootstrapEnv, opts Options) BootstrapStep {
	step := BootstrapStep{Name: "starter_den_lead_and_permissions"}

	// Part 1: Den Lead config — leave an existing one completely alone.
	denPath := filepath.Join(env.wolfepackDir, "den-lead.json")
	denDetail := "exists; left alone"
	denChanged := false
	if _, err := os.Stat(denPath); err != nil {
		if opts.DryRun {
			denDetail = fmt.Sprintf("would install starter Den Lead config -> %s", denPath)
			denChanged = true
		} else {
			denLead := map[string]interface{}{
				"version":                     1,
				"alpha_handle":                nil,
				"thread_id":                   nil,
				"model_stack_id":              "auto", // neutral default (wp-4y0.70); the server resolves the actual provider stack at first use
				"scope":                       "den",
				"direct_wake_policy":          "only_when_no_live_lead",
				"can_solve_alpha_permissions": true,
				"updated_at":                  "",
			}
			if err := saveSettings(denPath, denLead); err != nil {
				step.Status = "warning"
				step.Detail = "could not write starter den-lead.json: " + err.Error()
				return step
			}
			denDetail = fmt.Sprintf("installed starter Den Lead config -> %s", denPath)
			denChanged = true
		}
	}

	// Part 2: starter safe headless permissions — never overwrite user ones.
	settingsPath := filepath.Join(paths.ClaudeHome, "settings.json")
	permDetail := "exists; left alone"
	permChanged := false
	st := loadSettings(settingsPath)
	if st.corrupt {
		step.Status = "warning"
		step.Detail = fmt.Sprintf("den-lead: %s; permissions: %s is not valid JSON, left untouched", denDetail, settingsPath)
		step.Hint = "fix the JSON in settings.json, then re-run howl setup"
		return step
	}
	if _, has := st.raw["permissions"]; has {
		permDetail = "permissions exist; left alone"
	} else if opts.DryRun {
		permDetail = fmt.Sprintf("would add starter safe headless permissions -> %s", settingsPath)
		permChanged = true
	} else {
		st.raw["permissions"] = map[string]interface{}{
			"allow": starterPermissionAllow,
			"deny":  starterPermissionDeny,
		}
		if err := saveSettings(settingsPath, st.raw); err != nil {
			step.Status = "warning"
			step.Detail = fmt.Sprintf("den-lead: %s; permissions: could not save %s: %v", denDetail, settingsPath, err)
			return step
		}
		permDetail = fmt.Sprintf("added starter safe headless permissions -> %s", settingsPath)
		permChanged = true
	}

	switch {
	case denChanged || permChanged:
		if opts.DryRun {
			step.Status = "would_install"
		} else {
			step.Status = "installed"
		}
	default:
		step.Status = "ok"
	}
	step.Detail = fmt.Sprintf("den-lead: %s; permissions: %s", denDetail, permDetail)
	return step
}

// starterPermissionAllow is the safe headless baseline: read-only git,
// local tests, and the team CLIs the agents use daily.
var starterPermissionAllow = []interface{}{
	"Bash(git status:*)",
	"Bash(git diff:*)",
	"Bash(git log:*)",
	"Bash(git branch --show-current)",
	"Bash(git rev-parse:*)",
	"Bash(python -m pytest:*)",
	"Bash(python -m unittest:*)",
	"Bash(go test:*)",
	"Bash(howl doctor:*)",
	"Bash(bd ready:*)",
	"Bash(bd list:*)",
	"Bash(bd show:*)",
}

// starterPermissionDeny blocks secret reads and destructive git/shell moves.
var starterPermissionDeny = []interface{}{
	"Read(//**/.env)",
	"Read(//**/staging.env)",
	"Read(//**/.env.*)",
	"Bash(git push --force:*)",
	"Bash(git reset --hard:*)",
	"Bash(rm -rf:*)",
}

// stepMemorySync fans bounded USER.md/MEMORY.md out to providers via
// scripts/sync-memory.py when present. Missing script or Python is a
// non-fatal skip.
func stepMemorySync(paths config.Paths, env bootstrapEnv, opts Options) BootstrapStep {
	step := BootstrapStep{Name: "memory_sync"}
	if paths.RepoRoot == "" {
		step.Status = "skipped"
		step.Detail = "repo root not found; sync-memory.py unavailable"
		return step
	}
	script := filepath.Join(paths.RepoRoot, "scripts", "sync-memory.py")
	if !fileExists(script) {
		step.Status = "skipped"
		step.Detail = "scripts/sync-memory.py not present in repo"
		return step
	}
	py := findPython()
	if py == "" {
		step.Status = "skipped"
		step.Detail = "Python 3 not found on PATH; memory sync skipped"
		step.Hint = "install Python 3 to sync bounded USER.md/MEMORY.md across providers"
		return step
	}

	targets := "claude"
	if env.geminiConfig != "" {
		targets += ",antigravity"
	}
	if env.codexHome != "" {
		targets += ",codex"
	}
	args := []string{script, "--repo", paths.RepoRoot, "--memory-dir", env.memoryDir,
		"--claude-home", paths.ClaudeHome, "--targets", targets}
	if env.geminiConfig != "" {
		args = append(args, "--gemini-config", env.geminiConfig)
	}
	if env.codexHome != "" {
		args = append(args, "--codex-home", env.codexHome)
	}
	if env.isolated {
		args = append(args, "--home", env.home)
	}
	if opts.DryRun {
		args = append(args, "--dry-run")
	}
	args = append(args, "--json")

	out, ok := runPythonScript(py, args, nil)
	if !ok && strings.Contains(out, "unrecognized arguments") {
		// The installed sync-memory.py predates the isolation flags: retry
		// with the flag subset it accepts, isolating via environment instead.
		// memory_store honours WOLFEPACK_MEMORY_DIR, and HOME/USERPROFILE
		// redirect the provider fan-out inside the isolated home.
		compat := []string{script, "--json"}
		if opts.DryRun {
			compat = append(compat, "--dry-run")
		}
		compatEnv := []string{"WOLFEPACK_MEMORY_DIR=" + env.memoryDir}
		if env.isolated {
			compatEnv = append(compatEnv, "HOME="+env.home, "USERPROFILE="+env.home)
		}
		out, ok = runPythonScript(py, compat, compatEnv)
	}
	if !ok {
		step.Status = "warning"
		step.Detail = "sync-memory.py failed: " + truncateOutput(out, 160)
		step.Hint = "run `python scripts/sync-memory.py --status` from the repo for details"
		return step
	}

	step.Status = "ok"
	if opts.DryRun {
		step.Detail = "dry-run: sync-memory.py reported the planned memory sync"
	} else {
		step.Detail = "synced bounded memory via scripts/sync-memory.py"
	}
	return step
}

// ---------------------------------------------------------------------------
// Bootstrap helpers
// ---------------------------------------------------------------------------

func howlBinName() string {
	if runtime.GOOS == "windows" {
		return "howl.exe"
	}
	return "howl"
}

func fileExists(path string) bool {
	if path == "" {
		return false
	}
	st, err := os.Stat(path)
	return err == nil && !st.IsDir()
}

func isDir(path string) bool {
	if path == "" {
		return false
	}
	st, err := os.Stat(path)
	return err == nil && st.IsDir()
}

// findPython locates a Python 3 interpreter on PATH.
func findPython() string {
	candidates := []string{"python3", "python", "py"}
	if runtime.GOOS == "windows" {
		candidates = []string{"python", "python3", "py"}
	}
	for _, name := range candidates {
		if p := config.LookPathSimple(name); p != "" {
			return p
		}
	}
	return ""
}

// runPythonScript runs one interpreter invocation, hiding any console window
// on Windows, and returns combined stdout+stderr with success.
func runPythonScript(py string, args []string, extraEnv []string) (string, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, py, args...)
	procutil.HideWindow(cmd)
	if len(extraEnv) > 0 {
		cmd.Env = append(os.Environ(), extraEnv...)
	}
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	combined := strings.TrimSpace(stdout.String() + "\n" + stderr.String())
	return combined, err == nil
}

// settingsFile is the parsed state of a Claude Code settings.json.
type settingsFile struct {
	path    string
	raw     map[string]interface{}
	exists  bool
	corrupt bool
}

// loadSettings reads settings.json without ever failing hard: a missing file
// is an empty object, and anything unparseable is flagged corrupt so callers
// leave it untouched.
func loadSettings(path string) settingsFile {
	sf := settingsFile{path: path, raw: map[string]interface{}{}}
	b, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return sf
		}
		sf.corrupt = true
		return sf
	}
	sf.exists = true
	if err := json.Unmarshal(b, &sf.raw); err != nil {
		sf.corrupt = true
		sf.raw = nil
		return sf
	}
	if sf.raw == nil { // JSON literal null
		sf.raw = map[string]interface{}{}
	}
	return sf
}

// saveSettings writes settings.json (2-space indent, trailing LF) like the
// rest of the Go CLI's JSON writers.
func saveSettings(path string, raw map[string]interface{}) error {
	out, err := json.MarshalIndent(raw, "", "  ")
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	return os.WriteFile(path, append(out, '\n'), 0o644)
}

// hookCommand renders the registered command, matching setup.py's convention.
func hookCommand(scriptPath string) string {
	return fmt.Sprintf("python \"%s\"", filepath.ToSlash(scriptPath))
}

// hookCommandExists reports whether any command already registered under
// hooks[event] references the script basename (dedupe guard).
func hookCommandExists(hooksMap map[string]interface{}, event, basename string) bool {
	groups, _ := hooksMap[event].([]interface{})
	for _, g := range groups {
		gm, _ := g.(map[string]interface{})
		if gm == nil {
			continue
		}
		entries, _ := gm["hooks"].([]interface{})
		for _, e := range entries {
			em, _ := e.(map[string]interface{})
			if em == nil {
				continue
			}
			if cmd, ok := em["command"].(string); ok && strings.Contains(cmd, basename) {
				return true
			}
		}
	}
	return false
}

// appendHookGroup adds one matcher group to hooks[event], preserving every
// existing group.
func appendHookGroup(hooksMap map[string]interface{}, event, matcher, command string, timeout int) {
	groups, _ := hooksMap[event].([]interface{})
	group := map[string]interface{}{
		"hooks": []interface{}{
			map[string]interface{}{
				"type":    "command",
				"command": command,
				"timeout": timeout,
			},
		},
	}
	if matcher != "" {
		group["matcher"] = matcher
	}
	hooksMap[event] = append(groups, group)
}

// sameFileBytes reports whether two paths hold identical bytes; a missing
// destination simply means "different".
func sameFileBytes(a, b string) (bool, error) {
	ab, err := os.ReadFile(a)
	if err != nil {
		return false, err
	}
	bb, err := os.ReadFile(b)
	if err != nil {
		if os.IsNotExist(err) {
			return false, nil
		}
		return false, err
	}
	return bytes.Equal(ab, bb), nil
}

func copyFileBytes(src, dst string) error {
	b, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	return os.WriteFile(dst, b, 0o644)
}

func truncateOutput(s string, max int) string {
	s = strings.TrimSpace(s)
	if len(s) <= max {
		return s
	}
	return s[:max] + "..."
}
