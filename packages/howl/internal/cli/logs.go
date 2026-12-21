package cli

import (
	"fmt"
	"io"
	"os"
	"os/signal"
	"syscall"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/den"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

// newLogsCmd builds `howl logs` (also mounted as `howl den logs`): tail and
// follow the WolfeDen server, ngrok tunnel and bridge logs.
func newLogsCmd() *cobra.Command {
	var (
		follow   bool
		lines    int
		source   string
		errsOnly bool
		grep     string
		showPath bool
		raw      bool
	)

	cmd := &cobra.Command{
		Use:   "logs",
		Short: "Tail WolfeDen server, proxy, ngrok & bridge logs",
		Long: "Tail and follow the logs WolfeDen writes: the Python server\n" +
			"(stdout & stderr), the howl reverse proxy, the ngrok tunnel, and\n" +
			"the bridge JSONL log.\n" +
			"\n" +
			"Sources: all (default), server (err+out), err, out, proxy, ngrok, bridge.\n" +
			"Use --errors for error/traceback/5xx/ngrok lines only, --grep for a\n" +
			"case-insensitive regex or substring filter, and --raw for unprefixed output.\n" +
			"\n" +
			"Examples:\n" +
			"  howl logs -f                 follow everything live\n" +
			"  howl logs -s proxy           follow proxy cutover events\n" +
			"  howl logs -e -s ngrok        ngrok error lines only\n" +
			"  howl logs -g \"err|502\"       filter by pattern\n" +
			"  howl logs --path             show resolved paths, sizes & existence",
		RunE: func(cmd *cobra.Command, args []string) error {
			paths, err := config.ResolvePaths(flagRepo, "")
			if err != nil {
				return err
			}
			sources, err := den.ResolveLogSources(paths, source)
			if err != nil {
				return err
			}
			out := cmd.OutOrStdout()

			if showPath {
				return printLogPaths(out, sources)
			}

			ctx, stop := signal.NotifyContext(cmd.Context(), os.Interrupt, syscall.SIGTERM)
			defer stop()

			opts := den.LogOptions{
				Source:     source,
				Lines:      lines,
				Follow:     follow,
				ErrorsOnly: errsOnly,
				Grep:       grep,
				Raw:        raw,
			}
			return den.StreamLogs(ctx, sources, opts, out, sourcePrefix)
		},
	}

	cmd.Flags().BoolVarP(&follow, "follow", "f", false, "Follow log output live (handles rotation/truncation)")
	cmd.Flags().IntVarP(&lines, "lines", "n", den.DefaultLogLines, "Number of trailing lines per source")
	cmd.Flags().StringVarP(&source, "source", "s", "all", "Log source (all|server|err|out|proxy|ngrok|bridge)")
	cmd.Flags().BoolVarP(&errsOnly, "errors", "e", false, "Show only error, traceback, 5xx, and ngrok error lines")
	cmd.Flags().StringVarP(&grep, "grep", "g", "", "Case-insensitive substring/regex filter")
	cmd.Flags().BoolVar(&showPath, "path", false, "Print resolved log file paths, existence, and sizes then exit")
	cmd.Flags().BoolVar(&raw, "raw", false, "Omit [server]/[proxy]/[ngrok]/[bridge] prefixes and ANSI colors")
	return cmd
}

// sourcePrefix renders the coloured `[label] ` line prefix for a source.
// StreamLogs skips prefixes entirely when opts.Raw is set.
func sourcePrefix(src den.LogSource) string {
	t := theme.Default()
	switch src.Label {
	case "proxy":
		return t.Emerald.Render("[proxy] ")
	case "ngrok":
		return t.Amber.Render("[ngrok] ")
	case "bridge":
		return t.Muted.Render("[bridge] ")
	default:
		return t.Cyan.Render("[server] ")
	}
}

// printLogPaths writes each resolved path with its existence & size (--path).
func printLogPaths(out io.Writer, sources []den.LogSource) error {
	t := theme.Default()
	fmt.Fprintln(out, t.Bold.Render("WolfeDen log files:"))
	for _, info := range den.InspectLogPaths(sources) {
		state := t.Rose.Render("missing")
		if info.Exists {
			state = t.Emerald.Render(fmt.Sprintf("%d bytes", info.Size))
		}
		fmt.Fprintf(out, "  [%s] %s (%s)\n", info.Key, info.Path, state)
	}
	return nil
}
