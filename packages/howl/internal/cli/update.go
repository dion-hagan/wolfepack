package cli

import (
	"encoding/json"
	"fmt"
	"os"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/updater"
)

func newUpdateCmd() *cobra.Command {
	var channel string
	var apply bool
	var noFetch bool
	var jsonOut bool

	cmd := &cobra.Command{
		Use:   "update",
		Short: "Check or apply SemVer updates on stable, beta, or latest channels",
		RunE: func(cmd *cobra.Command, args []string) error {
			if jsonOut {
				theme.DisableColor()
			}
			paths, err := config.ResolvePaths(flagRepo, "")
			if err != nil {
				return err
			}
			st, err := updater.CheckOrApply(paths, channel, apply, !noFetch)
			if err != nil {
				return err
			}
			if jsonOut {
				enc := json.NewEncoder(os.Stdout)
				enc.SetIndent("", "  ")
				return enc.Encode(st)
			}
			t := theme.Default()
			kind := "ok"
			if !st.OK {
				kind = "warn"
			} else if st.UpdateAvailable && !st.Applied {
				kind = "pending"
			}
			fmt.Println(t.Badge(kind, fmt.Sprintf("[%s] v%s — %s", st.Channel, st.CurrentVersion, st.Detail)))
			if !st.OK {
				return &ExitError{Code: 1}
			}
			return nil
		},
	}

	cmd.Flags().StringVar(&channel, "channel", "", "Override update channel: stable, beta, or latest")
	cmd.Flags().BoolVar(&apply, "apply", false, "Apply the update cleanly (fast-forward / tag checkout + skill sync)")
	cmd.Flags().BoolVar(&noFetch, "no-fetch", false, "Skip git fetch --tags origin before checking")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output structured JSON update status")
	return cmd
}
