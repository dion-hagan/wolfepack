package den

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/version"
)

// Diagnostics collection & redaction (wp-kzl.2 Slice 2, M1 desktop support).
//
// `howl den diagnostics` assembles a self-contained support bundle: howl build
// metadata, host facts, how the WolfeDen resource root resolved (Slice 1's
// ResolveDenPaths), live proxy/backend status, bounded log tails and an
// opt-in provider CLI version check.
//
// Every string that reaches the report passes through the redaction engine
// below before it is stored, so neither the JSON report nor a .zip bundle
// member can carry a credential or an OS username. Credential files are never
// opened at all (see isForbiddenDiagnosticFile).
//
// Collection degrades rather than fails: a stopped WolfeDen, a missing log
// directory or an unresolved bundle produce degraded fields plus a note, never
// an error. The error return is reserved for a collector that cannot run.

const (
	// DiagnosticsSchemaVersion versions the diagnostics.json shape so a
	// support reader can tell bundles apart.
	DiagnosticsSchemaVersion = 1

	// DefaultDiagMaxLogLines is how many trailing lines each log tail keeps.
	DefaultDiagMaxLogLines = 200
	// DefaultDiagMaxLogBytes is how many trailing bytes each log file reads.
	DefaultDiagMaxLogBytes = 64 * 1024

	// DefaultDiagProviderTimeout bounds one provider CLI version probe.
	DefaultDiagProviderTimeout = 3 * time.Second

	// maxDiagProviderVersionChars caps a reported version string.
	maxDiagProviderVersionChars = 200
	// maxDiagZipEntryNameChars caps a sanitised bundle entry name.
	maxDiagZipEntryNameChars = 120
)

// Bundle resolution modes reported by DiagnosticsReport.Bundle.Mode.
const (
	// DiagModePackagedBundle means the root resolved from a packaged desktop bundle.
	DiagModePackagedBundle = "packaged_bundle"
	// DiagModeGitCheckout means the root resolved from a development checkout.
	DiagModeGitCheckout = "git_checkout"
	// DiagModeError means no usable WolfeDen root resolved.
	DiagModeError = "error"
)

// Redaction placeholders substituted into every collected value.
const (
	// RedactedValue replaces secret material.
	RedactedValue = "[REDACTED]"
	// UserHomePlaceholder replaces an OS home directory prefix, so an exported
	// bundle cannot leak the machine's username while keeping the rest of the
	// path useful for support.
	UserHomePlaceholder = "<USER_HOME>"
)

// DefaultDiagProviders are the provider CLIs the opt-in version probe checks.
var DefaultDiagProviders = []string{"python", "git", "claude", "codex", "agy"}

// diagAPIKeyRe matches well-known API key shapes. Longer, more specific
// prefixes are listed first so they win at the same start position.
var diagAPIKeyRe = regexp.MustCompile(`\b(?:sk-ant-[A-Za-z0-9_-]{16,}|sk-or-[A-Za-z0-9_-]{16,}|sk-proj-[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|ghu_[A-Za-z0-9]{20,}|ghs_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{20,}|xox[bprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16,}|ASIA[0-9A-Z]{16,}|ya29\.[0-9A-Za-z_-]{10,})`)

// diagBearerRe matches "Bearer <tok>" / "Basic <tok>", keeping the scheme so
// the redacted line still reads as an auth header.
var diagBearerRe = regexp.MustCompile(`(?i)\b(bearer|basic)([ \t]+)[A-Za-z0-9._~+/=-]{8,}`)

// diagSecretKVRe matches key/value pairs whose key name looks like a
// credential, across JSON ("token": "..."), env (API_KEY=...) and log
// (token: ...) forms. The key and separator are preserved in ${1}; only the
// value is replaced.
var diagSecretKVRe = regexp.MustCompile(`(?i)(["']?[\w.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|apikey|private[_-]?key|credential|cookie|auth)[\w.-]*["']?[ \t]*[:=][ \t]*)("[^"\r\n]*"|'[^'\r\n]*'|[^\s,;"'&}]+)`)

// diagHeaderRe matches credential-bearing HTTP headers. The value is redacted
// to end of line: a header line carrying a credential is treated as wholly
// sensitive, which over-redacts harmless trailing fields but can never leak.
var diagHeaderRe = regexp.MustCompile(`(?i)\b(authorization|proxy-authorization|x-wolfeden-[a-z0-9_-]+|x-api-key|cookie|set-cookie)([ \t]*:[ \t]*)(\S[^\r\n]*)`)

// diagWinHomeRe matches a Windows home prefix (C:\Users\<name>, C:/Users/<name>,
// and the JSON-escaped C:\\Users\\<name>) up to the next path separator,
// allowing spaced account folder names.
var diagWinHomeRe = regexp.MustCompile(`(?i)\b[A-Za-z]:[\\/]+Users[\\/]+[^\s\\/"'<>|:]+(?:[ \t]+[^\s\\/"'<>|:]+)*`)

// diagPosixHomeRe matches /Users/<name> and /home/<name>. The leading group
// keeps whatever precedes the path so it is not eaten by the replacement.
var diagPosixHomeRe = regexp.MustCompile(`(?i)(^|[^\w~/\\:.-])/(?:Users|home)/[^\s\\/"'<>|:]+(?:[ \t]+[^\s\\/"'<>|:]+)*`)

// redactRule is one ordered scrubbing pass. template is a Go expansion
// template (${1} refers to a captured group).
type redactRule struct {
	name     string
	re       *regexp.Regexp
	template string
}

// redactRules run in order: precise secret shapes first, then broad header
// lines, then home directory paths.
var redactRules = []redactRule{
	{"api_key_prefix", diagAPIKeyRe, RedactedValue},
	{"bearer_token", diagBearerRe, "${1}${2}" + RedactedValue},
	{"secret_kv", diagSecretKVRe, "${1}" + RedactedValue},
	{"credential_header", diagHeaderRe, "${1}${2}" + RedactedValue},
	{"windows_home_path", diagWinHomeRe, UserHomePlaceholder},
	{"posix_home_path", diagPosixHomeRe, "${1}" + UserHomePlaceholder},
}

// forbiddenDiagnosticNames are exact file names the collector must never open.
var forbiddenDiagnosticNames = map[string]bool{
	".env":                true,
	".credentials.json":   true,
	"runtime-tokens.json": true,
	".git-credentials":    true,
	".netrc":              true,
	"_netrc":              true,
	".npmrc":              true,
	".pypirc":             true,
	"id_rsa":              true,
	"id_dsa":              true,
	"id_ecdsa":            true,
	"id_ed25519":          true,
	"credentials":         true,
	"credentials.db":      true,
	"tokens.json":         true,
	"auth.json":           true,
	"ngrok.yml":           true,
	"ngrok.yaml":          true,
}

// forbiddenDiagnosticPrefixes mark files whose name starts with a credential
// marker (for example .env.local, .env.production).
var forbiddenDiagnosticPrefixes = []string{".env"}

// forbiddenDiagnosticSubstrings mark files whose name contains a credential
// marker, and forbiddenDiagnosticSuffixes the key/certificate formats that are
// never diagnostics material.
var forbiddenDiagnosticSubstrings = []string{
	"token", "secret", "password", "passwd", "api_key", "apikey",
	"private_key", "credential", "cookie", "auth",
}

var forbiddenDiagnosticSuffixes = []string{
	".key", ".pem", ".p12", ".pfx", ".p8", ".credentials",
}

// isForbiddenDiagnosticFile reports whether name must never be opened by the
// collector. It is a guard, not the primary control: collection only ever
// opens the fixed WolfeDen log sources, but a redirected CLAUDE_HOME, a
// future source list or an injected seam must not turn into a credential read.
func isForbiddenDiagnosticFile(name string) bool {
	base := strings.ToLower(strings.TrimSpace(name))
	if base == "" {
		return false
	}
	base = filepath.Base(strings.ReplaceAll(base, "\\", "/"))
	if forbiddenDiagnosticNames[base] {
		return true
	}
	for _, prefix := range forbiddenDiagnosticPrefixes {
		if strings.HasPrefix(base, prefix) {
			return true
		}
	}
	for _, sub := range forbiddenDiagnosticSubstrings {
		if strings.Contains(base, sub) {
			return true
		}
	}
	for _, suffix := range forbiddenDiagnosticSuffixes {
		if strings.HasSuffix(base, suffix) {
			return true
		}
	}
	return false
}

// redactor scrubs collected strings. homeDirs is an optional set of literal
// home directory paths anonymised as a backstop for homes that do not match
// the C:\Users, /Users or /home shapes.
type redactor struct {
	byRule  map[string]int
	homeRes []*regexp.Regexp
}

// newRedactor builds a redactor for the given home directories.
func newRedactor(homeDirs []string) *redactor {
	r := &redactor{byRule: map[string]int{}}
	seen := map[string]bool{}
	for _, dir := range homeDirs {
		dir = strings.TrimSpace(dir)
		if dir == "" || dir == "." || seen[dir] {
			continue
		}
		seen[dir] = true
		// A very short home string could match ordinary prose; require a
		// plausible path before using it as a literal backstop.
		if len(dir) >= 6 {
			r.homeRes = append(r.homeRes, regexp.MustCompile(`(?i)`+regexp.QuoteMeta(dir)))
		}
	}
	return r
}

// String returns s with every redaction rule applied, counting each hit.
func (r *redactor) String(s string) string {
	if s == "" {
		return s
	}
	if r.byRule == nil {
		r.byRule = map[string]int{}
	}
	out := s
	for _, rule := range redactRules {
		hits := len(rule.re.FindAllStringIndex(out, -1))
		if hits == 0 {
			continue
		}
		out = rule.re.ReplaceAllString(out, rule.template)
		r.byRule[rule.name] += hits
	}
	for _, re := range r.homeRes {
		hits := len(re.FindAllStringIndex(out, -1))
		if hits == 0 {
			continue
		}
		out = re.ReplaceAllString(out, UserHomePlaceholder)
		r.byRule["home_dir_path"] += hits
	}
	return out
}

// summary reports what was scrubbed, so a support reader can see the engine
// actually ran rather than assuming the bundle was clean by luck.
func (r *redactor) summary() RedactionSummary {
	byRule := map[string]int{}
	total := 0
	for name, n := range r.byRule {
		if n <= 0 {
			continue
		}
		byRule[name] = n
		total += n
	}
	home := byRule["windows_home_path"] + byRule["posix_home_path"] + byRule["home_dir_path"]
	return RedactionSummary{Total: total, ByRule: byRule, UserHomeAnonymized: home}
}

// RedactString scrubs s with the shared rule set. It is exported so callers
// outside this package can reuse the engine rather than rolling their own
// scrubbing; the home-directory backstop is not applied (no home is known).
func RedactString(s string) string {
	return newRedactor(nil).String(s)
}

// RedactionSummary counts what the engine scrubbed from one report.
type RedactionSummary struct {
	// Total is the number of replacements across every rule.
	Total int `json:"total"`
	// ByRule maps a rule name to its replacement count.
	ByRule map[string]int `json:"by_rule,omitempty"`
	// UserHomeAnonymized counts home-directory replacements specifically.
	UserHomeAnonymized int `json:"user_home_anonymized"`
}

// HowlBuildInfo describes the running howl binary.
type HowlBuildInfo struct {
	Version   string `json:"version"`
	Commit    string `json:"commit,omitempty"`
	BuildDate string `json:"build_date,omitempty"`
	GoVersion string `json:"go_version,omitempty"`
}

// SystemInfo describes the host the bundle was collected from.
type SystemInfo struct {
	OS        string `json:"os"`
	Arch      string `json:"arch"`
	GoVersion string `json:"go_version,omitempty"`
}

// BundleDiagnostics is how the WolfeDen resource root resolved (Slice 1).
type BundleDiagnostics struct {
	// Mode is packaged_bundle, git_checkout or error.
	Mode string `json:"mode"`
	// ResolutionSource is the precedence layer that resolved the root
	// (config.BundleSource*), empty when resolution failed.
	ResolutionSource   string `json:"resolution_source,omitempty"`
	RepoRoot           string `json:"repo_root,omitempty"`
	WolfedenDir        string `json:"wolfeden_dir,omitempty"`
	ServerScriptPath   string `json:"server_script_path,omitempty"`
	RunsDir            string `json:"runs_dir,omitempty"`
	IsPackagedBundle   bool   `json:"is_packaged_bundle"`
	ServerScriptExists bool   `json:"server_script_exists"`
	ResolveError       string `json:"resolve_error,omitempty"`
}

// DenDiagnostics is live WolfeDen proxy/backend state. It never carries the
// proxy control token: den.Status has no such field and none is added here.
type DenDiagnostics struct {
	Running       bool   `json:"running"`
	URL           string `json:"url,omitempty"`
	Port          int    `json:"port"`
	Sessions      int    `json:"sessions,omitempty"`
	ProxyMode     bool   `json:"proxy_mode,omitempty"`
	ProxyPID      int    `json:"proxy_pid,omitempty"`
	BackendPID    int    `json:"backend_pid,omitempty"`
	BackendPort   int    `json:"backend_port,omitempty"`
	BootSHA       string `json:"boot_sha,omitempty"`
	CutoverCount  int    `json:"cutover_count,omitempty"`
	LastCutoverAt string `json:"last_cutover_at,omitempty"`
	NgrokEnabled  bool   `json:"ngrok_enabled"`
	NgrokDomain   string `json:"ngrok_domain,omitempty"`
	DefaultCwd    string `json:"default_cwd,omitempty"`
	// HealthProbe summarises the health check: "ok" or "unreachable".
	HealthProbe string `json:"health_probe,omitempty"`
	// StatusError records a non-fatal status problem, when there is one.
	StatusError string `json:"status_error,omitempty"`
}

// LogDiagnostics is one bounded, redacted log tail.
type LogDiagnostics struct {
	// Name is the sanitised bundle entry name under logs/.
	Name string `json:"name"`
	// Key is the log source key (err|out|proxy|ngrok|bridge).
	Key string `json:"key,omitempty"`
	// Label is the human source label (server|proxy|ngrok|bridge).
	Label string `json:"label,omitempty"`
	// Path is the redacted absolute path that was read.
	Path      string `json:"path,omitempty"`
	Exists    bool   `json:"exists"`
	Size      int64  `json:"size,omitempty"`
	Lines     int    `json:"lines"`
	BytesRead int64  `json:"bytes_read,omitempty"`
	Truncated bool   `json:"truncated,omitempty"`
	// Skipped explains why nothing was read (missing, forbidden, symlink escape).
	Skipped string `json:"skipped,omitempty"`
	// Content is the redacted tail text; the .zip writer moves it into logs/.
	Content string `json:"content,omitempty"`
}

// ProviderVersion is one provider CLI availability check result.
type ProviderVersion struct {
	Name    string `json:"name"`
	Found   bool   `json:"found"`
	Path    string `json:"path,omitempty"`
	Version string `json:"version,omitempty"`
	Error   string `json:"error,omitempty"`
}

// DiagnosticsReport is the full collected bundle. Every string field is
// already redacted by the time CollectDiagnostics returns it.
type DiagnosticsReport struct {
	SchemaVersion int               `json:"schema_version"`
	GeneratedAt   string            `json:"generated_at"`
	Howl          HowlBuildInfo     `json:"howl"`
	System        SystemInfo        `json:"system"`
	Bundle        BundleDiagnostics `json:"bundle"`
	Den           DenDiagnostics    `json:"den"`
	// LogDir is the redacted directory the log tails were read from.
	LogDir    string            `json:"log_dir,omitempty"`
	Logs      []LogDiagnostics  `json:"logs"`
	Providers []ProviderVersion `json:"providers,omitempty"`
	Redaction RedactionSummary  `json:"redaction"`
	Notes     []string          `json:"notes,omitempty"`
}

// DiagnosticsOptions configures CollectDiagnostics. The *Fn fields are
// injectable seams (nil means live behaviour) so hermetic tests can drive
// collection without a real WolfeDen, log directory or provider CLI.
type DiagnosticsOptions struct {
	// RepoFlag is the --repo override handed to path resolution.
	RepoFlag string
	// Host and Port select the WolfeDen instance to probe.
	Host string
	Port int
	// MaxLogLines and MaxLogBytes bound each collected log tail.
	MaxLogLines int
	MaxLogBytes int64
	// IncludeProviders runs the provider CLI version probe.
	IncludeProviders bool
	// ProviderNames overrides DefaultDiagProviders.
	ProviderNames []string
	// ProviderTimeout bounds one version probe.
	ProviderTimeout time.Duration

	NowFn               func() time.Time
	ResolvePathsFn      func(repoFlag string) (config.Paths, error)
	ResolveBundleRootFn func(repoFlag string) (config.BundleInfo, error)
	ResolveLogSourcesFn func(paths config.Paths, source string) ([]LogSource, error)
	StatusFn            func(paths config.Paths, host string, port int) Status
	ProbeProviderFn     func(name string, timeout time.Duration) ProviderVersion
	HomeDirsFn          func() []string
}

// CollectDiagnostics gathers the redacted diagnostics report. It degrades
// gracefully: a stopped WolfeDen, missing logs or an unresolved bundle produce
// notes and degraded fields rather than an error.
func CollectDiagnostics(opts DiagnosticsOptions) (*DiagnosticsReport, error) {
	host := strings.TrimSpace(opts.Host)
	if host == "" || host == "0.0.0.0" {
		host = "127.0.0.1"
	}
	port := opts.Port
	if port <= 0 {
		port = config.DefaultPort
	}
	maxLines := opts.MaxLogLines
	if maxLines <= 0 {
		maxLines = DefaultDiagMaxLogLines
	}
	maxBytes := opts.MaxLogBytes
	if maxBytes <= 0 {
		maxBytes = DefaultDiagMaxLogBytes
	}
	providerTimeout := opts.ProviderTimeout
	if providerTimeout <= 0 {
		providerTimeout = DefaultDiagProviderTimeout
	}
	providerNames := opts.ProviderNames
	if len(providerNames) == 0 {
		providerNames = DefaultDiagProviders
	}

	now := time.Now().UTC()
	if opts.NowFn != nil {
		if t := opts.NowFn(); !t.IsZero() {
			now = t.UTC()
		}
	}

	// --- Resource root resolution (Slice 1) --------------------------------
	resolvePaths := opts.ResolvePathsFn
	if resolvePaths == nil {
		resolvePaths = func(repoFlag string) (config.Paths, error) {
			return config.ResolveDenPaths(repoFlag, "")
		}
	}
	paths, pathsErr := resolvePaths(opts.RepoFlag)

	// ResolutionSource is not part of config.Paths, so the precedence layer is
	// read from ResolveBundleRoot directly. Both read the same environment and
	// --repo value, so they cannot disagree outside a concurrent edit.
	resolveBundleRoot := opts.ResolveBundleRootFn
	if resolveBundleRoot == nil {
		resolveBundleRoot = config.ResolveBundleRoot
	}
	bundle, bundleErr := resolveBundleRoot(opts.RepoFlag)

	mode := DiagModeError
	switch {
	case pathsErr != nil:
	case paths.IsPackagedBundle:
		mode = DiagModePackagedBundle
	case strings.TrimSpace(paths.RepoRoot) != "":
		mode = DiagModeGitCheckout
	}

	red := newRedactor(diagHomeDirs(opts, paths))

	var notes []string
	if pathsErr != nil {
		notes = append(notes, "bundle resolution failed: "+pathsErr.Error())
	}
	if bundleErr != nil && pathsErr == nil {
		notes = append(notes, "bundle metadata unavailable: "+bundleErr.Error())
	}

	// Probe the real path before redacting it: an anonymised path cannot be
	// stat'd, and whether server.py exists is useful support information.
	scriptExists := false
	if s := strings.TrimSpace(paths.ServerScriptPath); s != "" {
		if _, err := os.Stat(s); err == nil {
			scriptExists = true
		}
	}

	bundleDiag := BundleDiagnostics{
		Mode:               mode,
		ResolutionSource:   red.String(bundle.Source),
		RepoRoot:           red.String(paths.RepoRoot),
		WolfedenDir:        red.String(paths.WolfedenDir),
		ServerScriptPath:   red.String(paths.ServerScriptPath),
		RunsDir:            red.String(paths.RunsDir),
		IsPackagedBundle:   paths.IsPackagedBundle,
		ServerScriptExists: scriptExists,
	}
	if pathsErr != nil {
		bundleDiag.ResolveError = red.String(pathsErr.Error())
	}

	// --- Live WolfeDen status ------------------------------------------------
	statusFn := opts.StatusFn
	if statusFn == nil {
		statusFn = GetStatus
	}
	st := statusFn(paths, host, port)
	denDiag := DenDiagnostics{
		Running:       st.Running,
		URL:           red.String(st.URL),
		Port:          st.Port,
		Sessions:      st.Sessions,
		ProxyMode:     st.ProxyMode,
		ProxyPID:      st.ProxyPID,
		BackendPID:    st.BackendPID,
		BackendPort:   st.BackendPort,
		BootSHA:       red.String(st.BootSHA),
		CutoverCount:  st.CutoverCount,
		LastCutoverAt: red.String(st.LastCutoverAt),
		NgrokEnabled:  st.NgrokEnabled,
		NgrokDomain:   red.String(st.NgrokDomain),
		DefaultCwd:    red.String(st.DefaultCwd),
		HealthProbe:   "unreachable",
	}
	if st.Running {
		denDiag.HealthProbe = "ok"
	}
	if !st.Running {
		notes = append(notes, fmt.Sprintf("WolfeDen is not reachable at %s; status was collected offline", denDiag.URL))
	}

	// --- Log tails -----------------------------------------------------------
	logDir := red.String(paths.ClaudeHome)
	sourcesFn := opts.ResolveLogSourcesFn
	if sourcesFn == nil {
		sourcesFn = ResolveLogSources
	}
	sources, srcErr := sourcesFn(paths, "all")
	if srcErr != nil {
		notes = append(notes, "log sources unavailable: "+srcErr.Error())
	}
	logs := collectDiagnosticLogs(sources, red, maxLines, maxBytes, &notes)

	// --- Provider CLI versions (opt-in) --------------------------------------
	var providers []ProviderVersion
	if opts.IncludeProviders {
		probe := opts.ProbeProviderFn
		if probe == nil {
			probe = probeProviderCLI
		}
		for _, name := range providerNames {
			name = strings.TrimSpace(name)
			if name == "" {
				continue
			}
			pv := probe(name, providerTimeout)
			pv.Name = red.String(name)
			pv.Path = red.String(pv.Path)
			pv.Version = red.String(pv.Version)
			pv.Error = red.String(pv.Error)
			providers = append(providers, pv)
		}
	}

	info := version.Get()
	report := &DiagnosticsReport{
		SchemaVersion: DiagnosticsSchemaVersion,
		GeneratedAt:   now.Format(time.RFC3339),
		Howl: HowlBuildInfo{
			Version:   info.Version,
			Commit:    red.String(info.Commit),
			BuildDate: red.String(info.BuildDate),
			GoVersion: info.GoVersion,
		},
		System: SystemInfo{
			OS:        runtime.GOOS,
			Arch:      runtime.GOARCH,
			GoVersion: info.GoVersion,
		},
		Bundle:    bundleDiag,
		Den:       denDiag,
		LogDir:    logDir,
		Logs:      logs,
		Providers: providers,
		Redaction: red.summary(),
		Notes:     notes,
	}
	// Notes may embed paths from error text; scrub them last so every string in
	// the report has been through the engine.
	for i, n := range report.Notes {
		report.Notes[i] = red.String(n)
	}
	return report, nil
}

// diagHomeDirs collects the home directories anonymised as literal backstops.
func diagHomeDirs(opts DiagnosticsOptions, paths config.Paths) []string {
	if opts.HomeDirsFn != nil {
		return opts.HomeDirsFn()
	}
	dirs := make([]string, 0, 2)
	if h := strings.TrimSpace(paths.HomeDir); h != "" {
		dirs = append(dirs, h)
	}
	if h, err := os.UserHomeDir(); err == nil && strings.TrimSpace(h) != "" {
		dirs = append(dirs, h)
	}
	return dirs
}

// collectDiagnosticLogs reads and redacts one bounded tail per source.
func collectDiagnosticLogs(sources []LogSource, red *redactor, maxLines int, maxBytes int64, notes *[]string) []LogDiagnostics {
	out := make([]LogDiagnostics, 0, len(sources))
	seen := map[string]int{}
	for _, src := range sources {
		base := sanitizeBundleEntryName(filepath.Base(src.Path))
		if base == "" {
			base = fmt.Sprintf("log-%d", len(out)+1)
		}
		seen[base]++
		name := base
		if seen[base] > 1 {
			ext := filepath.Ext(base)
			name = fmt.Sprintf("%s-%d%s", strings.TrimSuffix(base, ext), seen[base], ext)
		}

		entry := LogDiagnostics{
			Name:  name,
			Key:   red.String(src.Key),
			Label: red.String(src.Label),
			Path:  red.String(src.Path),
		}
		read := readDiagnosticLogTail(src, maxLines, maxBytes)
		entry.Exists = read.exists
		entry.Size = read.size
		entry.Lines = read.lines
		entry.BytesRead = read.bytesRead
		entry.Truncated = read.truncated
		entry.Skipped = red.String(read.skip)
		if read.content != "" {
			entry.Content = red.String(read.content)
		}
		if entry.Skipped != "" && entry.Skipped != "missing" {
			*notes = append(*notes, fmt.Sprintf("log %s skipped: %s", entry.Name, entry.Skipped))
		}
		if read.err != "" {
			*notes = append(*notes, fmt.Sprintf("log %s unreadable: %s", entry.Name, red.String(read.err)))
		}
		out = append(out, entry)
	}
	return out
}

// diagLogRead is the outcome of reading one log source.
type diagLogRead struct {
	content   string
	lines     int
	bytesRead int64
	size      int64
	exists    bool
	truncated bool
	skip      string
	err       string
}

// readDiagnosticLogTail reads at most maxBytes trailing bytes and keeps at most
// maxLines of them. It never opens a credential file and never follows a
// symlink out of the log directory; both cases are reported, not fatal.
func readDiagnosticLogTail(src LogSource, maxLines int, maxBytes int64) diagLogRead {
	if maxLines <= 0 {
		maxLines = DefaultDiagMaxLogLines
	}
	if maxBytes <= 0 {
		maxBytes = DefaultDiagMaxLogBytes
	}
	out := diagLogRead{}

	if isForbiddenDiagnosticFile(src.Path) {
		out.skip = "credential file (never read)"
		return out
	}
	li, err := os.Lstat(src.Path)
	if err != nil {
		out.skip = "missing"
		return out
	}
	out.exists = true

	dir := filepath.Dir(src.Path)
	if li.Mode()&os.ModeSymlink != 0 {
		resolvedDir := dir
		if abs, derr := filepath.EvalSymlinks(dir); derr == nil {
			resolvedDir = abs
		}
		resolved, rerr := filepath.EvalSymlinks(src.Path)
		if rerr != nil {
			out.skip = "symlink cannot be resolved"
			return out
		}
		if !pathWithinDir(resolved, resolvedDir) {
			out.skip = "symlink escapes the log directory"
			return out
		}
	}
	fi, serr := os.Stat(src.Path)
	if serr != nil {
		out.skip = "missing"
		out.exists = false
		return out
	}
	out.size = fi.Size()
	if !fi.Mode().IsRegular() {
		out.skip = "not a regular file"
		return out
	}

	f, oerr := os.Open(src.Path)
	if oerr != nil {
		out.err = oerr.Error()
		return out
	}
	defer f.Close()

	start := int64(0)
	if fi.Size() > maxBytes {
		start = fi.Size() - maxBytes
	}
	if _, seekErr := f.Seek(start, io.SeekStart); seekErr != nil {
		out.err = seekErr.Error()
		return out
	}
	buf, rerr := io.ReadAll(io.LimitReader(f, maxBytes))
	if rerr != nil {
		out.err = rerr.Error()
		return out
	}
	out.bytesRead = int64(len(buf))
	out.truncated = start > 0

	// Drop a partial leading line when the read started mid-file.
	if start > 0 {
		if idx := bytes.IndexByte(buf, '\n'); idx >= 0 {
			buf = buf[idx+1:]
		}
	}
	text := strings.ReplaceAll(string(buf), "\r\n", "\n")
	lines := strings.Split(text, "\n")
	// A trailing newline yields one empty final element; do not count it.
	if n := len(lines); n > 0 && lines[n-1] == "" {
		lines = lines[:n-1]
	}
	if len(lines) > maxLines {
		lines = lines[len(lines)-maxLines:]
		out.truncated = true
	}
	out.lines = len(lines)
	out.content = strings.Join(lines, "\n")
	if out.lines > 0 {
		out.content += "\n"
	}
	return out
}

// pathWithinDir reports whether child stays inside dir, refusing ".." escapes.
func pathWithinDir(child, dir string) bool {
	child = filepath.Clean(child)
	dir = filepath.Clean(dir)
	rel, err := filepath.Rel(dir, child)
	if err != nil {
		return false
	}
	if rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return false
	}
	return !filepath.IsAbs(rel)
}

// sanitizeBundleEntryName reduces a log file name to a safe zip entry name, so
// a crafted path cannot escape the logs/ prefix (zip-slip).
func sanitizeBundleEntryName(raw string) string {
	name := strings.TrimSpace(raw)
	if name == "" {
		return ""
	}
	name = strings.ReplaceAll(name, "\\", "/")
	if idx := strings.LastIndex(name, "/"); idx >= 0 {
		name = name[idx+1:]
	}
	name = filepath.Clean(name)
	if name == "" || name == "." || name == ".." || filepath.IsAbs(name) {
		return ""
	}
	if name != filepath.Base(name) {
		return ""
	}
	// Strip control characters that could confuse an archive reader.
	var b strings.Builder
	for _, r := range name {
		if r >= 0x20 && r != 0x7f {
			b.WriteRune(r)
		}
	}
	name = b.String()
	if name == "" {
		return ""
	}
	if len(name) > maxDiagZipEntryNameChars {
		ext := filepath.Ext(name)
		if len(ext) > 8 {
			ext = ""
		}
		keep := maxDiagZipEntryNameChars - len(ext)
		name = name[:keep] + ext
	}
	return name
}

// BundleOptions tunes WriteDiagnosticsBundleWithOptions.
type BundleOptions struct {
	// Force overwrites an existing bundle instead of refusing to.
	Force bool
}

// WriteDiagnosticsBundle writes report as a .zip bundle at outPath, refusing to
// overwrite an existing file. The archive holds diagnostics.json (report
// metadata without log bodies) and one redacted logs/<name> file per collected
// log tail.
func WriteDiagnosticsBundle(report *DiagnosticsReport, outPath string) error {
	return WriteDiagnosticsBundleWithOptions(report, outPath, BundleOptions{})
}

// WriteDiagnosticsBundleWithOptions writes the bundle, honouring opts.Force to
// replace an existing file.
func WriteDiagnosticsBundleWithOptions(report *DiagnosticsReport, outPath string, opts BundleOptions) error {
	if report == nil {
		return fmt.Errorf("diagnostics report is nil")
	}
	target, err := validateBundlePath(outPath)
	if err != nil {
		return err
	}
	if _, serr := os.Stat(target); serr == nil {
		if !opts.Force {
			return fmt.Errorf("%s already exists; pass --force to overwrite it", target)
		}
		if rerr := os.Remove(target); rerr != nil {
			return fmt.Errorf("cannot replace %s: %w", target, rerr)
		}
	} else if !os.IsNotExist(serr) {
		return fmt.Errorf("cannot inspect %s: %w", target, serr)
	}

	modTime := time.Now()
	if t, terr := time.Parse(time.RFC3339, report.GeneratedAt); terr == nil {
		modTime = t
	}

	dir := filepath.Dir(target)
	tmp, terr := os.CreateTemp(dir, ".howl-diagnostics-*.zip")
	if terr != nil {
		return fmt.Errorf("cannot create a temporary bundle in %s: %w", dir, terr)
	}
	tmpName := tmp.Name()
	// Remove the temporary file on every failure path; clear the name once it
	// has been renamed into place so the deferred cleanup cannot delete it.
	defer func() {
		if tmpName != "" {
			_ = os.Remove(tmpName)
		}
	}()

	zw := zip.NewWriter(tmp)
	if werr := writeBundleEntries(zw, report, modTime); werr != nil {
		_ = zw.Close()
		_ = tmp.Close()
		return werr
	}
	if cerr := zw.Close(); cerr != nil {
		_ = tmp.Close()
		return fmt.Errorf("cannot finalise the zip archive: %w", cerr)
	}
	if cerr := tmp.Close(); cerr != nil {
		return fmt.Errorf("cannot write the bundle: %w", cerr)
	}
	if rerr := os.Rename(tmpName, target); rerr != nil {
		return fmt.Errorf("cannot place the bundle at %s: %w", target, rerr)
	}
	tmpName = ""
	return nil
}

// writeBundleEntries adds diagnostics.json and the redacted log tails.
func writeBundleEntries(zw *zip.Writer, report *DiagnosticsReport, modTime time.Time) error {
	meta, merr := json.MarshalIndent(report.bundleView(), "", "  ")
	if merr != nil {
		return fmt.Errorf("cannot encode diagnostics.json: %w", merr)
	}
	meta = append(meta, '\n')
	if err := writeZipFile(zw, "diagnostics.json", meta, modTime); err != nil {
		return err
	}
	for _, log := range report.Logs {
		if log.Content == "" {
			continue
		}
		entry, nerr := bundleLogEntryName(log.Name)
		if nerr != nil {
			return nerr
		}
		if err := writeZipFile(zw, entry, []byte(log.Content), modTime); err != nil {
			return err
		}
	}
	return nil
}

// bundleLogEntryName builds and validates the logs/<name> entry path.
func bundleLogEntryName(name string) (string, error) {
	safe := sanitizeBundleEntryName(name)
	if safe == "" {
		return "", fmt.Errorf("log name %q cannot be sanitised into a bundle entry", name)
	}
	entry := "logs/" + safe
	for _, part := range strings.Split(entry, "/") {
		if part == ".." {
			return "", fmt.Errorf("bundle entry %q escapes the logs/ directory", name)
		}
	}
	if filepath.IsAbs(entry) || strings.HasPrefix(entry, "/") || strings.HasPrefix(entry, "\\") {
		return "", fmt.Errorf("bundle entry %q must be relative", name)
	}
	return entry, nil
}

// writeZipFile adds one deflate-compressed entry.
func writeZipFile(zw *zip.Writer, name string, data []byte, modTime time.Time) error {
	fh := &zip.FileHeader{Name: name, Method: zip.Deflate, Modified: modTime}
	fh.SetMode(0o644)
	w, err := zw.CreateHeader(fh)
	if err != nil {
		return fmt.Errorf("cannot add %s to the bundle: %w", name, err)
	}
	if _, werr := w.Write(data); werr != nil {
		return fmt.Errorf("cannot write %s to the bundle: %w", name, werr)
	}
	return nil
}

// bundleView is the report as stored in diagnostics.json: log bodies live in
// the logs/ entries instead, so they are not duplicated in the metadata.
func (r *DiagnosticsReport) bundleView() *DiagnosticsReport {
	view := *r
	view.Logs = make([]LogDiagnostics, 0, len(r.Logs))
	for _, log := range r.Logs {
		log.Content = ""
		view.Logs = append(view.Logs, log)
	}
	return &view
}

// validateBundlePath checks an --output target: a .zip path whose parent
// directory exists and is not itself the target.
func validateBundlePath(p string) (string, error) {
	trimmed := strings.TrimSpace(p)
	if trimmed == "" {
		return "", fmt.Errorf("diagnostics output path is empty")
	}
	if !strings.EqualFold(filepath.Ext(trimmed), ".zip") {
		return "", fmt.Errorf("diagnostics bundle must be a .zip file, got %q", trimmed)
	}
	abs, err := filepath.Abs(trimmed)
	if err != nil {
		return "", fmt.Errorf("cannot resolve %q: %w", trimmed, err)
	}
	target := filepath.Clean(abs)
	if fi, serr := os.Stat(target); serr == nil && fi.IsDir() {
		return "", fmt.Errorf("%s is a directory", target)
	}
	dir := filepath.Dir(target)
	if di, derr := os.Stat(dir); derr != nil || !di.IsDir() {
		return "", fmt.Errorf("output directory %s does not exist", dir)
	}
	return target, nil
}

// --- Provider CLI version probe ---------------------------------------------

// resolveProviderBin locates a provider CLI, reusing the discovery the rest of
// howl uses for claude and agy, and falling back to python3 on POSIX where a
// bare `python` is often absent.
func resolveProviderBin(name string) string {
	switch strings.ToLower(name) {
	case "claude":
		if p := config.FindClaudeBinary(); p != "" {
			return p
		}
	case "agy":
		if p := config.FindAgyBinary(); p != "" {
			return p
		}
	}
	if p, err := exec.LookPath(name); err == nil && p != "" {
		return p
	}
	if strings.EqualFold(name, "python") && runtime.GOOS != "windows" {
		if p, err := exec.LookPath("python3"); err == nil {
			return p
		}
	}
	return ""
}

// probeProviderCLI runs one provider CLI's --version and keeps the first line.
// A failing or timing-out probe is reported, never fatal.
func probeProviderCLI(name string, timeout time.Duration) ProviderVersion {
	if timeout <= 0 {
		timeout = DefaultDiagProviderTimeout
	}
	bin := resolveProviderBin(name)
	if bin == "" {
		return ProviderVersion{Name: name, Found: false, Error: "not found on PATH"}
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()

	cmd := exec.CommandContext(ctx, bin, "--version")
	procutil.HideWindow(cmd) // CLI probes must not flash console windows
	var out bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &out
	runErr := cmd.Run()

	first := firstNonEmptyLine(out.String())
	if r := []rune(first); len(r) > maxDiagProviderVersionChars {
		first = string(r[:maxDiagProviderVersionChars])
	}
	pv := ProviderVersion{Name: name, Found: true, Path: bin, Version: first}
	if runErr != nil {
		pv.Error = fmt.Sprintf("--version failed: %v", runErr)
	}
	return pv
}

// firstNonEmptyLine returns the first non-blank line of s, trimmed.
func firstNonEmptyLine(s string) string {
	for _, line := range strings.Split(s, "\n") {
		if t := strings.TrimSpace(line); t != "" {
			return t
		}
	}
	return ""
}
