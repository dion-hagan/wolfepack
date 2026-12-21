package cli

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// setupLogsHome points CLAUDE_HOME at a temp dir and pins the bridge override
// off, so log resolution is fully deterministic.
func setupLogsHome(t *testing.T) string {
	t.Helper()
	home := t.TempDir()
	t.Setenv("CLAUDE_HOME", home)
	t.Setenv("WOLFEPACK_BRIDGE_LOG_PATH", "")
	return home
}

func writeLogsFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatalf("WriteFile(%s): %v", path, err)
	}
}

// runLogsArgs executes `howl logs <args>` with NO_COLOR pinned so theme
// rendering is deterministic, and returns captured stdout.
func runLogsArgs(t *testing.T, args ...string) (string, error) {
	t.Helper()
	t.Setenv("NO_COLOR", "1")
	root := NewRootCmd()
	var buf bytes.Buffer
	root.SetOut(&buf)
	root.SetErr(&buf)
	root.SetArgs(append([]string{"logs"}, args...))
	err := root.Execute()
	return buf.String(), err
}

// runDenLogsArgs executes `howl den logs <args>` the same way.
func runDenLogsArgs(t *testing.T, args ...string) (string, error) {
	t.Helper()
	t.Setenv("NO_COLOR", "1")
	root := NewRootCmd()
	var buf bytes.Buffer
	root.SetOut(&buf)
	root.SetErr(&buf)
	root.SetArgs(append([]string{"den", "logs"}, args...))
	err := root.Execute()
	return buf.String(), err
}

func TestLogsCommandsRegistered(t *testing.T) {
	root := NewRootCmd()
	var hasLogs, hasDenLogs bool
	for _, c := range root.Commands() {
		switch c.Name() {
		case "logs":
			hasLogs = true
		case "den":
			for _, sc := range c.Commands() {
				if sc.Name() == "logs" {
					hasDenLogs = true
				}
			}
		}
	}
	if !hasLogs {
		t.Error("`howl logs` is not registered on the root command")
	}
	if !hasDenLogs {
		t.Error("`howl den logs` is not registered on the den command")
	}
}

func TestLogsPathFlag(t *testing.T) {
	home := setupLogsHome(t)
	errP := filepath.Join(home, "wolfeden-server.err.log")
	outP := filepath.Join(home, "wolfeden-server.log")
	proxyP := filepath.Join(home, "wolfeden-proxy.log")
	ngP := filepath.Join(home, "wolfeden-ngrok.log")
	writeLogsFile(t, errP, "0123456789") // 10 bytes
	writeLogsFile(t, outP, "abc")        // 3 bytes; proxy & ngrok stay missing

	out, err := runLogsArgs(t, "--path")
	if err != nil {
		t.Fatalf("logs --path: %v", err)
	}
	for _, want := range []string{
		fmt.Sprintf("  [err] %s (10 bytes)", errP),
		fmt.Sprintf("  [out] %s (3 bytes)", outP),
		fmt.Sprintf("  [proxy] %s (missing)", proxyP),
		fmt.Sprintf("  [ngrok] %s (missing)", ngP),
	} {
		if !strings.Contains(out, want) {
			t.Errorf("output missing %q\ngot:\n%s", want, out)
		}
	}
	if strings.Contains(out, "[bridge]") {
		t.Errorf("source=all should not list the bridge log\ngot:\n%s", out)
	}
}

func TestLogsBridgeSourceOverride(t *testing.T) {
	home := setupLogsHome(t)
	custom := filepath.Join(home, "custom-bridge.jsonl")
	t.Setenv("WOLFEPACK_BRIDGE_LOG_PATH", custom)
	writeLogsFile(t, custom, "{\"a\":1}\n") // 8 bytes

	out, err := runLogsArgs(t, "--path", "-s", "bridge")
	if err != nil {
		t.Fatalf("logs --path -s bridge: %v", err)
	}
	if want := fmt.Sprintf("  [bridge] %s (8 bytes)", custom); !strings.Contains(out, want) {
		t.Errorf("output missing %q\ngot:\n%s", want, out)
	}
}

func TestLogsTailAndRaw(t *testing.T) {
	home := setupLogsHome(t)
	writeLogsFile(t, filepath.Join(home, "wolfeden-server.err.log"), "l1\nl2\nl3\n")
	writeLogsFile(t, filepath.Join(home, "wolfeden-server.log"), "o1\no2\n")

	out, err := runLogsArgs(t, "-n", "2")
	if err != nil {
		t.Fatalf("logs -n 2: %v", err)
	}
	if want := "[server] l2\n[server] l3\n[server] o1\n[server] o2\n"; out != want {
		t.Errorf("prefixed output = %q, want %q", out, want)
	}

	rawOut, err := runLogsArgs(t, "--raw", "-n", "2")
	if err != nil {
		t.Fatalf("logs --raw -n 2: %v", err)
	}
	if want := "l2\nl3\no1\no2\n"; rawOut != want {
		t.Errorf("raw output = %q, want %q", rawOut, want)
	}
	if strings.Contains(rawOut, "[server]") {
		t.Errorf("raw output must not carry prefixes:\n%s", rawOut)
	}
}

func TestLogsErrorsFlag(t *testing.T) {
	home := setupLogsHome(t)
	writeLogsFile(t, filepath.Join(home, "wolfeden-server.err.log"),
		"Error: boom\ninfo line\nGET /x 502 bad\nplain\n")

	out, err := runLogsArgs(t, "--errors", "--source", "err", "-n", "10", "--raw")
	if err != nil {
		t.Fatalf("logs --errors: %v", err)
	}
	if want := "Error: boom\nGET /x 502 bad\n"; out != want {
		t.Errorf("errors output = %q, want %q", out, want)
	}
}

func TestLogsGrepFlag(t *testing.T) {
	home := setupLogsHome(t)
	writeLogsFile(t, filepath.Join(home, "wolfeden-server.err.log"), "alpha one\nbeta two\nALPHA three\n")

	out, err := runLogsArgs(t, "--source", "err", "-g", "alpha", "-n", "10", "--raw")
	if err != nil {
		t.Fatalf("logs -g alpha: %v", err)
	}
	if want := "alpha one\nALPHA three\n"; out != want {
		t.Errorf("grep output = %q, want %q", out, want)
	}

	regexOut, err := runLogsArgs(t, "--source", "err", "-g", "^b", "-n", "10", "--raw")
	if err != nil {
		t.Fatalf("logs -g ^b: %v", err)
	}
	if want := "beta two\n"; regexOut != want {
		t.Errorf("regex grep output = %q, want %q", regexOut, want)
	}
}

func TestLogsInvalidSource(t *testing.T) {
	setupLogsHome(t)
	_, err := runLogsArgs(t, "--source", "nope")
	if err == nil {
		t.Fatal("expected an error for an unknown source")
	}
	for _, choice := range []string{"all", "server", "err", "out", "proxy", "ngrok", "bridge"} {
		if !strings.Contains(err.Error(), choice) {
			t.Errorf("error %q should mention %q", err.Error(), choice)
		}
	}
}

func TestDenLogsAlias(t *testing.T) {
	home := setupLogsHome(t)
	writeLogsFile(t, filepath.Join(home, "wolfeden-server.err.log"), "x1\nx2\n")

	out, err := runDenLogsArgs(t, "-n", "1", "--raw")
	if err != nil {
		t.Fatalf("den logs: %v", err)
	}
	if want := "x2\n"; out != want {
		t.Errorf("den logs output = %q, want %q", out, want)
	}
}
