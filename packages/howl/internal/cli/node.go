package cli

import (
	"fmt"
	"strconv"
	"strings"

	"github.com/spf13/cobra"
)

// runNodePythonScript is indirection for unit tests to capture script dispatch
// without invoking Python.
var runNodePythonScript = runRepoPythonScript

func normalizeNodeTransport(transport string) (string, error) {
	mode := strings.ToLower(strings.TrimSpace(transport))
	switch mode {
	case "", "http", "packwire":
		return mode, nil
	default:
		return "", fmt.Errorf("unsupported --transport %q (expected http or packwire)", transport)
	}
}

func newNodeCmd() *cobra.Command {
	cmd := &cobra.Command{
		Use:   "node",
		Short: "Initialize, serve, probe, and benchmark a local or LAN compute node",
	}
	cmd.AddCommand(
		newNodeInitCmd(),
		newNodeServeCmd(),
		newNodeTokenCmd(),
		newNodeProbeCmd(),
		newNodeBenchCmd(),
		newNodeStatusCmd(),
		newNodePackwireCmd(),
	)
	return cmd
}

func newNodeInitCmd() *cobra.Command {
	var host, engine, model, urlStr, tokenEnv, location string
	var port, maxSlots, ctx int
	var yes, dryRun, jsonOut bool

	cmd := &cobra.Command{
		Use:   "init",
		Short: "Initialize compute node configuration (~/.wolfepack/lan-node.json) with hardware auto-detection",
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{"init"}
			if strings.TrimSpace(host) != "" {
				pyArgs = append(pyArgs, "--host", host)
			}
			if cmd.Flags().Changed("port") {
				pyArgs = append(pyArgs, "--port", strconv.Itoa(port))
			}
			if strings.TrimSpace(engine) != "" {
				pyArgs = append(pyArgs, "--engine", engine)
			}
			if strings.TrimSpace(model) != "" {
				pyArgs = append(pyArgs, "--model", model)
			}
			if cmd.Flags().Changed("max-slots") {
				pyArgs = append(pyArgs, "--max-slots", strconv.Itoa(maxSlots))
			}
			if cmd.Flags().Changed("ctx") {
				pyArgs = append(pyArgs, "--ctx", strconv.Itoa(ctx))
			}
			if strings.TrimSpace(location) != "" {
				pyArgs = append(pyArgs, "--location", location)
			}
			if strings.TrimSpace(urlStr) != "" {
				pyArgs = append(pyArgs, "--url", urlStr)
			}
			if strings.TrimSpace(tokenEnv) != "" {
				pyArgs = append(pyArgs, "--token-env", tokenEnv)
			}
			if yes {
				pyArgs = append(pyArgs, "--non-interactive")
			}
			if dryRun {
				pyArgs = append(pyArgs, "--dry-run")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runNodePythonScript("scripts/lan-node.py", pyArgs)
		},
	}

	cmd.Flags().StringVar(&host, "host", "", "Compute node bind host or IP")
	cmd.Flags().IntVar(&port, "port", 0, "Compute node server port")
	cmd.Flags().StringVar(&engine, "engine", "", "Inference engine backend (auto-detected when omitted)")
	cmd.Flags().StringVar(&model, "model", "", "Default model identifier")
	cmd.Flags().IntVar(&maxSlots, "max-slots", 0, "Maximum concurrent inference slots (auto-detected when omitted)")
	cmd.Flags().IntVar(&ctx, "ctx", 0, "Context window size (auto-detected when omitted)")
	cmd.Flags().StringVar(&location, "location", "", "Pool location: 'local' (this machine) or 'lan' (another machine); auto-derived from host when omitted")
	cmd.Flags().StringVar(&urlStr, "url", "", "Advertised compute node base URL")
	cmd.Flags().StringVar(&tokenEnv, "token-env", "", "Environment variable name holding the bearer token")
	cmd.Flags().BoolVarP(&yes, "yes", "y", false, "Run non-interactively")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview actions without writing config")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newNodeServeCmd() *cobra.Command {
	var host, engine, model, tokenEnv, transport string
	var port, maxSlots, ctx int
	var benchOnly, caffeinate, replaceExisting, dryRun, jsonOut bool

	cmd := &cobra.Command{
		Use:     "serve",
		Aliases: []string{"start"},
		Short:   "Start the compute node server (hardware-neutral launcher) using saved ~/.wolfepack/lan-node.json",
		RunE: func(cmd *cobra.Command, args []string) error {
			mode, err := normalizeNodeTransport(transport)
			if err != nil {
				return err
			}
			if benchOnly && mode != "packwire" {
				return fmt.Errorf("--bench-only requires --transport packwire")
			}
			if mode == "packwire" {
				pyArgs := []string{"serve"}
				if benchOnly {
					pyArgs = append(pyArgs, "--bench-only")
				}
				if strings.TrimSpace(host) != "" {
					pyArgs = append(pyArgs, "--upstream-host", host)
				}
				if cmd.Flags().Changed("port") {
					pyArgs = append(pyArgs, "--upstream-port", strconv.Itoa(port))
				}
				if strings.TrimSpace(engine) != "" {
					pyArgs = append(pyArgs, "--engine", engine)
				}
				if strings.TrimSpace(model) != "" {
					pyArgs = append(pyArgs, "--model", model)
				}
				if cmd.Flags().Changed("max-slots") {
					pyArgs = append(pyArgs, "--max-slots", strconv.Itoa(maxSlots))
				}
				if cmd.Flags().Changed("ctx") {
					pyArgs = append(pyArgs, "--ctx", strconv.Itoa(ctx))
				}
				if caffeinate {
					pyArgs = append(pyArgs, "--caffeinate")
				}
				if replaceExisting {
					pyArgs = append(pyArgs, "--replace-existing")
				}
				if dryRun {
					pyArgs = append(pyArgs, "--dry-run")
				}
				if jsonOut {
					pyArgs = append(pyArgs, "--json")
				}
				return runNodePythonScript("scripts/packwire_node.py", pyArgs)
			}

			pyArgs := []string{}
			if strings.TrimSpace(host) != "" {
				pyArgs = append(pyArgs, "--host", host)
			}
			if cmd.Flags().Changed("port") {
				pyArgs = append(pyArgs, "--port", strconv.Itoa(port))
			}
			if strings.TrimSpace(engine) != "" {
				pyArgs = append(pyArgs, "--engine", engine)
			}
			if strings.TrimSpace(model) != "" {
				pyArgs = append(pyArgs, "--model", model)
			}
			if cmd.Flags().Changed("max-slots") {
				pyArgs = append(pyArgs, "--max-slots", strconv.Itoa(maxSlots))
			}
			if cmd.Flags().Changed("ctx") {
				pyArgs = append(pyArgs, "--ctx", strconv.Itoa(ctx))
			}
			if strings.TrimSpace(tokenEnv) != "" {
				pyArgs = append(pyArgs, "--token-env", tokenEnv)
			}
			if caffeinate {
				pyArgs = append(pyArgs, "--caffeinate")
			}
			if replaceExisting {
				pyArgs = append(pyArgs, "--replace-existing")
			}
			if dryRun {
				pyArgs = append(pyArgs, "--dry-run")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runNodePythonScript("scripts/compute-server.py", pyArgs)
		},
	}

	cmd.Flags().StringVar(&host, "host", "", "Override bind host or IP")
	cmd.Flags().IntVar(&port, "port", 0, "Override server port")
	cmd.Flags().StringVar(&engine, "engine", "", "Override inference engine backend (llama-cpp, mlx-lm, vllm, basalt, ollama)")
	cmd.Flags().StringVar(&model, "model", "", "Override default model identifier")
	cmd.Flags().IntVar(&maxSlots, "max-slots", 0, "Override maximum concurrent slots (clamped 1..16)")
	cmd.Flags().IntVar(&ctx, "ctx", 0, "Override context window size")
	cmd.Flags().StringVar(&tokenEnv, "token-env", "", "Override bearer token environment variable name")
	cmd.Flags().StringVar(&transport, "transport", "", "Node transport mode: http (default) or packwire")
	cmd.Flags().BoolVar(&benchOnly, "bench-only", false, "Serve PackWire bench endpoint only (requires --transport packwire)")
	cmd.Flags().BoolVar(&caffeinate, "caffeinate", false, "Prevent macOS from sleeping while serving")
	cmd.Flags().BoolVar(&replaceExisting, "replace-existing", false, "Safely stop existing known inference/PackWire server(s) owned by the current user")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview server launch command without starting")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newNodeTokenCmd() *cobra.Command {
	var tokenEnv string
	var dryRun, jsonOut bool

	appendCommon := func(pyArgs []string) []string {
		if strings.TrimSpace(tokenEnv) != "" {
			pyArgs = append(pyArgs, "--token-env", tokenEnv)
		}
		if dryRun {
			pyArgs = append(pyArgs, "--dry-run")
		}
		if jsonOut {
			pyArgs = append(pyArgs, "--json")
		}
		return pyArgs
	}

	cmd := &cobra.Command{
		Use:   "token [generate|send <peer>|import [path]|status]",
		Short: "Manage LAN node bearer tokens (defaults to status)",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runNodePythonScript("scripts/lan-node.py", appendCommon([]string{"token", "status"}))
		},
	}

	cmd.PersistentFlags().StringVar(&tokenEnv, "token-env", "", "Environment variable name holding the bearer token")
	cmd.PersistentFlags().BoolVar(&dryRun, "dry-run", false, "Preview token operation without making changes")
	cmd.PersistentFlags().BoolVar(&jsonOut, "json", false, "Output JSON")

	generateCmd := &cobra.Command{
		Use:   "generate",
		Short: "Generate a new LAN node bearer token",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runNodePythonScript("scripts/lan-node.py", appendCommon([]string{"token", "generate"}))
		},
	}

	sendCmd := &cobra.Command{
		Use:   "send <peer>",
		Short: "Send the LAN node bearer token to a peer",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			return runNodePythonScript("scripts/lan-node.py", appendCommon([]string{"token", "send", args[0]}))
		},
	}

	importCmd := &cobra.Command{
		Use:   "import [path]",
		Short: "Import a LAN node bearer token from a file or stdin",
		Args:  cobra.MaximumNArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{"token", "import"}
			if len(args) > 0 {
				pyArgs = append(pyArgs, args[0])
			}
			return runNodePythonScript("scripts/lan-node.py", appendCommon(pyArgs))
		},
	}

	statusCmd := &cobra.Command{
		Use:   "status",
		Short: "Show LAN node bearer token status",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, args []string) error {
			return runNodePythonScript("scripts/lan-node.py", appendCommon([]string{"token", "status"}))
		},
	}

	cmd.AddCommand(generateCmd, sendCmd, importCmd, statusCmd)
	return cmd
}

func newNodeProbeCmd() *cobra.Command {
	var urlStr, tokenEnv string
	var timeout float64
	var checkAnthropic, noCheckAnthropic, dryRun, jsonOut bool

	cmd := &cobra.Command{
		Use:   "probe",
		Short: "Probe a LAN node's health and Anthropic-compatible endpoint",
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{}
			if checkAnthropic && !noCheckAnthropic {
				pyArgs = append(pyArgs, "--check-anthropic")
			}
			if strings.TrimSpace(urlStr) != "" {
				pyArgs = append(pyArgs, "--url", urlStr)
			}
			if strings.TrimSpace(tokenEnv) != "" {
				pyArgs = append(pyArgs, "--token-env", tokenEnv)
			}
			if cmd.Flags().Changed("timeout") {
				pyArgs = append(pyArgs, "--timeout", strconv.FormatFloat(timeout, 'f', -1, 64))
			}
			if dryRun {
				pyArgs = append(pyArgs, "--dry-run")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runNodePythonScript("scripts/lan-node-probe.py", pyArgs)
		},
	}

	cmd.Flags().BoolVar(&checkAnthropic, "check-anthropic", true, "Verify the Anthropic-compatible endpoint")
	cmd.Flags().BoolVar(&noCheckAnthropic, "no-check-anthropic", false, "Skip the Anthropic-compatible endpoint check")
	cmd.Flags().StringVar(&urlStr, "url", "", "LAN node base URL to probe")
	cmd.Flags().StringVar(&tokenEnv, "token-env", "", "Environment variable name holding the bearer token")
	cmd.Flags().Float64Var(&timeout, "timeout", 0, "Probe request timeout in seconds")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview probe command without executing")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newNodeBenchCmd() *cobra.Command {
	var slots, lanURL, localURL, outPath, tokenEnv, transport, peer string
	var jsonOut, dryRun bool

	cmd := &cobra.Command{
		Use:   "bench",
		Short: "Benchmark LAN compute node performance against the local primary compute node",
		RunE: func(cmd *cobra.Command, args []string) error {
			mode, err := normalizeNodeTransport(transport)
			if err != nil {
				return err
			}
			if mode == "packwire" {
				pyArgs := []string{"bench", "--slots", slots}
				if strings.TrimSpace(peer) != "" {
					pyArgs = append(pyArgs, "--peer", peer)
				}
				if strings.TrimSpace(lanURL) != "" {
					pyArgs = append(pyArgs, "--shim-url", lanURL)
				}
				if strings.TrimSpace(localURL) != "" {
					pyArgs = append(pyArgs, "--local-url", localURL)
				}
				if strings.TrimSpace(outPath) != "" {
					pyArgs = append(pyArgs, "--out", outPath)
				}
				if jsonOut {
					pyArgs = append(pyArgs, "--json")
				}
				if dryRun {
					pyArgs = append(pyArgs, "--dry-run")
				}
				return runNodePythonScript("scripts/packwire_node.py", pyArgs)
			}

			pyArgs := []string{"--slots", slots}
			if strings.TrimSpace(lanURL) != "" {
				pyArgs = append(pyArgs, "--lan-url", lanURL)
			}
			if strings.TrimSpace(localURL) != "" {
				pyArgs = append(pyArgs, "--local-url", localURL)
			}
			if strings.TrimSpace(outPath) != "" {
				pyArgs = append(pyArgs, "--out", outPath)
			}
			if strings.TrimSpace(tokenEnv) != "" {
				pyArgs = append(pyArgs, "--token-env", tokenEnv)
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			if dryRun {
				pyArgs = append(pyArgs, "--dry-run")
			}
			return runNodePythonScript("scripts/bench-lan-vs-5090.py", pyArgs)
		},
	}

	cmd.Flags().StringVar(&slots, "slots", "1,2", "Comma-separated concurrency slot counts to benchmark")
	cmd.Flags().StringVar(&lanURL, "lan-url", "", "LAN node base URL")
	cmd.Flags().StringVar(&localURL, "local-url", "", "Local GPU server base URL")
	cmd.Flags().StringVar(&outPath, "out", "", "Write benchmark report to file")
	cmd.Flags().StringVar(&tokenEnv, "token-env", "", "Environment variable name holding the bearer token")
	cmd.Flags().StringVar(&transport, "transport", "", "Node transport mode: http (default) or packwire")
	cmd.Flags().StringVar(&peer, "peer", "", "PackWire peer name (used with --transport packwire)")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview benchmark command without executing")
	return cmd
}

func newNodePackwireCmd() *cobra.Command {
	cmd := &cobra.Command{
		Use:   "packwire",
		Short: "Set up, pair, serve, connect, and benchmark a PackWire mTLS QUIC compute node",
	}
	cmd.AddCommand(
		newNodePackwireSetupCmd(),
		newNodePackwirePairCmd(),
		newNodePackwireServeCmd(),
		newNodePackwireConnectCmd(),
		newNodePackwireBenchCmd(),
	)
	return cmd
}

func newNodePackwireSetupCmd() *cobra.Command {
	var pair, nodeID, repoDir, upstream string
	var port int
	var skipBuild, dryRun, jsonOut bool

	cmd := &cobra.Command{
		Use:   "setup",
		Short: "Set up a PackWire compute node and optionally send a pairing invite",
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{"setup"}
			if strings.TrimSpace(pair) != "" {
				pyArgs = append(pyArgs, "--pair", pair)
			}
			if strings.TrimSpace(nodeID) != "" {
				pyArgs = append(pyArgs, "--node-id", nodeID)
			}
			if strings.TrimSpace(repoDir) != "" {
				pyArgs = append(pyArgs, "--repo-dir", repoDir)
			}
			if cmd.Flags().Changed("port") {
				pyArgs = append(pyArgs, "--port", strconv.Itoa(port))
			}
			if strings.TrimSpace(upstream) != "" {
				pyArgs = append(pyArgs, "--upstream", upstream)
			}
			if skipBuild {
				pyArgs = append(pyArgs, "--skip-build")
			}
			if dryRun {
				pyArgs = append(pyArgs, "--dry-run")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runNodePythonScript("scripts/packwire_node.py", pyArgs)
		},
	}

	cmd.Flags().StringVar(&pair, "pair", "", "Tailscale peer to send a pw1_ invite to")
	cmd.Flags().StringVar(&nodeID, "node-id", "", "PackWire node identifier")
	cmd.Flags().StringVar(&repoDir, "repo-dir", "", "Path to repository checkout")
	cmd.Flags().IntVar(&port, "port", 0, "PackWire listener port")
	cmd.Flags().StringVar(&upstream, "upstream", "", "Loopback upstream host:port (e.g. 127.0.0.1:8086)")
	cmd.Flags().BoolVar(&skipBuild, "skip-build", false, "Skip building PackWire binaries")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview setup actions without executing")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newNodePackwirePairCmd() *cobra.Command {
	var invite, tier, nodeID string
	var shimPort int
	var noSendBack, noRegister, dryRun, jsonOut bool

	cmd := &cobra.Command{
		Use:   "pair <peer>",
		Short: "Pair with a PackWire compute peer",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{"pair", args[0]}
			if strings.TrimSpace(invite) != "" {
				pyArgs = append(pyArgs, "--invite", invite)
			}
			if strings.TrimSpace(tier) != "" {
				pyArgs = append(pyArgs, "--tier", tier)
			}
			if noSendBack {
				pyArgs = append(pyArgs, "--no-send-back")
			}
			if noRegister {
				pyArgs = append(pyArgs, "--no-register")
			}
			if cmd.Flags().Changed("shim-port") {
				pyArgs = append(pyArgs, "--shim-port", strconv.Itoa(shimPort))
			}
			if strings.TrimSpace(nodeID) != "" {
				pyArgs = append(pyArgs, "--node-id", nodeID)
			}
			if dryRun {
				pyArgs = append(pyArgs, "--dry-run")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runNodePythonScript("scripts/packwire_node.py", pyArgs)
		},
	}

	cmd.Flags().StringVar(&invite, "invite", "", "Pairing invite code (pw1_...)")
	cmd.Flags().StringVar(&tier, "tier", "", "Peer trust tier")
	cmd.Flags().BoolVar(&noSendBack, "no-send-back", false, "Do not send a reciprocal invite back to the peer")
	cmd.Flags().BoolVar(&noRegister, "no-register", false, "Skip registering the peer locally")
	cmd.Flags().IntVar(&shimPort, "shim-port", 0, "Local HTTP shim port for the peer")
	cmd.Flags().StringVar(&nodeID, "node-id", "", "Local PackWire node identifier")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview pairing actions without executing")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newNodePackwireServeCmd() *cobra.Command {
	var upstreamHost, quicBind, engine, model string
	var upstreamPort, maxSlots, ctx int
	var benchOnly, caffeinate, noCaffeinate, replaceExisting, dryRun, jsonOut bool

	cmd := &cobra.Command{
		Use:   "serve",
		Short: "Serve a PackWire mTLS QUIC compute node",
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{"serve"}
			if benchOnly {
				pyArgs = append(pyArgs, "--bench-only")
			}
			if strings.TrimSpace(upstreamHost) != "" {
				pyArgs = append(pyArgs, "--upstream-host", upstreamHost)
			}
			if cmd.Flags().Changed("upstream-port") {
				pyArgs = append(pyArgs, "--upstream-port", strconv.Itoa(upstreamPort))
			}
			if strings.TrimSpace(quicBind) != "" {
				pyArgs = append(pyArgs, "--quic-bind", quicBind)
			}
			if strings.TrimSpace(engine) != "" {
				pyArgs = append(pyArgs, "--engine", engine)
			}
			if strings.TrimSpace(model) != "" {
				pyArgs = append(pyArgs, "--model", model)
			}
			if cmd.Flags().Changed("max-slots") {
				pyArgs = append(pyArgs, "--max-slots", strconv.Itoa(maxSlots))
			}
			if cmd.Flags().Changed("ctx") {
				pyArgs = append(pyArgs, "--ctx", strconv.Itoa(ctx))
			}
			if caffeinate {
				pyArgs = append(pyArgs, "--caffeinate")
			}
			if noCaffeinate {
				pyArgs = append(pyArgs, "--no-caffeinate")
			}
			if replaceExisting {
				pyArgs = append(pyArgs, "--replace-existing")
			}
			if dryRun {
				pyArgs = append(pyArgs, "--dry-run")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runNodePythonScript("scripts/packwire_node.py", pyArgs)
		},
	}

	cmd.Flags().BoolVar(&benchOnly, "bench-only", false, "Serve PackWire bench endpoint without starting inference engine")
	cmd.Flags().StringVar(&upstreamHost, "upstream-host", "", "Upstream compute server host")
	cmd.Flags().IntVar(&upstreamPort, "upstream-port", 0, "Upstream compute server port")
	cmd.Flags().StringVar(&quicBind, "quic-bind", "", "QUIC listener bind address")
	cmd.Flags().StringVar(&engine, "engine", "", "Inference engine backend")
	cmd.Flags().StringVar(&model, "model", "", "Default model identifier")
	cmd.Flags().IntVar(&maxSlots, "max-slots", 0, "Maximum concurrent slots")
	cmd.Flags().IntVar(&ctx, "ctx", 0, "Context window size")
	cmd.Flags().BoolVar(&caffeinate, "caffeinate", false, "Prevent macOS from sleeping while serving")
	cmd.Flags().BoolVar(&noCaffeinate, "no-caffeinate", false, "Disable caffeinate even on macOS")
	cmd.Flags().BoolVar(&replaceExisting, "replace-existing", false, "Safely stop existing known inference/PackWire server(s) owned by the current user")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview serve command without starting")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newNodePackwireConnectCmd() *cobra.Command {
	var peer, peerNodeID, httpShim, model string
	var dryRun, jsonOut bool

	cmd := &cobra.Command{
		Use:   "connect",
		Short: "Connect to a paired PackWire compute node via a local HTTP shim",
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{"connect"}
			if strings.TrimSpace(peer) != "" {
				pyArgs = append(pyArgs, "--peer", peer)
			}
			if strings.TrimSpace(peerNodeID) != "" {
				pyArgs = append(pyArgs, "--peer-node-id", peerNodeID)
			}
			if strings.TrimSpace(httpShim) != "" {
				pyArgs = append(pyArgs, "--http-shim", httpShim)
			}
			if strings.TrimSpace(model) != "" {
				pyArgs = append(pyArgs, "--model", model)
			}
			if dryRun {
				pyArgs = append(pyArgs, "--dry-run")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runNodePythonScript("scripts/packwire_node.py", pyArgs)
		},
	}

	cmd.Flags().StringVar(&peer, "peer", "", "Paired peer name")
	cmd.Flags().StringVar(&peerNodeID, "peer-node-id", "", "Target PackWire peer node identifier")
	cmd.Flags().StringVar(&httpShim, "http-shim", "", "Local HTTP shim bind address")
	cmd.Flags().StringVar(&model, "model", "", "Default model identifier")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview connect command without starting")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newNodePackwireBenchCmd() *cobra.Command {
	var peer, peerNodeID, shimURL, localURL, slots, outPath string
	var skipWireBench, skipLLMBench, dryRun, jsonOut bool

	cmd := &cobra.Command{
		Use:   "bench",
		Short: "Benchmark a PackWire compute node transport and inference throughput",
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{"bench", "--slots", slots}
			if strings.TrimSpace(peer) != "" {
				pyArgs = append(pyArgs, "--peer", peer)
			}
			if strings.TrimSpace(peerNodeID) != "" {
				pyArgs = append(pyArgs, "--peer-node-id", peerNodeID)
			}
			if strings.TrimSpace(shimURL) != "" {
				pyArgs = append(pyArgs, "--shim-url", shimURL)
			}
			if strings.TrimSpace(localURL) != "" {
				pyArgs = append(pyArgs, "--local-url", localURL)
			}
			if strings.TrimSpace(outPath) != "" {
				pyArgs = append(pyArgs, "--out", outPath)
			}
			if skipWireBench {
				pyArgs = append(pyArgs, "--skip-wire-bench")
			}
			if skipLLMBench {
				pyArgs = append(pyArgs, "--skip-llm-bench")
			}
			if dryRun {
				pyArgs = append(pyArgs, "--dry-run")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runNodePythonScript("scripts/packwire_node.py", pyArgs)
		},
	}

	cmd.Flags().StringVar(&peer, "peer", "", "Paired peer name")
	cmd.Flags().StringVar(&peerNodeID, "peer-node-id", "", "Target PackWire peer node identifier")
	cmd.Flags().StringVar(&shimURL, "shim-url", "", "PackWire local HTTP shim base URL")
	cmd.Flags().StringVar(&localURL, "local-url", "", "Local compute node base URL")
	cmd.Flags().StringVar(&slots, "slots", "1,2", "Comma-separated concurrency slot counts to benchmark")
	cmd.Flags().StringVar(&outPath, "out", "", "Write benchmark report to file")
	cmd.Flags().BoolVar(&skipWireBench, "skip-wire-bench", false, "Skip wire-level throughput benchmark")
	cmd.Flags().BoolVar(&skipLLMBench, "skip-llm-bench", false, "Skip LLM inference benchmark")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview benchmark command without executing")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newNodeStatusCmd() *cobra.Command {
	var noProbe, jsonOut bool

	cmd := &cobra.Command{
		Use:   "status",
		Short: "Show LAN node configuration, token, and live health status",
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{"status"}
			if noProbe {
				pyArgs = append(pyArgs, "--no-probe")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runNodePythonScript("scripts/lan-node.py", pyArgs)
		},
	}

	cmd.Flags().BoolVar(&noProbe, "no-probe", false, "Skip live HTTP health probing")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}
