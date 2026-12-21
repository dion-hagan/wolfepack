package installer

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)

// CmdSpec represents one direct executable invocation (no shell interpolation).
type CmdSpec struct {
	Bin  string   `json:"bin"`
	Args []string `json:"args,omitempty"`
}

// String formats Bin and Args cleanly, quoting arguments containing whitespace.
func (c CmdSpec) String() string {
	parts := make([]string, 0, 1+len(c.Args))
	if c.Bin != "" {
		parts = append(parts, formatCmdArg(c.Bin))
	}
	for _, a := range c.Args {
		parts = append(parts, formatCmdArg(a))
	}
	return strings.Join(parts, " ")
}

func formatCmdArg(s string) string {
	if s == "" {
		return `""`
	}
	if strings.ContainsAny(s, " \t\n\r") {
		escaped := strings.ReplaceAll(s, `"`, `\"`)
		return `"` + escaped + `"`
	}
	return s
}

// ToolCommandPlan describes how to install, configure/sign-in, and verify a tool on a host OS.
type ToolCommandPlan struct {
	Tool       string    `json:"tool"`
	Label      string    `json:"label"`
	Required   bool      `json:"required"`
	Manager    string    `json:"manager,omitempty"`     // winget, scoop, choco, brew, apt, dnf, pacman, npm, go, ""
	InstallCmd string    `json:"install_cmd,omitempty"` // human/agent display command
	SetupCmd   string    `json:"setup_cmd,omitempty"`   // auth/init command (e.g., "gh auth login", "claude auth login", "bd init")
	VerifyCmd  string    `json:"verify_cmd,omitempty"`  // verification command (e.g., "gh --version", "gh auth status")
	Steps      []CmdSpec `json:"-"`                     // concrete argv steps to execute install
	Prereq     string    `json:"prereq,omitempty"`      // e.g., "node" for ccr/claude-via-npm, "go" for bd-via-go, "gh" for gh_auth
	Notes      string    `json:"notes,omitempty"`       // fallback hint when no manager is available
}

// CanExecute reports whether this plan has concrete executable install steps and a resolved manager.
func (p ToolCommandPlan) CanExecute() bool {
	return len(p.Steps) > 0 && p.Manager != ""
}

// HostEnv abstracts host OS, PATH lookup, command execution, and PATH refresh for hermetic tests.
type HostEnv struct {
	GOOS        string
	LookPath    func(bin string) string
	RunCmd      func(ctx context.Context, spec CmdSpec) (string, error)
	RefreshPath func() (string, error)
}

// DefaultHostEnv returns a HostEnv wired to the real OS, PATH lookup, subprocess runner, and PATH refresh.
func DefaultHostEnv() HostEnv {
	return HostEnv{
		GOOS:        runtime.GOOS,
		LookPath:    lookPathSimple,
		RunCmd:      defaultRunCmd,
		RefreshPath: RefreshProcessPath,
	}
}

func normalizeEnv(env HostEnv) HostEnv {
	if env.GOOS == "" {
		env.GOOS = runtime.GOOS
	}
	if env.LookPath == nil {
		env.LookPath = lookPathSimple
	}
	if env.RunCmd == nil {
		env.RunCmd = defaultRunCmd
	}
	return env
}

func defaultRunCmd(ctx context.Context, spec CmdSpec) (string, error) {
	cmd := exec.CommandContext(ctx, spec.Bin, spec.Args...)
	procutil.HideWindow(cmd)
	out, err := cmd.CombinedOutput()
	return strings.TrimSpace(string(out)), err
}

func lookPathSimple(bin string) string {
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

// DetectPackageManagers returns available package managers in strict priority order for env.GOOS.
func DetectPackageManagers(env HostEnv) []string {
	env = normalizeEnv(env)
	var out []string
	addIf := func(name string, bins ...string) {
		for _, b := range bins {
			if env.LookPath(b) != "" {
				out = append(out, name)
				return
			}
		}
	}

	switch env.GOOS {
	case "windows":
		addIf("winget", "winget")
		addIf("scoop", "scoop")
		addIf("choco", "choco")
		addIf("npm", "npm")
		addIf("go", "go")
	case "darwin":
		addIf("brew", "brew")
		addIf("npm", "npm")
		addIf("go", "go")
	default: // linux and other unix platforms
		addIf("apt", "apt-get", "apt")
		addIf("dnf", "dnf")
		addIf("pacman", "pacman")
		addIf("npm", "npm")
		addIf("go", "go")
	}
	return out
}

// HasPackageManager reports whether name appears in managers.
func HasPackageManager(managers []string, name string) bool {
	for _, m := range managers {
		if m == name {
			return true
		}
	}
	return false
}

// AllToolNames lists every tool key supported by ResolveToolPlan in canonical order.
var AllToolNames = []string{
	"git",
	"gh",
	"gh_auth",
	"python",
	"node",
	"claude",
	"bd",
	"ngrok",
	"ccr",
	"go",
	"howl",
}

func wingetSpec(id string) CmdSpec {
	return CmdSpec{
		Bin: "winget",
		Args: []string{
			"install", "--id", id, "-e",
			"--accept-package-agreements", "--accept-source-agreements",
		},
	}
}

func scoopSpec(pkg string) CmdSpec {
	return CmdSpec{Bin: "scoop", Args: []string{"install", pkg}}
}

func chocoSpec(pkg string) CmdSpec {
	return CmdSpec{Bin: "choco", Args: []string{"install", pkg, "-y"}}
}

func brewSpec(pkg string) CmdSpec {
	return CmdSpec{Bin: "brew", Args: []string{"install", pkg}}
}

func aptSpec(pkgs ...string) CmdSpec {
	args := append([]string{"apt-get", "install", "-y"}, pkgs...)
	return CmdSpec{Bin: "sudo", Args: args}
}

func dnfSpec(pkgs ...string) CmdSpec {
	args := append([]string{"dnf", "install", "-y"}, pkgs...)
	return CmdSpec{Bin: "sudo", Args: args}
}

func pacmanSpec(pkgs ...string) CmdSpec {
	args := append([]string{"pacman", "-S", "--noconfirm"}, pkgs...)
	return CmdSpec{Bin: "sudo", Args: args}
}

func npmGlobalSpec(pkg string) CmdSpec {
	return CmdSpec{Bin: "npm", Args: []string{"install", "-g", pkg}}
}

func firstNativeManager(goos string, managers []string) string {
	var order []string
	switch goos {
	case "windows":
		order = []string{"winget", "scoop", "choco"}
	case "darwin":
		order = []string{"brew"}
	default:
		order = []string{"apt", "dnf", "pacman"}
	}
	for _, m := range order {
		if HasPackageManager(managers, m) {
			return m
		}
	}
	return ""
}

func fallbackManagerLabel(goos string) string {
	switch goos {
	case "windows":
		return "winget, scoop, or choco"
	case "darwin":
		return "brew"
	default:
		return "apt, dnf, or pacman"
	}
}

func canonicalNativeCmd(goos string, byMgr map[string]CmdSpec) CmdSpec {
	switch goos {
	case "windows":
		return byMgr["winget"]
	case "darwin":
		return byMgr["brew"]
	default:
		return byMgr["apt"]
	}
}

func resolveNativeTool(env HostEnv, managers []string, tool, label string, required bool, verifyCmd, setupCmd string, byMgr map[string]CmdSpec, allowNPMFallback string) ToolCommandPlan {
	plan := ToolCommandPlan{
		Tool:      tool,
		Label:     label,
		Required:  required,
		SetupCmd:  setupCmd,
		VerifyCmd: verifyCmd,
	}
	if mgr := firstNativeManager(env.GOOS, managers); mgr != "" {
		if spec, ok := byMgr[mgr]; ok {
			plan.Manager = mgr
			plan.Steps = []CmdSpec{spec}
			plan.InstallCmd = spec.String()
			return plan
		}
	}
	if allowNPMFallback != "" && HasPackageManager(managers, "npm") {
		spec := npmGlobalSpec(allowNPMFallback)
		plan.Manager = "npm"
		plan.Prereq = "node"
		plan.Steps = []CmdSpec{spec}
		plan.InstallCmd = spec.String()
		return plan
	}
	fb := canonicalNativeCmd(env.GOOS, byMgr)
	if fb.Bin != "" {
		plan.InstallCmd = fb.String()
		plan.Notes = fmt.Sprintf("No supported package manager detected (%s). Install manually: %s", fallbackManagerLabel(env.GOOS), plan.InstallCmd)
	}
	return plan
}

// ResolveToolPlan computes the install, setup, and verify plan for one tool on env.
func ResolveToolPlan(env HostEnv, tool string) ToolCommandPlan {
	env = normalizeEnv(env)
	managers := DetectPackageManagers(env)

	switch tool {
	case "git":
		return resolveNativeTool(env, managers, "git", "Git", true, "git --version", "", map[string]CmdSpec{
			"winget": wingetSpec("Git.Git"),
			"scoop":  scoopSpec("git"),
			"choco":  chocoSpec("git"),
			"brew":   brewSpec("git"),
			"apt":    aptSpec("git"),
			"dnf":    dnfSpec("git"),
			"pacman": pacmanSpec("git"),
		}, "")

	case "gh":
		return resolveNativeTool(env, managers, "gh", "GitHub CLI (gh)", true, "gh --version", "gh auth login", map[string]CmdSpec{
			"winget": wingetSpec("GitHub.cli"),
			"scoop":  scoopSpec("gh"),
			"choco":  chocoSpec("gh"),
			"brew":   brewSpec("gh"),
			"apt":    aptSpec("gh"),
			"dnf":    dnfSpec("gh"),
			"pacman": pacmanSpec("github-cli"),
		}, "")

	case "gh_auth":
		return ToolCommandPlan{
			Tool:      "gh_auth",
			Label:     "GitHub Auth",
			Required:  true,
			SetupCmd:  "gh auth login",
			VerifyCmd: "gh auth status",
			Prereq:    "gh",
		}

	case "python":
		verifyCmd := "python3 --version"
		if env.GOOS == "windows" {
			verifyCmd = "python --version"
		}
		return resolveNativeTool(env, managers, "python", "Python 3", true, verifyCmd, "", map[string]CmdSpec{
			"winget": wingetSpec("Python.Python.3.12"),
			"scoop":  scoopSpec("python"),
			"choco":  chocoSpec("python"),
			"brew":   brewSpec("python"),
			"apt":    aptSpec("python3", "python3-pip"),
			"dnf":    dnfSpec("python3", "python3-pip"),
			"pacman": pacmanSpec("python", "python-pip"),
		}, "")

	case "node":
		return resolveNativeTool(env, managers, "node", "Node.js (CCR)", false, "node --version", "", map[string]CmdSpec{
			"winget": wingetSpec("OpenJS.NodeJS.LTS"),
			"scoop":  scoopSpec("nodejs-lts"),
			"choco":  chocoSpec("nodejs-lts"),
			"brew":   brewSpec("node"),
			"apt":    aptSpec("nodejs", "npm"),
			"dnf":    dnfSpec("nodejs", "npm"),
			"pacman": pacmanSpec("nodejs", "npm"),
		}, "")

	case "claude":
		plan := ToolCommandPlan{
			Tool:      "claude",
			Label:     "Claude Code CLI",
			Required:  true,
			SetupCmd:  "claude auth login",
			VerifyCmd: "claude --version",
		}
		switch {
		case HasPackageManager(managers, "npm"):
			spec := npmGlobalSpec("@anthropic-ai/claude-code")
			plan.Manager = "npm"
			plan.Prereq = "node"
			plan.Steps = []CmdSpec{spec}
			plan.InstallCmd = spec.String()
		case env.GOOS == "windows" && HasPackageManager(managers, "winget"):
			spec := wingetSpec("Anthropic.ClaudeCode")
			plan.Manager = "winget"
			plan.Steps = []CmdSpec{spec}
			plan.InstallCmd = spec.String()
		case env.GOOS == "darwin" && HasPackageManager(managers, "brew"):
			spec := CmdSpec{Bin: "brew", Args: []string{"install", "--cask", "claude-code"}}
			plan.Manager = "brew"
			plan.Steps = []CmdSpec{spec}
			plan.InstallCmd = spec.String()
		default:
			plan.Prereq = "node"
			plan.InstallCmd = "npm install -g @anthropic-ai/claude-code"
			plan.Notes = "Install Node.js (npm) first, then run: npm install -g @anthropic-ai/claude-code"
		}
		return plan

	case "bd":
		plan := ToolCommandPlan{
			Tool:      "bd",
			Label:     "Beads CLI (bd)",
			Required:  false,
			SetupCmd:  "bd init",
			VerifyCmd: "bd --version",
		}
		switch {
		case HasPackageManager(managers, "brew"):
			spec := brewSpec("beads")
			plan.Manager = "brew"
			plan.Steps = []CmdSpec{spec}
			plan.InstallCmd = spec.String()
		case HasPackageManager(managers, "go"):
			spec := CmdSpec{Bin: "go", Args: []string{"install", "github.com/gastownhall/beads/cmd/bd@latest"}}
			plan.Manager = "go"
			plan.Prereq = "go"
			plan.Steps = []CmdSpec{spec}
			plan.InstallCmd = spec.String()
		default:
			plan.Prereq = "go"
			plan.InstallCmd = "go install github.com/gastownhall/beads/cmd/bd@latest"
			plan.Notes = "Install Go (or Homebrew on macOS) first, then run: go install github.com/gastownhall/beads/cmd/bd@latest"
		}
		return plan

	case "ngrok":
		return resolveNativeTool(env, managers, "ngrok", "ngrok (Remote Mobile)", false, "ngrok version", "ngrok config add-authtoken <TOKEN>", map[string]CmdSpec{
			"winget": wingetSpec("Ngrok.Ngrok"),
			"scoop":  scoopSpec("ngrok"),
			"choco":  chocoSpec("ngrok"),
			"brew":   brewSpec("ngrok/ngrok/ngrok"),
			"apt":    aptSpec("ngrok"),
			"dnf":    dnfSpec("ngrok"),
			"pacman": pacmanSpec("ngrok"),
		}, "ngrok")

	case "ccr":
		plan := ToolCommandPlan{
			Tool:      "ccr",
			Label:     "Claude Code Router (ccr)",
			Required:  false,
			SetupCmd:  "ccr ui",
			VerifyCmd: "ccr -v",
			Prereq:    "node",
		}
		if HasPackageManager(managers, "npm") {
			spec := npmGlobalSpec("@musistudio/claude-code-router")
			plan.Manager = "npm"
			plan.Steps = []CmdSpec{spec}
			plan.InstallCmd = spec.String()
		} else {
			plan.InstallCmd = "npm install -g @musistudio/claude-code-router"
			plan.Notes = "Install Node.js (npm) first, then run: npm install -g @musistudio/claude-code-router"
		}
		return plan

	case "go":
		return resolveNativeTool(env, managers, "go", "Go Toolchain", false, "go version", "", map[string]CmdSpec{
			"winget": wingetSpec("GoLang.Go"),
			"scoop":  scoopSpec("go"),
			"choco":  chocoSpec("golang"),
			"brew":   brewSpec("go"),
			"apt":    aptSpec("golang-go"),
			"dnf":    dnfSpec("golang"),
			"pacman": pacmanSpec("go"),
		}, "")

	case "howl":
		installCmd := "go build -o howl ./cmd/howl"
		if env.GOOS == "windows" {
			installCmd = "go build -o howl.exe ./cmd/howl"
		}
		return ToolCommandPlan{
			Tool:       "howl",
			Label:      "howl CLI",
			Required:   false,
			InstallCmd: installCmd,
			SetupCmd:   "howl setup",
			VerifyCmd:  "howl --version",
		}

	default:
		return ToolCommandPlan{
			Tool:  tool,
			Label: tool,
		}
	}
}

// ResolveAllToolPlans returns resolved ToolCommandPlans for every supported tool.
func ResolveAllToolPlans(env HostEnv) map[string]ToolCommandPlan {
	env = normalizeEnv(env)
	plans := make(map[string]ToolCommandPlan, len(AllToolNames))
	for _, name := range AllToolNames {
		plans[name] = ResolveToolPlan(env, name)
	}
	return plans
}

var toolPrereqs = map[string]string{
	"claude":  "node",
	"ccr":     "node",
	"bd":      "go",
	"gh_auth": "gh",
}

var requiredTools = map[string]bool{
	"git":     true,
	"gh":      true,
	"gh_auth": true,
	"python":  true,
	"claude":  true,
}

// SortToolsForInstall returns a deduplicated copy of tools ordered so prerequisites
// run before dependents (node before claude/ccr, go before bd, gh before gh_auth),
// required tools (and their prerequisites) run before optional tools, and ties preserve input order.
func SortToolsForInstall(tools []string) []string {
	if len(tools) == 0 {
		return nil
	}
	seen := make(map[string]int, len(tools))
	unique := make([]string, 0, len(tools))
	for _, t := range tools {
		t = strings.TrimSpace(t)
		if t == "" {
			continue
		}
		if _, exists := seen[t]; exists {
			continue
		}
		seen[t] = len(unique)
		unique = append(unique, t)
	}
	if len(unique) <= 1 {
		return unique
	}

	// Build priority tier: 0 = required (or transitive prereq of a required tool in set), 1 = optional.
	tier := make(map[string]int, len(unique))
	for _, t := range unique {
		if requiredTools[t] {
			tier[t] = 0
		} else {
			tier[t] = 1
		}
	}
	for _, t := range unique {
		if tier[t] != 0 {
			continue
		}
		cur := t
		for {
			pre, ok := toolPrereqs[cur]
			if !ok {
				break
			}
			if _, inSet := seen[pre]; !inSet {
				break
			}
			if tier[pre] == 0 {
				break
			}
			tier[pre] = 0
			cur = pre
		}
	}

	// Build dependency graph limited to tools present in unique.
	indeg := make(map[string]int, len(unique))
	dependents := make(map[string][]string, len(unique))
	for _, t := range unique {
		if pre, ok := toolPrereqs[t]; ok {
			if _, inSet := seen[pre]; inSet && pre != t {
				indeg[t]++
				dependents[pre] = append(dependents[pre], t)
			}
		}
	}

	picked := make(map[string]bool, len(unique))
	result := make([]string, 0, len(unique))
	for len(result) < len(unique) {
		best := ""
		bestTier := 99
		bestIdx := len(unique) + 1
		for _, t := range unique {
			if picked[t] || indeg[t] > 0 {
				continue
			}
			tr := tier[t]
			idx := seen[t]
			if tr < bestTier || (tr == bestTier && idx < bestIdx) {
				best = t
				bestTier = tr
				bestIdx = idx
			}
		}
		if best == "" {
			// Cycle fallback (should not occur with static toolPrereqs).
			for _, t := range unique {
				if !picked[t] {
					best = t
					break
				}
			}
		}
		picked[best] = true
		result = append(result, best)
		for _, dep := range dependents[best] {
			indeg[dep]--
		}
	}
	return result
}

// DepInstallResult records the outcome of installing (or dry-running) one external dependency.
type DepInstallResult struct {
	Tool          string `json:"tool"`
	Label         string `json:"label"`
	Manager       string `json:"manager,omitempty"`
	InstallCmd    string `json:"install_cmd,omitempty"`
	Status        string `json:"status"` // installed, would_install, skipped, failed, unavailable
	Detail        string `json:"detail"`
	PathRefreshed bool   `json:"path_refreshed,omitempty"`
}

// ExecuteInstallPlan executes plan's install steps using env (or reports what would run when dryRun is true).
func ExecuteInstallPlan(ctx context.Context, env HostEnv, plan ToolCommandPlan, dryRun bool) DepInstallResult {
	env = normalizeEnv(env)
	res := DepInstallResult{
		Tool:       plan.Tool,
		Label:      plan.Label,
		Manager:    plan.Manager,
		InstallCmd: plan.InstallCmd,
	}
	if !plan.CanExecute() {
		res.Status = "unavailable"
		if strings.TrimSpace(plan.Notes) != "" {
			res.Detail = plan.Notes
		} else {
			res.Detail = "no supported package manager available"
		}
		return res
	}
	if dryRun {
		res.Status = "would_install"
		res.Detail = "would run: " + plan.InstallCmd
		return res
	}

	for _, step := range plan.Steps {
		out, err := env.RunCmd(ctx, step)
		if err != nil {
			res.Status = "failed"
			msg := strings.TrimSpace(out)
			if msg == "" {
				msg = err.Error()
			} else {
				msg = fmt.Sprintf("%s: %s", err.Error(), msg)
			}
			res.Detail = truncateDetail(msg, 240)
			return res
		}
	}

	if env.GOOS == "windows" && env.RefreshPath != nil {
		if _, err := env.RefreshPath(); err == nil {
			res.PathRefreshed = true
		}
	}

	res.Status = "installed"
	res.Detail = fmt.Sprintf("installed via %s", plan.Manager)
	return res
}

func truncateDetail(s string, maxLen int) string {
	s = strings.Join(strings.Fields(s), " ")
	if len(s) <= maxLen {
		return s
	}
	if maxLen <= 3 {
		return s[:maxLen]
	}
	return s[:maxLen-3] + "..."
}

// MergePathLists merges machinePath, userPath, and current PATH entries in priority order
// (machine, user, then leftover current entries), removing empties and duplicates.
func MergePathLists(current, machinePath, userPath, listSep string, caseInsensitive bool) string {
	seen := make(map[string]bool)
	var merged []string
	addList := func(raw string) {
		if raw == "" {
			return
		}
		for _, entry := range strings.Split(raw, listSep) {
			trimmed := strings.TrimSpace(entry)
			if trimmed == "" {
				continue
			}
			key := normalizePathKey(trimmed, caseInsensitive)
			if seen[key] {
				continue
			}
			seen[key] = true
			merged = append(merged, trimmed)
		}
	}
	addList(machinePath)
	addList(userPath)
	addList(current)
	return strings.Join(merged, listSep)
}

func normalizePathKey(entry string, caseInsensitive bool) string {
	k := strings.TrimSpace(entry)
	// Trim trailing separators while preserving root "/" on Unix.
	stripped := strings.TrimRight(k, `/\`)
	if stripped != "" {
		k = stripped
	}
	if caseInsensitive {
		k = strings.ToLower(k)
	}
	return k
}
