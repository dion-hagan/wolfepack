package den

import (
	"archive/zip"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

// diagTestHome is the synthetic OS home every hermetic test builds paths from:
// anything carrying it must come back anonymised.
const diagTestHome = `C:\Users\AlderTest`

// diagTestSecrets are values that must not survive anywhere in a report, a
// JSON dump or a zip member.
var diagTestSecrets = []string{
	"sk-ant-api03-ZzzSecret1111111111111111",
	"sk-or-v1-ZzzSecret2222222222222222",
	"ghp_ZzzSecret33333333333333333333",
	"AIzaZzzSecret444444444444444444",
	"xoxb-ZzzSecret-555555555555555555",
	"AKIAZZZSECRET6666666",
	"github_pat_ZzzSecret7777777777777777777777",
	"ZzzBearer8888888888888888",
	"ZzzHeaderToken999999999999999999",
	"ZzzCookieValue00000000000000000",
	"ZzzJSONToken11111111111111111",
	"ZzzEnvKey2222222222222222222",
	"ZzzPassword3333333333333333",
	"ZzzCookieValue",
	diagTestHome,
	`AlderTest`,
	"/Users/aldertest",
	"/home/aldertest",
	"aldertest",
}

// diagSecretLogBody is a realistic WolfeDen proxy/server log excerpt carrying
// one secret of every shape the engine claims to scrub, plus a benign trailing
// line that must survive untouched.
const diagSecretLogBody = `2026-12-28T11:59:58Z [proxy] upstream request Authorization: Bearer ZzzBearer8888888888888888
2026-12-28T11:59:59Z [proxy] header X-WolfeDen-Proxy-Token: ZzzHeaderToken999999999999999999
2026-12-28T12:00:00Z [server] request Cookie: sessionid=ZzzCookieValue00000000000000000; Path=/
2026-12-28T12:00:01Z [server] config {"token": "ZzzJSONToken11111111111111111", "model": "qwen4"}
2026-12-28T12:00:02Z [server] env API_KEY=ZzzEnvKey2222222222222222222 password=ZzzPassword3333333333333333
2026-12-28T12:00:03Z [server] keys sk-ant-api03-ZzzSecret1111111111111111 sk-or-v1-ZzzSecret2222222222222222
2026-12-28T12:00:04Z [server] keys ghp_ZzzSecret33333333333333333333 AIzaZzzSecret444444444444444444
2026-12-28T12:00:05Z [server] keys xoxb-ZzzSecret-555555555555555555 AKIAZZZSECRET6666666
2026-12-28T12:00:06Z [server] repo C:\Users\AlderTest\code\wolfepack and /home/aldertest/.claude
2026-12-28T12:00:07Z [proxy] cutover complete boot=8e98653 port=4100 sessions=3
`

// diagTestPaths builds the config.Paths a hermetic collection starts from.
func diagTestPaths(claudeHome string) config.Paths {
	return config.Paths{
		HomeDir:          diagTestHome,
		ClaudeHome:       claudeHome,
		RepoRoot:         diagTestHome + `\code\wolfepack`,
		IsPackagedBundle: false,
		WolfedenDir:      diagTestHome + `\code\wolfepack\packages\wolfeden`,
		ServerScriptPath: diagTestHome + `\code\wolfepack\packages\wolfeden\server.py`,
		RunsDir:          diagTestHome + `\code\wolfepack\packages\packrun\runs`,
	}
}

// hermeticDiagOptions wires every seam to a fake: no real WolfeDen, log
// directory, bundle root, provider CLI or OS home is touched.
func hermeticDiagOptions(paths config.Paths, bundle config.BundleInfo, sources []LogSource) DiagnosticsOptions {
	return DiagnosticsOptions{
		Host: "127.0.0.1",
		Port: 4100,
		NowFn: func() time.Time {
			return time.Date(2026, 12, 28, 12, 0, 0, 0, time.UTC)
		},
		ResolvePathsFn: func(string) (config.Paths, error) { return paths, nil },
		ResolveBundleRootFn: func(string) (config.BundleInfo, error) {
			return bundle, nil
		},
		ResolveLogSourcesFn: func(config.Paths, string) ([]LogSource, error) {
			return sources, nil
		},
		StatusFn: func(config.Paths, string, int) Status {
			return Status{
				Running:      true,
				URL:          "http://127.0.0.1:4100/",
				Port:         4100,
				Sessions:     3,
				ProxyMode:    true,
				ProxyPID:     4242,
				BackendPID:   4343,
				BackendPort:  4101,
				BootSHA:      "8e98653",
				CutoverCount: 2,
				NgrokDomain:  "example.trycloudflare.com",
				DefaultCwd:   diagTestHome + `\code\wolfepack`,
			}
		},
		ProbeProviderFn: func(name string, _ time.Duration) ProviderVersion {
			return ProviderVersion{
				Name:    name,
				Found:   true,
				Path:    diagTestHome + `\tools\` + name + `.exe`,
				Version: name + " 1.2.3",
			}
		},
		HomeDirsFn: func() []string { return []string{diagTestHome} },
	}
}

// writeDiagLog writes content to dir/name and returns the path.
func writeDiagLog(t *testing.T, dir, name, content string) string {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0o600); err != nil {
		t.Fatalf("WriteFile(%s): %v", name, err)
	}
	return filepath.Join(dir, name)
}

// assertNoSecrets fails when any diagTestSecrets value appears in s.
func assertNoSecrets(t *testing.T, label, s string) {
	t.Helper()
	for _, secret := range diagTestSecrets {
		if strings.Contains(s, secret) {
			t.Errorf("%s leaked secret %q:\n%s", label, secret, s)
		}
	}
}

// --- Redaction engine --------------------------------------------------------

func TestRedactStringScrubsSecretShapes(t *testing.T) {
	cases := []struct {
		name      string
		input     string
		forbidden []string
		kept      []string
	}{
		{
			name:      "bearer token in an authorization header",
			input:     "ctl request Authorization: Bearer ZzzBearer8888888888888888",
			forbidden: []string{"ZzzBearer8888888888888888"},
			kept:      []string{"Authorization", RedactedValue},
		},
		{
			name:      "basic auth header",
			input:     "Authorization: Basic YWxhZGxlcnRlc3Q6cGFzc3dvcmQ=",
			forbidden: []string{"YWxhZGxlcnRlc3Q6cGFzc3dvcmQ="},
			kept:      []string{"Authorization"},
		},
		{
			name:      "anthropic key prefix",
			input:     "upstream sk-ant-api03-ZzzSecret1111111111111111 rejected",
			forbidden: []string{"ZzzSecret1111111111111111"},
			kept:      []string{"upstream", "rejected"},
		},
		{
			name:      "openrouter key prefix",
			input:     `{"provider":"openrouter","key":"sk-or-v1-ZzzSecret2222222222222222"}`,
			forbidden: []string{"ZzzSecret2222222222222222"},
			kept:      []string{"openrouter"},
		},
		{
			name:      "github personal token",
			input:     "clone failed ghp_ZzzSecret33333333333333333333",
			forbidden: []string{"ZzzSecret33333333333333333333"},
			kept:      []string{"clone failed"},
		},
		{
			name:      "github fine-grained pat",
			input:     "token github_pat_ZzzSecret7777777777777777777777",
			forbidden: []string{"ZzzSecret7777777777777777777777"},
		},
		{
			name:      "google api key",
			input:     "AIzaZzzSecret444444444444444444 is invalid",
			forbidden: []string{"ZzzSecret444444444444444444"},
			kept:      []string{"is invalid"},
		},
		{
			name:      "slack bot token",
			input:     "xoxb-ZzzSecret-555555555555555555",
			forbidden: []string{"ZzzSecret-555555555555555555"},
		},
		{
			name:      "aws access key id",
			input:     "credentials AKIAZZZSECRET6666666 expired",
			forbidden: []string{"ZZZSECRET6666666"},
			kept:      []string{"expired"},
		},
		{
			name:      "wolfeDen proxy token header",
			input:     "X-WolfeDen-Proxy-Token: ZzzHeaderToken999999999999999999",
			forbidden: []string{"ZzzHeaderToken999999999999999999"},
			kept:      []string{"X-WolfeDen-Proxy-Token"},
		},
		{
			name:      "api key header",
			input:     "x-api-key: ZzzHeaderToken999999999999999999 and more text",
			forbidden: []string{"ZzzHeaderToken999999999999999999"},
		},
		{
			name:      "cookie header",
			input:     "Cookie: sessionid=ZzzCookieValue00000000000000000; Path=/",
			forbidden: []string{"ZzzCookieValue00000000000000000"},
			kept:      []string{"Cookie"},
		},
		{
			name:      "set-cookie header",
			input:     "Set-Cookie: wd_session=ZzzCookieValue00000000000000000; HttpOnly",
			forbidden: []string{"ZzzCookieValue00000000000000000"},
		},
		{
			name:      "json token field",
			input:     `{"token": "ZzzJSONToken11111111111111111", "model": "qwen4"}`,
			forbidden: []string{"ZzzJSONToken11111111111111111"},
			kept:      []string{"qwen4"},
		},
		{
			name:      "json api_key field",
			input:     `{"api_key":"ZzzEnvKey2222222222222222222"}`,
			forbidden: []string{"ZzzEnvKey2222222222222222222"},
		},
		{
			name:      "env style key and password",
			input:     "API_KEY=ZzzEnvKey2222222222222222222 password=ZzzPassword3333333333333333",
			forbidden: []string{"ZzzEnvKey2222222222222222222", "ZzzPassword3333333333333333"},
			kept:      []string{"API_KEY=", "password="},
		},
		{
			name:      "secret and credential keys",
			input:     "secret: ZzzPassword3333333333333333 credential=ZzzPassword3333333333333333",
			forbidden: []string{"ZzzPassword3333333333333333"},
		},
		{
			name:      "private key and auth keys",
			input:     `private_key = ZzzJSONToken11111111111111111 auth: ZzzJSONToken11111111111111111`,
			forbidden: []string{"ZzzJSONToken11111111111111111"},
		},
		{
			name:      "windows home path",
			input:     `repo at C:\Users\AlderTest\code\wolfepack`,
			forbidden: []string{"AlderTest"},
			kept:      []string{UserHomePlaceholder, `\code\wolfepack`},
		},
		{
			name:      "windows home path with forward slashes",
			input:     `C:/Users/AlderTest/.claude/wolfeden.json`,
			forbidden: []string{"AlderTest"},
			kept:      []string{UserHomePlaceholder, `.claude`},
		},
		{
			name:      "json escaped windows home path",
			input:     `{"repo_root":"C:\\Users\\AlderTest\\code\\wolfepack"}`,
			forbidden: []string{"AlderTest"},
			kept:      []string{UserHomePlaceholder},
		},
		{
			name:      "windows home path with a spaced account name",
			input:     `opened C:\Users\Alder Test\code now`,
			forbidden: []string{"Alder", "Test"},
			kept:      []string{UserHomePlaceholder},
		},
		{
			name:      "posix users home path",
			input:     `cwd /Users/aldertest/dev/wolfepack`,
			forbidden: []string{"aldertest"},
			kept:      []string{UserHomePlaceholder, `dev/wolfepack`},
		},
		{
			name:      "posix home home path",
			input:     `cfg /home/aldertest/.claude/wolfeden.json`,
			forbidden: []string{"aldertest"},
			kept:      []string{UserHomePlaceholder},
		},
		{
			name:      "quoted posix home path at start of line",
			input:     "/home/aldertest/.ssh/id_rsa",
			forbidden: []string{"aldertest"},
			kept:      []string{UserHomePlaceholder},
		},
		{
			name:      "home path inside a url is left alone",
			input:     "see https://example.com/home/page for details",
			forbidden: []string{},
			kept:      []string{"https://example.com/home/page"},
		},
		{
			name:  "benign proxy line is untouched",
			input: "2026-12-28T12:00:07Z [proxy] cutover complete boot=8e98653 port=4100 sessions=3",
			kept:  []string{"2026-12-28T12:00:07Z [proxy] cutover complete boot=8e98653 port=4100 sessions=3"},
		},
		{
			name:  "ordinary server line is untouched",
			input: "2026-12-28T12:00:00Z [server] GET /api/sessions 200 in 12ms from 127.0.0.1:52341",
			kept:  []string{"2026-12-28T12:00:00Z [server] GET /api/sessions 200 in 12ms from 127.0.0.1:52341"},
		},
		{
			name:  "author word alone is not a secret",
			input: "committed by alder on torin/wp-kzl-2-m1-diagnostics",
			kept:  []string{"committed by alder on torin/wp-kzl-2-m1-diagnostics"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := RedactString(tc.input)
			for _, bad := range tc.forbidden {
				if strings.Contains(got, bad) {
					t.Errorf("redaction leaked %q\n  input: %q\n  output: %q", bad, tc.input, got)
				}
			}
			for _, keep := range tc.kept {
				if !strings.Contains(got, keep) {
					t.Errorf("redaction removed %q\n  input:  %q\n  output: %q", keep, tc.input, got)
				}
			}
			assertNoSecrets(t, "redaction", got)
		})
	}
}

func TestRedactStringCountsEveryRule(t *testing.T) {
	r := newRedactor([]string{diagTestHome})
	out := r.String("Bearer ZzzBearer8888888888888888 token=ZzzJSONToken11111111111111111 at " + diagTestHome + `\code`)
	if out == "" {
		t.Fatal("redactor returned an empty string")
	}
	assertNoSecrets(t, "counting redaction", out)
	summary := r.summary()
	if summary.Total == 0 {
		t.Fatalf("summary counted no replacements for %q", out)
	}
	if summary.UserHomeAnonymized == 0 {
		t.Errorf("home path replacement was not counted: %+v", summary)
	}
	for _, rule := range []string{"bearer_token", "secret_kv", "windows_home_path"} {
		if summary.ByRule[rule] == 0 {
			t.Errorf("rule %q was not counted: %+v", rule, summary.ByRule)
		}
	}
}

func TestRedactStringIsIdempotent(t *testing.T) {
	once := RedactString(diagSecretLogBody)
	twice := RedactString(once)
	if once != twice {
		t.Errorf("redaction is not idempotent:\n once: %q\n twice: %q", once, twice)
	}
	assertNoSecrets(t, "idempotent redaction", twice)
}

func TestRedactStringLeavesBenignLinesIntact(t *testing.T) {
	benign := []string{
		"",
		"2026-12-28T12:00:07Z [proxy] cutover complete boot=8e98653 port=4100 sessions=3",
		"Traceback (most recent call last):",
		`  File "packages/wolfeden/server.py", line 4100, in handle_sessions`,
		"ERR_NGROK_88: tunnel unreachable",
		"model qwen4 routed to local-basalt at http://127.0.0.1:8085",
		"git rev-list --left-right --count origin/main...HEAD",
	}
	for _, line := range benign {
		if got := RedactString(line); got != line {
			t.Errorf("benign line was altered:\n  in:  %q\n  out: %q", line, got)
		}
	}
}

func TestIsForbiddenDiagnosticFile(t *testing.T) {
	forbidden := []string{
		".env", ".env.local", ".env.production",
		"runtime-tokens.json", ".credentials.json", ".git-credentials",
		"id_rsa", "id_ed25519", ".netrc", "_netrc", ".npmrc", ".pypirc",
		"api_key.json", "tokens.json", "credentials", "auth.json",
		"wolfeden-tokens.log", "server.key", "bundle.pem",
		`C:\Users\test\.ssh\id_rsa`,
	}
	for _, name := range forbidden {
		if !isForbiddenDiagnosticFile(name) {
			t.Errorf("isForbiddenDiagnosticFile(%q) = false, want true", name)
		}
	}
	allowed := []string{
		"",
		"wolfeden-server.log",
		"wolfeden-server.err.log",
		"wolfeden-proxy.log",
		"wolfeden-ngrok.log",
		"bridge-log.jsonl",
		"server.log",
		"howl.log.1",
	}
	for _, name := range allowed {
		if isForbiddenDiagnosticFile(name) {
			t.Errorf("isForbiddenDiagnosticFile(%q) = true, want false", name)
		}
	}
}

// --- Path & entry-name guards -------------------------------------------------

func TestPathWithinDir(t *testing.T) {
	root := t.TempDir()
	nested := filepath.Join(root, "sub")
	if err := os.MkdirAll(nested, 0o755); err != nil {
		t.Fatalf("MkdirAll: %v", err)
	}
	cases := []struct {
		child string
		want  bool
	}{
		{filepath.Join(root, "a.log"), true},
		{filepath.Join(nested, "a.log"), true},
		{root, true},
		{filepath.Join(root, "..", "a.log"), false},
		{filepath.Join(filepath.Dir(root), "outside.log"), false},
		{filepath.Join(root, "..", "..", "Windows", "system32", "evil.log"), false},
	}
	for _, tc := range cases {
		if got := pathWithinDir(tc.child, root); got != tc.want {
			t.Errorf("pathWithinDir(%q, %q) = %v, want %v", tc.child, root, got, tc.want)
		}
	}
	// A parent directory is not contained in its own child.
	if pathWithinDir(root, nested) {
		t.Error("pathWithinDir reported a parent as contained in its child")
	}
}

func TestSanitizeBundleEntryName(t *testing.T) {
	cases := []struct {
		in   string
		want string
	}{
		{"wolfeden-server.log", "wolfeden-server.log"},
		{"wolfeden-server.err.log", "wolfeden-server.err.log"},
		{"../../etc/passwd", "passwd"},
		{`..\..\windows\system32\evil.log`, "evil.log"},
		{"/absolute/path/x.log", "x.log"},
		{"", ""},
		{".", ""},
		{"..", ""},
		{"/", ""},
		{"bad\x01name.log", "badname.log"},
	}
	for _, tc := range cases {
		if got := sanitizeBundleEntryName(tc.in); got != tc.want {
			t.Errorf("sanitizeBundleEntryName(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}

	long := strings.Repeat("a", maxDiagZipEntryNameChars+40) + ".log"
	got := sanitizeBundleEntryName(long)
	if len(got) > maxDiagZipEntryNameChars {
		t.Errorf("sanitised name is %d chars, cap is %d", len(got), maxDiagZipEntryNameChars)
	}
	if !strings.HasSuffix(got, ".log") {
		t.Errorf("sanitised long name lost its extension: %q", got)
	}
}

func TestBundleLogEntryNameStaysUnderLogs(t *testing.T) {
	entry, err := bundleLogEntryName("wolfeden-proxy.log")
	if err != nil {
		t.Fatalf("bundleLogEntryName: %v", err)
	}
	if entry != "logs/wolfeden-proxy.log" {
		t.Errorf("entry = %q, want logs/wolfeden-proxy.log", entry)
	}
	// A hostile name is reduced to its base element, never allowed to escape.
	entry, err = bundleLogEntryName(`..\..\evil.log`)
	if err != nil {
		t.Fatalf("bundleLogEntryName(hostile): %v", err)
	}
	if entry != "logs/evil.log" {
		t.Errorf("hostile entry = %q, want logs/evil.log", entry)
	}
	if _, err := bundleLogEntryName(".."); err == nil {
		t.Error("bundleLogEntryName(..) returned no error, want one")
	}
	if _, err := bundleLogEntryName("   "); err == nil {
		t.Error("bundleLogEntryName(blank) returned no error, want one")
	}
}

// --- Log tail reading ---------------------------------------------------------

func TestReadDiagnosticLogTailBounds(t *testing.T) {
	dir := t.TempDir()
	var b strings.Builder
	for i := 0; i < 500; i++ {
		b.WriteString("line ")
		b.WriteString(strings.Repeat("x", 36))
		b.WriteString(" padding to reach forty bytes\n")
	}
	path := writeDiagLog(t, dir, "wolfeden-proxy.log", b.String())

	got := readDiagnosticLogTail(LogSource{Key: "proxy", Label: "proxy", Path: path}, 10, 1000)
	if !got.exists {
		t.Error("Exists = false for a file that was written")
	}
	if got.lines > 10 {
		t.Errorf("kept %d lines, want at most 10", got.lines)
	}
	if got.bytesRead > 1000 {
		t.Errorf("read %d bytes, want at most 1000", got.bytesRead)
	}
	if !got.truncated {
		t.Error("Truncated = false although both bounds were exceeded")
	}
	if got.skip != "" {
		t.Errorf("Skipped = %q, want empty", got.skip)
	}
	if got.err != "" {
		t.Errorf("Err = %q, want empty", got.err)
	}
	if strings.Count(got.content, "\n") != got.lines {
		t.Errorf("content has %d newlines but Lines = %d", strings.Count(got.content, "\n"), got.lines)
	}
	// The tail must be the END of the file, not the beginning.
	wantLast := "line " + strings.Repeat("x", 36) + " padding to reach forty bytes"
	if strings.TrimSpace(got.content) != strings.TrimSpace(strings.Repeat(wantLast+"\n", 10)) {
		t.Errorf("tail is not the last %d lines of the file:\n%q", 10, got.content)
	}

	small := writeDiagLog(t, dir, "wolfeden-server.log", "one\ntwo\nthree\n")
	gotSmall := readDiagnosticLogTail(LogSource{Key: "out", Label: "server", Path: small}, 200, 64*1024)
	if gotSmall.lines != 3 {
		t.Errorf("lines = %d, want 3", gotSmall.lines)
	}
	if gotSmall.truncated {
		t.Error("Truncated = true for a small file")
	}
	if gotSmall.content != "one\ntwo\nthree\n" {
		t.Errorf("content = %q, want the whole file", gotSmall.content)
	}
}

func TestReadDiagnosticLogTailDefaults(t *testing.T) {
	dir := t.TempDir()
	path := writeDiagLog(t, dir, "wolfeden-proxy.log", "a\nb\nc\n")
	got := readDiagnosticLogTail(LogSource{Path: path}, 0, 0)
	if got.lines != 3 {
		t.Errorf("lines = %d, want 3 with default bounds", got.lines)
	}
	if got.err != "" {
		t.Errorf("Err = %q, want empty", got.err)
	}
}

func TestReadDiagnosticLogTailNeverOpensCredentialFiles(t *testing.T) {
	dir := t.TempDir()
	secret := writeDiagLog(t, dir, ".env", "API_KEY=ZzzEnvKey2222222222222222222\n")
	got := readDiagnosticLogTail(LogSource{Key: "err", Label: "server", Path: secret}, 200, 4096)
	if got.content != "" {
		t.Errorf("a credential file was read: %q", got.content)
	}
	if !strings.Contains(got.skip, "never read") {
		t.Errorf("Skipped = %q, want a credential-file reason", got.skip)
	}
	if got.bytesRead != 0 {
		t.Errorf("BytesRead = %d, want 0", got.bytesRead)
	}
}

func TestReadDiagnosticLogTailMissingAndNonRegular(t *testing.T) {
	dir := t.TempDir()
	missing := readDiagnosticLogTail(LogSource{Path: filepath.Join(dir, "nope.log")}, 10, 1024)
	if missing.exists || missing.content != "" {
		t.Errorf("missing file reported as %+v", missing)
	}
	if missing.skip != "missing" {
		t.Errorf("Skipped = %q, want \"missing\"", missing.skip)
	}

	dirPath := filepath.Join(dir, "adir")
	if err := os.MkdirAll(dirPath, 0o755); err != nil {
		t.Fatalf("MkdirAll: %v", err)
	}
	got := readDiagnosticLogTail(LogSource{Path: dirPath}, 10, 1024)
	if got.skip != "not a regular file" {
		t.Errorf("Skipped = %q, want \"not a regular file\"", got.skip)
	}
}

func TestReadDiagnosticLogTailSkipsSymlinkEscape(t *testing.T) {
	root := t.TempDir()
	logDir := filepath.Join(root, "logs")
	outside := filepath.Join(root, "outside")
	for _, d := range []string{logDir, outside} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatalf("MkdirAll(%s): %v", d, err)
		}
	}
	secret := writeDiagLog(t, outside, "secret.log", "ZzzCookieValue00000000000000000\n")
	link := filepath.Join(logDir, "wolfeden-proxy.log")
	if err := os.Symlink(secret, link); err != nil {
		t.Skipf("symlinks are not creatable on this host: %v", err)
	}

	got := readDiagnosticLogTail(LogSource{Key: "proxy", Label: "proxy", Path: link}, 100, 4096)
	if got.content != "" {
		t.Errorf("a symlink escaping the log dir was read: %q", got.content)
	}
	if !strings.Contains(got.skip, "escapes") {
		t.Errorf("Skipped = %q, want a symlink-escape reason", got.skip)
	}
	assertNoSecrets(t, "symlink escape", got.content)
}

func TestReadDiagnosticLogTailFollowsSymlinkInsideDir(t *testing.T) {
	root := t.TempDir()
	logDir := filepath.Join(root, "logs")
	if err := os.MkdirAll(logDir, 0o755); err != nil {
		t.Fatalf("MkdirAll: %v", err)
	}
	real := writeDiagLog(t, logDir, "real.log", "inside the log dir\n")
	link := filepath.Join(logDir, "wolfeden-server.log")
	if err := os.Symlink(real, link); err != nil {
		t.Skipf("symlinks are not creatable on this host: %v", err)
	}
	got := readDiagnosticLogTail(LogSource{Key: "out", Label: "server", Path: link}, 100, 4096)
	if got.skip != "" {
		t.Errorf("an in-directory symlink was skipped: %q", got.skip)
	}
	if strings.TrimSpace(got.content) != "inside the log dir" {
		t.Errorf("content = %q, want the symlink target's text", got.content)
	}
}

// --- Collection ---------------------------------------------------------------

func TestCollectDiagnosticsRedactsEveryCollectedValue(t *testing.T) {
	dir := t.TempDir()
	proxyPath := writeDiagLog(t, dir, "wolfeden-proxy.log", diagSecretLogBody)
	serverPath := writeDiagLog(t, dir, "wolfeden-server.err.log", diagSecretLogBody)
	sources := []LogSource{
		{Key: "err", Label: "server", Path: serverPath},
		{Key: "out", Label: "server", Path: filepath.Join(dir, "wolfeden-server.log")},
		{Key: "proxy", Label: "proxy", Path: proxyPath},
		{Key: "ngrok", Label: "ngrok", Path: filepath.Join(dir, "wolfeden-ngrok.log")},
	}
	paths := diagTestPaths(dir)
	bundle := config.BundleInfo{
		RootDir:          paths.RepoRoot,
		WolfedenDir:      paths.WolfedenDir,
		ServerScriptPath: paths.ServerScriptPath,
		Source:           config.BundleSourceCheckout,
	}
	opts := hermeticDiagOptions(paths, bundle, sources)
	opts.IncludeProviders = true

	report, err := CollectDiagnostics(opts)
	if err != nil {
		t.Fatalf("CollectDiagnostics: %v", err)
	}
	if report == nil {
		t.Fatal("report is nil")
	}

	blob, merr := json.Marshal(report)
	if merr != nil {
		t.Fatalf("marshal report: %v", merr)
	}
	assertNoSecrets(t, "report json", string(blob))

	for _, log := range report.Logs {
		assertNoSecrets(t, "log "+log.Name, log.Content)
		assertNoSecrets(t, "log path "+log.Name, log.Path)
	}
	for _, pv := range report.Providers {
		assertNoSecrets(t, "provider "+pv.Name, pv.Path+" "+pv.Version)
	}
	if report.Redaction.Total == 0 {
		t.Error("Redaction.Total = 0; the engine did not run on secret-laden input")
	}
	if report.Redaction.UserHomeAnonymized == 0 {
		t.Error("no home directory path was anonymised")
	}
}

func TestCollectDiagnosticsShape(t *testing.T) {
	dir := t.TempDir()
	writeDiagLog(t, dir, "wolfeden-proxy.log", "2026-12-28T12:00:00Z [proxy] ready\n")
	sources := []LogSource{
		{Key: "err", Label: "server", Path: filepath.Join(dir, "wolfeden-server.err.log")},
		{Key: "proxy", Label: "proxy", Path: filepath.Join(dir, "wolfeden-proxy.log")},
	}
	paths := diagTestPaths(dir)
	opts := hermeticDiagOptions(paths, config.BundleInfo{Source: config.BundleSourceCheckout}, sources)

	report, err := CollectDiagnostics(opts)
	if err != nil {
		t.Fatalf("CollectDiagnostics: %v", err)
	}
	if report.SchemaVersion != DiagnosticsSchemaVersion {
		t.Errorf("SchemaVersion = %d, want %d", report.SchemaVersion, DiagnosticsSchemaVersion)
	}
	if report.GeneratedAt != "2026-12-28T12:00:00Z" {
		t.Errorf("GeneratedAt = %q, want an ISO-8601 UTC Z timestamp", report.GeneratedAt)
	}
	if report.Howl.Version == "" {
		t.Error("howl version is empty")
	}
	if report.System.OS == "" || report.System.Arch == "" {
		t.Errorf("system facts are empty: %+v", report.System)
	}
	if report.Bundle.Mode != DiagModeGitCheckout {
		t.Errorf("Bundle.Mode = %q, want %q", report.Bundle.Mode, DiagModeGitCheckout)
	}
	if report.Bundle.ResolutionSource != config.BundleSourceCheckout {
		t.Errorf("ResolutionSource = %q, want %q", report.Bundle.ResolutionSource, config.BundleSourceCheckout)
	}
	if !report.Den.Running || report.Den.HealthProbe != "ok" {
		t.Errorf("den status not reported: %+v", report.Den)
	}
	if report.Den.ProxyPID != 4242 || report.Den.BackendPort != 4101 {
		t.Errorf("proxy/backend pids not reported: %+v", report.Den)
	}
	if len(report.Logs) != 2 {
		t.Fatalf("collected %d log entries, want 2", len(report.Logs))
	}
	if report.Logs[0].Name != "wolfeden-server.err.log" || report.Logs[0].Exists {
		t.Errorf("missing log entry not reported: %+v", report.Logs[0])
	}
	if !report.Logs[1].Exists || report.Logs[1].Lines != 1 {
		t.Errorf("present log entry not reported: %+v", report.Logs[1])
	}
	if !strings.HasSuffix(report.Logs[1].Path, "wolfeden-proxy.log") {
		t.Errorf("log path = %q", report.Logs[1].Path)
	}
	if len(report.Providers) != 0 {
		t.Errorf("providers collected without opting in: %+v", report.Providers)
	}
}

func TestCollectDiagnosticsBundleModes(t *testing.T) {
	cases := []struct {
		name      string
		paths     config.Paths
		want      string
		wantError bool
	}{
		{
			name:  "packaged bundle",
			paths: config.Paths{RepoRoot: `C:\Program Files\WolfeDen\resources`, IsPackagedBundle: true},
			want:  DiagModePackagedBundle,
		},
		{
			name:  "git checkout",
			paths: config.Paths{RepoRoot: `C:\code\wolfepack`},
			want:  DiagModeGitCheckout,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			opts := hermeticDiagOptions(tc.paths, config.BundleInfo{}, nil)
			report, err := CollectDiagnostics(opts)
			if err != nil {
				t.Fatalf("CollectDiagnostics: %v", err)
			}
			if report.Bundle.Mode != tc.want {
				t.Errorf("Mode = %q, want %q", report.Bundle.Mode, tc.want)
			}
		})
	}

	t.Run("resolution failure degrades to error mode", func(t *testing.T) {
		opts := hermeticDiagOptions(config.Paths{}, config.BundleInfo{}, nil)
		opts.ResolvePathsFn = func(string) (config.Paths, error) {
			return config.Paths{}, errTestResolve
		}
		opts.ResolveBundleRootFn = func(string) (config.BundleInfo, error) {
			return config.BundleInfo{}, errTestResolve
		}
		opts.StatusFn = func(config.Paths, string, int) Status {
			return Status{URL: "http://127.0.0.1:4100/", Port: 4100}
		}
		report, err := CollectDiagnostics(opts)
		if err != nil {
			t.Fatalf("a stopped/unresolved Den must not fail collection: %v", err)
		}
		if report.Bundle.Mode != DiagModeError {
			t.Errorf("Mode = %q, want %q", report.Bundle.Mode, DiagModeError)
		}
		if report.Bundle.ResolveError == "" {
			t.Error("ResolveError is empty after a resolution failure")
		}
		if report.Den.Running {
			t.Error("Running = true although the health probe failed")
		}
		found := false
		for _, note := range report.Notes {
			if strings.Contains(note, "bundle resolution failed") {
				found = true
			}
		}
		if !found {
			t.Errorf("no resolution-failure note in %v", report.Notes)
		}
	})
}

var errTestResolve = resolveTestError("no WolfeDen root found")

type resolveTestError string

func (e resolveTestError) Error() string { return string(e) }

func TestCollectDiagnosticsGracefulWhenDenStopped(t *testing.T) {
	dir := t.TempDir()
	paths := diagTestPaths(dir)
	// No log files exist at all and WolfeDen is stopped.
	sources := []LogSource{
		{Key: "err", Label: "server", Path: filepath.Join(dir, "wolfeden-server.err.log")},
		{Key: "proxy", Label: "proxy", Path: filepath.Join(dir, "wolfeden-proxy.log")},
	}
	opts := hermeticDiagOptions(paths, config.BundleInfo{}, sources)
	opts.StatusFn = func(config.Paths, string, int) Status {
		return Status{URL: "http://127.0.0.1:4100/", Port: 4100}
	}

	report, err := CollectDiagnostics(opts)
	if err != nil {
		t.Fatalf("a stopped WolfeDen must degrade, not fail: %v", err)
	}
	if report.Den.Running || report.Den.HealthProbe != "unreachable" {
		t.Errorf("den status = %+v, want stopped", report.Den)
	}
	offline := false
	for _, note := range report.Notes {
		if strings.Contains(note, "not reachable") {
			offline = true
		}
	}
	if !offline {
		t.Errorf("no offline note in %v", report.Notes)
	}
	for _, log := range report.Logs {
		if log.Exists || log.Skipped != "missing" {
			t.Errorf("log %+v should be reported missing", log)
		}
	}
}

func TestCollectDiagnosticsProviders(t *testing.T) {
	opts := hermeticDiagOptions(config.Paths{}, config.BundleInfo{}, nil)
	opts.IncludeProviders = true
	opts.ProviderNames = []string{"python", "git", "claude", "codex", "agy", "  ", ""}

	report, err := CollectDiagnostics(opts)
	if err != nil {
		t.Fatalf("CollectDiagnostics: %v", err)
	}
	if len(report.Providers) != 5 {
		t.Fatalf("collected %d providers, want 5 (blank names skipped)", len(report.Providers))
	}
	for i, want := range []string{"python", "git", "claude", "codex", "agy"} {
		if report.Providers[i].Name != want {
			t.Errorf("providers[%d].Name = %q, want %q", i, report.Providers[i].Name, want)
		}
		if !report.Providers[i].Found {
			t.Errorf("providers[%d] not found: %+v", i, report.Providers[i])
		}
	}
}

func TestProbeProviderCLIReportsMissingBinary(t *testing.T) {
	got := probeProviderCLI("howl-definitely-missing-cli-xyz", 500*time.Millisecond)
	if got.Found {
		t.Errorf("Found = true for a binary that cannot exist: %+v", got)
	}
	if got.Error == "" {
		t.Error("Error is empty for a missing binary")
	}
	if got.Name != "howl-definitely-missing-cli-xyz" {
		t.Errorf("Name = %q", got.Name)
	}
}

func TestFirstNonEmptyLine(t *testing.T) {
	cases := []struct {
		in   string
		want string
	}{
		{"", ""},
		{"\n\n", ""},
		{"  git version 2.45.0  \nmore\n", "git version 2.45.0"},
		{"first\nsecond", "first"},
	}
	for _, tc := range cases {
		if got := firstNonEmptyLine(tc.in); got != tc.want {
			t.Errorf("firstNonEmptyLine(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

// --- Bundle writing -----------------------------------------------------------

// readDiagZip returns every zip member's content keyed by entry name.
func readDiagZip(t *testing.T, path string) map[string][]byte {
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
		rc, err := zf.Open()
		if err != nil {
			t.Fatalf("open zip entry %s: %v", zf.Name, err)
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

// secretLadenReport collects a report whose logs and paths carry every secret
// shape, for bundle-writing assertions.
func secretLadenReport(t *testing.T) *DiagnosticsReport {
	t.Helper()
	dir := t.TempDir()
	writeDiagLog(t, dir, "wolfeden-proxy.log", diagSecretLogBody)
	writeDiagLog(t, dir, "wolfeden-server.err.log", diagSecretLogBody)
	paths := diagTestPaths(dir)
	sources := []LogSource{
		{Key: "err", Label: "server", Path: filepath.Join(dir, "wolfeden-server.err.log")},
		{Key: "proxy", Label: "proxy", Path: filepath.Join(dir, "wolfeden-proxy.log")},
	}
	opts := hermeticDiagOptions(paths, config.BundleInfo{Source: config.BundleSourceCheckout}, sources)
	opts.IncludeProviders = true
	report, err := CollectDiagnostics(opts)
	if err != nil {
		t.Fatalf("CollectDiagnostics: %v", err)
	}
	return report
}

func TestWriteDiagnosticsBundleContents(t *testing.T) {
	report := secretLadenReport(t)
	out := filepath.Join(t.TempDir(), "diagnostics.zip")
	if err := WriteDiagnosticsBundle(report, out); err != nil {
		t.Fatalf("WriteDiagnosticsBundle: %v", err)
	}

	entries := readDiagZip(t, out)
	if _, ok := entries["diagnostics.json"]; !ok {
		t.Errorf("bundle is missing diagnostics.json; entries: %v", keysOf(entries))
	}
	for _, log := range report.Logs {
		if log.Content == "" {
			continue
		}
		entry := "logs/" + log.Name
		data, ok := entries[entry]
		if !ok {
			t.Errorf("bundle is missing %s; entries: %v", entry, keysOf(entries))
			continue
		}
		assertNoSecrets(t, "zip member "+entry, string(data))
		if string(data) != log.Content {
			t.Errorf("zip member %s does not match the collected tail", entry)
		}
	}

	// No member of any kind may carry a secret.
	for name, data := range entries {
		assertNoSecrets(t, "zip member "+name, string(data))
	}

	var meta DiagnosticsReport
	if err := json.Unmarshal(entries["diagnostics.json"], &meta); err != nil {
		t.Fatalf("diagnostics.json is not valid JSON: %v", err)
	}
	if meta.SchemaVersion != DiagnosticsSchemaVersion {
		t.Errorf("schema_version = %d, want %d", meta.SchemaVersion, DiagnosticsSchemaVersion)
	}
	if len(meta.Logs) != len(report.Logs) {
		t.Errorf("diagnostics.json lists %d logs, collected %d", len(meta.Logs), len(report.Logs))
	}
	for _, log := range meta.Logs {
		if log.Content != "" {
			t.Errorf("diagnostics.json duplicated the body of %s; it belongs in logs/", log.Name)
		}
	}
}

func TestWriteDiagnosticsBundleSanitisesHostileLogNames(t *testing.T) {
	dir := t.TempDir()

	t.Run("a traversal name is reduced to its base element", func(t *testing.T) {
		report := &DiagnosticsReport{
			SchemaVersion: DiagnosticsSchemaVersion,
			GeneratedAt:   "2026-12-28T12:00:00Z",
			Logs: []LogDiagnostics{
				{Name: `..\..\evil.log`, Content: "harmless\n"},
				{Name: "/absolute/path/other.log", Content: "harmless too\n"},
			},
		}
		out := filepath.Join(dir, "hostile.zip")
		if err := WriteDiagnosticsBundle(report, out); err != nil {
			t.Fatalf("WriteDiagnosticsBundle: %v", err)
		}
		entries := readDiagZip(t, out)
		for name := range entries {
			if strings.Contains(name, "..") || strings.HasPrefix(name, "/") || strings.HasPrefix(name, "\\") {
				t.Errorf("bundle entry %q escapes its directory", name)
			}
		}
		if _, ok := entries["logs/evil.log"]; !ok {
			t.Errorf("hostile name was not reduced to logs/evil.log; entries: %v", keysOf(entries))
		}
		if _, ok := entries["logs/other.log"]; !ok {
			t.Errorf("absolute name was not reduced to logs/other.log; entries: %v", keysOf(entries))
		}
	})

	t.Run("an unnameable entry fails closed", func(t *testing.T) {
		report := &DiagnosticsReport{
			SchemaVersion: DiagnosticsSchemaVersion,
			GeneratedAt:   "2026-12-28T12:00:00Z",
			Logs:          []LogDiagnostics{{Name: "..", Content: "harmless\n"}},
		}
		out := filepath.Join(dir, "unnameable.zip")
		if err := WriteDiagnosticsBundle(report, out); err == nil {
			t.Fatal("an unnameable log entry was accepted, want an error")
		}
		if _, serr := os.Stat(out); serr == nil {
			t.Error("a failed bundle was still written to disk")
		}
		leftovers, _ := filepath.Glob(filepath.Join(dir, ".howl-diagnostics-*"))
		if len(leftovers) != 0 {
			t.Errorf("temporary bundle files were left behind: %v", leftovers)
		}
	})
}

func TestWriteDiagnosticsBundleRejectsBadTargets(t *testing.T) {
	report := secretLadenReport(t)
	dir := t.TempDir()
	dirTarget := filepath.Join(dir, "diag.zip")
	if err := os.MkdirAll(dirTarget, 0o755); err != nil {
		t.Fatalf("MkdirAll: %v", err)
	}

	cases := []struct {
		name string
		path string
		want string
	}{
		{"empty path", "", "empty"},
		{"non-zip extension", filepath.Join(dir, "diag.txt"), ".zip"},
		{"missing parent directory", filepath.Join(dir, "nope", "diag.zip"), "does not exist"},
		{"directory target", dirTarget, "is a directory"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			err := WriteDiagnosticsBundle(report, tc.path)
			if err == nil {
				t.Fatalf("WriteDiagnosticsBundle(%q) succeeded, want an error", tc.path)
			}
			if !strings.Contains(err.Error(), tc.want) {
				t.Errorf("error %q does not mention %q", err.Error(), tc.want)
			}
		})
	}

	if err := WriteDiagnosticsBundle(nil, filepath.Join(dir, "x.zip")); err == nil {
		t.Error("a nil report was accepted, want an error")
	}
}

func TestWriteDiagnosticsBundleOverwriteSafety(t *testing.T) {
	report := secretLadenReport(t)
	out := filepath.Join(t.TempDir(), "diag.zip")
	if err := WriteDiagnosticsBundle(report, out); err != nil {
		t.Fatalf("first write: %v", err)
	}
	before, err := os.ReadFile(out)
	if err != nil {
		t.Fatalf("read bundle: %v", err)
	}

	if err := WriteDiagnosticsBundle(report, out); err == nil {
		t.Error("overwriting an existing bundle succeeded, want an error")
	} else if !strings.Contains(err.Error(), "--force") {
		t.Errorf("error %q does not point at --force", err.Error())
	}
	after, err := os.ReadFile(out)
	if err != nil {
		t.Fatalf("read bundle: %v", err)
	}
	if string(before) != string(after) {
		t.Error("a refused overwrite still modified the bundle")
	}

	if err := WriteDiagnosticsBundleWithOptions(report, out, BundleOptions{Force: true}); err != nil {
		t.Fatalf("forced write: %v", err)
	}
	entries := readDiagZip(t, out)
	if _, ok := entries["diagnostics.json"]; !ok {
		t.Errorf("forced overwrite produced an invalid bundle: %v", keysOf(entries))
	}
	// No temporary files may be left behind next to the bundle.
	leftovers, _ := filepath.Glob(filepath.Join(filepath.Dir(out), ".howl-diagnostics-*"))
	if len(leftovers) != 0 {
		t.Errorf("temporary bundle files were left behind: %v", leftovers)
	}
}

func TestValidateBundlePath(t *testing.T) {
	dir := t.TempDir()
	good := filepath.Join(dir, "sub", "diag.zip")
	if err := os.MkdirAll(filepath.Dir(good), 0o755); err != nil {
		t.Fatalf("MkdirAll: %v", err)
	}
	got, err := validateBundlePath(good)
	if err != nil {
		t.Fatalf("validateBundlePath(%q): %v", good, err)
	}
	if got != filepath.Clean(good) {
		t.Errorf("validateBundlePath returned %q, want %q", got, filepath.Clean(good))
	}
	// An uppercase extension is still a zip.
	upper, err := validateBundlePath(filepath.Join(dir, "DIAG.ZIP"))
	if err != nil {
		t.Fatalf("uppercase .ZIP rejected: %v", err)
	}
	if upper == "" {
		t.Error("validateBundlePath returned an empty path")
	}
}

func keysOf(m map[string][]byte) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	return out
}
