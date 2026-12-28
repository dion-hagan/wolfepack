package cli

import (
	"encoding/json"
	"fmt"
	"os"
	"os/signal"
	"syscall"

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
	var noProxy bool
	var explicitHost bool
	var restartReason string

	denCmd := &cobra.Command{
		Use:   "den",
		Short: "Start, open, stop, restart, or inspect the local WolfeDen web UI",
	}
	denCmd.PersistentFlags().StringVar(&host, "host", "127.0.0.1", "Listen host")
	denCmd.PersistentFlags().IntVar(&port, "port", config.DefaultPort, "WolfeDen server port")

	startCmd := &cobra.Command{
		Use:   "start",
		Short: "Ensure WolfeDen is running in the background (via howl proxy by default)",
		RunE: func(cmd *cobra.Command, args []string) error {
			// ResolveDenPaths (wp-kzl.2): packaged desktop bundles resolve
			// alongside git checkouts; unusable --repo values fail closed.
			paths, err := config.ResolveDenPaths(flagRepo, "")
			if err != nil {
				return err
			}
			isExplicitHost := cmd.Flags().Changed("host") || denCmd.PersistentFlags().Changed("host")
			st, err := den.StartWithOptions(paths, den.StartOptions{
				ListenHost:    host,
				Port:          port,
				DefaultCwd:    defaultCwd,
				ExtraRunsDirs: extraRuns,
				NoProxy:       noProxy,
				ExplicitHost:  isExplicitHost,
			})
			if err != nil {
				return err
			}
			t := theme.Default()
			mode := "proxy"
			if !st.ProxyMode {
				mode = "direct"
			}
			fmt.Println(t.Badge("ok", fmt.Sprintf("WolfeDen listening at %s (mode: %s, sessions: %d)", t.Cyan.Render(st.URL), mode, st.Sessions)))
			return nil
		},
	}
	startCmd.Flags().StringVar(&defaultCwd, "default-cwd", "", "Default projects directory override")
	startCmd.Flags().StringSliceVar(&extraRuns, "extra-runs-dir", nil, "Additional packrun runs/ folders")
	startCmd.Flags().BoolVar(&noProxy, "no-proxy", false, "Run server.py directly without the howl reverse proxy")

	serveCmd := &cobra.Command{
		Use:   "serve",
		Short: "Run the long-lived howl reverse proxy supervisor in the foreground",
		RunE: func(cmd *cobra.Command, args []string) error {
			paths, err := config.ResolveDenPaths(flagRepo, "")
			if err != nil {
				return err
			}
			isExplicitHost := explicitHost || cmd.Flags().Changed("host") || denCmd.PersistentFlags().Changed("host")
			sup, err := den.NewProxySupervisor(den.ProxyConfig{
				Paths:         paths,
				Host:          host,
				ExplicitHost:  isExplicitHost,
				Port:          port,
				DefaultCwd:    defaultCwd,
				ExtraRunsDirs: extraRuns,
			})
			if err != nil {
				return err
			}
			ctx, stop := signal.NotifyContext(cmd.Context(), os.Interrupt, syscall.SIGTERM)
			defer stop()
			return sup.Run(ctx)
		},
	}
	serveCmd.Flags().StringVar(&defaultCwd, "default-cwd", "", "Default projects directory override")
	serveCmd.Flags().StringSliceVar(&extraRuns, "extra-runs-dir", nil, "Additional packrun runs/ folders")
	serveCmd.Flags().BoolVar(&explicitHost, "explicit-host", false, "Treat --host as an explicit override (disable LAN bind swap)")

	restartCmd := &cobra.Command{
		Use:   "restart",
		Short: "Perform a zero-downtime standby-then-promote backend restart",
		RunE: func(cmd *cobra.Command, args []string) error {
			// ResolveDenPaths (wp-kzl.2, Sycamore review): restart resolves
			// like start/serve/open — packaged bundles alongside git
			// checkouts, and an unusable --repo fails closed.
			paths, err := config.ResolveDenPaths(flagRepo, "")
			if err != nil {
				return err
			}
			if err := den.Restart(paths, port, restartReason); err != nil {
				return err
			}
			t := theme.Default()
			fmt.Println(t.Badge("ok", fmt.Sprintf("Restarted WolfeDen backend on port %d (zero-downtime cutover complete)", port)))
			return nil
		},
	}
	restartCmd.Flags().StringVar(&restartReason, "reason", "cli restart", "Reason recorded for the reload")

	openCmd := &cobra.Command{
		Use:   "open",
		Short: "Start WolfeDen if needed and open it in Edge/Chrome app mode or your browser",
		RunE: func(cmd *cobra.Command, args []string) error {
			paths, err := config.ResolveDenPaths(flagRepo, "")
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
		Short: "Stop the local WolfeDen proxy/server listening on --port",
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
			// Status is diagnostic: a bundle-resolution failure must not block
			// reporting the live server, so keep whatever paths resolved and
			// surface the hint as a line instead of an error (wp-kzl.2).
			paths, resolveErr := config.ResolveDenPaths(flagRepo, "")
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
			}
			if st.ProxyMode {
				lines = append(lines,
					fmt.Sprintf("  Proxy PID    : %d", st.ProxyPID),
					fmt.Sprintf("  Backend PID  : %d (port %d)", st.BackendPID, st.BackendPort),
					fmt.Sprintf("  Boot SHA     : %s", st.BootSHA),
					fmt.Sprintf("  Cutovers     : %d", st.CutoverCount),
				)
			}
			resLine := fmt.Sprintf("  Resources    : %s", denResourceMode(st))
			if st.RepoRoot != "" {
				resLine = fmt.Sprintf("  Resources    : %s (%s)", denResourceMode(st), st.RepoRoot)
			}
			lines = append(lines,
				fmt.Sprintf("  Remote ngrok : enabled=%v domain=%s", st.NgrokEnabled, st.NgrokDomain),
				fmt.Sprintf("  Default CWD  : %s", st.DefaultCwd),
				resLine,
			)
			if resolveErr != nil {
				lines = append(lines, fmt.Sprintf("  Resolve hint : %s", resolveErr))
			}
			fmt.Println(t.Box("WOLFEDEN STATUS", lines, theme.ColorCyan))
			return nil
		},
	}
	statusCmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON status")

	denCmd.AddCommand(startCmd, serveCmd, restartCmd, openCmd, stopCmd, statusCmd, newLogsCmd())
	return denCmd
}

// denResourceMode labels how WolfeDen resources resolved for the status box
// (wp-kzl.2): a packaged desktop bundle, a development checkout, or nothing.
func denResourceMode(st den.Status) string {
	switch {
	case st.RepoRoot == "":
		return "not found"
	case st.IsPackagedBundle:
		return "packaged bundle"
	default:
		return "git checkout"
	}
}
