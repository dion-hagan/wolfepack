package cli

import (
	"archive/zip"
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/den"
)

// diagCLISecret is planted in a real log file under CLAUDE_HOME and must not
// appear in any CLI output, JSON document or zip member.
const diagCLISecret = "sk-ant-api03-CLISecretZzz1111111111111111"

// diagCLIBearer is the header-shaped secret variant.
const diagCLIBearer = "Bearer CLISecretBearerZzz99999999"

// diagCLIHomePlaceholder must replace the OS account name in an exported bundle.
const diagCLIHomePlaceholder = "<USER_HOME>"

// diagCLIHomeUser is the account name planted in the log; it must never reach
// a bundle, whichever machine the bundle was collected on.
const diagCLIHomeUser = "DiagTestUser"

// setupDiagHome points CLAUDE_HOME at an empty sandbox holding one secret-laden
// proxy log, and clears every bundle-root override so resolution cannot depend
// on the ambient shell.
func setupDiagHome(t *testing.T) string {
	t.Helper()
	home := t.TempDir()
	t.Setenv("CLAUDE_HOME", home)
	t.Setenv("WOLFEPACK_BRIDGE_LOG_PATH", "")
	for _, key := range []string{
		"WOLFEPACK_BUNDLE_ROOT",
		"WOLFEPACK_REPO_ROOT",
		"WOLFE_REPO_ROOT",
		"WOLFE_PACK_REPO",
	} {
		t.Setenv(key, "")
	}
	body := "2026-12-28T12:00:00Z [proxy] request Authorization: " + diagCLIBearer + "\n" +
		"2026-12-28T12:00:01Z [proxy] upstream key " + diagCLISecret + "\n" +
		`2026-12-28T12:00:02Z [proxy] workspace C:\Users\` + diagCLIHomeUser + `\code\wolfepack` + "\n" +
		"2026-12-28T12:00:03Z [proxy] cutover complete boot=8e98653 port=4100\n"
	if err := os.WriteFile(filepath.Join(home, "wolfeden-proxy.log"), []byte(body), 0o600); err != nil {
		t.Fatalf("plant proxy log: %v", err)
	}
	return home
}

// runDenDiagArgs executes `howl den diagnostics <args>` and returns stdout.
func runDenDiagArgs(t *testing.T, args ...string) (string, error) {
	t.Helper()
	t.Setenv("NO_COLOR", "1")
	root := NewRootCmd()
	var buf bytes.Buffer
	root.SetOut(&buf)
	root.SetErr(&buf)
	root.SetArgs(append([]string{"den", "diagnostics"}, args...))
	err := root.Execute()
	return buf.String(), err
}

// diagSubcommand walks parent -> name -> sub and fails the test when either is
// missing, so the flag tests read without nil checks at every level.
func diagSubcommand(t *testing.T, root *cobra.Command, names ...string) *cobra.Command {
	t.Helper()
	cmd := root
	for _, name := range names {
		var next *cobra.Command
		for _, c := range cmd.Commands() {
			if c.Name() == name {
				next = c
				break
			}
		}
		if next == nil {
			t.Fatalf("`howl %s` is not registered", strings.Join(names, " "))
		}
		cmd = next
	}
	return cmd
}

// zipMembers reads every entry of a zip bundle keyed by entry name.
func zipMembers(t *testing.T, path string) map[string][]byte {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatalf("open %s: %v", path, err)
	}
	defer f.Close()
	fi, err := f.Stat()
	if err != nil {
		t.Fatalf("stat %s: %v", path, err)
	}
	r, err := zip.NewReader(f, fi.Size())
	if err != nil {
		t.Fatalf("read zip %s: %v", path, err)
	}
	out := map[string][]byte{}
	for _, zf := range r.File {
		rc, oerr := zf.Open()
		if oerr != nil {
			t.Fatalf("open zip entry %s: %v", zf.Name, oerr)
		}
		data, rerr := io.ReadAll(rc)
		_ = rc.Close()
		if rerr != nil {
			t.Fatalf("read zip entry %s: %v", zf.Name, rerr)
		}
		out[zf.Name] = data
	}
	return out
}

// assertNoDiagSecrets fails when a planted secret or account name survives
// into s.
func assertNoDiagSecrets(t *testing.T, label, s string) {
	t.Helper()
	for _, secret := range []string{
		diagCLISecret,
		"CLISecretZzz",
		"CLISecretBearerZzz",
		diagCLIHomeUser,
		strings.ToLower(diagCLIHomeUser),
	} {
		if strings.Contains(s, secret) {
			t.Errorf("%s leaked %q:\n%s", label, secret, s)
		}
	}
}

func TestDenDiagnosticsRegistered(t *testing.T) {
	diag := diagSubcommand(t, NewRootCmd(), "den", "diagnostics")
	if strings.TrimSpace(diag.Short) == "" {
		t.Error("the diagnostics subcommand has no Short help line")
	}
	if strings.TrimSpace(diag.Long) == "" {
		t.Error("the diagnostics subcommand has no Long help text")
	}
	// The existing den subcommands must still be there.
	var names []string
	for _, sub := range diag.Parent().Commands() {
		names = append(names, sub.Name())
	}
	for _, want := range []string{"start", "serve", "restart", "open", "stop", "status", "logs", "diagnostics"} {
		if !diagContains(names, want) {
			t.Errorf("`howl den %s` disappeared; den subcommands: %v", want, names)
		}
	}
}

func TestDenDiagnosticsFlagDefaults(t *testing.T) {
	root := NewRootCmd()
	cmd := diagSubcommand(t, root, "den", "diagnostics")

	flags := []struct {
		name string
		want string
	}{
		{"json", "false"},
		{"output", ""},
		{"max-log-lines", strconv.Itoa(den.DefaultDiagMaxLogLines)},
		{"max-log-bytes", strconv.Itoa(int(den.DefaultDiagMaxLogBytes))},
		{"providers", "false"},
		{"force", "false"},
	}
	for _, f := range flags {
		flag := cmd.Flags().Lookup(f.name)
		if flag == nil {
			t.Errorf("the --%s flag is missing", f.name)
			continue
		}
		if flag.DefValue != f.want {
			t.Errorf("--%s default = %q, want %q", f.name, flag.DefValue, f.want)
		}
	}
	// --repo is the root persistent flag, inherited by every subcommand.
	if root.PersistentFlags().Lookup("repo") == nil {
		t.Error("the root --repo persistent flag is missing")
	}
	if cmd.Flags().Lookup("repo") != nil {
		t.Error("diagnostics re-declares --repo locally; it should inherit the root flag")
	}
}

func TestDenDiagnosticsJSON(t *testing.T) {
	setupDiagHome(t)
	out, err := runDenDiagArgs(t, "--json")
	if err != nil {
		t.Fatalf("`howl den diagnostics --json`: %v\n%s", err, out)
	}
	assertNoDiagSecrets(t, "json output", out)

	var report den.DiagnosticsReport
	if err := json.Unmarshal([]byte(out), &report); err != nil {
		t.Fatalf("json output is not valid JSON: %v\n%s", err, out)
	}
	if report.SchemaVersion != den.DiagnosticsSchemaVersion {
		t.Errorf("schema_version = %d, want %d", report.SchemaVersion, den.DiagnosticsSchemaVersion)
	}
	if _, perr := time.Parse(time.RFC3339, report.GeneratedAt); perr != nil {
		t.Errorf("generated_at %q is not an ISO-8601 UTC timestamp: %v", report.GeneratedAt, perr)
	}
	if !strings.HasSuffix(report.GeneratedAt, "Z") {
		t.Errorf("generated_at %q is not UTC (Z)", report.GeneratedAt)
	}
	if report.Howl.Version == "" || report.System.OS == "" || report.System.Arch == "" {
		t.Errorf("build/system facts are empty: %+v", report)
	}

	var proxy *den.LogDiagnostics
	for i := range report.Logs {
		if report.Logs[i].Name == "wolfeden-proxy.log" {
			proxy = &report.Logs[i]
		}
	}
	if proxy == nil {
		t.Fatalf("the planted proxy log was not collected: %+v", report.Logs)
	}
	if !proxy.Exists || proxy.Lines != 4 {
		t.Errorf("proxy log = %+v, want 4 collected lines", proxy)
	}
	if !strings.Contains(proxy.Content, den.RedactedValue) {
		t.Errorf("the secret-bearing log tail was not redacted:\n%s", proxy.Content)
	}
	if !strings.Contains(proxy.Content, "cutover complete boot=8e98653") {
		t.Errorf("redaction removed useful context:\n%s", proxy.Content)
	}
	if report.Redaction.Total == 0 {
		t.Error("Redaction.Total = 0; nothing was scrubbed")
	}
}

func TestDenDiagnosticsSummaryBox(t *testing.T) {
	setupDiagHome(t)
	out, err := runDenDiagArgs(t)
	if err != nil {
		t.Fatalf("`howl den diagnostics`: %v\n%s", err, out)
	}
	assertNoDiagSecrets(t, "summary output", out)
	for _, want := range []string{"WOLFEDEN DIAGNOSTICS", "Resources", "wolfeden-proxy.log", "Redactions"} {
		if !strings.Contains(out, want) {
			t.Errorf("summary is missing %q:\n%s", want, out)
		}
	}
	// A log body belongs in the bundle, not in the human summary.
	if strings.Contains(out, "cutover complete") {
		t.Errorf("the summary printed a raw log line:\n%s", out)
	}
}

func TestDenDiagnosticsAnonymizesHomeDirectory(t *testing.T) {
	setupDiagHome(t)
	out, err := runDenDiagArgs(t, "--json")
	if err != nil {
		t.Fatalf("`howl den diagnostics --json`: %v\n%s", err, out)
	}
	// The planted log line carries a Windows home directory; an exported
	// bundle must not carry the account name that goes with it.
	assertNoDiagSecrets(t, "anonymised json", out)
	var report den.DiagnosticsReport
	if err := json.Unmarshal([]byte(out), &report); err != nil {
		t.Fatalf("json output is not valid JSON: %v\n%s", err, out)
	}
	// Decode rather than scan the raw text: the JSON encoder escapes '<' and
	// '>', so the placeholder only appears literally once unmarshalled.
	if !strings.Contains(report.LogDir, diagCLIHomePlaceholder) {
		t.Errorf("log_dir %q has no %s placeholder", report.LogDir, diagCLIHomePlaceholder)
	}
	var foundPlaceholder bool
	for _, log := range report.Logs {
		if strings.Contains(log.Content, diagCLIHomePlaceholder) {
			foundPlaceholder = true
		}
	}
	if !foundPlaceholder {
		t.Errorf("no log tail carries the %s placeholder:\n%s", diagCLIHomePlaceholder, out)
	}

	// The same holds for the zip bundle a support engineer would be handed.
	bundle := filepath.Join(t.TempDir(), "home.zip")
	if _, err := runDenDiagArgs(t, "--output", bundle); err != nil {
		t.Fatalf("`howl den diagnostics --output`: %v", err)
	}
	for name, member := range zipMembers(t, bundle) {
		assertNoDiagSecrets(t, "zip member "+name, string(member))
	}
}

func TestDenDiagnosticsOutputBundle(t *testing.T) {
	setupDiagHome(t)
	bundle := filepath.Join(t.TempDir(), "diag.zip")
	out, err := runDenDiagArgs(t, "--output", bundle)
	if err != nil {
		t.Fatalf("`howl den diagnostics --output`: %v\n%s", err, out)
	}
	assertNoDiagSecrets(t, "output message", out)
	if !strings.Contains(out, "diag.zip") {
		t.Errorf("the confirmation does not name the bundle:\n%s", out)
	}

	members := zipMembers(t, bundle)
	if _, ok := members["diagnostics.json"]; !ok {
		t.Fatalf("bundle is missing diagnostics.json; members: %v", diagKeys(members))
	}
	data, ok := members["logs/wolfeden-proxy.log"]
	if !ok {
		t.Fatalf("bundle is missing logs/wolfeden-proxy.log; members: %v", diagKeys(members))
	}
	assertNoDiagSecrets(t, "logs/wolfeden-proxy.log", string(data))
	if !strings.Contains(string(data), den.RedactedValue) {
		t.Errorf("the bundled log tail was not redacted:\n%s", data)
	}
	for name, member := range members {
		assertNoDiagSecrets(t, "zip member "+name, string(member))
		if strings.Contains(name, "..") || filepath.IsAbs(name) {
			t.Errorf("bundle entry %q escapes its directory", name)
		}
	}

	var meta den.DiagnosticsReport
	if err := json.Unmarshal(members["diagnostics.json"], &meta); err != nil {
		t.Fatalf("diagnostics.json is not valid JSON: %v", err)
	}
	if meta.SchemaVersion != den.DiagnosticsSchemaVersion {
		t.Errorf("schema_version = %d, want %d", meta.SchemaVersion, den.DiagnosticsSchemaVersion)
	}
	for _, log := range meta.Logs {
		if log.Content != "" {
			t.Errorf("diagnostics.json duplicated the body of %s", log.Name)
		}
	}
}

func TestDenDiagnosticsOutputOverwriteSafety(t *testing.T) {
	setupDiagHome(t)
	bundle := filepath.Join(t.TempDir(), "diag.zip")
	if _, err := runDenDiagArgs(t, "--output", bundle); err != nil {
		t.Fatalf("first write: %v", err)
	}
	first, err := os.ReadFile(bundle)
	if err != nil {
		t.Fatalf("read bundle: %v", err)
	}

	_, err = runDenDiagArgs(t, "--output", bundle)
	if err == nil {
		t.Fatal("overwriting an existing bundle succeeded, want an error")
	}
	if !strings.Contains(err.Error(), "--force") {
		t.Errorf("error %q does not point at --force", err.Error())
	}
	second, err := os.ReadFile(bundle)
	if err != nil {
		t.Fatalf("read bundle: %v", err)
	}
	if !bytes.Equal(first, second) {
		t.Error("a refused overwrite still modified the bundle")
	}

	if _, err := runDenDiagArgs(t, "--output", bundle, "--force"); err != nil {
		t.Fatalf("forced overwrite: %v", err)
	}
	if _, ok := zipMembers(t, bundle)["diagnostics.json"]; !ok {
		t.Error("the forced overwrite produced an invalid bundle")
	}
}

func TestDenDiagnosticsRejectsConflictingFlags(t *testing.T) {
	setupDiagHome(t)
	_, err := runDenDiagArgs(t, "--json", "--output", filepath.Join(t.TempDir(), "x.zip"))
	if err == nil {
		t.Fatal("--json together with --output succeeded, want an error")
	}
	if !strings.Contains(err.Error(), "--json") || !strings.Contains(err.Error(), "--output") {
		t.Errorf("error %q does not name both flags", err.Error())
	}
}

func TestDenDiagnosticsRejectsBadInput(t *testing.T) {
	setupDiagHome(t)
	cases := [][]string{
		{"extra positional argument"},
		{"--max-log-lines", "abc"},
		{"--max-log-bytes", "abc"},
		{"--output", "diag.txt"},
	}
	for _, args := range cases {
		if _, err := runDenDiagArgs(t, args...); err == nil {
			t.Errorf("%v succeeded, want an error", args)
		}
	}
}

func TestDenDiagnosticsHelpText(t *testing.T) {
	setupDiagHome(t)
	out, err := runDenDiagArgs(t, "--help")
	if err != nil {
		t.Fatalf("`howl den diagnostics --help`: %v\n%s", err, out)
	}
	for _, want := range []string{"--json", "--output", "--max-log-lines", "--providers", "--force", "redact"} {
		if !strings.Contains(out, want) {
			t.Errorf("help text is missing %q:\n%s", want, out)
		}
	}
}

func TestDenDiagnosticsDegradesWhenResourcesUnresolved(t *testing.T) {
	setupDiagHome(t)
	// A --repo that cannot resolve must degrade to error mode, not fail.
	out, err := runDenDiagArgs(t, "--json", "--repo", filepath.Join(t.TempDir(), "not-a-repo"))
	if err != nil {
		t.Fatalf("`howl den diagnostics --json --repo <bogus>`: %v\n%s", err, out)
	}
	assertNoDiagSecrets(t, "degraded json", out)
	var report den.DiagnosticsReport
	if err := json.Unmarshal([]byte(out), &report); err != nil {
		t.Fatalf("degraded json is not valid JSON: %v\n%s", err, out)
	}
	if report.Bundle.Mode != den.DiagModeError {
		t.Errorf("Bundle.Mode = %q, want %q", report.Bundle.Mode, den.DiagModeError)
	}
	if len(report.Notes) == 0 {
		t.Errorf("no explanatory note for an unresolved bundle:\n%s", out)
	}
}

func TestDenDiagnosticsProvidersFlag(t *testing.T) {
	setupDiagHome(t)
	out, err := runDenDiagArgs(t, "--json", "--providers")
	if err != nil {
		t.Fatalf("`howl den diagnostics --json --providers`: %v\n%s", err, out)
	}
	assertNoDiagSecrets(t, "providers json", out)
	var report den.DiagnosticsReport
	if err := json.Unmarshal([]byte(out), &report); err != nil {
		t.Fatalf("providers json is not valid JSON: %v", err)
	}
	if len(report.Providers) != len(den.DefaultDiagProviders) {
		t.Errorf("collected %d providers, want %d", len(report.Providers), len(den.DefaultDiagProviders))
	}
	for _, pv := range report.Providers {
		if strings.TrimSpace(pv.Name) == "" {
			t.Error("a provider entry has no name")
		}
		assertNoDiagSecrets(t, "provider "+pv.Name, pv.Path+" "+pv.Version+" "+pv.Error)
	}
}

// --- small local helpers -----------------------------------------------------

// diagContains reports whether want is in list.
func diagContains(list []string, want string) bool {
	for _, s := range list {
		if s == want {
			return true
		}
	}
	return false
}

// diagKeys lists a zip bundle's entry names.
func diagKeys(m map[string][]byte) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	return out
}
