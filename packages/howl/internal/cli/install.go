package cli

import (
	"encoding/json"
	"fmt"
	"os"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func newInstallCmd() *cobra.Command {
	var dryRun bool
	var jsonOut bool
	var only string
	var claudeHome string
	var installSelf bool

	cmd := &cobra.Command{
		Use:   "install",
		Short: "Install CLAUDE.md, skills/*, starter config, and the howl binary into user PATH",
		RunE: func(cmd *cobra.Command, args []string) error {
			if jsonOut {
				theme.DisableColor()
			}
			t := theme.Default()
			paths, err := config.ResolvePaths(flagRepo, claudeHome)
			if err != nil {
				return err
			}
			rep, err := installer.Run(installer.Options{
				SrcRepo:    paths.RepoRoot,
				ClaudeHome: paths.ClaudeHome,
				HowlBin:    paths.HowlInstallBin,
				Only:       only,
				DryRun:     dryRun,
				InstallBin: installSelf,
			})
			if err != nil {
				return err
			}
			if jsonOut {
				enc := json.NewEncoder(os.Stdout)
				enc.SetIndent("", "  ")
				return enc.Encode(rep)
			}
			fmt.Println(t.MiniHeader("howl install", paths.ClaudeHome))
			if dryRun {
				fmt.Println(t.Gold.Render("  [dry-run] No files written"))
			}
			for _, a := range rep.Actions {
				kind := "ok"
				if a.Status == "would_install" || a.Status == "would_update" {
					kind = "pending"
				}
				line := fmt.Sprintf("%-22s %s", a.Target, t.Muted.Render(a.Detail))
				if a.Backup != "" {
					line += t.Muted.Render(" (backup: " + a.Backup + ")")
				}
				fmt.Println("  " + t.Badge(kind, line))
			}
			return nil
		},
	}

	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Show what would be installed or backed up without writing files")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output structured JSON report")
	cmd.Flags().StringVar(&only, "only", "", "Install a single part: skills, claude-md, config, or self")
	cmd.Flags().StringVar(&claudeHome, "claude-home", "", "Override destination directory (defaults to ~/.claude or $CLAUDE_HOME)")
	cmd.Flags().BoolVar(&installSelf, "self", true, "Also install this howl executable into user PATH")

	return cmd
}
