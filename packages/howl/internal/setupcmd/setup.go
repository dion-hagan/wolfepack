package setupcmd

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/den"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/doctor"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/hardware"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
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
	DefaultProvider string
	AddProvider     string
	DefaultCwd      string
	Channel         string
	Workload        string
	PreferredCloud  string
	WeeklyBudget    float64
	RepoRoot        string
	ClaudeHome      string
}

// AgentOutput is the structured machine-readable response for `howl setup --agent`.
type AgentOutput struct {
	Mode                string                      `json:"mode"`
	DryRun              bool                        `json:"dry_run"`
	Ready               bool                        `json:"ready"`
	HowlVersion         string                      `json:"howl_version,omitempty"`
	Doctor              doctor.Report               `json:"environment"`
	RecommendedPack     hardware.PackRecommendation `json:"recommended_pack"`
	StepsApplied        []string                    `json:"steps_applied"`
	InstallActions      []installer.ItemAction      `json:"install_actions,omitempty"`
	UserActionsRequired []string                    `json:"user_actions_required"`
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
	paths, err := config.ResolvePaths(opts.RepoRoot, opts.ClaudeHome)
	if err != nil {
		return AgentOutput{}, 1, err
	}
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
		rep := doctor.Run(paths)
		out := AgentOutput{
			Mode:            "agent",
			DryRun:          opts.DryRun,
			HowlVersion:     howlVer,
			Doctor:          rep,
			RecommendedPack: rec,
			StepsApplied:    []string{},
		}

		if !opts.SkipInstall && paths.RepoRoot != "" {
			instRep, err := installer.Run(installer.Options{
				SrcRepo:    paths.RepoRoot,
				ClaudeHome: paths.ClaudeHome,
				HowlBin:    paths.HowlInstallBin,
				DryRun:     opts.DryRun,
				InstallBin: true,
			})
			if err != nil {
				return out, 1, err
			}
			out.InstallActions = instRep.Actions
			out.StepsApplied = append(out.StepsApplied, fmt.Sprintf("installed/checked %d wolfepack items + howl binary", len(instRep.Actions)))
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
			if msg, err := configureProvider(paths, "claude", false, opts.DryRun); err == nil {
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
			rep = doctor.Run(paths)
			out.Doctor = rep
		}
		out.UserActionsRequired = computeUserActions(paths, rep)
		out.Ready = len(out.UserActionsRequired) == 0 && rep.MissingRequiredCount == 0
		if out.Ready {
			return out, 0, nil
		}
		return out, 2, nil
	}

	// Interactive or --demo warm cozy walkthrough!
	return runCozyWalkthrough(t, paths, opts, hw, rec)
}

func runCozyWalkthrough(t *theme.Theme, paths config.Paths, opts Options, hw hardware.Specs, rec hardware.PackRecommendation) (AgentOutput, int, error) {
	reader := bufio.NewReader(os.Stdin)

	// Act 1: Welcome
	fmt.Println(t.Banner("Let's cozy up WolfePack & WolfeDen on this machine"))
	fmt.Println(t.Box("ACT 1 // WELCOME TO THE DEN", []string{
		"Normally, chatting with an AI is like texting one busy engineer.",
		"WolfePack sets up a cozy crew: Alpha leads & merges, Betas own",
		"domain areas, and cheap/local Pups execute loops via `howl run`.",
		"",
		"Zero edits to Claude Code's ~/.claude/settings.json. Safe & idempotent.",
	}, theme.ColorAmber))
	fmt.Println()

	// Act 2: Architecture & Jargon
	fmt.Println(t.Box("ACT 2 // HOW THE PACK FITS TOGETHER", []string{
		"  [YOU] --> Alpha (Wolfe / Opus) -- plans, reviews, merges",
		"               |--> Betas (Domain leads)",
		"               +--> Pups (`howl run` -> Qwen4 (OpenRouter) / DeepSeek / GLM-5.4)",
		"                      \\-> Live threads in WolfeDen (http://127.0.0.1:4100)",
	}, theme.ColorCyan))
	fmt.Println()

	// Act 3: Preflight + Smart Pack Advisor
	rep := doctor.Run(paths)
	fmt.Println(doctor.Render(t, rep))
	fmt.Println(t.Box("ACT 3 // SMART PACK RECOMMENDATION", []string{
		fmt.Sprintf("  Detected Hardware : %s (%d CPU cores)", hw.GPUName, hw.CPUCores),
		fmt.Sprintf("  Recommended Pack  : %s", t.Bold.Render(rec.Headline)),
		fmt.Sprintf("  Alpha             : %s", rec.Slots["alpha"]),
		fmt.Sprintf("  Pup               : %s", rec.Slots["pup"]),
		fmt.Sprintf("  Reviewer          : %s", rec.Slots["reviewer"]),
		fmt.Sprintf("  Scout             : %s", rec.Slots["scout"]),
	}, theme.ColorGold))
	fmt.Println()

	// Act 4: Workspace & Provider preferences
	projDir := opts.DefaultCwd
	if projDir == "" {
		projDir = config.DetectDefaultProjectsDir(paths)
	}
	if !opts.Demo {
		fmt.Printf("%s Default projects directory [%s]: ", t.Amber.Render("?"), projDir)
		if line, err := reader.ReadString('\n'); err == nil && strings.TrimSpace(line) != "" {
			projDir = strings.TrimSpace(line)
		}
	}
	var steps []string
	if msg, err := saveDefaultCwd(paths, projDir, opts.DryRun); err == nil {
		steps = append(steps, msg)
		fmt.Println("  " + t.Badge("ok", msg))
	}

	prov := opts.DefaultProvider
	addOnly := false
	if opts.AddProvider != "" {
		prov = opts.AddProvider
		addOnly = true
	} else if prov == "" && !opts.Demo {
		fmt.Printf("%s Primary pack ecosystem (claude / neon / codex / hybrid) [claude]: ", t.Amber.Render("?"))
		if line, err := reader.ReadString('\n'); err == nil && strings.TrimSpace(line) != "" {
			prov = strings.TrimSpace(line)
		} else {
			prov = "claude"
		}
	} else if prov == "" {
		prov = "claude"
	}
	if msg, err := configureProvider(paths, prov, addOnly, opts.DryRun); err == nil {
		steps = append(steps, msg)
		fmt.Println("  " + t.Badge("ok", msg))
	}

	ch := opts.Channel
	if ch == "" && !opts.Demo {
		fmt.Printf("%s Update channel (stable / beta / latest) [stable]: ", t.Amber.Render("?"))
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

	// Act 5: Install skills + rules + howl binary
	if !opts.SkipInstall && paths.RepoRoot != "" {
		fmt.Println()
		fmt.Println(t.Amber.Render("Act 4 // Installing WolfePack rules, skills, and `howl` binary..."))
		instRep, err := installer.Run(installer.Options{
			SrcRepo:    paths.RepoRoot,
			ClaudeHome: paths.ClaudeHome,
			HowlBin:    paths.HowlInstallBin,
			DryRun:     opts.DryRun,
			InstallBin: true,
		})
		if err != nil {
			return AgentOutput{}, 1, err
		}
		for _, a := range instRep.Actions {
			kind := "ok"
			if a.Status == "would_install" || a.Status == "would_update" {
				kind = "pending"
			}
			fmt.Println("  " + t.Badge(kind, fmt.Sprintf("%-22s %s", a.Target, t.Muted.Render(a.Detail))))
		}
	}

	// Act 6: Finish & Offer WolfeDen
	actions := computeUserActions(paths, doctor.Run(paths))
	fmt.Println()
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
	fmt.Println(t.Box("SETUP COMPLETE // BY THE FIRESIDE", summaryLines, theme.ColorEmerald))

	if !opts.Demo && !opts.DryRun {
		fmt.Printf("\n%s Launch WolfeDen UI now (`howl den open`)? [Y/n]: ", t.Amber.Render("?"))
		if line, err := reader.ReadString('\n'); err == nil {
			ans := strings.ToLower(strings.TrimSpace(line))
			if ans == "" || ans == "y" || ans == "yes" {
				if _, err := den.Open(paths, "127.0.0.1", config.DefaultPort, projDir); err != nil {
					fmt.Fprintln(os.Stderr, t.Gold.Render("Note: "+err.Error()))
				}
			}
		}
	}

	return AgentOutput{
		Mode:                "interactive",
		DryRun:              opts.DryRun,
		Ready:               len(actions) == 0,
		Doctor:              rep,
		RecommendedPack:     rec,
		StepsApplied:        steps,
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
