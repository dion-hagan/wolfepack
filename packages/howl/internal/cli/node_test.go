package cli

import (
	"bytes"
	"reflect"
	"testing"

	"github.com/spf13/cobra"
)

type capturedNodeCall struct {
	scriptRel string
	args      []string
}

func runNodeArgs(t *testing.T, args ...string) (capturedNodeCall, error) {
	t.Helper()
	var got capturedNodeCall
	orig := runNodePythonScript
	runNodePythonScript = func(scriptRel string, pyArgs []string) error {
		got.scriptRel = scriptRel
		got.args = append([]string(nil), pyArgs...)
		return nil
	}
	t.Cleanup(func() { runNodePythonScript = orig })

	root := NewRootCmd()
	var buf bytes.Buffer
	root.SetOut(&buf)
	root.SetErr(&buf)
	root.SetArgs(append([]string{"node"}, args...))
	err := root.Execute()
	return got, err
}

func findSubcommand(parent *cobra.Command, name string) *cobra.Command {
	for _, c := range parent.Commands() {
		if c.Name() == name {
			return c
		}
	}
	return nil
}

func TestNodeCommandsRegistered(t *testing.T) {
	root := NewRootCmd()
	nodeCmd := findSubcommand(root, "node")
	if nodeCmd == nil {
		t.Fatal("`howl node` is not registered on the root command")
	}

	for _, name := range []string{"init", "serve", "token", "probe", "bench", "status", "packwire"} {
		if findSubcommand(nodeCmd, name) == nil {
			t.Errorf("`howl node %s` is not registered", name)
		}
	}

	packwireCmd := findSubcommand(nodeCmd, "packwire")
	for _, name := range []string{"setup", "pair", "serve", "connect", "bench"} {
		if findSubcommand(packwireCmd, name) == nil {
			t.Errorf("`howl node packwire %s` is not registered", name)
		}
	}

	serveCmd := findSubcommand(nodeCmd, "serve")
	if !reflect.DeepEqual(serveCmd.Aliases, []string{"start"}) {
		t.Errorf("serve aliases = %v, want [start]", serveCmd.Aliases)
	}

	tokenCmd := findSubcommand(nodeCmd, "token")
	for _, name := range []string{"generate", "send", "import", "status"} {
		if findSubcommand(tokenCmd, name) == nil {
			t.Errorf("`howl node token %s` is not registered", name)
		}
	}
}

func TestNodeZeroFlagDefaults(t *testing.T) {
	tests := []struct {
		name       string
		cliArgs    []string
		wantScript string
		wantArgs   []string
	}{
		{
			name:       "init",
			cliArgs:    []string{"init"},
			wantScript: "scripts/lan-node.py",
			wantArgs:   []string{"init"},
		},
		{
			name:       "serve",
			cliArgs:    []string{"serve"},
			wantScript: "scripts/compute-server.py",
			wantArgs:   nil,
		},
		{
			name:       "start alias",
			cliArgs:    []string{"start"},
			wantScript: "scripts/compute-server.py",
			wantArgs:   nil,
		},
		{
			name:       "token defaults to status",
			cliArgs:    []string{"token"},
			wantScript: "scripts/lan-node.py",
			wantArgs:   []string{"token", "status"},
		},
		{
			name:       "token generate",
			cliArgs:    []string{"token", "generate"},
			wantScript: "scripts/lan-node.py",
			wantArgs:   []string{"token", "generate"},
		},
		{
			name:       "token import without path",
			cliArgs:    []string{"token", "import"},
			wantScript: "scripts/lan-node.py",
			wantArgs:   []string{"token", "import"},
		},
		{
			name:       "token status",
			cliArgs:    []string{"token", "status"},
			wantScript: "scripts/lan-node.py",
			wantArgs:   []string{"token", "status"},
		},
		{
			name:       "probe defaults check-anthropic on",
			cliArgs:    []string{"probe"},
			wantScript: "scripts/lan-node-probe.py",
			wantArgs:   []string{"--check-anthropic"},
		},
		{
			name:       "bench defaults slots 1,2",
			cliArgs:    []string{"bench"},
			wantScript: "scripts/bench-lan-vs-5090.py",
			wantArgs:   []string{"--slots", "1,2"},
		},
		{
			name:       "status",
			cliArgs:    []string{"status"},
			wantScript: "scripts/lan-node.py",
			wantArgs:   []string{"status"},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := runNodeArgs(t, tc.cliArgs...)
			if err != nil {
				t.Fatalf("howl node %v returned error: %v", tc.cliArgs, err)
			}
			if got.scriptRel != tc.wantScript {
				t.Errorf("script = %q, want %q", got.scriptRel, tc.wantScript)
			}
			if !reflect.DeepEqual(got.args, tc.wantArgs) {
				t.Errorf("args = %v, want %v", got.args, tc.wantArgs)
			}
		})
	}
}

func TestNodeFlagOverrides(t *testing.T) {
	tests := []struct {
		name       string
		cliArgs    []string
		wantScript string
		wantArgs   []string
	}{
		{
			name: "init flags",
			cliArgs: []string{
				"init",
				"--host", "192.168.1.50",
				"--port", "8088",
				"--engine", "mlx",
				"--model", "qwen4-35b",
				"--max-slots", "4",
				"--ctx", "32768",
				"--location", "lan",
				"--url", "http://192.168.1.50:8088",
				"--token-env", "LAN_TOKEN",
				"-y",
				"--dry-run",
				"--json",
			},
			wantScript: "scripts/lan-node.py",
			wantArgs: []string{
				"init",
				"--host", "192.168.1.50",
				"--port", "8088",
				"--engine", "mlx",
				"--model", "qwen4-35b",
				"--max-slots", "4",
				"--ctx", "32768",
				"--location", "lan",
				"--url", "http://192.168.1.50:8088",
				"--token-env", "LAN_TOKEN",
				"--non-interactive",
				"--dry-run",
				"--json",
			},
		},
		{
			name: "serve with caffeinate and dry-run",
			cliArgs: []string{
				"serve",
				"--host", "0.0.0.0",
				"--port", "9090",
				"--caffeinate",
				"--dry-run",
				"--json",
			},
			wantScript: "scripts/compute-server.py",
			wantArgs: []string{
				"--host", "0.0.0.0",
				"--port", "9090",
				"--caffeinate",
				"--dry-run",
				"--json",
			},
		},
		{
			name: "serve forwards token-env to compute-server",
			cliArgs: []string{
				"serve",
				"--engine", "vllm",
				"--token-env", "COMPUTE_NODE_TOKEN",
				"--dry-run",
			},
			wantScript: "scripts/compute-server.py",
			wantArgs: []string{
				"--engine", "vllm",
				"--token-env", "COMPUTE_NODE_TOKEN",
				"--dry-run",
			},
		},
		{
			name:       "token send peer",
			cliArgs:    []string{"token", "send", "mac-m4", "--token-env", "MY_TOK", "--dry-run", "--json"},
			wantScript: "scripts/lan-node.py",
			wantArgs:   []string{"token", "send", "mac-m4", "--token-env", "MY_TOK", "--dry-run", "--json"},
		},
		{
			name:       "token import path",
			cliArgs:    []string{"token", "import", "/tmp/tok.txt", "--dry-run"},
			wantScript: "scripts/lan-node.py",
			wantArgs:   []string{"token", "import", "/tmp/tok.txt", "--dry-run"},
		},
		{
			name:       "probe check-anthropic false",
			cliArgs:    []string{"probe", "--check-anthropic=false", "--url", "http://m4.local:8088", "--timeout", "2.5", "--json"},
			wantScript: "scripts/lan-node-probe.py",
			wantArgs:   []string{"--url", "http://m4.local:8088", "--timeout", "2.5", "--json"},
		},
		{
			name:       "probe no-check-anthropic",
			cliArgs:    []string{"probe", "--no-check-anthropic", "--dry-run"},
			wantScript: "scripts/lan-node-probe.py",
			wantArgs:   []string{"--dry-run"},
		},
		{
			name: "bench overrides",
			cliArgs: []string{
				"bench",
				"--slots", "1,2,4",
				"--lan-url", "http://m4.local:8088",
				"--local-url", "http://127.0.0.1:8000",
				"--out", "report.json",
				"--token-env", "LAN_TOK",
				"--json",
				"--dry-run",
			},
			wantScript: "scripts/bench-lan-vs-5090.py",
			wantArgs: []string{
				"--slots", "1,2,4",
				"--lan-url", "http://m4.local:8088",
				"--local-url", "http://127.0.0.1:8000",
				"--out", "report.json",
				"--token-env", "LAN_TOK",
				"--json",
				"--dry-run",
			},
		},
		{
			name:       "status flags",
			cliArgs:    []string{"status", "--no-probe", "--json"},
			wantScript: "scripts/lan-node.py",
			wantArgs:   []string{"status", "--no-probe", "--json"},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := runNodeArgs(t, tc.cliArgs...)
			if err != nil {
				t.Fatalf("howl node %v returned error: %v", tc.cliArgs, err)
			}
			if got.scriptRel != tc.wantScript {
				t.Errorf("script = %q, want %q", got.scriptRel, tc.wantScript)
			}
			if !reflect.DeepEqual(got.args, tc.wantArgs) {
				t.Errorf("args = %v, want %v", got.args, tc.wantArgs)
			}
		})
	}
}

func TestNodeTokenSendRequiresPeer(t *testing.T) {
	if _, err := runNodeArgs(t, "token", "send"); err == nil {
		t.Fatal("expected error when `howl node token send` is called without <peer>")
	}
}

// wp-pi2.3: `howl node serve` / `start` must dispatch to the hardware-neutral
// scripts/compute-server.py launcher (scripts/m4-lan-server.py is a deprecated
// wrapper kept only for legacy callers).
func TestNodeServeDispatchesToComputeServer(t *testing.T) {
	for _, name := range []string{"serve", "start"} {
		got, err := runNodeArgs(t, name, "--dry-run", "--json")
		if err != nil {
			t.Fatalf("howl node %s returned error: %v", name, err)
		}
		if got.scriptRel != "scripts/compute-server.py" {
			t.Errorf("%s script = %q, want %q", name, got.scriptRel, "scripts/compute-server.py")
		}
	}
}

// wp-pi2.3: `howl node init --location local|lan` forwards to lan-node.py;
// when omitted it must NOT be forwarded (lan-node.py derives it from the host).
func TestNodeInitLocationFlag(t *testing.T) {
	got, err := runNodeArgs(t, "init", "--location", "local", "--dry-run")
	if err != nil {
		t.Fatalf("howl node init --location returned error: %v", err)
	}
	if got.scriptRel != "scripts/lan-node.py" {
		t.Errorf("script = %q, want %q", got.scriptRel, "scripts/lan-node.py")
	}
	want := []string{"init", "--location", "local", "--dry-run"}
	if !reflect.DeepEqual(got.args, want) {
		t.Errorf("args = %v, want %v", got.args, want)
	}

	got, err = runNodeArgs(t, "init", "--dry-run")
	if err != nil {
		t.Fatalf("howl node init returned error: %v", err)
	}
	for _, a := range got.args {
		if a == "--location" {
			t.Errorf("--location must not be forwarded when the flag is omitted: %v", got.args)
		}
	}
}

func TestNodePackwireZeroFlagDefaults(t *testing.T) {
	tests := []struct {
		name     string
		cliArgs  []string
		wantArgs []string
	}{
		{
			name:     "setup",
			cliArgs:  []string{"packwire", "setup"},
			wantArgs: []string{"setup"},
		},
		{
			name:     "serve",
			cliArgs:  []string{"packwire", "serve"},
			wantArgs: []string{"serve"},
		},
		{
			name:     "connect",
			cliArgs:  []string{"packwire", "connect"},
			wantArgs: []string{"connect"},
		},
		{
			name:     "bench",
			cliArgs:  []string{"packwire", "bench"},
			wantArgs: []string{"bench", "--slots", "1,2"},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := runNodeArgs(t, tc.cliArgs...)
			if err != nil {
				t.Fatalf("howl node %v returned error: %v", tc.cliArgs, err)
			}
			if got.scriptRel != "scripts/packwire_node.py" {
				t.Errorf("script = %q, want %q", got.scriptRel, "scripts/packwire_node.py")
			}
			if !reflect.DeepEqual(got.args, tc.wantArgs) {
				t.Errorf("args = %v, want %v", got.args, tc.wantArgs)
			}
		})
	}
}

func TestNodePackwireFlagOverrides(t *testing.T) {
	tests := []struct {
		name     string
		cliArgs  []string
		wantArgs []string
	}{
		{
			name: "setup overrides",
			cliArgs: []string{
				"packwire", "setup",
				"--pair", "peer-alpha",
				"--node-id", "node-local-1",
				"--repo-dir", "/work/wolfepack",
				"--port", "4433",
				"--upstream", "127.0.0.1:8085",
				"--skip-build",
				"--dry-run",
				"--json",
			},
			wantArgs: []string{
				"setup",
				"--pair", "peer-alpha",
				"--node-id", "node-local-1",
				"--repo-dir", "/work/wolfepack",
				"--port", "4433",
				"--upstream", "127.0.0.1:8085",
				"--skip-build",
				"--dry-run",
				"--json",
			},
		},
		{
			name: "pair overrides",
			cliArgs: []string{
				"packwire", "pair", "peer-alpha",
				"--invite", "pw1_sampleinvite",
				"--tier", "t0",
				"--no-send-back",
				"--no-register",
				"--shim-port", "18080",
				"--node-id", "node-local-1",
				"--dry-run",
				"--json",
			},
			wantArgs: []string{
				"pair", "peer-alpha",
				"--invite", "pw1_sampleinvite",
				"--tier", "t0",
				"--no-send-back",
				"--no-register",
				"--shim-port", "18080",
				"--node-id", "node-local-1",
				"--dry-run",
				"--json",
			},
		},
		{
			name: "serve overrides",
			cliArgs: []string{
				"packwire", "serve",
				"--bench-only",
				"--upstream-host", "127.0.0.1",
				"--upstream-port", "8085",
				"--quic-bind", "100.64.1.2:9443",
				"--engine", "mlx-lm",
				"--model", "sample-model",
				"--max-slots", "4",
				"--ctx", "32768",
				"--caffeinate",
				"--no-caffeinate",
				"--dry-run",
				"--json",
			},
			wantArgs: []string{
				"serve",
				"--bench-only",
				"--upstream-host", "127.0.0.1",
				"--upstream-port", "8085",
				"--quic-bind", "100.64.1.2:9443",
				"--engine", "mlx-lm",
				"--model", "sample-model",
				"--max-slots", "4",
				"--ctx", "32768",
				"--caffeinate",
				"--no-caffeinate",
				"--dry-run",
				"--json",
			},
		},
		{
			name: "connect overrides",
			cliArgs: []string{
				"packwire", "connect",
				"--peer", "peer-alpha",
				"--peer-node-id", "node-peer-1",
				"--http-shim", "127.0.0.1:18080",
				"--model", "sample-model",
				"--dry-run",
				"--json",
			},
			wantArgs: []string{
				"connect",
				"--peer", "peer-alpha",
				"--peer-node-id", "node-peer-1",
				"--http-shim", "127.0.0.1:18080",
				"--model", "sample-model",
				"--dry-run",
				"--json",
			},
		},
		{
			name: "bench overrides",
			cliArgs: []string{
				"packwire", "bench",
				"--peer", "peer-alpha",
				"--peer-node-id", "node-peer-1",
				"--shim-url", "http://127.0.0.1:18080",
				"--local-url", "http://127.0.0.1:8085",
				"--slots", "1,2,4",
				"--out", "packwire-bench.json",
				"--skip-wire-bench",
				"--skip-llm-bench",
				"--dry-run",
				"--json",
			},
			wantArgs: []string{
				"bench",
				"--slots", "1,2,4",
				"--peer", "peer-alpha",
				"--peer-node-id", "node-peer-1",
				"--shim-url", "http://127.0.0.1:18080",
				"--local-url", "http://127.0.0.1:8085",
				"--out", "packwire-bench.json",
				"--skip-wire-bench",
				"--skip-llm-bench",
				"--dry-run",
				"--json",
			},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := runNodeArgs(t, tc.cliArgs...)
			if err != nil {
				t.Fatalf("howl node %v returned error: %v", tc.cliArgs, err)
			}
			if got.scriptRel != "scripts/packwire_node.py" {
				t.Errorf("script = %q, want %q", got.scriptRel, "scripts/packwire_node.py")
			}
			if !reflect.DeepEqual(got.args, tc.wantArgs) {
				t.Errorf("args = %v, want %v", got.args, tc.wantArgs)
			}
		})
	}
}

func TestNodePackwirePairRequiresPeer(t *testing.T) {
	if _, err := runNodeArgs(t, "packwire", "pair"); err == nil {
		t.Fatal("expected error when `howl node packwire pair` is called without <peer>")
	}
}

func TestNodeServeTransport(t *testing.T) {
	tests := []struct {
		name       string
		cliArgs    []string
		wantScript string
		wantArgs   []string
		wantErr    bool
	}{
		{
			name:       "packwire default",
			cliArgs:    []string{"serve", "--transport", "packwire"},
			wantScript: "scripts/packwire_node.py",
			wantArgs:   []string{"serve"},
		},
		{
			name: "packwire case-insensitive with bench-only and overrides",
			cliArgs: []string{
				"serve",
				"--transport", "PackWire",
				"--bench-only",
				"--host", "127.0.0.1",
				"--port", "8085",
				"--engine", "vllm",
				"--model", "sample-model",
				"--max-slots", "2",
				"--ctx", "16384",
				"--caffeinate",
				"--dry-run",
				"--json",
			},
			wantScript: "scripts/packwire_node.py",
			wantArgs: []string{
				"serve",
				"--bench-only",
				"--upstream-host", "127.0.0.1",
				"--upstream-port", "8085",
				"--engine", "vllm",
				"--model", "sample-model",
				"--max-slots", "2",
				"--ctx", "16384",
				"--caffeinate",
				"--dry-run",
				"--json",
			},
		},
		{
			name:       "http preserves compute-server",
			cliArgs:    []string{"serve", "--transport", "http", "--host", "127.0.0.1", "--dry-run"},
			wantScript: "scripts/compute-server.py",
			wantArgs:   []string{"--host", "127.0.0.1", "--dry-run"},
		},
		{
			name:       "http forwards replace-existing",
			cliArgs:    []string{"serve", "--replace-existing", "--dry-run"},
			wantScript: "scripts/compute-server.py",
			wantArgs:   []string{"--replace-existing", "--dry-run"},
		},
		{
			name:       "packwire forwards replace-existing",
			cliArgs:    []string{"serve", "--transport", "packwire", "--replace-existing", "--dry-run"},
			wantScript: "scripts/packwire_node.py",
			wantArgs:   []string{"serve", "--replace-existing", "--dry-run"},
		},
		{
			name:       "packwire subcommand forwards replace-existing",
			cliArgs:    []string{"packwire", "serve", "--replace-existing", "--dry-run"},
			wantScript: "scripts/packwire_node.py",
			wantArgs:   []string{"serve", "--replace-existing", "--dry-run"},
		},
		{
			name:    "bench-only without transport packwire errors",
			cliArgs: []string{"serve", "--bench-only"},
			wantErr: true,
		},
		{
			name:    "bench-only with transport http errors",
			cliArgs: []string{"serve", "--transport", "http", "--bench-only"},
			wantErr: true,
		},
		{
			name:    "invalid transport errors",
			cliArgs: []string{"serve", "--transport", "foo"},
			wantErr: true,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := runNodeArgs(t, tc.cliArgs...)
			if tc.wantErr {
				if err == nil {
					t.Fatalf("howl node %v succeeded, want error", tc.cliArgs)
				}
				return
			}
			if err != nil {
				t.Fatalf("howl node %v returned error: %v", tc.cliArgs, err)
			}
			if got.scriptRel != tc.wantScript {
				t.Errorf("script = %q, want %q", got.scriptRel, tc.wantScript)
			}
			if !reflect.DeepEqual(got.args, tc.wantArgs) {
				t.Errorf("args = %v, want %v", got.args, tc.wantArgs)
			}
		})
	}
}

func TestNodeBenchTransport(t *testing.T) {
	tests := []struct {
		name       string
		cliArgs    []string
		wantScript string
		wantArgs   []string
		wantErr    bool
	}{
		{
			name:       "packwire default",
			cliArgs:    []string{"bench", "--transport", "packwire"},
			wantScript: "scripts/packwire_node.py",
			wantArgs:   []string{"bench", "--slots", "1,2"},
		},
		{
			name: "packwire case-insensitive with overrides",
			cliArgs: []string{
				"bench",
				"--transport", "PACKWIRE",
				"--peer", "peer-alpha",
				"--lan-url", "http://127.0.0.1:18080",
				"--local-url", "http://127.0.0.1:8085",
				"--slots", "1,4",
				"--out", "report.json",
				"--json",
				"--dry-run",
			},
			wantScript: "scripts/packwire_node.py",
			wantArgs: []string{
				"bench",
				"--slots", "1,4",
				"--peer", "peer-alpha",
				"--shim-url", "http://127.0.0.1:18080",
				"--local-url", "http://127.0.0.1:8085",
				"--out", "report.json",
				"--json",
				"--dry-run",
			},
		},
		{
			name:       "http preserves bench script",
			cliArgs:    []string{"bench", "--transport", "http", "--slots", "2", "--dry-run"},
			wantScript: "scripts/bench-lan-vs-5090.py",
			wantArgs:   []string{"--slots", "2", "--dry-run"},
		},
		{
			name:    "invalid transport errors",
			cliArgs: []string{"bench", "--transport", "quic"},
			wantErr: true,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := runNodeArgs(t, tc.cliArgs...)
			if tc.wantErr {
				if err == nil {
					t.Fatalf("howl node %v succeeded, want error", tc.cliArgs)
				}
				return
			}
			if err != nil {
				t.Fatalf("howl node %v returned error: %v", tc.cliArgs, err)
			}
			if got.scriptRel != tc.wantScript {
				t.Errorf("script = %q, want %q", got.scriptRel, tc.wantScript)
			}
			if !reflect.DeepEqual(got.args, tc.wantArgs) {
				t.Errorf("args = %v, want %v", got.args, tc.wantArgs)
			}
		})
	}
}
