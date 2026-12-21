package setupcmd

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/doctor"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func TestSetupAgentDryRun(t *testing.T) {
	theme.DisableColor()
	tmpRepo := filepath.Join(t.TempDir(), "repo")
	tmpClaude := filepath.Join(t.TempDir(), "claude")
	_ = os.MkdirAll(filepath.Join(tmpRepo, "packages", "wolfeden"), 0o755)
	_ = os.MkdirAll(filepath.Join(tmpRepo, "skills", "delegate-worker"), 0o755)
	_ = os.WriteFile(filepath.Join(tmpRepo, "CLAUDE.md"), []byte("# Test\n"), 0o644)
	_ = os.WriteFile(filepath.Join(tmpRepo, "config.example.yaml"), []byte("MANAGER_NAME: Wolf\n"), 0o644)
	_ = os.WriteFile(filepath.Join(tmpRepo, "packages", "wolfeden", "server.py"), []byte("# server\n"), 0o644)
	_ = os.WriteFile(filepath.Join(tmpRepo, "skills", "delegate-worker", "SKILL.md"), []byte("# skill\n"), 0o644)

	out, _, err := Run(Options{
		Agent:      true,
		DryRun:     true,
		RepoRoot:   tmpRepo,
		ClaudeHome: tmpClaude,
	}, "1.0.0")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if out.Mode != "agent" || !out.DryRun {
		t.Fatalf("unexpected mode/dryrun: %+v", out)
	}
	if len(out.StepsApplied) == 0 {
		t.Fatalf("expected dry-run steps reported")
	}
	if !strings.Contains(RenderGlossary(theme.New(true)), "howl:") {
		t.Fatalf("expected howl in glossary")
	}
}

// ---------------------------------------------------------------------------
// Unified first-run bootstrap tests (hermetic: t.TempDir only, zero real ~)
// ---------------------------------------------------------------------------

// writeBootstrapRepo creates a minimal hermetic wolfepack checkout: enough
// for config.FindRepoRoot to accept it and for every bootstrap step to find
// its sources. No scripts/ dir on purpose, so no Python subprocess runs.
func writeBootstrapRepo(t *testing.T) string {
	t.Helper()
	repo := filepath.Join(t.TempDir(), "repo")
	dirs := []string{
		filepath.Join(repo, "packages", "wolfeden"),
		filepath.Join(repo, "skills", "delegate-worker"),
		filepath.Join(repo, "hooks"),
	}
	for _, d := range dirs {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatalf("mkdir %s: %v", d, err)
		}
	}
	files := map[string]string{
		filepath.Join(repo, "CLAUDE.md"):                                   "# Test repo\n",
		filepath.Join(repo, "config.example.yaml"):                         "MANAGER_NAME: Wolf\n",
		filepath.Join(repo, "packages", "wolfeden", "server.py"):           "# server\n",
		filepath.Join(repo, "packages", "wolfeden", "spend-guard-hook.py"): "# spend guard\n",
		filepath.Join(repo, "skills", "delegate-worker", "SKILL.md"):       "# skill\n",
		filepath.Join(repo, "hooks", "project-fence-hook.py"):              "# fence\n",
		filepath.Join(repo, "hooks", "block-python-stdin.py"):              "# stdin guard\n",
	}
	for p, content := range files {
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatalf("write %s: %v", p, err)
		}
	}
	return repo
}

func readJSONFile(t *testing.T, path string) map[string]interface{} {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read %s: %v", path, err)
	}
	var raw map[string]interface{}
	if err := json.Unmarshal(b, &raw); err != nil {
		t.Fatalf("parse %s: %v", path, err)
	}
	return raw
}

// hookCommands collects every command string registered under hooks[event].
func hookCommands(t *testing.T, settings map[string]interface{}, event string) []string {
	t.Helper()
	hooks, _ := settings["hooks"].(map[string]interface{})
	if hooks == nil {
		return nil
	}
	groups, _ := hooks[event].([]interface{})
	var cmds []string
	for _, g := range groups {
		gm, _ := g.(map[string]interface{})
		if gm == nil {
			continue
		}
		entries, _ := gm["hooks"].([]interface{})
		for _, e := range entries {
			em, _ := e.(map[string]interface{})
			if em == nil {
				continue
			}
			if c, ok := em["command"].(string); ok {
				cmds = append(cmds, c)
			}
		}
	}
	return cmds
}

func countSubstring(cmds []string, sub string) int {
	n := 0
	for _, c := range cmds {
		if strings.Contains(c, sub) {
			n++
		}
	}
	return n
}

func containsString(list []interface{}, want string) bool {
	for _, v := range list {
		if s, ok := v.(string); ok && s == want {
			return true
		}
	}
	return false
}

func stepByName(steps []BootstrapStep, name string) (BootstrapStep, bool) {
	for _, s := range steps {
		if s.Name == name {
			return s, true
		}
	}
	return BootstrapStep{}, false
}

func TestSetupUnifiedBootstrapDryRunWritesNothing(t *testing.T) {
	theme.DisableColor()
	repo := writeBootstrapRepo(t)
	home := filepath.Join(t.TempDir(), "home")

	out, _, err := Run(Options{Agent: true, DryRun: true, RepoRoot: repo, HomeDir: home}, "1.0.0")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if out.Mode != "agent" || !out.DryRun {
		t.Fatalf("unexpected mode/dryrun: %+v", out)
	}

	wantSteps := []string{"howl_binary", "beads_cli", "skills_sync", "hooks_install", "starter_den_lead_and_permissions", "memory_sync"}
	for _, name := range wantSteps {
		s, ok := stepByName(out.BootstrapSteps, name)
		if !ok {
			t.Fatalf("bootstrap step %q missing from %+v", name, out.BootstrapSteps)
		}
		if s.Status == "" {
			t.Fatalf("bootstrap step %q has empty status", name)
		}
	}
	if s, _ := stepByName(out.BootstrapSteps, "hooks_install"); s.Status != "would_install" {
		t.Fatalf("expected hooks_install would_install on dry run, got %+v", s)
	}
	if s, _ := stepByName(out.BootstrapSteps, "starter_den_lead_and_permissions"); s.Status != "would_install" {
		t.Fatalf("expected starter step would_install on dry run, got %+v", s)
	}
	if len(out.StepsApplied) == 0 {
		t.Fatalf("expected dry-run steps applied summary")
	}

	// Dry run must not create the isolated home at all.
	if _, err := os.Stat(home); err == nil {
		t.Fatalf("dry run created %s", home)
	}
	claudeHome := filepath.Join(home, ".claude")
	for _, p := range []string{
		filepath.Join(claudeHome, "settings.json"),
		filepath.Join(home, ".wolfepack", "den-lead.json"),
		filepath.Join(claudeHome, "scripts"),
	} {
		if _, err := os.Stat(p); err == nil {
			t.Fatalf("dry run wrote %s", p)
		}
	}
}

func TestSetupUnifiedBootstrapInstallsHooksPresetsAndIsIdempotent(t *testing.T) {
	theme.DisableColor()
	repo := writeBootstrapRepo(t)
	home := filepath.Join(t.TempDir(), "home")
	opts := Options{Agent: true, RepoRoot: repo, HomeDir: home}

	out1, _, err := Run(opts, "1.0.0")
	if err != nil {
		t.Fatalf("first run failed: %v", err)
	}

	claudeHome := filepath.Join(home, ".claude")
	scriptsDir := filepath.Join(claudeHome, "scripts")
	for _, name := range []string{"project-fence-hook.py", "wolfeden-spend-guard.py"} {
		if _, err := os.Stat(filepath.Join(scriptsDir, name)); err != nil {
			t.Fatalf("expected %s staged in %s after first run: %v", name, scriptsDir, err)
		}
	}
	if runtime.GOOS == "windows" {
		if _, err := os.Stat(filepath.Join(scriptsDir, "block-python-stdin.py")); err != nil {
			t.Fatalf("expected block-python-stdin.py staged on windows: %v", err)
		}
	}

	settingsPath := filepath.Join(claudeHome, "settings.json")
	settings := readJSONFile(t, settingsPath)
	if n := countSubstring(hookCommands(t, settings, "UserPromptSubmit"), "wolfeden-spend-guard.py"); n != 1 {
		t.Fatalf("expected exactly one spend-guard registration, got %d (%v)", n, hookCommands(t, settings, "UserPromptSubmit"))
	}
	if n := countSubstring(hookCommands(t, settings, "PreToolUse"), "project-fence-hook.py"); n != 1 {
		t.Fatalf("expected exactly one project-fence registration, got %d (%v)", n, hookCommands(t, settings, "PreToolUse"))
	}
	if runtime.GOOS == "windows" {
		if n := countSubstring(hookCommands(t, settings, "PreToolUse"), "block-python-stdin.py"); n != 1 {
			t.Fatalf("expected exactly one block-python-stdin registration, got %d (%v)", n, hookCommands(t, settings, "PreToolUse"))
		}
	}

	// Den Lead starter schema.
	denPath := filepath.Join(home, ".wolfepack", "den-lead.json")
	den := readJSONFile(t, denPath)
	if den["model_stack_id"] != "claude" ||
		den["direct_wake_policy"] != "only_when_no_live_lead" ||
		den["can_solve_alpha_permissions"] != true {
		t.Fatalf("unexpected den-lead schema: %+v", den)
	}
	if den["alpha_handle"] != nil || den["thread_id"] != nil || den["scope"] != "den" || den["version"] != float64(1) {
		t.Fatalf("unexpected den-lead fields: %+v", den)
	}

	// Starter safe headless permissions.
	perms, _ := settings["permissions"].(map[string]interface{})
	if perms == nil {
		t.Fatalf("expected starter permissions in settings.json: %+v", settings)
	}
	allow, _ := perms["allow"].([]interface{})
	deny, _ := perms["deny"].([]interface{})
	for _, want := range []string{"Bash(git status:*)", "Bash(howl doctor:*)", "Bash(bd ready:*)", "Bash(go test:*)"} {
		if !containsString(allow, want) {
			t.Fatalf("expected allow rule %q, got %v", want, allow)
		}
	}
	for _, want := range []string{"Read(//**/.env)", "Read(//**/staging.env)", "Bash(rm -rf:*)"} {
		if !containsString(deny, want) {
			t.Fatalf("expected deny rule %q, got %v", want, deny)
		}
	}

	// First-run statuses.
	if s, _ := stepByName(out1.BootstrapSteps, "hooks_install"); s.Status != "installed" {
		t.Fatalf("expected hooks_install installed on first run, got %+v", s)
	}
	if s, _ := stepByName(out1.BootstrapSteps, "starter_den_lead_and_permissions"); s.Status != "installed" {
		t.Fatalf("expected starter step installed on first run, got %+v", s)
	}

	// Second run: byte-identical settings/den-lead, zero duplicate hooks.
	settingsBefore, err := os.ReadFile(settingsPath)
	if err != nil {
		t.Fatalf("read settings: %v", err)
	}
	denBefore, err := os.ReadFile(denPath)
	if err != nil {
		t.Fatalf("read den-lead: %v", err)
	}

	out2, _, err := Run(opts, "1.0.0")
	if err != nil {
		t.Fatalf("second run failed: %v", err)
	}
	settingsAfter, err := os.ReadFile(settingsPath)
	if err != nil {
		t.Fatalf("read settings after 2nd run: %v", err)
	}
	if !bytes.Equal(settingsBefore, settingsAfter) {
		t.Fatalf("second run modified settings.json\nbefore: %s\nafter: %s", settingsBefore, settingsAfter)
	}
	denAfter, err := os.ReadFile(denPath)
	if err != nil {
		t.Fatalf("read den-lead after 2nd run: %v", err)
	}
	if !bytes.Equal(denBefore, denAfter) {
		t.Fatalf("second run modified den-lead.json\nbefore: %s\nafter: %s", denBefore, denAfter)
	}
	if s, _ := stepByName(out2.BootstrapSteps, "hooks_install"); s.Status != "ok" {
		t.Fatalf("expected hooks_install ok on second run, got %+v", s)
	}
	if s, _ := stepByName(out2.BootstrapSteps, "starter_den_lead_and_permissions"); s.Status != "ok" {
		t.Fatalf("expected starter step ok on second run, got %+v", s)
	}
	settings2 := readJSONFile(t, settingsPath)
	if n := countSubstring(hookCommands(t, settings2, "UserPromptSubmit"), "wolfeden-spend-guard.py"); n != 1 {
		t.Fatalf("duplicate spend-guard hook after second run: %d (%v)", n, hookCommands(t, settings2, "UserPromptSubmit"))
	}
	if n := countSubstring(hookCommands(t, settings2, "PreToolUse"), "project-fence-hook.py"); n != 1 {
		t.Fatalf("duplicate project-fence hook after second run: %d (%v)", n, hookCommands(t, settings2, "PreToolUse"))
	}
}

func TestSetupBootstrapPreservesExistingUserHooksPermissionsAndDenLead(t *testing.T) {
	theme.DisableColor()
	repo := writeBootstrapRepo(t)
	home := filepath.Join(t.TempDir(), "home")
	claudeHome := filepath.Join(home, ".claude")
	if err := os.MkdirAll(claudeHome, 0o755); err != nil {
		t.Fatalf("mkdir claude home: %v", err)
	}

	// A realistic user settings.json: custom env, custom PreToolUse hook,
	// custom permissions — none of which setup may touch.
	userSettings := map[string]interface{}{
		"env": map[string]interface{}{"MY_CUSTOM_KEY": "custom-value"},
		"hooks": map[string]interface{}{
			"PreToolUse": []interface{}{
				map[string]interface{}{
					"matcher": "Bash",
					"hooks": []interface{}{
						map[string]interface{}{"type": "command", "command": `python "C:/custom/my-user-hook.py"`, "timeout": 7},
					},
				},
			},
		},
		"permissions": map[string]interface{}{
			"allow": []interface{}{"Bash(custom-cmd:*)"},
			"deny":  []interface{}{"Read(//**/secret.txt)"},
		},
	}
	sb, err := json.MarshalIndent(userSettings, "", "  ")
	if err != nil {
		t.Fatalf("marshal user settings: %v", err)
	}
	settingsPath := filepath.Join(claudeHome, "settings.json")
	if err := os.WriteFile(settingsPath, sb, 0o644); err != nil {
		t.Fatalf("write user settings: %v", err)
	}

	// A custom Den Lead config that must survive untouched.
	wolfepackDir := filepath.Join(home, ".wolfepack")
	if err := os.MkdirAll(wolfepackDir, 0o755); err != nil {
		t.Fatalf("mkdir wolfepack dir: %v", err)
	}
	userDen := map[string]interface{}{
		"version":                     1,
		"alpha_handle":                "wolfe",
		"thread_id":                   "t-123",
		"model_stack_id":              "claude",
		"scope":                       "den",
		"direct_wake_policy":          "manual",
		"can_solve_alpha_permissions": false,
		"updated_at":                  "2026-01-01T00:00:00Z",
	}
	db, err := json.MarshalIndent(userDen, "", "  ")
	if err != nil {
		t.Fatalf("marshal user den-lead: %v", err)
	}
	denPath := filepath.Join(wolfepackDir, "den-lead.json")
	if err := os.WriteFile(denPath, db, 0o644); err != nil {
		t.Fatalf("write user den-lead: %v", err)
	}

	out, _, err := Run(Options{Agent: true, RepoRoot: repo, HomeDir: home}, "1.0.0")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	settings := readJSONFile(t, settingsPath)
	if envMap, _ := settings["env"].(map[string]interface{}); envMap["MY_CUSTOM_KEY"] != "custom-value" {
		t.Fatalf("custom env lost: %+v", settings["env"])
	}
	pre := hookCommands(t, settings, "PreToolUse")
	if countSubstring(pre, "my-user-hook.py") != 1 {
		t.Fatalf("custom user PreToolUse hook lost: %v", pre)
	}
	if countSubstring(pre, "project-fence-hook.py") != 1 {
		t.Fatalf("project-fence hook not registered alongside the user hook: %v", pre)
	}
	if countSubstring(hookCommands(t, settings, "UserPromptSubmit"), "wolfeden-spend-guard.py") != 1 {
		t.Fatalf("spend-guard hook not registered: %v", hookCommands(t, settings, "UserPromptSubmit"))
	}

	perms, _ := settings["permissions"].(map[string]interface{})
	if perms == nil {
		t.Fatalf("permissions block vanished: %+v", settings)
	}
	allow, _ := perms["allow"].([]interface{})
	deny, _ := perms["deny"].([]interface{})
	if !containsString(allow, "Bash(custom-cmd:*)") || containsString(allow, "Bash(git status:*)") {
		t.Fatalf("user permissions allow list was modified: %v", allow)
	}
	if !containsString(deny, "Read(//**/secret.txt)") || containsString(deny, "Read(//**/.env)") {
		t.Fatalf("user permissions deny list was modified: %v", deny)
	}

	denAfter, err := os.ReadFile(denPath)
	if err != nil {
		t.Fatalf("read den-lead: %v", err)
	}
	if !bytes.Equal(denAfter, db) {
		t.Fatalf("den-lead.json was overwritten\nbefore: %s\nafter: %s", db, denAfter)
	}

	if s, ok := stepByName(out.BootstrapSteps, "starter_den_lead_and_permissions"); !ok || s.Status != "ok" {
		t.Fatalf("expected starter step ok when user config exists, got %+v", s)
	}
}

func TestSetupBootstrapRefusesCorruptedSettingsJSON(t *testing.T) {
	theme.DisableColor()
	repo := writeBootstrapRepo(t)
	home := filepath.Join(t.TempDir(), "home")
	claudeHome := filepath.Join(home, ".claude")
	if err := os.MkdirAll(claudeHome, 0o755); err != nil {
		t.Fatalf("mkdir claude home: %v", err)
	}
	settingsPath := filepath.Join(claudeHome, "settings.json")
	corrupt := []byte("{not valid json")
	if err := os.WriteFile(settingsPath, corrupt, 0o644); err != nil {
		t.Fatalf("write corrupt settings: %v", err)
	}

	out, _, err := Run(Options{Agent: true, RepoRoot: repo, HomeDir: home}, "1.0.0")
	if err != nil {
		t.Fatalf("setup should not fail on corrupted settings.json: %v", err)
	}

	after, err := os.ReadFile(settingsPath)
	if err != nil {
		t.Fatalf("read settings after run: %v", err)
	}
	if !bytes.Equal(after, corrupt) {
		t.Fatalf("corrupted settings.json was clobbered: %s", after)
	}

	if s, ok := stepByName(out.BootstrapSteps, "hooks_install"); !ok || s.Status != "warning" {
		t.Fatalf("expected hooks_install warning on corrupted settings.json, got %+v", s)
	}
	if s, ok := stepByName(out.BootstrapSteps, "starter_den_lead_and_permissions"); !ok || s.Status != "warning" {
		t.Fatalf("expected starter step warning on corrupted settings.json, got %+v", s)
	}
}

// ---------------------------------------------------------------------------
// Dependency installer & guided walkthrough tests (hermetic)
// ---------------------------------------------------------------------------

func depByTool(results []installer.DepInstallResult, tool string) (installer.DepInstallResult, bool) {
	for _, r := range results {
		if r.Tool == tool {
			return r, true
		}
	}
	return installer.DepInstallResult{}, false
}

func walkByName(results []WalkthroughStepResult, name string) (WalkthroughStepResult, bool) {
	for _, r := range results {
		if r.Name == name {
			return r, true
		}
	}
	return WalkthroughStepResult{}, false
}

func TestSetupConflictingInstallFlags(t *testing.T) {
	theme.DisableColor()
	_, code, err := Run(Options{
		Agent:       true,
		DryRun:      true,
		AutoInstall: true,
		NoInstall:   true,
	}, "1.0.0")
	if err == nil {
		t.Fatalf("expected error when combining AutoInstall and NoInstall")
	}
	if code != 1 {
		t.Fatalf("expected exit code 1, got %d", code)
	}
}

func TestSetupInstallMissingDepsDryRunAndNoInstall(t *testing.T) {
	theme.DisableColor()
	th := theme.New(false)
	runCalls := 0
	refreshCalls := 0
	env := installer.HostEnv{
		GOOS: "windows",
		LookPath: func(bin string) string {
			if bin == "winget" || bin == "npm" {
				return `C:\bin\` + bin + ".exe"
			}
			return ""
		},
		RunCmd: func(ctx context.Context, spec installer.CmdSpec) (string, error) {
			runCalls++
			return "", nil
		},
		RefreshPath: func() (string, error) {
			refreshCalls++
			return "", nil
		},
	}
	rep := doctor.Report{
		Tools: []doctor.ToolCheck{
			{Name: "git", Label: "Git", OK: true, Required: true},
			{Name: "gh", Label: "GitHub CLI (gh)", OK: false, Required: true},
			{Name: "gh_auth", Label: "GitHub Auth", OK: false, Required: true},
			{Name: "claude", Label: "Claude Code CLI", OK: false, Required: true},
			{Name: "ccr", Label: "Claude Code Router", OK: false, Required: false},
			{Name: "howl", Label: "howl CLI", OK: false, Required: false},
		},
	}

	// NoInstall: 0 results, 0 commands.
	resNo, anyNo := InstallMissingDependencies(context.Background(), th, Options{NoInstall: true}, env, rep, nil, io.Discard)
	if len(resNo) != 0 || anyNo {
		t.Fatalf("expected empty result with NoInstall, got %+v (any=%v)", resNo, anyNo)
	}
	if runCalls != 0 || refreshCalls != 0 {
		t.Fatalf("expected zero RunCmd/RefreshPath calls with NoInstall, got run=%d refresh=%d", runCalls, refreshCalls)
	}

	// DryRun + AutoInstall: would_install for external missing tools only (not gh_auth or howl).
	var buf bytes.Buffer
	resDry, anyDry := InstallMissingDependencies(context.Background(), th, Options{DryRun: true, AutoInstall: true}, env, rep, nil, &buf)
	if anyDry {
		t.Fatalf("expected anyInstalled=false on DryRun")
	}
	if runCalls != 0 || refreshCalls != 0 {
		t.Fatalf("expected zero RunCmd/RefreshPath calls on DryRun, got run=%d refresh=%d", runCalls, refreshCalls)
	}
	for _, wantTool := range []string{"gh", "claude", "ccr"} {
		r, ok := depByTool(resDry, wantTool)
		if !ok || r.Status != "would_install" {
			t.Fatalf("expected %s would_install, got ok=%v res=%+v", wantTool, ok, r)
		}
	}
	if _, ok := depByTool(resDry, "gh_auth"); ok {
		t.Fatalf("gh_auth must not be treated as installable dependency")
	}
	if _, ok := depByTool(resDry, "howl"); ok {
		t.Fatalf("howl must not be treated as installable dependency")
	}
}

func TestSetupInstallMissingDepsAutoInstallPrereqOrderAndWindowsPathRefresh(t *testing.T) {
	theme.DisableColor()
	th := theme.New(false)
	npmAvailable := false
	refreshCalls := 0
	var cmds []string

	env := installer.HostEnv{
		GOOS: "windows",
		LookPath: func(bin string) string {
			switch bin {
			case "winget":
				return `C:\Windows\System32\winget.exe`
			case "go":
				return `C:\Go\bin\go.exe`
			case "npm":
				if npmAvailable {
					return `C:\Program Files\nodejs\npm.cmd`
				}
			}
			return ""
		},
		RunCmd: func(ctx context.Context, spec installer.CmdSpec) (string, error) {
			cmds = append(cmds, spec.String())
			return "ok", nil
		},
		RefreshPath: func() (string, error) {
			refreshCalls++
			// Simulate node installer adding npm to Windows Registry PATH.
			for _, c := range cmds {
				if strings.Contains(c, "OpenJS.NodeJS.LTS") {
					npmAvailable = true
				}
			}
			return `C:\Program Files\nodejs`, nil
		},
	}

	rep := doctor.Report{
		Tools: []doctor.ToolCheck{
			{Name: "claude", Label: "Claude Code CLI", OK: false, Required: true},
			{Name: "ccr", Label: "Claude Code Router", OK: false, Required: false},
			{Name: "node", Label: "Node.js (CCR)", OK: false, Required: false},
			{Name: "bd", Label: "Beads CLI (bd)", OK: false, Required: false},
			{Name: "gh", Label: "GitHub CLI (gh)", OK: false, Required: true},
		},
	}

	results, anyInstalled := InstallMissingDependencies(context.Background(), th, Options{AutoInstall: true}, env, rep, nil, io.Discard)
	if !anyInstalled {
		t.Fatalf("expected anyInstalled=true")
	}
	if refreshCalls == 0 {
		t.Fatalf("expected RefreshPath to be called on Windows installs")
	}

	idxOf := func(tool string) int {
		for i, r := range results {
			if r.Tool == tool {
				return i
			}
		}
		return -1
	}
	nodeIdx := idxOf("node")
	claudeIdx := idxOf("claude")
	ccrIdx := idxOf("ccr")
	if nodeIdx < 0 || claudeIdx < 0 || ccrIdx < 0 {
		t.Fatalf("missing expected tools in results: %+v", results)
	}
	if nodeIdx >= claudeIdx || nodeIdx >= ccrIdx {
		t.Fatalf("expected node before claude and ccr, got node=%d claude=%d ccr=%d", nodeIdx, claudeIdx, ccrIdx)
	}

	// Dynamic re-resolution after node + PATH refresh must yield npm install -g for claude and ccr.
	claudeRes, _ := depByTool(results, "claude")
	if claudeRes.Manager != "npm" || !strings.Contains(claudeRes.InstallCmd, "npm install -g @anthropic-ai/claude-code") {
		t.Fatalf("expected claude to resolve dynamically to npm after node install, got %+v", claudeRes)
	}
	ccrRes, _ := depByTool(results, "ccr")
	if ccrRes.Manager != "npm" || !strings.Contains(ccrRes.InstallCmd, "npm install -g @musistudio/claude-code-router") {
		t.Fatalf("expected ccr to resolve dynamically to npm after node install, got %+v", ccrRes)
	}
	for _, tool := range []string{"node", "claude", "ccr", "gh", "bd"} {
		r, ok := depByTool(results, tool)
		if !ok || r.Status != "installed" || !r.PathRefreshed {
			t.Fatalf("expected %s installed with PathRefreshed=true, got ok=%v res=%+v", tool, ok, r)
		}
	}
}

func TestSetupInstallMissingDepsInteractiveYN(t *testing.T) {
	theme.DisableColor()
	th := theme.New(false)
	env := installer.HostEnv{
		GOOS: "darwin",
		LookPath: func(bin string) string {
			if bin == "brew" {
				return "/opt/homebrew/bin/brew"
			}
			return ""
		},
		RunCmd: func(ctx context.Context, spec installer.CmdSpec) (string, error) {
			return "installed", nil
		},
	}

	rep := doctor.Report{
		Tools: []doctor.ToolCheck{
			{Name: "git", Label: "Git", OK: false, Required: true},
			{Name: "gh", Label: "GitHub CLI (gh)", OK: false, Required: true},
			{Name: "node", Label: "Node.js (CCR)", OK: false, Required: false},
			{Name: "ngrok", Label: "ngrok (Remote Mobile)", OK: false, Required: false},
		},
	}

	// Input lines match sorted order: git (req), gh (req), node (opt), ngrok (opt)
	// git: empty Enter -> default Y (installed)
	// gh: "n" -> skipped
	// node: empty Enter -> default N (skipped)
	// ngrok: "y" -> installed
	reader := bufio.NewReader(strings.NewReader("\nn\n\ny\n"))
	var out bytes.Buffer
	results, anyInstalled := InstallMissingDependencies(context.Background(), th, Options{}, env, rep, reader, &out)
	if !anyInstalled {
		t.Fatalf("expected anyInstalled=true")
	}
	want := map[string]string{
		"git":   "installed",
		"gh":    "skipped",
		"node":  "skipped",
		"ngrok": "installed",
	}
	for tool, wantStatus := range want {
		r, ok := depByTool(results, tool)
		if !ok || r.Status != wantStatus {
			t.Fatalf("tool %s: expected %s, got ok=%v res=%+v", tool, wantStatus, ok, r)
		}
	}

	// EOF on required tool must safely skip (never hang or auto-install).
	eofRes, eofAny := InstallMissingDependencies(context.Background(), th, Options{}, env, doctor.Report{
		Tools: []doctor.ToolCheck{{Name: "git", Label: "Git", OK: false, Required: true}},
	}, bufio.NewReader(strings.NewReader("")), io.Discard)
	if eofAny || len(eofRes) != 1 || eofRes[0].Status != "skipped" {
		t.Fatalf("expected EOF to safely skip, got any=%v res=%+v", eofAny, eofRes)
	}
}

func TestSetupWalkthroughGHAuthRunSkipRetry(t *testing.T) {
	theme.DisableColor()
	th := theme.New(false)
	home := t.TempDir()
	paths := config.Paths{HomeDir: home}
	rep := doctor.Report{
		Tools: []doctor.ToolCheck{
			{Name: "gh", Label: "GitHub CLI (gh)", OK: true, Required: true},
			{Name: "gh_auth", Label: "GitHub Auth", OK: false, Required: true},
		},
	}

	// Branch 1: run + verify pass
	t.Run("run_and_verify_pass", func(t *testing.T) {
		inBuf := strings.NewReader("r\n")
		var outBuf, errBuf bytes.Buffer
		loginCalls, statusCalls := 0, 0
		opts := Options{
			Stdin:  inBuf,
			Stdout: &outBuf,
			Stderr: &errBuf,
			InteractiveRunner: func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
				loginCalls++
				if bin != "gh" || strings.Join(args, " ") != "auth login" {
					t.Fatalf("unexpected command: %s %v", bin, args)
				}
				if stdin != inBuf || stdout != &outBuf || stderr != &errBuf {
					t.Fatalf("expected injected stdin/stdout/stderr passed to InteractiveRunner")
				}
				return nil
			},
			VerifyRunner: func(ctx context.Context, dir, bin string, args []string) (bool, string) {
				statusCalls++
				return true, "Logged in to github.com"
			},
		}
		res := RunInteractiveWalkthrough(context.Background(), th, opts, paths, "", rep, bufio.NewReader(inBuf), &outBuf)
		gh, ok := walkByName(res, "gh_auth")
		if !ok || gh.Status != "verified" || gh.Attempts != 1 {
			t.Fatalf("expected verified attempts=1, got %+v", gh)
		}
		if loginCalls != 1 || statusCalls != 1 {
			t.Fatalf("expected login=1 status=1, got login=%d status=%d", loginCalls, statusCalls)
		}
	})

	// Branch 2: skip
	t.Run("skip", func(t *testing.T) {
		loginCalls := 0
		opts := Options{
			InteractiveRunner: func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
				loginCalls++
				return nil
			},
			VerifyRunner: func(ctx context.Context, dir, bin string, args []string) (bool, string) {
				return false, ""
			},
		}
		res := RunInteractiveWalkthrough(context.Background(), th, opts, paths, "", rep, bufio.NewReader(strings.NewReader("s\n")), io.Discard)
		gh, ok := walkByName(res, "gh_auth")
		if !ok || gh.Status != "skipped" || gh.Attempts != 0 {
			t.Fatalf("expected skipped attempts=0, got %+v", gh)
		}
		if loginCalls != 0 {
			t.Fatalf("expected 0 login calls on skip, got %d", loginCalls)
		}
	})

	// Branch 3: run -> verify fails -> retry -> verify passes
	t.Run("run_fail_retry_pass", func(t *testing.T) {
		loginCalls, statusCalls := 0, 0
		opts := Options{
			InteractiveRunner: func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
				loginCalls++
				return nil
			},
			VerifyRunner: func(ctx context.Context, dir, bin string, args []string) (bool, string) {
				statusCalls++
				if statusCalls == 1 {
					return false, "not logged in"
				}
				return true, "Logged in"
			},
		}
		res := RunInteractiveWalkthrough(context.Background(), th, opts, paths, "", rep, bufio.NewReader(strings.NewReader("r\nr\n")), io.Discard)
		gh, ok := walkByName(res, "gh_auth")
		if !ok || gh.Status != "verified" || gh.Attempts != 2 {
			t.Fatalf("expected verified attempts=2, got %+v", gh)
		}
		if loginCalls != 2 || statusCalls != 2 {
			t.Fatalf("expected login=2 status=2, got login=%d status=%d", loginCalls, statusCalls)
		}
	})

	// Branch 4: run fails -> skip
	t.Run("run_error_then_skip", func(t *testing.T) {
		loginCalls := 0
		opts := Options{
			InteractiveRunner: func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
				loginCalls++
				return errors.New("exit status 1")
			},
			VerifyRunner: func(ctx context.Context, dir, bin string, args []string) (bool, string) {
				return false, ""
			},
		}
		res := RunInteractiveWalkthrough(context.Background(), th, opts, paths, "", rep, bufio.NewReader(strings.NewReader("r\ns\n")), io.Discard)
		gh, ok := walkByName(res, "gh_auth")
		if !ok || gh.Status != "failed" || gh.Attempts != 1 {
			t.Fatalf("expected failed attempts=1, got %+v", gh)
		}
		if loginCalls != 1 {
			t.Fatalf("expected 1 login call, got %d", loginCalls)
		}
	})
}

func TestSetupWalkthroughAllStepsAndDryRun(t *testing.T) {
	theme.DisableColor()
	th := theme.New(false)
	home := t.TempDir()
	proj := filepath.Join(t.TempDir(), "proj")
	_ = os.MkdirAll(proj, 0o755)
	paths := config.Paths{HomeDir: home, RepoRoot: proj}

	rep := doctor.Report{
		CCRFounds: true,
		Tools: []doctor.ToolCheck{
			{Name: "gh", OK: true, Required: true},
			{Name: "gh_auth", OK: true, Required: true},
			{Name: "claude", OK: true, Required: true},
			{Name: "bd", OK: true, Required: false},
			{Name: "ccr", OK: true, Required: false},
		},
	}

	// Scenario A: claude already pre-verified, bd_init run + verified, ccr default skip (empty Enter).
	var ranCmds []string
	optsA := Options{
		InteractiveRunner: func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
			ranCmds = append(ranCmds, bin+" "+strings.Join(args, " "))
			return nil
		},
		VerifyRunner: func(ctx context.Context, dir, bin string, args []string) (bool, string) {
			if bin == "claude" {
				return true, "authenticated"
			}
			if bin == "bd" && strings.Join(args, " ") == "status" {
				return true, "beads ready"
			}
			return false, ""
		},
	}
	resA := RunInteractiveWalkthrough(context.Background(), th, optsA, paths, proj, rep, bufio.NewReader(strings.NewReader("r\n\n")), io.Discard)
	if w, _ := walkByName(resA, "gh_auth"); w.Status != "ok" {
		t.Fatalf("expected gh_auth ok, got %+v", w)
	}
	if w, _ := walkByName(resA, "claude_auth"); w.Status != "ok" {
		t.Fatalf("expected claude_auth pre-verified ok, got %+v", w)
	}
	if w, _ := walkByName(resA, "bd_init"); w.Status != "verified" || w.Attempts != 1 {
		t.Fatalf("expected bd_init verified, got %+v", w)
	}
	if w, _ := walkByName(resA, "ccr_setup"); w.Status != "skipped" {
		t.Fatalf("expected ccr_setup default skipped, got %+v", w)
	}
	if len(ranCmds) != 1 || ranCmds[0] != "bd init" {
		t.Fatalf("expected only 'bd init' run, got %v", ranCmds)
	}

	// Scenario B: claude run + verify, bd already initialized, ccr explicit run + verify.
	ranCmds = nil
	claudeChecks := 0
	repB := rep
	repB.BeadsInitialized = true
	optsB := Options{
		InteractiveRunner: func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
			ranCmds = append(ranCmds, bin+" "+strings.Join(args, " "))
			return nil
		},
		VerifyRunner: func(ctx context.Context, dir, bin string, args []string) (bool, string) {
			if bin == "claude" {
				claudeChecks++
				return claudeChecks >= 2, "authenticated"
			}
			if bin == "ccr" {
				return true, "ccr configured"
			}
			return false, ""
		},
	}
	resB := RunInteractiveWalkthrough(context.Background(), th, optsB, paths, proj, repB, bufio.NewReader(strings.NewReader("r\nr\n")), io.Discard)
	if w, _ := walkByName(resB, "claude_auth"); w.Status != "verified" || w.Attempts != 1 {
		t.Fatalf("expected claude_auth verified, got %+v", w)
	}
	if w, _ := walkByName(resB, "bd_init"); w.Status != "ok" {
		t.Fatalf("expected bd_init ok when already initialized, got %+v", w)
	}
	if w, _ := walkByName(resB, "ccr_setup"); w.Status != "verified" || w.Attempts != 1 {
		t.Fatalf("expected ccr_setup verified, got %+v", w)
	}

	// Scenario C: ccr missing -> skipped with tip.
	repC := doctor.Report{
		CCRFounds: false,
		Tools: []doctor.ToolCheck{
			{Name: "gh", OK: true, Required: true},
			{Name: "gh_auth", OK: true, Required: true},
		},
	}
	var tipBuf bytes.Buffer
	resC := RunInteractiveWalkthrough(context.Background(), th, optsB, paths, proj, repC, bufio.NewReader(strings.NewReader("")), &tipBuf)
	if w, _ := walkByName(resC, "ccr_setup"); w.Status != "skipped" {
		t.Fatalf("expected ccr_setup skipped when missing, got %+v", w)
	}
	if !strings.Contains(tipBuf.String(), "@musistudio/claude-code-router") {
		t.Fatalf("expected ccr install tip in output, got %s", tipBuf.String())
	}

	// Scenario D: DryRun -> would_run, 0 commands executed.
	ranCmds = nil
	verifyCalls := 0
	optsDry := Options{
		DryRun: true,
		InteractiveRunner: func(ctx context.Context, dir, bin string, args []string, stdin io.Reader, stdout, stderr io.Writer) error {
			ranCmds = append(ranCmds, bin+" "+strings.Join(args, " "))
			return nil
		},
		VerifyRunner: func(ctx context.Context, dir, bin string, args []string) (bool, string) {
			verifyCalls++
			return false, ""
		},
	}
	repDry := doctor.Report{
		CCRFounds: true,
		Tools: []doctor.ToolCheck{
			{Name: "gh", OK: true, Required: true},
			{Name: "gh_auth", OK: false, Required: true},
			{Name: "claude", OK: true, Required: true},
			{Name: "bd", OK: true, Required: false},
			{Name: "ccr", OK: true, Required: false},
		},
	}
	resDry := RunInteractiveWalkthrough(context.Background(), th, optsDry, paths, proj, repDry, nil, io.Discard)
	for _, name := range []string{"gh_auth", "claude_auth", "bd_init", "ccr_setup"} {
		if w, ok := walkByName(resDry, name); !ok || w.Status != "would_run" {
			t.Fatalf("expected %s would_run on DryRun, got ok=%v res=%+v", name, ok, w)
		}
	}
	if len(ranCmds) != 0 || verifyCalls != 0 {
		t.Fatalf("expected zero commands executed on DryRun, got ran=%v verify=%d", ranCmds, verifyCalls)
	}
}

func TestSetupAgentJSONEnrichedMetadataAndAutoInstall(t *testing.T) {
	theme.DisableColor()
	repo := writeBootstrapRepo(t)
	home := filepath.Join(t.TempDir(), "home")

	mockEnv := installer.HostEnv{
		GOOS: "linux",
		LookPath: func(bin string) string {
			if bin == "apt-get" || bin == "npm" {
				return "/usr/bin/" + bin
			}
			return ""
		},
		RunCmd: func(ctx context.Context, spec installer.CmdSpec) (string, error) {
			t.Fatalf("RunCmd must not be called in DryRun: %s", spec.String())
			return "", nil
		},
	}
	mockDoc := func(paths config.Paths) doctor.Report {
		return doctor.Report{
			OS:   "linux",
			Arch: "amd64",
			Tools: []doctor.ToolCheck{
				{Name: "git", Label: "Git", OK: true, Required: true},
				{Name: "gh", Label: "GitHub CLI (gh)", OK: false, Required: true},
				{Name: "claude", Label: "Claude Code CLI", OK: false, Required: true},
				{Name: "bd", Label: "Beads CLI (bd)", OK: false, Required: false},
				{Name: "ccr", Label: "Claude Code Router", OK: false, Required: false},
			},
			MissingRequiredCount: 2,
		}
	}

	out, _, err := Run(Options{
		Agent:        true,
		DryRun:       true,
		AutoInstall:  true,
		RepoRoot:     repo,
		HomeDir:      home,
		HostEnv:      &mockEnv,
		DoctorRunner: mockDoc,
	}, "1.0.0")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	rawBytes, err := json.Marshal(out)
	if err != nil {
		t.Fatalf("marshal AgentOutput: %v", err)
	}
	var parsed map[string]interface{}
	if err := json.Unmarshal(rawBytes, &parsed); err != nil {
		t.Fatalf("unmarshal AgentOutput: %v", err)
	}

	// package_managers populated
	mgrs, _ := parsed["package_managers"].([]interface{})
	if len(mgrs) == 0 || mgrs[0] != "apt" {
		t.Fatalf("expected package_managers starting with apt, got %v", parsed["package_managers"])
	}

	// dependency_installs populated with would_install previews
	deps, _ := parsed["dependency_installs"].([]interface{})
	if len(deps) < 3 {
		t.Fatalf("expected dependency_installs entries, got %v", parsed["dependency_installs"])
	}

	// environment.tools[*] carry install_cmd, setup_cmd, verify_cmd
	envMap, _ := parsed["environment"].(map[string]interface{})
	tools, _ := envMap["tools"].([]interface{})
	foundGH := false
	for _, item := range tools {
		tm, _ := item.(map[string]interface{})
		if tm["name"] == "gh" {
			foundGH = true
			if tm["install_cmd"] == "" || tm["setup_cmd"] == "" || tm["verify_cmd"] == "" {
				t.Fatalf("expected enriched install_cmd/setup_cmd/verify_cmd on gh tool, got %+v", tm)
			}
		}
	}
	if !foundGH {
		t.Fatalf("expected gh in environment.tools: %+v", tools)
	}
}
