package installer

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestInstallerFreshDryRunBackupAndSettingsUntouched(t *testing.T) {
	srcRepo := filepath.Join(t.TempDir(), "repo")
	claudeHome := filepath.Join(t.TempDir(), "claude")

	if err := os.MkdirAll(filepath.Join(srcRepo, "skills", "delegate-worker"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(claudeHome, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcRepo, "CLAUDE.md"), []byte("# Rules v1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcRepo, "config.example.yaml"), []byte("MANAGER_NAME: Wolf\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcRepo, "skills", "delegate-worker", "SKILL.md"), []byte("skill v1\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	// Place settings.json and ensure installer never alters it.
	settingsPath := filepath.Join(claudeHome, "settings.json")
	if err := os.WriteFile(settingsPath, []byte(`{"keep":true}`), 0o644); err != nil {
		t.Fatal(err)
	}

	// Dry-run writes nothing.
	dryRep, err := Run(Options{SrcRepo: srcRepo, ClaudeHome: claudeHome, DryRun: true})
	if err != nil {
		t.Fatal(err)
	}
	if len(dryRep.Actions) != 3 {
		t.Fatalf("expected 3 actions, got %d", len(dryRep.Actions))
	}
	if _, err := os.Stat(filepath.Join(claudeHome, "CLAUDE.md")); !os.IsNotExist(err) {
		t.Fatalf("dry-run should not write CLAUDE.md")
	}

	// Real install.
	if _, err := Run(Options{SrcRepo: srcRepo, ClaudeHome: claudeHome}); err != nil {
		t.Fatal(err)
	}
	// Second run is idempotent up_to_date.
	rep2, err := Run(Options{SrcRepo: srcRepo, ClaudeHome: claudeHome})
	if err != nil {
		t.Fatal(err)
	}
	for _, a := range rep2.Actions {
		if a.Status != "up_to_date" {
			t.Errorf("expected up_to_date for %s, got %s", a.Target, a.Status)
		}
	}

	// Update CLAUDE.md and edit config; verify backup created & config preserved.
	if err := os.WriteFile(filepath.Join(srcRepo, "CLAUDE.md"), []byte("# Rules v2\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(claudeHome, "wolfepack.config.yaml"), []byte("CUSTOM: true\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	rep3, err := Run(Options{SrcRepo: srcRepo, ClaudeHome: claudeHome})
	if err != nil {
		t.Fatal(err)
	}
	var sawUpdated, sawKeptConfig bool
	for _, a := range rep3.Actions {
		if a.Target == "CLAUDE.md" && a.Status == "updated" && a.Backup != "" {
			sawUpdated = true
		}
		if a.Target == "wolfepack.config.yaml" && a.Status == "up_to_date" {
			sawKeptConfig = true
		}
	}
	if !sawUpdated || !sawKeptConfig {
		t.Fatalf("unexpected actions on update: %+v", rep3.Actions)
	}
	sb, _ := os.ReadFile(settingsPath)
	if string(sb) != `{"keep":true}` {
		t.Fatalf("settings.json was altered!")
	}
}

func makeTestRepo(t *testing.T) string {
	t.Helper()
	srcRepo := filepath.Join(t.TempDir(), "repo")
	if err := os.MkdirAll(filepath.Join(srcRepo, "skills", "delegate-worker"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(srcRepo, "skills", "recall"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(srcRepo, "templates"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcRepo, "VERSION"), []byte("1.2.3\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcRepo, "CLAUDE.md"), []byte("# WolfePack Rules\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcRepo, "config.example.yaml"), []byte("MANAGER_NAME: Wolf\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcRepo, "templates", "antigravity-plugin-AGENTS.md"), []byte("Repo: <wolfepack-path>\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcRepo, "skills", "delegate-worker", "SKILL.md"), []byte("delegate v1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(srcRepo, "skills", "recall", "SKILL.md"), []byte("recall v1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return srcRepo
}

func actionMap(actions []ItemAction) map[string]ItemAction {
	m := make(map[string]ItemAction, len(actions))
	for _, a := range actions {
		m[a.Target] = a
	}
	return m
}

func TestRepairIdempotentDryRunAndIntegrity(t *testing.T) {
	srcRepo := makeTestRepo(t)
	tmp := t.TempDir()
	claudeHome := filepath.Join(tmp, "claude")
	geminiConfig := filepath.Join(tmp, "gemini")
	codexHome := filepath.Join(tmp, "codex")
	binDir := filepath.Join(tmp, "bin")
	if err := os.MkdirAll(binDir, 0o755); err != nil {
		t.Fatal(err)
	}
	shimName := "howl"
	if runtime.GOOS == "windows" {
		shimName = "howl.exe"
	}
	howlBin := filepath.Join(binDir, shimName)

	// Initial install.
	if _, err := Run(Options{
		SrcRepo:      srcRepo,
		ClaudeHome:   claudeHome,
		GeminiConfig: geminiConfig,
		CodexHome:    codexHome,
	}); err != nil {
		t.Fatal(err)
	}

	// Drift CLAUDE.md, delete a skill, add valid settings.json, put binDir on PATH with missing shim.
	if err := os.WriteFile(filepath.Join(claudeHome, "CLAUDE.md"), []byte("# Corrupted\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(filepath.Join(claudeHome, "skills", "recall")); err != nil {
		t.Fatal(err)
	}
	settingsPath := filepath.Join(claudeHome, "settings.json")
	if err := os.WriteFile(settingsPath, []byte(`{"theme":"dark"}`), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", binDir)

	// Dry-run reports would_repair without modifying disk.
	dryRep, err := Repair(Options{
		SrcRepo:      srcRepo,
		ClaudeHome:   claudeHome,
		GeminiConfig: geminiConfig,
		CodexHome:    codexHome,
		HowlBin:      howlBin,
		DryRun:       true,
	})
	if err != nil {
		t.Fatal(err)
	}
	dry := actionMap(dryRep.Actions)
	if dry["CLAUDE.md"].Status != "would_repair" {
		t.Fatalf("expected CLAUDE.md would_repair, got %+v", dry["CLAUDE.md"])
	}
	if dry["skill:recall"].Status != "would_repair" {
		t.Fatalf("expected skill:recall would_repair, got %+v", dry["skill:recall"])
	}
	if dry["skill:delegate-worker"].Status != "up_to_date" {
		t.Fatalf("expected skill:delegate-worker up_to_date, got %+v", dry["skill:delegate-worker"])
	}
	if dry["settings.json"].Status != "up_to_date" {
		t.Fatalf("expected settings.json up_to_date, got %+v", dry["settings.json"])
	}
	if dry["PATH"].Status != "up_to_date" {
		t.Fatalf("expected PATH up_to_date, got %+v", dry["PATH"])
	}
	if dry["howl binary"].Status != "warning" {
		t.Fatalf("expected howl binary warning when missing, got %+v", dry["howl binary"])
	}
	if _, err := os.Stat(filepath.Join(claudeHome, "skills", "recall")); !os.IsNotExist(err) {
		t.Fatalf("dry-run should not restore missing skill")
	}

	// Real repair restores drifted/missing items and verifies integrity.
	rep, err := Repair(Options{
		SrcRepo:      srcRepo,
		ClaudeHome:   claudeHome,
		GeminiConfig: geminiConfig,
		CodexHome:    codexHome,
		HowlBin:      howlBin,
	})
	if err != nil {
		t.Fatal(err)
	}
	got := actionMap(rep.Actions)
	if got["CLAUDE.md"].Status != "repaired" || got["CLAUDE.md"].Backup == "" {
		t.Fatalf("expected CLAUDE.md repaired with backup, got %+v", got["CLAUDE.md"])
	}
	if got["skill:recall"].Status != "repaired" {
		t.Fatalf("expected skill:recall repaired, got %+v", got["skill:recall"])
	}
	if got["skill:delegate-worker"].Status != "up_to_date" {
		t.Fatalf("expected skill:delegate-worker up_to_date, got %+v", got["skill:delegate-worker"])
	}
	cb, _ := os.ReadFile(filepath.Join(claudeHome, "CLAUDE.md"))
	if string(cb) != "# WolfePack Rules\n" {
		t.Fatalf("CLAUDE.md not restored, got %q", string(cb))
	}

	// Second repair is completely idempotent (no repaired items).
	if err := os.WriteFile(howlBin, []byte("shim"), 0o755); err != nil {
		t.Fatal(err)
	}
	rep2, err := Repair(Options{
		SrcRepo:      srcRepo,
		ClaudeHome:   claudeHome,
		GeminiConfig: geminiConfig,
		CodexHome:    codexHome,
		HowlBin:      howlBin,
	})
	if err != nil {
		t.Fatal(err)
	}
	for _, a := range rep2.Actions {
		if a.Status != "up_to_date" {
			t.Errorf("expected all up_to_date on second repair, got %s: %+v", a.Target, a)
		}
	}

	// Invalid settings.json triggers warning without overwriting it.
	if err := os.WriteFile(settingsPath, []byte(`{broken`), 0o644); err != nil {
		t.Fatal(err)
	}
	rep3, err := Repair(Options{
		SrcRepo:    srcRepo,
		ClaudeHome: claudeHome,
	})
	if err != nil {
		t.Fatal(err)
	}
	if actionMap(rep3.Actions)["settings.json"].Status != "warning" {
		t.Fatalf("expected warning for invalid settings.json, got %+v", rep3.Actions)
	}
	sb, _ := os.ReadFile(settingsPath)
	if string(sb) != `{broken` {
		t.Fatalf("repair must never overwrite settings.json")
	}
}

func TestRepairWarnsWhenBinDirNotOnPath(t *testing.T) {
	srcRepo := makeTestRepo(t)
	tmp := t.TempDir()
	claudeHome := filepath.Join(tmp, "claude")
	binDir := filepath.Join(tmp, "not-on-path")
	if err := os.MkdirAll(binDir, 0o755); err != nil {
		t.Fatal(err)
	}
	howlBin := filepath.Join(binDir, "howl")
	if err := os.WriteFile(howlBin, []byte("bin"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", filepath.Join(tmp, "other-bin"))

	rep, err := Repair(Options{
		SrcRepo:    srcRepo,
		ClaudeHome: claudeHome,
		HowlBin:    howlBin,
	})
	if err != nil {
		t.Fatal(err)
	}
	m := actionMap(rep.Actions)
	if m["PATH"].Status != "warning" || !strings.Contains(m["PATH"].Detail, "not on PATH") {
		t.Fatalf("expected PATH warning, got %+v", m["PATH"])
	}
	if m["howl binary"].Status != "up_to_date" {
		t.Fatalf("expected howl binary up_to_date, got %+v", m["howl binary"])
	}
}

func TestUninstallDryRunAndPreservesUserState(t *testing.T) {
	srcRepo := makeTestRepo(t)
	tmp := t.TempDir()
	claudeHome := filepath.Join(tmp, "claude")
	geminiConfig := filepath.Join(tmp, "gemini")
	codexHome := filepath.Join(tmp, "codex")
	memoryDir := filepath.Join(tmp, "wolfepack", "memory")
	userRepoDir := filepath.Join(tmp, "user-repo")
	binDir := filepath.Join(tmp, "bin")

	if _, err := Run(Options{
		SrcRepo:      srcRepo,
		ClaudeHome:   claudeHome,
		GeminiConfig: geminiConfig,
		CodexHome:    codexHome,
	}); err != nil {
		t.Fatal(err)
	}

	// Create user-owned files and unrelated skills that Uninstall must NEVER touch.
	customSkill := filepath.Join(claudeHome, "skills", "my-custom-skill", "SKILL.md")
	codexCustom := filepath.Join(codexHome, "skills", "user-codex-skill", "SKILL.md")
	settingsPath := filepath.Join(claudeHome, "settings.json")
	envPath := filepath.Join(claudeHome, ".env")
	projectsFile := filepath.Join(claudeHome, "projects", "proj-a", "notes.txt")
	claudeMemFile := filepath.Join(claudeHome, "memory", "MEMORY.md")
	wpMemFile := filepath.Join(memoryDir, "MEMORY.md")
	userRepoFile := filepath.Join(userRepoDir, "README.md")
	howlBin := filepath.Join(binDir, "howl.exe")

	for _, f := range []string{customSkill, codexCustom, settingsPath, envPath, projectsFile, claudeMemFile, wpMemFile, userRepoFile, howlBin} {
		if err := os.MkdirAll(filepath.Dir(f), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(f, []byte("keep:"+filepath.Base(f)), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	// Dry-run removes nothing.
	dryRep, err := Uninstall(UninstallOptions{
		SrcRepo:      srcRepo,
		ClaudeHome:   claudeHome,
		GeminiConfig: geminiConfig,
		CodexHome:    codexHome,
		HowlBin:      howlBin,
		RemoveShim:   true,
		RemoveConfig: true,
		DryRun:       true,
	})
	if err != nil {
		t.Fatal(err)
	}
	dry := actionMap(dryRep.Actions)
	if dry["CLAUDE.md"].Status != "would_remove" {
		t.Fatalf("expected CLAUDE.md would_remove, got %+v", dry["CLAUDE.md"])
	}
	if dry["skill:delegate-worker"].Status != "would_remove" {
		t.Fatalf("expected skill:delegate-worker would_remove, got %+v", dry["skill:delegate-worker"])
	}
	if dry["antigravity:plugin"].Status != "would_remove" {
		t.Fatalf("expected antigravity:plugin would_remove, got %+v", dry["antigravity:plugin"])
	}
	if dry["wolfepack.config.yaml"].Status != "would_remove" {
		t.Fatalf("expected wolfepack.config.yaml would_remove, got %+v", dry["wolfepack.config.yaml"])
	}
	if dry["howl binary"].Status != "would_remove" {
		t.Fatalf("expected howl binary would_remove, got %+v", dry["howl binary"])
	}
	// Verify nothing was actually deleted.
	for _, mustExist := range []string{
		filepath.Join(claudeHome, "CLAUDE.md"),
		filepath.Join(claudeHome, "skills", "delegate-worker", "SKILL.md"),
		filepath.Join(geminiConfig, "plugins", "wolfepack", "plugin.json"),
		filepath.Join(codexHome, "skills", "recall", "SKILL.md"),
		filepath.Join(claudeHome, "wolfepack.config.yaml"),
		howlBin,
	} {
		if _, err := os.Stat(mustExist); err != nil {
			t.Fatalf("dry-run deleted %s: %v", mustExist, err)
		}
	}

	// Real uninstall with default RemoveConfig=false and RemoveShim=false.
	rep, err := Uninstall(UninstallOptions{
		SrcRepo:      srcRepo,
		ClaudeHome:   claudeHome,
		GeminiConfig: geminiConfig,
		CodexHome:    codexHome,
		HowlBin:      howlBin,
	})
	if err != nil {
		t.Fatal(err)
	}
	got := actionMap(rep.Actions)
	for _, target := range []string{"CLAUDE.md", "skill:delegate-worker", "skill:recall", "antigravity:plugin", "codex:delegate-worker", "codex:recall"} {
		if got[target].Status != "removed" {
			t.Errorf("expected %s removed, got %+v", target, got[target])
		}
	}
	for _, target := range []string{"wolfepack.config.yaml", "howl binary", "settings.json", ".env", "projects", "memory"} {
		if got[target].Status != "preserved" {
			t.Errorf("expected %s preserved, got %+v", target, got[target])
		}
	}

	// Managed artifacts are gone.
	for _, mustBeGone := range []string{
		filepath.Join(claudeHome, "CLAUDE.md"),
		filepath.Join(claudeHome, "skills", "delegate-worker"),
		filepath.Join(claudeHome, "skills", "recall"),
		filepath.Join(geminiConfig, "plugins", "wolfepack"),
		filepath.Join(codexHome, "skills", "delegate-worker"),
		filepath.Join(codexHome, "skills", "recall"),
	} {
		if _, err := os.Stat(mustBeGone); !os.IsNotExist(err) {
			t.Fatalf("expected %s to be removed", mustBeGone)
		}
	}

	// User-owned state and opt-in items are all intact.
	for _, mustExist := range []string{
		customSkill,
		codexCustom,
		settingsPath,
		envPath,
		projectsFile,
		claudeMemFile,
		wpMemFile,
		userRepoFile,
		filepath.Join(claudeHome, "wolfepack.config.yaml"),
		howlBin,
	} {
		if _, err := os.Stat(mustExist); err != nil {
			t.Fatalf("uninstall removed protected file %s: %v", mustExist, err)
		}
	}

	// Opt-in RemoveConfig + RemoveShim cleans config & shim, still preserving user files.
	rep2, err := Uninstall(UninstallOptions{
		SrcRepo:      srcRepo,
		ClaudeHome:   claudeHome,
		HowlBin:      howlBin,
		RemoveConfig: true,
		RemoveShim:   true,
	})
	if err != nil {
		t.Fatal(err)
	}
	got2 := actionMap(rep2.Actions)
	if got2["wolfepack.config.yaml"].Status != "removed" {
		t.Fatalf("expected config removed with RemoveConfig=true, got %+v", got2["wolfepack.config.yaml"])
	}
	if got2["howl binary"].Status != "removed" {
		t.Fatalf("expected shim removed with RemoveShim=true, got %+v", got2["howl binary"])
	}
	for _, mustExist := range []string{customSkill, settingsPath, envPath, projectsFile, claudeMemFile, wpMemFile, userRepoFile} {
		if _, err := os.Stat(mustExist); err != nil {
			t.Fatalf("opt-in uninstall removed protected file %s: %v", mustExist, err)
		}
	}
}

func TestUninstallWithoutSourceUsesSafeFallback(t *testing.T) {
	tmp := t.TempDir()
	claudeHome := filepath.Join(tmp, "claude")
	customSkill := filepath.Join(claudeHome, "skills", "custom-skill", "SKILL.md")
	if err := os.MkdirAll(filepath.Dir(customSkill), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(customSkill, []byte("keep"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(claudeHome, "CLAUDE.md"), []byte("# Rules\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	// Refuses unexpected non-howl shim path even when RemoveShim=true.
	bogusPath := filepath.Join(tmp, "not-a-shim.exe")
	if err := os.WriteFile(bogusPath, []byte("keep"), 0o644); err != nil {
		t.Fatal(err)
	}

	rep, err := Uninstall(UninstallOptions{
		ClaudeHome: claudeHome,
		HowlBin:    bogusPath,
		RemoveShim: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	got := actionMap(rep.Actions)
	if got["CLAUDE.md"].Status != "removed" {
		t.Fatalf("expected CLAUDE.md removed, got %+v", got["CLAUDE.md"])
	}
	if got["skills"].Status != "skipped" {
		t.Fatalf("expected skills skipped without manifest, got %+v", got["skills"])
	}
	if got["howl binary"].Status != "skipped" {
		t.Fatalf("expected bogus shim path skipped, got %+v", got["howl binary"])
	}
	if _, err := os.Stat(customSkill); err != nil {
		t.Fatalf("custom skill must be preserved when no manifest exists: %v", err)
	}
	if _, err := os.Stat(bogusPath); err != nil {
		t.Fatalf("non-howl binary must be preserved: %v", err)
	}
}
