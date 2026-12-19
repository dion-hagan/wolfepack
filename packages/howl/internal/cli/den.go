package cli

import (
	"encoding/json"
	"fmt"
	"os"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/den"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func newDenCmd() *cobra.Command {
	var host string
	var port int
	var defaultCwd string
	var extraRuns []string
	var jsonOut bool

	denCmd := &cobra.Command{
		Use:   "den",
		Short: "Start, open, stop, or inspect the local WolfeDen web UI",
	}
	denCmd.PersistentFlags().StringVar(&host, "host", "127.0.0.1", "Listen host")
	denCmd.PersistentFlags().IntVar(&port, "port", config.DefaultPort, "WolfeDen server port")

	startCmd := &cobra.Command{
		Use:   "start",
		Short: "Ensure WolfeDen server.py is running in the background",
		RunE: func(cmd *cobra.Command, args []string) error {
			paths, err := config.ResolvePaths(flagRepo, "")
			if err != nil {
				return err
			}
			st, err := den.Start(paths, host, port, defaultCwd, extraRuns)
			if err != nil {
				return err
			}
			t := theme.Default()
			fmt.Println(t.Badge("ok", fmt.Sprintf("WolfeDen listening at %s (sessions: %d)", t.Cyan.Render(st.URL), st.Sessions)))
			return nil
		},
	}
	startCmd.Flags().StringVar(&defaultCwd, "default-cwd", "", "Default projects directory override")
	startCmd.Flags().StringSliceVar(&extraRuns, "extra-runs-dir", nil, "Additional packrun runs/ folders")

	openCmd := &cobra.Command{
		Use:   "open",
		Short: "Start WolfeDen if needed and open it in Edge/Chrome app mode or your browser",
		RunE: func(cmd *cobra.Command, args []string) error {
			paths, err := config.ResolvePaths(flagRepo, "")
			if err != nil {
				return err
			}
			st, err := den.Open(paths, host, port, defaultCwd)
			if err != nil {
				return err
			}
			t := theme.Default()
			fmt.Println(t.Badge("ok", "Opened WolfeDen at "+t.Cyan.Render(st.URL)))
			return nil
		},
	}
	openCmd.Flags().StringVar(&defaultCwd, "default-cwd", "", "Default projects directory override")

	stopCmd := &cobra.Command{
		Use:   "stop",
		Short: "Stop the local WolfeDen server listening on --port",
		RunE: func(cmd *cobra.Command, args []string) error {
			if err := den.Stop(port); err != nil {
				return err
			}
			t := theme.Default()
			fmt.Println(t.Badge("ok", fmt.Sprintf("Stopped local WolfeDen server on port %d (if running)", port)))
			return nil
		},
	}

	statusCmd := &cobra.Command{
		Use:   "status",
		Short: "Show WolfeDen server status, session count, and remote ngrok settings",
		RunE: func(cmd *cobra.Command, args []string) error {
			if jsonOut {
				theme.DisableColor()
			}
			paths, err := config.ResolvePaths(flagRepo, "")
			if err != nil {
				return err
			}
			st := den.GetStatus(paths, host, port)
			if jsonOut {
				enc := json.NewEncoder(os.Stdout)
				enc.SetIndent("", "  ")
				return enc.Encode(st)
			}
			t := theme.Default()
			kind, msg := "warn", fmt.Sprintf("offline (%s)", st.URL)
			if st.Running {
				kind, msg = "ok", fmt.Sprintf("online at %s (%d sessions)", st.URL, st.Sessions)
			}
			lines := []string{
				"  " + t.Badge(kind, msg),
				fmt.Sprintf("  Remote ngrok : enabled=%v domain=%s", st.NgrokEnabled, st.NgrokDomain),
				fmt.Sprintf("  Default CWD  : %s", st.DefaultCwd),
			}
			fmt.Println(t.Box("WOLFEDEN STATUS", lines, theme.ColorCyan))
			return nil
		},
	}
	statusCmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON status")

	denCmd.AddCommand(startCmd, openCmd, stopCmd, statusCmd, newLogsCmd())
	return denCmd
}
