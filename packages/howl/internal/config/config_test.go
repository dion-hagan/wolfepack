package config

import (
	"os"
	"path/filepath"
	"testing"
)

// writeFile is a tiny hermetic helper: t.Fatal on any failure.
func writeFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", filepath.Dir(path), err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
}

// makeRepo lays down the two markers isWolfePackRoot() looks for.
func makeRepo(t *testing.T, root string) {
	t.Helper()
	writeFile(t, filepath.Join(root, "CLAUDE.md"), "# fake\n")
	writeFile(t, filepath.Join(root, "packages", "wolfeden", "server.py"), "# fake\n")
}

func TestResolvePaths_WorktreeUsesMainRepoRunsDir(t *testing.T) {
	t.Setenv("WOLFE_PACK_RUNS_DIR", "")

	base := t.TempDir()
	mainRepo := filepath.Join(base, "wolfepack")
	wtRepo := filepath.Join(base, "wolfepack-wt", "feat1")
	claudeTmp := filepath.Join(base, "claudehome")

	makeRepo(t, mainRepo)
	makeRepo(t, wtRepo)
	// The worktree's gitdir points into the main repo's .git/worktrees/<name>.
	if err := os.MkdirAll(filepath.Join(mainRepo, ".git", "worktrees", "feat1"), 0o755); err != nil {
		t.Fatalf("mkdir worktrees: %v", err)
	}
	writeFile(t, filepath.Join(wtRepo, ".git"),
		"gitdir: "+filepath.Join(mainRepo, ".git", "worktrees", "feat1")+"\n")

	paths, err := ResolvePaths(wtRepo, claudeTmp)
	if err != nil {
		t.Fatalf("ResolvePaths: %v", err)
	}
	if paths.RepoRoot != wtRepo {
		t.Errorf("RepoRoot = %q, want %q", paths.RepoRoot, wtRepo)
	}
	want := filepath.Join(mainRepo, "packages", "packrun", "runs")
	if paths.RunsDir != want {
		t.Errorf("RunsDir = %q, want %q", paths.RunsDir, want)
	}
}

func TestResolvePaths_WorktreeRelativeGitdir(t *testing.T) {
	t.Setenv("WOLFE_PACK_RUNS_DIR", "")

	base := t.TempDir()
	mainRepo := filepath.Join(base, "main")
	wtRepo := filepath.Join(base, "wt")

	makeRepo(t, mainRepo)
	makeRepo(t, wtRepo)
	if err := os.MkdirAll(filepath.Join(mainRepo, ".git", "worktrees", "feat2"), 0o755); err != nil {
		t.Fatalf("mkdir worktrees: %v", err)
	}
	// Relative gitdir, resolved against the worktree root.
	writeFile(t, filepath.Join(wtRepo, ".git"),
		"gitdir: "+filepath.Join("..", "main", ".git", "worktrees", "feat2")+"\n")

	paths, err := ResolvePaths(wtRepo, filepath.Join(base, "claudehome"))
	if err != nil {
		t.Fatalf("ResolvePaths: %v", err)
	}
	if paths.RepoRoot != wtRepo {
		t.Errorf("RepoRoot = %q, want %q", paths.RepoRoot, wtRepo)
	}
	want := filepath.Join(mainRepo, "packages", "packrun", "runs")
	if paths.RunsDir != want {
		t.Errorf("RunsDir = %q, want %q", paths.RunsDir, want)
	}
}

func TestResolvePaths_StandaloneRepoUsesOwnRunsDir(t *testing.T) {
	t.Setenv("WOLFE_PACK_RUNS_DIR", "")

	base := t.TempDir()
	repo := filepath.Join(base, "wolfepack")
	makeRepo(t, repo)
	if err := os.MkdirAll(filepath.Join(repo, ".git"), 0o755); err != nil {
		t.Fatalf("mkdir .git: %v", err)
	}

	paths, err := ResolvePaths(repo, filepath.Join(base, "claudehome"))
	if err != nil {
		t.Fatalf("ResolvePaths: %v", err)
	}
	if paths.RepoRoot != repo {
		t.Errorf("RepoRoot = %q, want %q", paths.RepoRoot, repo)
	}
	want := filepath.Join(repo, "packages", "packrun", "runs")
	if paths.RunsDir != want {
		t.Errorf("RunsDir = %q, want %q", paths.RunsDir, want)
	}
}

func TestResolvePaths_EnvRunsDirOverride(t *testing.T) {
	base := t.TempDir()
	repo := filepath.Join(base, "wolfepack")
	makeRepo(t, repo)
	if err := os.MkdirAll(filepath.Join(repo, ".git"), 0o755); err != nil {
		t.Fatalf("mkdir .git: %v", err)
	}
	custom := filepath.Join(base, "elsewhere", "runs")
	t.Setenv("WOLFE_PACK_RUNS_DIR", "  "+custom+"  ")

	paths, err := ResolvePaths(repo, filepath.Join(base, "claudehome"))
	if err != nil {
		t.Fatalf("ResolvePaths: %v", err)
	}
	if paths.RunsDir != custom {
		t.Errorf("RunsDir = %q, want %q", paths.RunsDir, custom)
	}
}

func TestReadLowSpendConfig(t *testing.T) {
	base := t.TempDir()

	// A global-scope config with Low-Spend and Maintenance on.
	globalPath := filepath.Join(base, "global.json")
	writeFile(t, globalPath, `{"low_spend_mode": true, "low_spend_scope": "global", "maintenance_mode": true}`)
	cfg := ReadLowSpendConfig(globalPath)
	if !cfg.LowSpend || cfg.Scope != "global" || !cfg.Maintenance {
		t.Errorf("global config = %+v, want LowSpend/Maintenance true and scope global", cfg)
	}

	// A legacy config without low_spend_scope keeps the global behaviour.
	legacyPath := filepath.Join(base, "legacy.json")
	writeFile(t, legacyPath, `{"low_spend_mode": true, "maintenance_mode": true}`)
	cfg = ReadLowSpendConfig(legacyPath)
	if !cfg.LowSpend || cfg.Scope != "" || !cfg.Maintenance {
		t.Errorf("legacy config = %+v, want LowSpend/Maintenance true and empty scope", cfg)
	}

	// A standby-only exhaustion suppresses Maintenance and normalises the
	// scope, active platform and exhausted platform lists (trimmed,
	// lowercased, deduplicated; non-strings skipped).
	standbyPath := filepath.Join(base, "standby.json")
	writeFile(t, standbyPath, `{"low_spend_mode": true, "low_spend_scope": " STANDBY_EXHAUSTED ", "low_spend_active_platform": " Antigravity ", "low_spend_exhausted_platforms": [" Claude ", "claude", "codex", 42], "maintenance_mode": true}`)
	cfg = ReadLowSpendConfig(standbyPath)
	if !cfg.LowSpend || cfg.Scope != "standby_exhausted" || cfg.ActivePlatform != "antigravity" {
		t.Errorf("standby config = %+v, want LowSpend true, scope standby_exhausted, active platform antigravity", cfg)
	}
	if len(cfg.ExhaustedPlatforms) != 2 || cfg.ExhaustedPlatforms[0] != "claude" || cfg.ExhaustedPlatforms[1] != "codex" {
		t.Errorf("exhausted platforms = %v, want [claude codex]", cfg.ExhaustedPlatforms)
	}
	if cfg.Maintenance {
		t.Errorf("maintenance mode must be suppressed outside the global scope, got %+v", cfg)
	}

	// Maintenance stays off when low_spend_mode itself is off (legacy rule).
	offPath := filepath.Join(base, "off.json")
	writeFile(t, offPath, `{"low_spend_mode": false, "maintenance_mode": true}`)
	cfg = ReadLowSpendConfig(offPath)
	if cfg.LowSpend || cfg.Maintenance {
		t.Errorf("config = %+v, want both flags false when low_spend_mode is off", cfg)
	}

	// A missing or unreadable file yields the zero config, never an error.
	cfg = ReadLowSpendConfig(filepath.Join(base, "missing.json"))
	if cfg.LowSpend || cfg.Maintenance || cfg.Scope != "" || cfg.ActivePlatform != "" || cfg.ExhaustedPlatforms != nil {
		t.Errorf("missing file config = %+v, want zero value", cfg)
	}
	badPath := filepath.Join(base, "bad.json")
	writeFile(t, badPath, `{not json`)
	cfg = ReadLowSpendConfig(badPath)
	if cfg.LowSpend || cfg.Maintenance || cfg.Scope != "" || cfg.ActivePlatform != "" || cfg.ExhaustedPlatforms != nil {
		t.Errorf("bad JSON config = %+v, want zero value", cfg)
	}
}

func TestReadLowSpendFlagsDelegatesScopedConfig(t *testing.T) {
	base := t.TempDir()

	writeFile(t, filepath.Join(base, "legacy.json"), `{"low_spend_mode": true, "maintenance_mode": true}`)
	lowSpend, maintenance := ReadLowSpendFlags(filepath.Join(base, "legacy.json"))
	if !lowSpend || !maintenance {
		t.Errorf("legacy flags = (%v, %v), want (true, true)", lowSpend, maintenance)
	}

	writeFile(t, filepath.Join(base, "global.json"), `{"low_spend_mode": true, "low_spend_scope": "global", "maintenance_mode": true}`)
	lowSpend, maintenance = ReadLowSpendFlags(filepath.Join(base, "global.json"))
	if !lowSpend || !maintenance {
		t.Errorf("global flags = (%v, %v), want (true, true)", lowSpend, maintenance)
	}

	writeFile(t, filepath.Join(base, "standby.json"), `{"low_spend_mode": true, "low_spend_scope": "standby_exhausted", "low_spend_exhausted_platforms": ["claude"], "maintenance_mode": true}`)
	lowSpend, maintenance = ReadLowSpendFlags(filepath.Join(base, "standby.json"))
	if lowSpend || maintenance {
		t.Errorf("standby flags = (%v, %v), want (false, false): a scoped exhaustion is not global Low-Spend", lowSpend, maintenance)
	}

	writeFile(t, filepath.Join(base, "none.json"), `{"low_spend_mode": true, "low_spend_scope": "none"}`)
	lowSpend, maintenance = ReadLowSpendFlags(filepath.Join(base, "none.json"))
	if lowSpend || maintenance {
		t.Errorf("none-scope flags = (%v, %v), want (false, false)", lowSpend, maintenance)
	}

	lowSpend, maintenance = ReadLowSpendFlags(filepath.Join(base, "missing.json"))
	if lowSpend || maintenance {
		t.Errorf("missing-file flags = (%v, %v), want (false, false)", lowSpend, maintenance)
	}
}
