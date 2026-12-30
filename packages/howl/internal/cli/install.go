package cli

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func resolveInstallHomes(paths config.Paths, claudeHome, geminiConfig, codexHome string) (string, string) {
	if geminiConfig == "" && claudeHome == "" {
		if envG := os.Getenv("GEMINI_CONFIG_DIR"); envG != "" {
			geminiConfig = envG
		} else if paths.HomeDir != "" {
			geminiConfig = filepath.Join(paths.HomeDir, ".gemini", "config")
		}
	}
	if codexHome == "" && claudeHome == "" {
		if envC := os.Getenv("CODEX_HOME"); envC != "" {
			codexHome = envC
		} else if paths.HomeDir != "" {
			cand := filepath.Join(paths.HomeDir, ".codex")
			if st, statErr := os.Stat(cand); statErr == nil && st.IsDir() {
				codexHome = cand
			}
		}
	}
	return geminiConfig, codexHome
}

func newInstallCmd() *cobra.Command {
	var dryRun bool
	var jsonOut bool
	var only string
	var claudeHome string
	var geminiConfig string
	var codexHome string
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
			geminiConfig, codexHome = resolveInstallHomes(paths, claudeHome, geminiConfig, codexHome)
			rep, err := installer.Run(installer.Options{
				SrcRepo:      paths.RepoRoot,
				ClaudeHome:   paths.ClaudeHome,
				GeminiConfig: geminiConfig,
				CodexHome:    codexHome,
				HowlBin:      paths.HowlInstallBin,
				Only:         only,
				DryRun:       dryRun,
				InstallBin:   installSelf,
			})
			if err != nil {
				return err
			}
			if jsonOut {
				enc := json.NewEncoder(cmd.OutOrStdout())
				enc.SetIndent("", "  ")
				return enc.Encode(rep)
			}
			out := cmd.OutOrStdout()
			fmt.Fprintln(out, t.MiniHeader("howl install", paths.ClaudeHome))
			if dryRun {
				fmt.Fprintln(out, t.Gold.Render("  [dry-run] No files written"))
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
				fmt.Fprintln(out, "  "+t.Badge(kind, line))
			}
			return nil
		},
	}

	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Show what would be installed or backed up without writing files")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output structured JSON report")
	cmd.Flags().StringVar(&only, "only", "", "Install a single part: skills, claude-md, config, or self")
	cmd.Flags().StringVar(&claudeHome, "claude-home", "", "Override destination directory (defaults to ~/.claude or $CLAUDE_HOME)")
	cmd.Flags().StringVar(&geminiConfig, "gemini-config", "", "Override Antigravity config directory (defaults to ~/.gemini/config)")
	cmd.Flags().StringVar(&codexHome, "codex-home", "", "Override Codex home directory (defaults to ~/.codex when present)")
	cmd.Flags().BoolVar(&installSelf, "self", true, "Also install this howl executable into user PATH")

	return cmd
}

func newRepairCmd() *cobra.Command {
	var dryRun bool
	var jsonOut bool
	var source string
	var claudeHome string
	var geminiConfig string
	var codexHome string
	var installSelf bool

	cmd := &cobra.Command{
		Use:   "repair",
		Short: "Re-sync and verify managed WolfePack rules, skills, settings, and PATH/shim",
		RunE: func(cmd *cobra.Command, args []string) error {
			if jsonOut {
				theme.DisableColor()
			}
			t := theme.Default()
			repoOverride := source
			if repoOverride == "" {
				repoOverride = flagRepo
			}
			paths, err := config.ResolvePaths(repoOverride, claudeHome)
			if err != nil {
				return err
			}
			geminiConfig, codexHome = resolveInstallHomes(paths, claudeHome, geminiConfig, codexHome)
			howlBin := paths.HowlInstallBin
			if claudeHome != "" {
				howlBin = ""
			}
			rep, err := installer.Repair(installer.Options{
				SrcRepo:      paths.RepoRoot,
				ClaudeHome:   paths.ClaudeHome,
				GeminiConfig: geminiConfig,
				CodexHome:    codexHome,
				HowlBin:      howlBin,
				DryRun:       dryRun,
				InstallBin:   installSelf,
			})
			if err != nil {
				return err
			}
			out := cmd.OutOrStdout()
			if jsonOut {
				enc := json.NewEncoder(out)
				enc.SetIndent("", "  ")
				return enc.Encode(rep)
			}
			fmt.Fprintln(out, t.MiniHeader("howl repair", paths.ClaudeHome))
			if dryRun {
				fmt.Fprintln(out, t.Gold.Render("  [dry-run] No files written"))
			}
			for _, a := range rep.Actions {
				kind := "ok"
				switch a.Status {
				case "repaired":
					kind = "ok"
				case "would_repair", "would_install", "would_update":
					kind = "pending"
				case "warning", "skipped":
					kind = "warn"
				}
				line := fmt.Sprintf("%-22s %s", a.Target, t.Muted.Render(a.Detail))
				if a.Backup != "" {
					line += t.Muted.Render(" (backup: " + a.Backup + ")")
				}
				fmt.Fprintln(out, "  "+t.Badge(kind, line))
			}
			return nil
		},
	}

	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview items that would be repaired without writing files")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output structured JSON report")
	cmd.Flags().StringVar(&source, "source", "", "Path to WolfePack source repo (defaults to --repo or auto-detected checkout)")
	cmd.Flags().StringVar(&claudeHome, "claude-home", "", "Override destination directory (defaults to ~/.claude or $CLAUDE_HOME)")
	cmd.Flags().StringVar(&geminiConfig, "gemini-config", "", "Override Antigravity config directory (defaults to ~/.gemini/config)")
	cmd.Flags().StringVar(&codexHome, "codex-home", "", "Override Codex home directory (defaults to ~/.codex when present)")
	cmd.Flags().BoolVar(&installSelf, "self", false, "Also re-install this howl executable into user PATH")

	return cmd
}

func newUninstallCmd() *cobra.Command {
	var dryRun bool
	var yes bool
	var jsonOut bool
	var source string
	var removeConfig bool
	var removeShim bool
	var claudeHome string
	var geminiConfig string
	var codexHome string

	cmd := &cobra.Command{
		Use:   "uninstall",
		Short: "Remove WolfePack-managed rules, skills, and plugins while preserving user memory and projects",
		RunE: func(cmd *cobra.Command, args []string) error {
			if jsonOut {
				theme.DisableColor()
			}
			t := theme.Default()
			repoOverride := source
			if repoOverride == "" {
				repoOverride = flagRepo
			}
			paths, err := config.ResolvePaths(repoOverride, claudeHome)
			if err != nil {
				return err
			}
			geminiConfig, codexHome = resolveInstallHomes(paths, claudeHome, geminiConfig, codexHome)
			howlBin := paths.HowlInstallBin
			if claudeHome != "" {
				howlBin = ""
			}
			// Safe default: refuse destructive removal without --yes unless --dry-run is set.
			effectiveDryRun := dryRun || !yes
			rep, err := installer.Uninstall(installer.UninstallOptions{
				SrcRepo:      paths.RepoRoot,
				ClaudeHome:   paths.ClaudeHome,
				GeminiConfig: geminiConfig,
				CodexHome:    codexHome,
				HowlBin:      howlBin,
				RemoveShim:   removeShim,
				RemoveConfig: removeConfig,
				DryRun:       effectiveDryRun,
			})
			if err != nil {
				return err
			}
			out := cmd.OutOrStdout()
			if jsonOut {
				enc := json.NewEncoder(out)
				enc.SetIndent("", "  ")
				return enc.Encode(rep)
			}
			fmt.Fprintln(out, t.MiniHeader("howl uninstall", paths.ClaudeHome))
			if dryRun {
				fmt.Fprintln(out, t.Gold.Render("  [dry-run] No files removed"))
			} else if !yes {
				fmt.Fprintln(out, t.Gold.Render("  [preview] Refusing destructive removal without --yes; re-run with --yes to apply."))
			}
			if len(rep.Actions) == 0 {
				fmt.Fprintln(out, t.Muted.Render("  No managed WolfePack artifacts found."))
			}
			for _, a := range rep.Actions {
				kind := "ok"
				switch a.Status {
				case "would_remove":
					kind = "pending"
				case "removed":
					kind = "removed"
				case "preserved":
					kind = "kept"
				case "skipped", "warning":
					kind = "warn"
				}
				line := fmt.Sprintf("%-22s %s", a.Target, t.Muted.Render(a.Detail))
				fmt.Fprintln(out, "  "+t.Badge(kind, line))
			}
			fmt.Fprintln(out, t.Muted.Render("  Preserved user state: ~/.wolfepack/memory/, user repos, .env, settings.json, ~/.claude/projects/"))
			return nil
		},
	}

	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview what would be removed without deleting any files")
	cmd.Flags().BoolVar(&yes, "yes", false, "Confirm removal of WolfePack-managed artifacts")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output structured JSON report")
	cmd.Flags().StringVar(&source, "source", "", "Optional WolfePack repo path to scope managed skill removal")
	cmd.Flags().BoolVar(&removeConfig, "remove-config", false, "Also remove wolfepack.config.yaml (never touches .env or memory)")
	cmd.Flags().BoolVar(&removeShim, "remove-shim", false, "Also remove the installed howl binary/shim")
	cmd.Flags().StringVar(&claudeHome, "claude-home", "", "Override destination directory (defaults to ~/.claude or $CLAUDE_HOME)")
	cmd.Flags().StringVar(&geminiConfig, "gemini-config", "", "Override Antigravity config directory (defaults to ~/.gemini/config)")
	cmd.Flags().StringVar(&codexHome, "codex-home", "", "Override Codex home directory (defaults to ~/.codex when present)")

	return cmd
}

func newMigrateCmd() *cobra.Command {
	var dryRun bool
	var jsonOut bool
	var source string
	var claudeHome string
	var geminiConfig string
	var codexHome string

	cmd := &cobra.Command{
		Use:   "migrate",
		Short: "Safely detect, back up, and migrate existing WolfePack/provider installs",
		RunE: func(cmd *cobra.Command, args []string) error {
			if jsonOut {
				theme.DisableColor()
			}
			t := theme.Default()
			repoOverride := source
			if repoOverride == "" {
				repoOverride = flagRepo
			}
			paths, err := config.ResolvePaths(repoOverride, claudeHome)
			if err != nil {
				return err
			}
			srcRepo := repoOverride
			if srcRepo == "" {
				srcRepo = paths.RepoRoot
			}
			rep, err := installer.Migrate(installer.MigrateOptions{
				HomeDir:      paths.HomeDir,
				SrcRepo:      srcRepo,
				ClaudeHome:   paths.ClaudeHome,
				GeminiConfig: geminiConfig,
				CodexHome:    codexHome,
				DryRun:       dryRun,
			})
			if err != nil {
				return err
			}
			out := cmd.OutOrStdout()
			if jsonOut {
				enc := json.NewEncoder(out)
				enc.SetIndent("", "  ")
				return enc.Encode(rep)
			}
			fmt.Fprintln(out, t.MiniHeader("howl migrate", paths.HomeDir))
			if dryRun {
				fmt.Fprintln(out, t.Gold.Render("  [dry-run] No files written or backed up"))
			}
			if len(rep.Detected) == 0 {
				fmt.Fprintln(out, t.Muted.Render("  No legacy or drifted artifacts detected."))
			} else {
				fmt.Fprintf(out, "  Backup dir: %s\n", rep.BackupDir)
				for _, d := range rep.Detected {
					fmt.Fprintf(out, "  %s %-12s %-10s %s (%s)\n", t.Badge("pending", ""), d.Provider, d.Kind, d.Path, d.Reason)
				}
			}
			for _, a := range rep.Actions {
				kind := "ok"
				switch a.Status {
				case "would_backup", "would_install", "would_update":
					kind = "pending"
				case "preserved":
					kind = "kept"
				case "warning", "skipped":
					kind = "warn"
				}
				line := fmt.Sprintf("%-26s %s", a.Target, t.Muted.Render(a.Detail))
				if a.Backup != "" {
					line += t.Muted.Render(" (backup: " + a.Backup + ")")
				}
				fmt.Fprintln(out, "  "+t.Badge(kind, line))
			}
			if len(rep.Preserved) > 0 {
				fmt.Fprintln(out, t.Muted.Render(fmt.Sprintf("  Strictly preserved %d protected path(s) (RULES.md, memory, projects, .env, settings.json).", len(rep.Preserved))))
			}
			return nil
		},
	}

	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview detected legacy artifacts and planned backup/migration steps without mutating disk")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output structured JSON report")
	cmd.Flags().StringVar(&source, "source", "", "Path to WolfePack source repo (defaults to --repo or auto-detected checkout)")
	cmd.Flags().StringVar(&claudeHome, "claude-home", "", "Override Claude home directory (defaults to ~/.claude or $CLAUDE_HOME)")
	cmd.Flags().StringVar(&geminiConfig, "gemini-config", "", "Override Antigravity config directory (defaults to ~/.gemini/config)")
	cmd.Flags().StringVar(&codexHome, "codex-home", "", "Override Codex home directory (defaults to ~/.codex when present)")

	return cmd
}
