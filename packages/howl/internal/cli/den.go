package cli

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/signal"
	"sort"
	"strings"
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
	var (
		diagJSON        bool
		diagOutput      string
		diagMaxLogLines int
		diagMaxLogBytes int64
		diagProviders   bool
		diagForce       bool
	)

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

	// diagnostics (wp-kzl.2): a support bundle that is scrubbed before it
	// leaves the machine. --repo comes from the root persistent flag.
	diagnosticsCmd := &cobra.Command{
		Use:   "diagnostics",
		Short: "Collect a redacted diagnostics bundle for support",
		Long: "Collect what is needed to debug a WolfeDen install, then scrub it\n" +
			"before anything is printed or zipped: how the resources resolved\n" +
			"(packaged bundle or git checkout), live proxy/server status, and\n" +
			"bounded tails of the server, proxy and ngrok logs.\n" +
			"\n" +
			"Every collected value passes through the redaction engine first:\n" +
			"bearer/API-key material, credential headers, token/secret/password\n" +
			"key-value pairs and the OS home directory path are replaced. Credential\n" +
			"files (.env, runtime-tokens.json, SSH keys) are never opened.\n" +
			"\n" +
			"A stopped WolfeDen, a missing log or an unresolved bundle is reported,\n" +
			"not fatal.\n" +
			"\n" +
			"Examples:\n" +
			"  howl den diagnostics                  print a redacted summary\n" +
			"  howl den diagnostics --json           print the full report as JSON\n" +
			"  howl den diagnostics --output d.zip   write a shareable .zip bundle\n" +
			"  howl den diagnostics --providers      also probe provider CLI versions\n" +
			"  howl den diagnostics --repo <path>    resolve a different checkout",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			if diagJSON && diagOutput != "" {
				return fmt.Errorf("choose --json or --output, not both")
			}
			report, err := den.CollectDiagnostics(den.DiagnosticsOptions{
				RepoFlag:         flagRepo,
				Host:             host,
				Port:             port,
				MaxLogLines:      diagMaxLogLines,
				MaxLogBytes:      diagMaxLogBytes,
				IncludeProviders: diagProviders,
			})
			if err != nil {
				return err
			}
			out := cmd.OutOrStdout()
			switch {
			case diagJSON:
				theme.DisableColor()
				enc := json.NewEncoder(out)
				enc.SetIndent("", "  ")
				return enc.Encode(report)
			case diagOutput != "":
				if werr := den.WriteDiagnosticsBundleWithOptions(report, diagOutput, den.BundleOptions{Force: diagForce}); werr != nil {
					return werr
				}
				t := theme.Default()
				fmt.Fprintln(out, t.Badge("ok", fmt.Sprintf("Wrote the redacted diagnostics bundle to %s", t.Cyan.Render(diagOutput))))
				printDiagnosticsSummary(out, report)
				return nil
			default:
				printDiagnosticsSummary(out, report)
				return nil
			}
		},
	}
	diagnosticsCmd.Flags().BoolVar(&diagJSON, "json", false, "Print the redacted report as JSON")
	diagnosticsCmd.Flags().StringVar(&diagOutput, "output", "", "Write a .zip bundle (diagnostics.json + redacted logs/) instead of printing")
	diagnosticsCmd.Flags().IntVar(&diagMaxLogLines, "max-log-lines", den.DefaultDiagMaxLogLines, "Trailing lines kept per log file")
	diagnosticsCmd.Flags().Int64Var(&diagMaxLogBytes, "max-log-bytes", den.DefaultDiagMaxLogBytes, "Trailing bytes read per log file")
	diagnosticsCmd.Flags().BoolVar(&diagProviders, "providers", false, "Also probe provider CLI availability and version strings")
	diagnosticsCmd.Flags().BoolVar(&diagForce, "force", false, "Overwrite an existing --output bundle")

	denCmd.AddCommand(startCmd, serveCmd, restartCmd, openCmd, stopCmd, statusCmd, newLogsCmd(), diagnosticsCmd)
	return denCmd
}

// diagLabelWidth is the width of the label column in the diagnostics box, so
// every row's value starts in the same column.
const diagLabelWidth = 13

// printDiagnosticsSummary renders the human-facing `howl den diagnostics` box.
// It reports counts and already-redacted paths only; a log body is never
// printed here, it goes to the bundle's logs/ entries.
func printDiagnosticsSummary(out io.Writer, r *den.DiagnosticsReport) {
	t := theme.Default()
	state := t.Badge("warn", fmt.Sprintf("offline (%s)", r.Den.URL))
	if r.Den.Running {
		state = t.Badge("ok", fmt.Sprintf("online at %s (%d sessions)", r.Den.URL, r.Den.Sessions))
	}
	lines := []string{
		"  " + t.Badge("info", "collected "+r.GeneratedAt),
		fmt.Sprintf("  howl         : %s (%s/%s, %s)", r.Howl.Version, r.System.OS, r.System.Arch, r.System.GoVersion),
		fmt.Sprintf("  Resources    : %s", r.Bundle.Mode),
	}
	if r.Bundle.RepoRoot != "" {
		lines = append(lines, fmt.Sprintf("  Repo root    : %s", r.Bundle.RepoRoot))
	}
	if r.Bundle.ServerScriptPath != "" {
		serverState := t.Rose.Render("missing")
		if r.Bundle.ServerScriptExists {
			serverState = t.Emerald.Render("present")
		}
		lines = append(lines, fmt.Sprintf("  server.py    : %s (%s)", r.Bundle.ServerScriptPath, serverState))
	}
	lines = append(lines, "  "+state)
	if r.Den.ProxyMode {
		lines = append(lines,
			fmt.Sprintf("  Proxy PID    : %d", r.Den.ProxyPID),
			fmt.Sprintf("  Backend PID  : %d (port %d)", r.Den.BackendPID, r.Den.BackendPort),
			fmt.Sprintf("  Boot SHA     : %s", r.Den.BootSHA),
			fmt.Sprintf("  Cutovers     : %d", r.Den.CutoverCount),
		)
	}
	lines = append(lines, fmt.Sprintf("  Log dir      : %s", r.LogDir))
	// Align the log column to the longest name, starting from the width of the
	// box's label column, so a long file name does not push its own state out
	// of line with the log rows above it.
	nameWidth := diagLabelWidth
	for _, log := range r.Logs {
		if n := len(log.Name); n > nameWidth {
			nameWidth = n
		}
	}
	for _, log := range r.Logs {
		logState := t.Rose.Render(log.Skipped)
		if log.Exists {
			logState = t.Emerald.Render(fmt.Sprintf("%d lines, %d bytes", log.Lines, log.BytesRead))
			if log.Truncated {
				logState += t.Amber.Render(" (truncated)")
			}
		}
		lines = append(lines, fmt.Sprintf("  %-*s : %s", nameWidth, log.Name, logState))
	}
	if len(r.Providers) > 0 {
		probes := make([]string, 0, len(r.Providers))
		for _, pv := range r.Providers {
			if pv.Found {
				probes = append(probes, fmt.Sprintf("%s %s", pv.Name, pv.Version))
				continue
			}
			probes = append(probes, pv.Name+" (missing)")
		}
		lines = append(lines, fmt.Sprintf("  Providers    : %s", strings.Join(probes, ", ")))
	}
	lines = append(lines, fmt.Sprintf("  Redactions   : %d %s", r.Redaction.Total, denRedactionBreakdown(r.Redaction)))
	for _, note := range r.Notes {
		lines = append(lines, t.Amber.Render("  ! "+note))
	}
	fmt.Fprintln(out, t.Box("WOLFEDEN DIAGNOSTICS", lines, theme.ColorCyan))
}

// denRedactionBreakdown renders the per-rule replacement counts in a stable
// order, so repeated runs of the same bundle diff cleanly.
func denRedactionBreakdown(s den.RedactionSummary) string {
	if len(s.ByRule) == 0 {
		return "(nothing matched)"
	}
	rules := make([]string, 0, len(s.ByRule))
	for name, count := range s.ByRule {
		rules = append(rules, fmt.Sprintf("%s=%d", name, count))
	}
	sort.Strings(rules)
	return "(" + strings.Join(rules, " ") + ")"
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
