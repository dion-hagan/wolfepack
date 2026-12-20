package setupcmd

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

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
