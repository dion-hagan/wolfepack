package installer

import (
	"os"
	"path/filepath"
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
