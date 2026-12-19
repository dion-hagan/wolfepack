package cli

import (
	"encoding/json"
	"fmt"
	"os"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/doctor"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func newDoctorCmd() *cobra.Command {
	var jsonOut bool
	var claudeHome string

	cmd := &cobra.Command{
		Use:   "doctor",
		Short: "Check tools, GPU/VRAM, live ports (:4100/:3456/:8085/:8100/:11434), and configs",
		RunE: func(cmd *cobra.Command, args []string) error {
			if jsonOut {
				theme.DisableColor()
			}
			paths, err := config.ResolvePaths(flagRepo, claudeHome)
			if err != nil {
				return err
			}
			rep := doctor.Run(paths)
			if jsonOut {
				enc := json.NewEncoder(os.Stdout)
				enc.SetIndent("", "  ")
				return enc.Encode(rep)
			}
			fmt.Print(doctor.Render(theme.Default(), rep))
			return nil
		},
	}

	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output clean structured JSON for agents")
	cmd.Flags().StringVar(&claudeHome, "claude-home", "", "Override ~/.claude directory")
	return cmd
}
