package cli

import (
	"encoding/json"
	"os"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/setupcmd"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/version"
)

func newSetupCmd() *cobra.Command {
	var opts setupcmd.Options

	cmd := &cobra.Command{
		Use:   "setup",
		Short: "Interactive cozy setup wizard or --agent non-interactive installer",
		RunE: func(cmd *cobra.Command, args []string) error {
			opts.RepoRoot = flagRepo
			if opts.Agent {
				theme.DisableColor()
			}
			out, code, err := setupcmd.Run(opts, version.Get().Version)
			if opts.Agent {
				enc := json.NewEncoder(os.Stdout)
				enc.SetIndent("", "  ")
				_ = enc.Encode(out)
				if code != 0 {
					return &ExitError{Code: code, Err: err}
				}
				return nil
			}
			if err != nil {
				return &ExitError{Code: code, Err: err}
			}
			if code != 0 {
				return &ExitError{Code: code}
			}
			return nil
		},
	}

	cmd.Flags().BoolVar(&opts.Agent, "agent", false, "Agent-native non-interactive mode (outputs JSON to stdout)")
	cmd.Flags().BoolVar(&opts.DryRun, "dry-run", false, "Preview setup changes without writing files")
	cmd.Flags().BoolVar(&opts.Demo, "demo", false, "Non-interactive warm walkthrough preview")
	cmd.Flags().BoolVar(&opts.Check, "check", false, "Run system preflight check only")
	cmd.Flags().BoolVar(&opts.Glossary, "glossary", false, "Print Jargon Decoder cards only")
	cmd.Flags().BoolVar(&opts.Recommend, "recommend", false, "Run hardware/budget Smart Pack Advisor")
	cmd.Flags().BoolVar(&opts.SkipInstall, "skip-install", false, "Skip copying rules/skills (useful with --agent)")
	cmd.Flags().BoolVar(&opts.AutoInstall, "auto-install", false, "Automatically install missing external dependencies without prompting")
	cmd.Flags().BoolVar(&opts.NoInstall, "no-install", false, "Skip installing external dependencies")
	cmd.Flags().StringVar(&opts.DefaultProvider, "default-provider", "", "Set primary pack provider (claude, neon, codex, hybrid)")
	cmd.Flags().StringVar(&opts.AddProvider, "add-provider", "", "Add a provider to an existing setup without replacing default")
	cmd.Flags().StringVar(&opts.DefaultCwd, "default-cwd", "", "Default parent projects directory")
	cmd.Flags().StringVar(&opts.Channel, "channel", "", "Preferred release channel (stable, beta, latest)")
	cmd.Flags().StringVar(&opts.ClaudeHome, "claude-home", "", "Override ~/.claude directory (defaults to ~/.claude or $CLAUDE_HOME)")
	cmd.Flags().StringVar(&opts.GeminiConfig, "gemini-config", "", "Override Antigravity config directory (defaults to ~/.gemini/config)")
	cmd.Flags().StringVar(&opts.CodexHome, "codex-home", "", "Override Codex home directory (defaults to ~/.codex when present)")
	cmd.Flags().StringVar(&opts.Workload, "workload", "medium", "Advisor workload: light, medium, heavy, swarm")
	cmd.Flags().StringVar(&opts.PreferredCloud, "preferred-cloud", "claude", "Advisor preference: claude, codex, neon, local_only")
	cmd.Flags().Float64Var(&opts.WeeklyBudget, "budget", 25, "Target weekly budget in USD for --recommend")

	return cmd
}
