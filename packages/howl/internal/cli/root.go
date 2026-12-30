package cli

import (
	"errors"
	"fmt"
	"os"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/version"
)

// ExitError signals a specific non-zero exit code without duplicate Cobra usage noise.
type ExitError struct {
	Code int
	Err  error
}

func (e *ExitError) Error() string {
	if e.Err != nil {
		return e.Err.Error()
	}
	return fmt.Sprintf("exit status %d", e.Code)
}

var (
	flagNoColor bool
	flagRepo    string
)

// NewRootCmd constructs the cozy Cobra CLI tree.
func NewRootCmd() *cobra.Command {
	root := &cobra.Command{
		Use:           "howl",
		Short:         "Cozy cross-platform CLI for WolfePack, packrun Pups, and WolfeDen",
		SilenceUsage:  true,
		SilenceErrors: true,
		PersistentPreRun: func(cmd *cobra.Command, args []string) {
			theme.SetNoColor(flagNoColor)
		},
		RunE: func(cmd *cobra.Command, args []string) error {
			t := theme.Default()
			fmt.Println(t.Banner("Warm & cozy AI coding pack — " + version.String()))
			fmt.Println(t.Box("QUICK COMMANDS", []string{
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl setup")), "Interactive cozy setup (or `--agent` for AI agents)"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl install")), "Install rules, skills, starter config & binary"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl den open")), "Launch WolfeDen dashboard (http://127.0.0.1:4100)"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl logs")), "Tail WolfeDen server, proxy & bridge logs (`-f`, `--errors`)"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl doctor")), "System, GPU, port & config health check (`--json`)"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl run")), "Dispatch a Pup (DeepSeek / GLM-5.4 / Qwen4 / Codex)"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl node")), "Initialize, serve, probe & benchmark a LAN node"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl recall")), "Cross-session FTS5 search across Claude, Neon & Codex"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl memory")), "Inspect token budgets & sync USER.md + MEMORY.md"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl schedule")), "Manage built-in cron jobs & zero-token watchers"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl undo")), "Preview & roll back turn-level Git checkpoints"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl update")), "Check or apply SemVer updates (`stable|beta|latest`)"),
				fmt.Sprintf("  %s %s", t.Amber.Render(fmt.Sprintf("%-14s", "howl glossary")), "Plain-English Jargon Decoder cards"),
			}, theme.ColorGold))
			fmt.Println()
			fmt.Println(t.Muted.Render("Run `howl --help` or `howl <command> --help` for all flags & shell completions."))
			return nil
		},
	}

	root.PersistentFlags().BoolVar(&flagNoColor, "no-color", false, "Disable ANSI colors and box borders")
	root.PersistentFlags().StringVar(&flagRepo, "repo", "", "Path to local wolfepack checkout")

	root.AddCommand(
		newRunCmd(),
		newNodeCmd(),
		newSetupCmd(),
		newInstallCmd(),
		newMigrateCmd(),
		newRepairCmd(),
		newUninstallCmd(),
		newDenCmd(),
		newLogsCmd(),
		newDoctorCmd(),
		newRecallCmd(),
		newMemoryCmd(),
		newScheduleCmd(),
		newUndoCmd(),
		newUpdateCmd(),
		newGlossaryCmd(),
		newVersionCmd(),
	)
	return root
}

// Execute runs the root command and returns the OS process exit code.
func Execute() int {
	root := NewRootCmd()
	if err := root.Execute(); err != nil {
		var exitErr *ExitError
		if errors.As(err, &exitErr) {
			if exitErr.Err != nil {
				fmt.Fprintln(os.Stderr, exitErr.Err.Error())
			}
			return exitErr.Code
		}
		fmt.Fprintln(os.Stderr, err.Error())
		return 1
	}
	return 0
}
