package config

import (
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strings"
)

// DefaultPort is the default WolfeDen HTTP server port.
const DefaultPort = 4100

// DefaultBasaltURL is the default root of the local Basalt server, which serves
// the Qwen4 35B-A3B models over OpenAI-compatible (/v1/models) and Anthropic
// (/v1/messages) endpoints on the same port.
const DefaultBasaltURL = "http://127.0.0.1:8085"

// BuiltinRouteKeys lists all short model keys accepted by `howl run`.
var BuiltinRouteKeys = map[string]string{
	"qwen4":                  "OpenRouter/qwen/qwen4-35b-a3b",
	"deepseek":               "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
	"glm":                    "OpenRouter/z-ai/glm-5.3-flash[1m]",
	"glm-pro":                "OpenRouter/z-ai/glm-5.4",
	"claude-opus":            "Anthropic/claude-opus",
	"claude-sonnet":          "Anthropic/claude-sonnet",
	"claude-haiku":           "Anthropic/claude-haiku",
	"antigravity-pro":        "OpenRouter/google/gemini-4-neon",
	"antigravity-carbon":     "OpenRouter/google/gemini-4-carbon",
	"antigravity-flash":      "OpenRouter/google/gemini-4-argon",
	"antigravity-flash-lite": "OpenRouter/google/gemini-4-hydrogen",
	"codex-astra":            "OpenRouter/openai/gpt-6.2-astra",
	"codex-gpt":              "OpenRouter/openai/gpt-6.2-sol",
	"codex-mini":             "OpenRouter/openai/gpt-6-luna",
	"local-vllm":             "vLLM/qwen4-35b-a3b",
	"local-basalt":           "basalt/qwen4-35b-a3b",
}

// NativeClaudeCLIModels maps native Claude aliases to the --model flag value
// accepted directly by the native `claude` CLI (bypassing CCR).
var NativeClaudeCLIModels = map[string]string{
	"claude-opus":   "opus",
	"claude-sonnet": "sonnet",
	"claude-haiku":  "haiku",
}

// DefaultCloudFallbackChain is the escalation order for cloud Pup builders:
// qwen4 (OpenRouter Qwen4-35B-A3B) first, then deepseek, then glm.
var DefaultCloudFallbackChain = []string{"qwen4", "deepseek", "glm"}

// BasaltBaseURL resolves the Basalt server root: WOLFEPACK_BASALT_URL, then
// BASALT_URL, then DefaultBasaltURL. Trailing whitespace, "/" and "/v1" are
// stripped so callers can append their own path (mirrors providers.py's
// get_basalt_base_url, so the Go CLI and WolfeDen probe the same endpoint).
func BasaltBaseURL() string {
	base := strings.TrimSpace(os.Getenv("WOLFEPACK_BASALT_URL"))
	if base == "" {
		base = strings.TrimSpace(os.Getenv("BASALT_URL"))
	}
	base = strings.TrimRight(base, "/")
	if strings.HasSuffix(strings.ToLower(base), "/v1") {
		base = base[:len(base)-3]
	}
	if base == "" {
		return DefaultBasaltURL
	}
	return base
}

// BasaltModelsURL is the Basalt OpenAI-compatible models endpoint used as the
// `howl doctor` health probe.
func BasaltModelsURL() string {
	return BasaltBaseURL() + "/v1/models"
}

// SupportedProviders matches setup.py's primary ecosystems.
var SupportedProviders = []string{"claude", "neon", "codex", "hybrid"}

// UpdateChannels lists supported WolfePack release channels.
var UpdateChannels = []string{"stable", "beta", "latest"}

// WolfeDenConfig mirrors ~/.claude/wolfeden.json (camelCase/snake_case fields used by server.py).
type WolfeDenConfig struct {
	DefaultCwd         string                 `json:"default_cwd,omitempty"`
	RecentCwds         []string               `json:"recent_cwds,omitempty"`
	AutoUpdate         bool                   `json:"auto_update,omitempty"`
	UpdateChannel      string                 `json:"update_channel,omitempty"`
	LowSpendMode       bool                   `json:"low_spend_mode,omitempty"`
	MaintenanceMode    bool                   `json:"maintenance_mode,omitempty"`
	NgrokEnabled       bool                   `json:"ngrok_enabled,omitempty"`
	NgrokDomain        string                 `json:"ngrok_domain,omitempty"`
	NgrokOAuthProvider string                 `json:"ngrok_oauth_provider,omitempty"`
	NgrokOAuthEmail    string                 `json:"ngrok_oauth_email,omitempty"`
	Extra              map[string]interface{} `json:"-"`
}

// Paths resolves all relevant WolfePack / Claude / CCR paths on the current OS.
type Paths struct {
	HomeDir        string
	ClaudeHome     string
	RepoRoot       string
	RunsDir        string
	WolfedenCfg    string
	ProfilesCfg    string
	HowlInstallBin string
	CCRCmd         string
	ClaudeCmd      string
}

// ResolvePaths locates directories cleanly across Windows, macOS, and Linux.
func ResolvePaths(repoOverride, claudeHomeOverride string) (Paths, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		home = "."
	}

	claudeHome := strings.TrimSpace(claudeHomeOverride)
	if claudeHome == "" {
		claudeHome = strings.TrimSpace(os.Getenv("CLAUDE_HOME"))
	}
	if claudeHome == "" {
		claudeHome = filepath.Join(home, ".claude")
	}

	repoRoot := FindRepoRoot(repoOverride)
	runsDir := ""
	if envRuns := strings.TrimSpace(os.Getenv("WOLFE_PACK_RUNS_DIR")); envRuns != "" {
		runsDir = envRuns
	} else if repoRoot != "" {
		runsRoot := resolveMainRepoRoot(repoRoot)
		runsDir = filepath.Join(runsRoot, "packages", "packrun", "runs")
	} else {
		runsDir = filepath.Join(claudeHome, "packrun-runs")
	}

	binName := "howl"
	installDir := filepath.Join(home, ".local", "bin")
	if runtime.GOOS == "windows" {
		binName = "howl.exe"
		localApp := os.Getenv("LOCALAPPDATA")
		if localApp == "" {
			localApp = filepath.Join(home, "AppData", "Local")
		}
		installDir = filepath.Join(localApp, "wolfepack", "bin")
	}

	return Paths{
		HomeDir:        home,
		ClaudeHome:     claudeHome,
		RepoRoot:       repoRoot,
		RunsDir:        runsDir,
		WolfedenCfg:    filepath.Join(claudeHome, "wolfeden.json"),
		ProfilesCfg:    filepath.Join(claudeHome, "wolfeden-profiles.json"),
		HowlInstallBin: filepath.Join(installDir, binName),
		CCRCmd:         FindCCRBinary(),
		ClaudeCmd:      FindClaudeBinary(),
	}, nil
}

// FindRepoRoot discovers the local WolfePack checkout by checking:
// 1. explicit override (--repo or WOLFE_PACK_REPO env)
// 2. current working directory & parents
// 3. relative to the running howl executable
// 4. common ~/code/wolfepack, ~/projects/wolfepack locations
func FindRepoRoot(override string) string {
	var candidates []string
	if strings.TrimSpace(override) != "" {
		candidates = append(candidates, override)
	}
	if envRepo := strings.TrimSpace(os.Getenv("WOLFE_PACK_REPO")); envRepo != "" {
		candidates = append(candidates, envRepo)
	}
	if wd, err := os.Getwd(); err == nil {
		cur := wd
		for i := 0; i < 6; i++ {
			candidates = append(candidates, cur)
			parent := filepath.Dir(cur)
			if parent == cur {
				break
			}
			cur = parent
		}
	}
	if exe, err := os.Executable(); err == nil {
		cur := filepath.Dir(exe)
		for i := 0; i < 5; i++ {
			candidates = append(candidates, cur)
			parent := filepath.Dir(cur)
			if parent == cur {
				break
			}
			cur = parent
		}
	}
	if home, err := os.UserHomeDir(); err == nil {
		for _, sub := range []string{
			filepath.Join("code", "wolfepack"),
			filepath.Join("projects", "wolfepack"),
			filepath.Join("dev", "wolfepack"),
			filepath.Join("src", "wolfepack"),
			"wolfepack",
		} {
			candidates = append(candidates, filepath.Join(home, sub))
		}
		if runtime.GOOS == "windows" {
			candidates = append(candidates, `C:\code\wolfepack`)
		}
	}

	seen := map[string]bool{}
	for _, c := range candidates {
		abs, err := filepath.Abs(c)
		if err != nil || seen[abs] {
			continue
		}
		seen[abs] = true
		if isWolfePackRoot(abs) {
			return abs
		}
	}
	return ""
}

func isWolfePackRoot(dir string) bool {
	if _, err := os.Stat(filepath.Join(dir, "CLAUDE.md")); err != nil {
		return false
	}
	if _, err := os.Stat(filepath.Join(dir, "packages", "wolfeden", "server.py")); err != nil {
		return false
	}
	return true
}

// resolveMainRepoRoot returns the main WolfePack checkout when repoRoot is a git
// worktree, so shared state (Pup runs) lands where WolfeDen — running from the
// main repo — can see it. A regular checkout, or anything unrecognised, is
// returned unchanged.
func resolveMainRepoRoot(repoRoot string) string {
	dotGit := filepath.Join(repoRoot, ".git")
	info, err := os.Stat(dotGit)
	if err != nil || info.IsDir() {
		// Regular checkout (a .git directory), or not a git repo at all.
		return repoRoot
	}

	// A worktree's .git is a file: "gitdir: <main>/.git/worktrees/<name>".
	b, err := os.ReadFile(dotGit)
	if err != nil {
		return repoRoot
	}
	rawGD := ""
	for _, line := range strings.Split(string(b), "\n") {
		line = strings.TrimSpace(line)
		if len(line) >= len("gitdir:") && strings.EqualFold(line[:len("gitdir:")], "gitdir:") {
			rawGD = strings.TrimSpace(line[len("gitdir:"):])
			break
		}
	}
	if rawGD == "" {
		return repoRoot
	}
	if !filepath.IsAbs(rawGD) {
		rawGD = filepath.Join(repoRoot, rawGD)
	}
	gd := filepath.Clean(rawGD)

	// <main>/.git/worktrees/<name> -> <main>
	if strings.EqualFold(filepath.Base(filepath.Dir(gd)), "worktrees") {
		mainGitDir := filepath.Dir(filepath.Dir(gd))
		mainRoot := filepath.Dir(mainGitDir)
		if isWolfePackRoot(mainRoot) {
			return mainRoot
		}
	}
	return repoRoot
}

// FindCCRBinary locates Claude Code Router across Windows, macOS, and Linux.
func FindCCRBinary() string {
	if runtime.GOOS == "windows" {
		if appData := os.Getenv("APPDATA"); appData != "" {
			cand := filepath.Join(appData, "claude-code-router", "bin", "ccr-claude-code-wrapper-claude-code.cmd")
			if _, err := os.Stat(cand); err == nil {
				return cand
			}
			npmCmd := filepath.Join(appData, "npm", "ccr.cmd")
			if _, err := os.Stat(npmCmd); err == nil {
				return npmCmd
			}
		}
	}
	for _, name := range []string{"ccr-claude-code-wrapper-claude-code", "ccr"} {
		if p := LookPathSimple(name); p != "" {
			return p
		}
	}
	return ""
}

// FindClaudeBinary locates the native Claude Code CLI across Windows, macOS,
// and Linux: PATH first, then the ~/.local/bin location the native installer
// uses. Returns "" when no claude binary exists.
func FindClaudeBinary() string {
	if p := LookPathSimple("claude"); p != "" {
		return p
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return ""
	}
	var candidates []string
	if runtime.GOOS == "windows" {
		candidates = append(candidates, filepath.Join(home, ".local", "bin", "claude.exe"))
	}
	candidates = append(candidates, filepath.Join(home, ".local", "bin", "claude"))
	for _, cand := range candidates {
		if info, err := os.Stat(cand); err == nil && !info.IsDir() {
			return cand
		}
	}
	return ""
}

// LookPathSimple is a thin wrapper around PATH resolution used across packages.
func LookPathSimple(bin string) string {
	pathEnv := os.Getenv("PATH")
	if pathEnv == "" {
		return ""
	}
	exts := []string{""}
	if runtime.GOOS == "windows" {
		exts = []string{".exe", ".cmd", ".bat", ""}
	}
	for _, dir := range filepath.SplitList(pathEnv) {
		if dir == "" {
			continue
		}
		for _, ext := range exts {
			cand := filepath.Join(dir, bin+ext)
			if info, err := os.Stat(cand); err == nil && !info.IsDir() {
				return cand
			}
		}
	}
	return ""
}

// LoadWolfedenRaw reads ~/.claude/wolfeden.json preserving unknown fields.
func LoadWolfedenRaw(path string) (map[string]interface{}, error) {
	raw := map[string]interface{}{}
	b, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return raw, nil
		}
		return raw, err
	}
	if err := json.Unmarshal(b, &raw); err != nil {
		return map[string]interface{}{}, err
	}
	return raw, nil
}

// SaveWolfedenRaw writes ~/.claude/wolfeden.json cleanly (UTF-8, LF, 2-space indent).
func SaveWolfedenRaw(path string, data map[string]interface{}) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	out, err := json.MarshalIndent(data, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(out, '\n'), 0o644)
}

// LowSpendConfig captures global and pack/platform-scoped Low-Spend settings from wolfeden.json.
type LowSpendConfig struct {
	LowSpend           bool
	Maintenance        bool
	Scope              string   // "", "none", "global", "standby_exhausted", "platform:<name>"
	ExhaustedPlatforms []string // e.g. ["claude"]
	ActivePlatform     string   // e.g. "antigravity"
}

// ReadLowSpendConfig reads low_spend_mode, low_spend_scope,
// low_spend_active_platform, low_spend_exhausted_platforms and
// maintenance_mode from wolfeden.json. Scope, platform and exhausted-platform
// values are trimmed and lowercased; exhausted platforms are deduplicated.
// Maintenance Mode only counts while the global Low-Spend scope is active
// (scope "" or "global"), so a standby-only or platform-scoped exhaustion
// never pauses task runs.
func ReadLowSpendConfig(path string) LowSpendConfig {
	cfg := LowSpendConfig{}
	raw, err := LoadWolfedenRaw(path)
	if err != nil {
		return cfg
	}
	if v, ok := raw["low_spend_mode"].(bool); ok {
		cfg.LowSpend = v
	}
	if v, ok := raw["low_spend_scope"].(string); ok {
		cfg.Scope = strings.ToLower(strings.TrimSpace(v))
	}
	if v, ok := raw["low_spend_active_platform"].(string); ok {
		cfg.ActivePlatform = strings.ToLower(strings.TrimSpace(v))
	}
	if list, ok := raw["low_spend_exhausted_platforms"].([]interface{}); ok {
		seen := map[string]bool{}
		for _, item := range list {
			if s, ok := item.(string); ok {
				s = strings.ToLower(strings.TrimSpace(s))
				if s != "" && !seen[s] {
					seen[s] = true
					cfg.ExhaustedPlatforms = append(cfg.ExhaustedPlatforms, s)
				}
			}
		}
	}
	if v, ok := raw["maintenance_mode"].(bool); ok && v && cfg.LowSpend && (cfg.Scope == "" || cfg.Scope == "global") {
		cfg.Maintenance = true
	}
	return cfg
}

// ReadLowSpendFlags reads low_spend_mode and maintenance_mode from
// wolfeden.json, keeping the legacy two-flag view: Low-Spend only counts
// while the scope is global (absent or "global"), so a standby-only or
// platform-scoped exhaustion reports no global Low-Spend to older callers
// (e.g. howl doctor).
func ReadLowSpendFlags(path string) (lowSpend bool, maintenance bool) {
	c := ReadLowSpendConfig(path)
	return c.LowSpend && (c.Scope == "" || c.Scope == "global"), c.Maintenance
}

// DetectDefaultProjectsDir returns wolfeden.json default_cwd, repo parent, or ~/code fallback.
func DetectDefaultProjectsDir(paths Paths) string {
	raw, _ := LoadWolfedenRaw(paths.WolfedenCfg)
	if s, ok := raw["default_cwd"].(string); ok && strings.TrimSpace(s) != "" {
		return strings.TrimSpace(s)
	}
	if paths.RepoRoot != "" {
		parent := filepath.Dir(paths.RepoRoot)
		if parent != "" && parent != paths.RepoRoot {
			return parent
		}
	}
	for _, sub := range []string{"projects", "code", "dev", "src", "workspace", "repos"} {
		cand := filepath.Join(paths.HomeDir, sub)
		if info, err := os.Stat(cand); err == nil && info.IsDir() {
			return cand
		}
	}
	return paths.HomeDir
}
