package installer

import (
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"
	"time"
)

func snapshotTree(t *testing.T, root string) map[string]string {
	t.Helper()
	snap := map[string]string{}
	err := filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(root, p)
		if err != nil {
			return err
		}
		rel = filepath.ToSlash(rel)
		if d.IsDir() {
			snap[rel+"/"] = "<dir>"
			return nil
		}
		b, err := os.ReadFile(p)
		if err != nil {
			return err
		}
		snap[rel] = string(b)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return snap
}

func seedLegacyHome(t *testing.T, home string) map[string]string {
	t.Helper()
	files := map[string]string{
		".claude/CLAUDE.md":                                     "# Old unmanaged rules\n",
		".claude/skills/delegate-worker/SKILL.md":               "old delegate skill\n",
		".claude/skills/custom-user-skill/SKILL.md":             "keep custom skill\n",
		".claude/settings.json":                                 `{"theme":"dark","custom":true}`,
		".claude/.env":                                          "ANTHROPIC_API_KEY=secret-claude\n",
		".claude/projects/demo/notes.md":                        "user project notes\n",
		".gemini/config/plugins/wolfepack/plugin.json":          `{"name":"wolfepack","version":"0.9.0"}`,
		".gemini/config/plugins/wolfepack/skills/recall/SKILL.md": "old ag recall\n",
		".gemini/antigravity/skills/legacy-ag/SKILL.md":         "legacy ag skill\n",
		".codex/skills/delegate-worker/SKILL.md":                "old codex delegate\n",
		".wolfepack/memory/RULES.md":                            "# Standing Rules - NEVER OVERWRITE\n",
		".wolfepack/.env":                                       "OPENROUTER_API_KEY=secret-wp\n",
		".wolfepack/config.yaml":                                "MANAGER_NAME: OldWolf\n",
		".wolfepack/wolfeden.json":                              `{"port":4100}`,
		".wolfepack/install.json":                               `{"legacy":true}`,
		"my-project/README.md":                                  "# My User Repo\n",
	}
	for rel, content := range files {
		full := filepath.Join(home, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return files
}

func TestMigrateDetectsLegacyAndDryRunDoesNotMutate(t *testing.T) {
	srcRepo := makeTestRepo(t)
	home := filepath.Join(t.TempDir(), "home")
	seedLegacyHome(t, home)

	before := snapshotTree(t, home)
	fixedNow := time.Date(2026, 12, 30, 15, 30, 45, 0, time.UTC)

	rep, err := Migrate(MigrateOptions{
		HomeDir: home,
		SrcRepo: srcRepo,
		DryRun:  true,
		Now:     func() time.Time { return fixedNow },
	})
	if err != nil {
		t.Fatalf("Migrate dry-run failed: %v", err)
	}
	if !rep.DryRun {
		t.Fatalf("expected DryRun=true")
	}
	if rep.HasStamp {
		t.Fatalf("expected HasStamp=false for legacy home")
	}
	wantBackup := filepath.Join(home, ".wolfepack", "backups", "migrate-20261230-153045")
	if rep.BackupDir != wantBackup {
		t.Fatalf("BackupDir = %q, want %q", rep.BackupDir, wantBackup)
	}

	// Verify all four providers were detected.
	providers := map[string]bool{}
	for _, d := range rep.Detected {
		providers[d.Provider] = true
	}
	for _, want := range []string{"claude", "antigravity", "codex", "wolfepack"} {
		if !providers[want] {
			t.Errorf("expected provider %q in detected artifacts, got %+v", want, rep.Detected)
		}
	}

	// Verify protected paths are listed in Preserved.
	preservedSet := map[string]bool{}
	for _, p := range rep.Preserved {
		preservedSet[filepath.Clean(p)] = true
	}
	for _, want := range []string{
		filepath.Join(home, ".wolfepack", "memory", "RULES.md"),
		filepath.Join(home, ".wolfepack", ".env"),
		filepath.Join(home, ".claude", "settings.json"),
		filepath.Join(home, ".claude", ".env"),
		filepath.Join(home, ".claude", "projects"),
	} {
		if !preservedSet[filepath.Clean(want)] {
			t.Errorf("expected %s in Preserved, got %v", want, rep.Preserved)
		}
	}

	// Verify zero filesystem mutation on dry-run.
	after := snapshotTree(t, home)
	if !reflect.DeepEqual(before, after) {
		var diffs []string
		for k, v := range before {
			if after[k] != v {
				diffs = append(diffs, "changed/removed: "+k)
			}
		}
		for k := range after {
			if _, ok := before[k]; !ok {
				diffs = append(diffs, "added: "+k)
			}
		}
		sort.Strings(diffs)
		t.Fatalf("dry-run mutated filesystem: %v", diffs)
	}
}

func TestMigrateCreatesBackupSyncsAndStrictlyPreservesUserFiles(t *testing.T) {
	srcRepo := makeTestRepo(t)
	home := filepath.Join(t.TempDir(), "home")
	seeded := seedLegacyHome(t, home)
	fixedNow := time.Date(2026, 12, 30, 16, 0, 0, 0, time.UTC)

	rep, err := Migrate(MigrateOptions{
		HomeDir: home,
		SrcRepo: srcRepo,
		DryRun:  false,
		Now:     func() time.Time { return fixedNow },
	})
	if err != nil {
		t.Fatalf("Migrate failed: %v", err)
	}
	if rep.DryRun {
		t.Fatalf("expected DryRun=false")
	}

	wantBackup := filepath.Join(home, ".wolfepack", "backups", "migrate-20261230-160000")
	if rep.BackupDir != wantBackup {
		t.Fatalf("BackupDir = %q, want %q", rep.BackupDir, wantBackup)
	}

	// Verify legacy artifacts were backed up with their pre-migration contents.
	backupChecks := map[string]string{
		"claude/CLAUDE.md":                                     seeded[".claude/CLAUDE.md"],
		"claude/skills/delegate-worker/SKILL.md":               seeded[".claude/skills/delegate-worker/SKILL.md"],
		"claude/skills/custom-user-skill/SKILL.md":             seeded[".claude/skills/custom-user-skill/SKILL.md"],
		"antigravity/plugins/wolfepack/plugin.json":            seeded[".gemini/config/plugins/wolfepack/plugin.json"],
		"antigravity/antigravity/skills/legacy-ag/SKILL.md":    seeded[".gemini/antigravity/skills/legacy-ag/SKILL.md"],
		"codex/skills/delegate-worker/SKILL.md":                seeded[".codex/skills/delegate-worker/SKILL.md"],
		"wolfepack/config.yaml":                                seeded[".wolfepack/config.yaml"],
		"wolfepack/wolfeden.json":                              seeded[".wolfepack/wolfeden.json"],
		"wolfepack/install.json":                               seeded[".wolfepack/install.json"],
	}
	for rel, want := range backupChecks {
		p := filepath.Join(wantBackup, filepath.FromSlash(rel))
		got, err := os.ReadFile(p)
		if err != nil {
			t.Errorf("missing backup file %s: %v", p, err)
			continue
		}
		if string(got) != want {
			t.Errorf("backup %s = %q, want %q", rel, string(got), want)
		}
	}

	// Verify managed files were synced from srcRepo.
	gotRules, err := os.ReadFile(filepath.Join(home, ".claude", "CLAUDE.md"))
	if err != nil {
		t.Fatal(err)
	}
	if string(gotRules) != "# WolfePack Rules\n" {
		t.Fatalf("CLAUDE.md not synced, got %q", string(gotRules))
	}
	gotSkill, err := os.ReadFile(filepath.Join(home, ".claude", "skills", "delegate-worker", "SKILL.md"))
	if err != nil {
		t.Fatal(err)
	}
	if string(gotSkill) != "delegate v1\n" {
		t.Fatalf("delegate-worker skill not synced, got %q", string(gotSkill))
	}
	gotAG, err := os.ReadFile(filepath.Join(home, ".gemini", "config", "plugins", "wolfepack", "skills", "recall", "SKILL.md"))
	if err != nil {
		t.Fatal(err)
	}
	if string(gotAG) != "recall v1\n" {
		t.Fatalf("antigravity recall skill not synced, got %q", string(gotAG))
	}
	gotCodex, err := os.ReadFile(filepath.Join(home, ".codex", "skills", "delegate-worker", "SKILL.md"))
	if err != nil {
		t.Fatal(err)
	}
	if string(gotCodex) != "delegate v1\n" {
		t.Fatalf("codex delegate-worker skill not synced, got %q", string(gotCodex))
	}

	// Verify protected user-owned files are strictly preserved byte-for-byte.
	protectedChecks := []string{
		".wolfepack/memory/RULES.md",
		".wolfepack/.env",
		".claude/settings.json",
		".claude/.env",
		".claude/projects/demo/notes.md",
		".claude/skills/custom-user-skill/SKILL.md",
		"my-project/README.md",
	}
	for _, rel := range protectedChecks {
		full := filepath.Join(home, filepath.FromSlash(rel))
		got, err := os.ReadFile(full)
		if err != nil {
			t.Fatalf("protected file missing %s: %v", rel, err)
		}
		if string(got) != seeded[rel] {
			t.Fatalf("protected file %s altered: got %q, want %q", rel, string(got), seeded[rel])
		}
	}

	// Verify install stamp was written.
	stampPath := filepath.Join(home, ".wolfepack", MigrateStampFile)
	stampBytes, err := os.ReadFile(stampPath)
	if err != nil {
		t.Fatalf("install stamp missing: %v", err)
	}
	if !strings.Contains(string(stampBytes), "1.2.3") {
		t.Fatalf("install stamp missing version 1.2.3: %s", string(stampBytes))
	}

	// Verify subsequent Migrate run is clean/idempotent (no detections, no new backup).
	secondNow := fixedNow.Add(5 * time.Minute)
	rep2, err := Migrate(MigrateOptions{
		HomeDir: home,
		SrcRepo: srcRepo,
		Now:     func() time.Time { return secondNow },
	})
	if err != nil {
		t.Fatalf("second Migrate failed: %v", err)
	}
	if !rep2.HasStamp {
		t.Fatalf("expected HasStamp=true on second run")
	}
	if len(rep2.Detected) != 0 {
		t.Fatalf("expected 0 detected artifacts on clean second run, got %+v", rep2.Detected)
	}
	if rep2.BackupDir != "" {
		t.Fatalf("expected empty BackupDir when nothing detected, got %q", rep2.BackupDir)
	}

	// Simulate drift after stamp: CLAUDE.md edited locally.
	if err := os.WriteFile(filepath.Join(home, ".claude", "CLAUDE.md"), []byte("# Drifted\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	thirdNow := fixedNow.Add(10 * time.Minute)
	rep3, err := Migrate(MigrateOptions{
		HomeDir: home,
		SrcRepo: srcRepo,
		Now:     func() time.Time { return thirdNow },
	})
	if err != nil {
		t.Fatalf("third Migrate failed: %v", err)
	}
	if len(rep3.Detected) != 1 || rep3.Detected[0].Provider != "claude" || rep3.Detected[0].Kind != "rules" {
		t.Fatalf("expected only drifted CLAUDE.md detected, got %+v", rep3.Detected)
	}
	driftedBak, err := os.ReadFile(filepath.Join(rep3.BackupDir, "claude", "CLAUDE.md"))
	if err != nil {
		t.Fatalf("expected drifted CLAUDE.md backup: %v", err)
	}
	if string(driftedBak) != "# Drifted\n" {
		t.Fatalf("drifted backup content = %q, want %q", string(driftedBak), "# Drifted\n")
	}
}

func TestMigrateBackupOnlyWithoutSourceAndValidation(t *testing.T) {
	if _, err := Migrate(MigrateOptions{}); err == nil {
		t.Fatal("expected error for empty HomeDir")
	}

	home := filepath.Join(t.TempDir(), "home")
	if _, err := Migrate(MigrateOptions{HomeDir: home, SrcRepo: filepath.Join(t.TempDir(), "missing")}); err == nil {
		t.Fatal("expected error for missing CLAUDE.md in SrcRepo")
	}

	seedLegacyHome(t, home)
	fixedNow := time.Date(2026, 12, 30, 17, 0, 0, 0, time.UTC)
	rep, err := Migrate(MigrateOptions{
		HomeDir: home,
		Now:     func() time.Time { return fixedNow },
	})
	if err != nil {
		t.Fatalf("backup-only Migrate failed: %v", err)
	}
	if len(rep.Detected) == 0 || rep.BackupDir == "" {
		t.Fatalf("expected detections and backup dir in backup-only mode: %+v", rep)
	}
	if _, err := os.Stat(filepath.Join(home, ".wolfepack", MigrateStampFile)); !os.IsNotExist(err) {
		t.Fatalf("backup-only mode must not write install stamp")
	}
	// Protected RULES.md untouched.
	rules, err := os.ReadFile(filepath.Join(home, ".wolfepack", "memory", "RULES.md"))
	if err != nil || string(rules) != "# Standing Rules - NEVER OVERWRITE\n" {
		t.Fatalf("RULES.md altered or missing: err=%v content=%q", err, string(rules))
	}
}
