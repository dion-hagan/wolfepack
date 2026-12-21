package doctor

import (
	"bytes"
	"context"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/hardware"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

// ToolCheck captures a CLI binary availability check.
type ToolCheck struct {
	Name       string `json:"name"`
	Label      string `json:"label"`
	OK         bool   `json:"ok"`
	Required   bool   `json:"required"`
	Detail     string `json:"detail"`
	Path       string `json:"path,omitempty"`
	InstallCmd string `json:"install_cmd,omitempty"`
	SetupCmd   string `json:"setup_cmd,omitempty"`
	VerifyCmd  string `json:"verify_cmd,omitempty"`
}

// ServiceCheck captures a live HTTP port health probe.
type ServiceCheck struct {
	Name   string `json:"name"`
	URL    string `json:"url"`
	Up     bool   `json:"up"`
	Detail string `json:"detail"`
}

// Report aggregates diagnostics across tools, services, hardware, and configs.
type Report struct {
	OS                        string         `json:"os"`
	Arch                      string         `json:"arch"`
	RepoRoot                  string         `json:"repo_root"`
	ClaudeHome                string         `json:"claude_home"`
	DefaultCwd                string         `json:"default_cwd"`
	Hardware                  hardware.Specs `json:"hardware"`
	PackageManagers           []string       `json:"package_managers,omitempty"`
	Tools                     []ToolCheck    `json:"tools"`
	Services                  []ServiceCheck `json:"services"`
	CCRFounds                 bool           `json:"ccr_found"`
	SkillInstalled            bool           `json:"skill_installed"`
	ConfigInstalled           bool           `json:"config_installed"`
	WolfedenCfgExists         bool           `json:"wolfeden_config_exists"`
	ProfilesCfgExists         bool           `json:"profiles_config_exists"`
	AntigravityDetected       bool           `json:"antigravity_detected"`
	LowSpendMode              bool           `json:"low_spend_mode"`
	MaintenanceMode           bool           `json:"maintenance_mode"`
	AutoUpdate                bool           `json:"auto_update"`
	NgrokEnabled              bool           `json:"ngrok_enabled"`
	HowlInstalled             bool           `json:"howl_installed"`
	BeadsInstalled            bool           `json:"beads_installed"`
	BeadsInitialized          bool           `json:"beads_initialized"`
	ProjectFenceHookInstalled bool           `json:"project_fence_hook_installed"`
	DenLeadCfgExists          bool           `json:"den_lead_config_exists"`
	MissingRequiredCount      int            `json:"missing_required_count"`
}

// Run inspects tools, ports, hardware, and WolfePack files.
func Run(paths config.Paths) Report {
	rep := Report{
		OS:         runtime.GOOS,
		Arch:       runtime.GOARCH,
		RepoRoot:   paths.RepoRoot,
		ClaudeHome: paths.ClaudeHome,
		DefaultCwd: config.DetectDefaultProjectsDir(paths),
		Hardware:   hardware.Detect(),
		CCRFounds:  paths.CCRCmd != "",
	}

	if _, err := os.Stat(filepath.Join(paths.ClaudeHome, "skills", "delegate-worker", "SKILL.md")); err == nil {
		rep.SkillInstalled = true
	}
	if _, err := os.Stat(filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml")); err == nil {
		rep.ConfigInstalled = true
	}
	if _, err := os.Stat(paths.WolfedenCfg); err == nil {
		rep.WolfedenCfgExists = true
	}
	if _, err := os.Stat(paths.ProfilesCfg); err == nil {
		rep.ProfilesCfgExists = true
	}
	if fileExists(filepath.Join(paths.ClaudeHome, "scripts", "project-fence-hook.py")) {
		rep.ProjectFenceHookInstalled = true
	}
	// Beads: .beads/ in the default projects dir or the repo root.
	for _, base := range []string{rep.DefaultCwd, paths.RepoRoot} {
		if base == "" {
			continue
		}
		if st, err := os.Stat(filepath.Join(base, ".beads")); err == nil && st.IsDir() {
			rep.BeadsInitialized = true
			break
		}
	}
	// Den Lead config: ~/.wolfepack/den-lead.json — or, when ClaudeHome is
	// isolated outside HomeDir, next to that Claude home first.
	denLeadCandidates := []string{}
	if paths.ClaudeHome != "" && pathOutsideHome(paths.HomeDir, paths.ClaudeHome) {
		denLeadCandidates = append(denLeadCandidates, filepath.Join(filepath.Dir(paths.ClaudeHome), ".wolfepack", "den-lead.json"))
	}
	denLeadCandidates = append(denLeadCandidates, filepath.Join(paths.HomeDir, ".wolfepack", "den-lead.json"))
	for _, cand := range denLeadCandidates {
		if _, err := os.Stat(cand); err == nil {
			rep.DenLeadCfgExists = true
			break
		}
	}
	rep.LowSpendMode, rep.MaintenanceMode = config.ReadLowSpendFlags(paths.WolfedenCfg)
	if raw, err := config.LoadWolfedenRaw(paths.WolfedenCfg); err == nil {
		rep.AutoUpdate, _ = raw["auto_update"].(bool)
		rep.NgrokEnabled, _ = raw["ngrok_enabled"].(bool)
	}

	// Check Antigravity IDE transcripts directory.
	agDir := filepath.Join(paths.HomeDir, ".gemini", "antigravity", "conversations")
	if entries, err := os.ReadDir(agDir); err == nil && len(entries) > 0 {
		rep.AntigravityDetected = true
	}

	pyCmd := "python3"
	if runtime.GOOS == "windows" {
		pyCmd = "python"
	}
	toolSpecs := []struct {
		name     string
		label    string
		bin      string
		args     []string
		required bool
	}{
		{"git", "Git", "git", []string{"--version"}, true},
		{"gh", "GitHub CLI (gh)", "gh", []string{"--version"}, true},
		{"python", "Python 3", pyCmd, []string{"--version"}, true},
		{"claude", "Claude Code CLI", "claude", []string{"--version"}, true},
		{"node", "Node.js (CCR)", "node", []string{"--version"}, false},
		{"ngrok", "ngrok (Remote Mobile)", "ngrok", []string{"version"}, false},
		{"go", "Go Toolchain", "go", []string{"version"}, false},
		{"bd", "Beads CLI (bd)", "bd", []string{"--version"}, false},
	}

	for _, spec := range toolSpecs {
		tc := ToolCheck{
			Name:     spec.name,
			Label:    spec.label,
			Required: spec.required,
		}
		bin := config.LookPathSimple(spec.bin)
		if bin == "" && spec.name == "python" {
			for _, alt := range []string{"python", "python3", "py"} {
				if p := config.LookPathSimple(alt); p != "" {
					bin = p
					break
				}
			}
		}
		if bin == "" {
			tc.Detail = "not installed"
			if tc.Required {
				rep.MissingRequiredCount++
			}
		} else {
			tc.Path = bin
			ok, out := runQuick(bin, spec.args...)
			tc.OK = ok
			if out == "" && ok {
				out = "installed"
			} else if out == "" {
				out = "check failed"
			}
			if len(out) > 48 {
				out = out[:48]
			}
			tc.Detail = out
			if !tc.OK && tc.Required {
				rep.MissingRequiredCount++
			}
		}
		rep.Tools = append(rep.Tools, tc)
	}

	// Beads (bd) is optional and never counts toward MissingRequiredCount.
	for _, tc := range rep.Tools {
		if tc.Name == "bd" && tc.OK {
			rep.BeadsInstalled = true
		}
	}

	// Optional: the howl CLI itself — PATH, the install bin dir, or a repo build.
	howlCheck := ToolCheck{Name: "howl", Label: "howl CLI"}
	howlPath := config.LookPathSimple("howl")
	if howlPath == "" && fileExists(paths.HowlInstallBin) {
		howlPath = paths.HowlInstallBin
	}
	if howlPath == "" && paths.RepoRoot != "" {
		repoBin := filepath.Join(paths.RepoRoot, "packages", "howl", "bin", "howl")
		if runtime.GOOS == "windows" {
			repoBin += ".exe"
		}
		if fileExists(repoBin) {
			howlPath = repoBin
		}
	}
	if howlPath == "" {
		howlCheck.Detail = "not installed"
	} else {
		howlCheck.Path = howlPath
		ok, out := runQuick(howlPath, "--version")
		howlCheck.OK = ok
		if out == "" {
			if ok {
				out = "installed"
			} else {
				out = "check failed"
			}
		}
		if len(out) > 48 {
			out = out[:48]
		}
		howlCheck.Detail = out
	}
	rep.Tools = append(rep.Tools, howlCheck)
	rep.HowlInstalled = howlCheck.OK

	// Probe gh auth status.
	ghAuth := ToolCheck{Name: "gh_auth", Label: "GitHub Auth", Required: true}
	if config.LookPathSimple("gh") != "" {
		ok, _ := runQuick("gh", "auth", "status")
		ghAuth.OK = ok
		if ok {
			ghAuth.Detail = "logged in"
		} else {
			ghAuth.Detail = "run: gh auth login"
			rep.MissingRequiredCount++
		}
	} else {
		ghAuth.Detail = "install gh first"
		rep.MissingRequiredCount++
	}
	rep.Tools = append(rep.Tools, ghAuth)

	// Optional: Claude Code Router (ccr) — needed for OpenRouter/vLLM Pups.
	ccrDetail := "not detected (needed for OpenRouter/vLLM Pups)"
	if rep.CCRFounds {
		ccrDetail = "detected"
	}
	rep.Tools = append(rep.Tools, ToolCheck{
		Name:     "ccr",
		Label:    "Claude Code Router",
		OK:       rep.CCRFounds,
		Required: false,
		Detail:   ccrDetail,
		Path:     paths.CCRCmd,
	})

	// Probe local HTTP services.
	svcSpecs := []struct {
		name        string
		url         string
		fallbackURL string
	}{
		{"WolfeDen UI", "http://127.0.0.1:4100/api/health", "http://127.0.0.1:4100/api/config"},
		{"CCR Router", "http://127.0.0.1:3456/", ""},
		{"vLLM Server", "http://127.0.0.1:8100/v1/models", ""},
		{"Basalt Server", config.BasaltModelsURL(), ""},
	}
	for _, s := range svcSpecs {
		up, code := probeHTTPWithFallback(s.url, s.fallbackURL)
		det := "offline"
		if up {
			det = fmt.Sprintf("listening (HTTP %d)", code)
		}
		rep.Services = append(rep.Services, ServiceCheck{
			Name:   s.name,
			URL:    s.url,
			Up:     up,
			Detail: det,
		})
	}

	EnrichToolPlans(&rep, installer.DefaultHostEnv())

	return rep
}

// EnrichToolPlans populates rep.PackageManagers and each ToolCheck's
// install_cmd, setup_cmd, and verify_cmd metadata using env.
func EnrichToolPlans(rep *Report, env installer.HostEnv) {
	if rep == nil {
		return
	}
	rep.PackageManagers = installer.DetectPackageManagers(env)
	for i := range rep.Tools {
		plan := installer.ResolveToolPlan(env, rep.Tools[i].Name)
		rep.Tools[i].InstallCmd = plan.InstallCmd
		rep.Tools[i].SetupCmd = plan.SetupCmd
		rep.Tools[i].VerifyCmd = plan.VerifyCmd
	}
}

// Render formats a cozy Lipgloss diagnostic view for humans.
func Render(t *theme.Theme, rep Report) string {
	var b strings.Builder
	b.WriteString(t.MiniHeader("howl doctor", "WolfePack hearth & system diagnostics"))
	b.WriteString("\n\n")

	sysLines := []string{
		fmt.Sprintf("  OS / Arch   : %s (%s, %d CPU cores)", rep.OS, rep.Arch, rep.Hardware.CPUCores),
		fmt.Sprintf("  GPU / SoC   : %s", rep.Hardware.GPUName),
		fmt.Sprintf("  Repo Root   : %s", valueOrFallback(rep.RepoRoot, "(not found — pass --repo)")),
		fmt.Sprintf("  Projects Dir: %s", rep.DefaultCwd),
		"---",
	}
	for _, tc := range rep.Tools {
		kind := "optional"
		if tc.OK {
			kind = "ok"
		} else if tc.Required {
			kind = "missing"
		} else if tc.Name == "ccr" {
			kind = "warn"
		}
		sysLines = append(sysLines, fmt.Sprintf("  %s %-22s %s", t.Badge(kind, ""), tc.Label, t.Muted.Render(tc.Detail)))
	}

	skillKind, skillTxt := "pending", "run: howl install"
	if rep.SkillInstalled {
		skillKind, skillTxt = "ok", "installed in ~/.claude/skills"
	}
	sysLines = append(sysLines, fmt.Sprintf("  %s %-22s %s", t.Badge(skillKind, ""), "delegate-worker skill", t.Muted.Render(skillTxt)))

	beadsKind, beadsTxt := "optional", "bd not found (WolfeDen Tasks disabled)"
	switch {
	case rep.BeadsInstalled && rep.BeadsInitialized:
		beadsKind, beadsTxt = "ok", "bd ready & .beads initialized"
	case rep.BeadsInstalled:
		beadsKind, beadsTxt = "pending", "bd installed; run 'bd init' in your project repo"
	}
	sysLines = append(sysLines, fmt.Sprintf("  %s %-22s %s", t.Badge(beadsKind, ""), "Beads (.beads/)", t.Muted.Render(beadsTxt)))

	fenceKind, fenceTxt := "pending", "run: howl setup"
	if rep.ProjectFenceHookInstalled {
		fenceKind, fenceTxt = "ok", "installed in ~/.claude/scripts"
	}
	sysLines = append(sysLines, fmt.Sprintf("  %s %-22s %s", t.Badge(fenceKind, ""), "Project Fence Hook", t.Muted.Render(fenceTxt)))

	agKind, agTxt := "optional", "none found (~/.gemini/antigravity)"
	if rep.AntigravityDetected {
		agKind, agTxt = "ok", "transcripts detected"
	}
	sysLines = append(sysLines, fmt.Sprintf("  %s %-22s %s", t.Badge(agKind, ""), "Antigravity (Neon)", t.Muted.Render(agTxt)))

	b.WriteString(t.Box("PACK WORKSTATION & TOOLS", sysLines, theme.ColorCyan))
	b.WriteString("\n\n")

	var svcLines []string
	for _, s := range rep.Services {
		kind := "warn"
		if s.Up {
			kind = "ok"
		}
		svcLines = append(svcLines, fmt.Sprintf("  %s %-18s %s", t.Badge(kind, ""), s.Name, t.Muted.Render(s.Detail)))
	}
	modeStr := "normal"
	if rep.MaintenanceMode {
		modeStr = "MAINTENANCE MODE (incident-watch only)"
	} else if rep.LowSpendMode {
		modeStr = "LOW-SPEND MODE (Alpha-gated)"
	}
	svcLines = append(svcLines, "---")
	svcLines = append(svcLines, fmt.Sprintf("  Spend Guard : %s", t.Bold.Render(modeStr)))
	svcLines = append(svcLines, fmt.Sprintf("  Auto-Update : %v   Remote ngrok : %v", rep.AutoUpdate, rep.NgrokEnabled))

	b.WriteString(t.Box("LIVE SERVICES & GUARDRAILS", svcLines, theme.ColorAmber))
	b.WriteString("\n")
	return b.String()
}

func runQuick(bin string, args ...string) (bool, string) {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, bin, args...)
	procutil.HideWindow(cmd) // CLI probes must not flash console windows
	var out bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &out
	err := cmd.Run()
	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	first := ""
	for _, ln := range lines {
		ln = strings.TrimSpace(ln)
		if ln != "" {
			first = ln
			break
		}
	}
	return err == nil, first
}

const httpProbeTimeout = 1500 * time.Millisecond

func probeHTTP(url string) (bool, int) {
	client := &http.Client{Timeout: httpProbeTimeout}
	resp, err := client.Get(url)
	if err != nil {
		return false, 0
	}
	_ = resp.Body.Close()
	return resp.StatusCode < 500, resp.StatusCode
}

func probeHTTPWithFallback(url, fallbackURL string) (bool, int) {
	up, code := probeHTTP(url)
	if code == http.StatusNotFound && fallbackURL != "" {
		return probeHTTP(fallbackURL)
	}
	return up, code
}

func valueOrFallback(v, fb string) string {
	if strings.TrimSpace(v) == "" {
		return fb
	}
	return v
}

// fileExists reports whether path names an existing regular file.
func fileExists(path string) bool {
	if path == "" {
		return false
	}
	st, err := os.Stat(path)
	return err == nil && !st.IsDir()
}

// pathOutsideHome reports whether child sits outside parent (as a path, not a
// string prefix), so an isolated Claude home can be told from the real one.
func pathOutsideHome(parent, child string) bool {
	if parent == "" || child == "" {
		return false
	}
	rel, err := filepath.Rel(parent, child)
	if err != nil {
		return false
	}
	return rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator))
}
