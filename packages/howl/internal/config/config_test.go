package config

import (
	"os"
	"path/filepath"
	"reflect"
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

// --- Local-basalt cap policy ------------------------------------------------

// basaltTestPaths builds a fully isolated Paths rooted at a temp dir and
// clears every cap-related env var, so each layer test controls exactly the
// files it writes and never touches the real home.
func basaltTestPaths(t *testing.T) Paths {
	t.Helper()
	t.Setenv("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "")
	t.Setenv("LOCAL_BASALT_MAX_CONCURRENT_PUPS", "")
	t.Setenv("WOLFE_LOCAL_BASALT_MAX_BUILDERS", "")
	t.Setenv("WOLFE_LOCAL_BASALT_MAX_REVIEWERS", "")
	t.Setenv("WOLFE_LOCAL_BASALT_WAIT_SECONDS", "")
	base := t.TempDir()
	claudeHome := filepath.Join(base, "claude")
	return Paths{
		HomeDir:        base,
		ClaudeHome:     claudeHome,
		RepoRoot:       filepath.Join(base, "repo"),
		WolfedenCfg:    filepath.Join(claudeHome, "wolfeden.json"),
		FleetPolicyCfg: filepath.Join(claudeHome, "wolfeden-fleet-policy.json"),
	}
}

func TestReadLocalBasaltCapConfigDefaults(t *testing.T) {
	paths := basaltTestPaths(t)

	cfg := ReadLocalBasaltCapConfig(paths)
	if cfg.MaxConcurrent != DefaultLocalBasaltMaxConcurrent {
		t.Errorf("MaxConcurrent = %d, want %d", cfg.MaxConcurrent, DefaultLocalBasaltMaxConcurrent)
	}
	if DefaultLocalBasaltMaxConcurrent != 4 {
		t.Errorf("DefaultLocalBasaltMaxConcurrent = %d, want 4", DefaultLocalBasaltMaxConcurrent)
	}
	if !cfg.AllowOpenRouterSpillover {
		t.Error("AllowOpenRouterSpillover = false, want true by default")
	}
	if cfg.SpilloverModel != "helium" {
		t.Errorf("SpilloverModel = %q, want helium", cfg.SpilloverModel)
	}
	if !reflect.DeepEqual(cfg.SpilloverChain, DefaultSpilloverChain) {
		t.Errorf("SpilloverChain = %v, want %v", cfg.SpilloverChain, DefaultSpilloverChain)
	}
	if cfg.AntigravitySpilloverMaxPct != DefaultAntigravitySpilloverMaxPct {
		t.Errorf("AntigravitySpilloverMaxPct = %v, want %v", cfg.AntigravitySpilloverMaxPct, DefaultAntigravitySpilloverMaxPct)
	}
	if cfg.Source != "default" {
		t.Errorf("Source = %q, want default", cfg.Source)
	}
	if got := cfg.EffectiveSpilloverChain(); !reflect.DeepEqual(got, []string{"helium", "qwen4", "deepseek", "glm"}) {
		t.Errorf("EffectiveSpilloverChain() = %v, want [helium qwen4 deepseek glm]", got)
	}
}

func TestReadLocalBasaltCapConfigYAMLLayer(t *testing.T) {
	t.Run("global wolfepack.config.yaml sets the cap, tolerating comments", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml"),
			"# fleet settings\nLOCAL_BASALT_MAX_CONCURRENT_PUPS: 6  # protects the RTX 5090 Slot 2 KV cache\nAGENT_LIMIT: 3\n")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 6 || cfg.Source != "config_yaml" {
			t.Errorf("cap = %d (source %q), want 6 (config_yaml)", cfg.MaxConcurrent, cfg.Source)
		}
	})

	t.Run("repo override uses the max_local_basalt_pups spelling", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, filepath.Join(paths.RepoRoot, "wolfepack.config.yaml"),
			"max_local_basalt_pups: 3\n")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 3 || cfg.Source != "config_yaml" {
			t.Errorf("cap = %d (source %q), want 3 (config_yaml)", cfg.MaxConcurrent, cfg.Source)
		}
	})

	t.Run("the repo yaml wins over the global yaml", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml"),
			"LOCAL_BASALT_MAX_CONCURRENT_PUPS: 6\n")
		writeFile(t, filepath.Join(paths.RepoRoot, "wolfepack.config.yaml"),
			"LOCAL_BASALT_MAX_CONCURRENT_PUPS: 9\n")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 9 {
			t.Errorf("cap = %d, want 9 (the repo file overrides the global file)", cfg.MaxConcurrent)
		}
	})
}

func TestReadLocalBasaltCapConfigWolfedenOverridesYAML(t *testing.T) {
	newEnv := func(t *testing.T) Paths {
		t.Helper()
		paths := basaltTestPaths(t)
		writeFile(t, filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml"),
			"LOCAL_BASALT_MAX_CONCURRENT_PUPS: 6\n")
		return paths
	}

	t.Run("wolfeden.json beats the yaml layer", func(t *testing.T) {
		paths := newEnv(t)
		writeFile(t, paths.WolfedenCfg, `{"local_basalt_max_concurrent_pups": 5}`)

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 5 || cfg.Source != "wolfeden_json" {
			t.Errorf("cap = %d (source %q), want 5 (wolfeden_json)", cfg.MaxConcurrent, cfg.Source)
		}
	})

	t.Run("alternate wolfeden.json spellings are accepted", func(t *testing.T) {
		paths := newEnv(t)
		writeFile(t, paths.WolfedenCfg, `{"max_local_basalt_pups": 7}`)
		if cfg := ReadLocalBasaltCapConfig(paths); cfg.MaxConcurrent != 7 {
			t.Errorf("max_local_basalt_pups: cap = %d, want 7", cfg.MaxConcurrent)
		}

		paths = basaltTestPaths(t)
		writeFile(t, paths.WolfedenCfg, `{"basalt_pup_cap": 8}`)
		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 8 || cfg.Source != "wolfeden_json" {
			t.Errorf("basalt_pup_cap: cap = %d (source %q), want 8 (wolfeden_json)", cfg.MaxConcurrent, cfg.Source)
		}
	})

	t.Run("a non-positive wolfeden.json value keeps the yaml cap", func(t *testing.T) {
		paths := newEnv(t)
		writeFile(t, paths.WolfedenCfg, `{"local_basalt_max_concurrent_pups": 0}`)

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 6 || cfg.Source != "config_yaml" {
			t.Errorf("cap = %d (source %q), want 6 (config_yaml): 0 must not zero the cap", cfg.MaxConcurrent, cfg.Source)
		}
	})
}

func TestReadLocalBasaltCapConfigFleetPolicyOverrides(t *testing.T) {
	t.Run("fleet policy beats wolfeden.json and loads every spillover field", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, paths.WolfedenCfg, `{"basalt_pup_cap": 5}`)
		writeFile(t, paths.FleetPolicyCfg, `{"basalt_pup_cap": 3, "allow_openrouter_spillover": false, "spillover_model": "deepseek", "spillover_chain": ["glm", "qwen4"]}`)

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 3 || cfg.Source != "fleet_policy" {
			t.Errorf("cap = %d (source %q), want 3 (fleet_policy)", cfg.MaxConcurrent, cfg.Source)
		}
		if cfg.AllowOpenRouterSpillover {
			t.Error("AllowOpenRouterSpillover = true, want false")
		}
		if cfg.SpilloverModel != "deepseek" {
			t.Errorf("SpilloverModel = %q, want deepseek", cfg.SpilloverModel)
		}
		if !reflect.DeepEqual(cfg.SpilloverChain, []string{"glm", "qwen4"}) {
			t.Errorf("SpilloverChain = %v, want [glm qwen4]", cfg.SpilloverChain)
		}
		if got := cfg.EffectiveSpilloverChain(); !reflect.DeepEqual(got, []string{"deepseek", "glm", "qwen4"}) {
			t.Errorf("EffectiveSpilloverChain() = %v, want [deepseek glm qwen4]", got)
		}
	})

	t.Run("spillover can be re-enabled explicitly", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, paths.FleetPolicyCfg, `{"allow_openrouter_spillover": true}`)

		cfg := ReadLocalBasaltCapConfig(paths)
		if !cfg.AllowOpenRouterSpillover {
			t.Error("AllowOpenRouterSpillover = false, want true")
		}
	})

	t.Run("an invalid fleet cap keeps the lower layer", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, paths.WolfedenCfg, `{"basalt_pup_cap": 5}`)
		writeFile(t, paths.FleetPolicyCfg, `{"basalt_pup_cap": 0}`)

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 5 || cfg.Source != "wolfeden_json" {
			t.Errorf("cap = %d (source %q), want 5 (wolfeden_json)", cfg.MaxConcurrent, cfg.Source)
		}
	})

	t.Run("chain entries are trimmed, blanks and non-strings dropped", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, paths.FleetPolicyCfg, `{"spillover_model": "deepseek", "spillover_chain": ["glm", "", 42, " qwen4 ", "glm"]}`)

		cfg := ReadLocalBasaltCapConfig(paths)
		// The loading layer trims and filters; deduplication happens in
		// EffectiveSpilloverChain, so the raw chain keeps its duplicate.
		if !reflect.DeepEqual(cfg.SpilloverChain, []string{"glm", "qwen4", "glm"}) {
			t.Errorf("SpilloverChain = %v, want [glm qwen4 glm]", cfg.SpilloverChain)
		}
		if got := cfg.EffectiveSpilloverChain(); !reflect.DeepEqual(got, []string{"deepseek", "glm", "qwen4"}) {
			t.Errorf("EffectiveSpilloverChain() = %v, want [deepseek glm qwen4]", got)
		}
	})
}

func TestReadLocalBasaltCapConfigEnvWins(t *testing.T) {
	t.Run("WOLFE_LOCAL_BASALT_MAX_CONCURRENT beats every file layer", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml"),
			"LOCAL_BASALT_MAX_CONCURRENT_PUPS: 6\n")
		writeFile(t, paths.FleetPolicyCfg, `{"basalt_pup_cap": 3}`)
		t.Setenv("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "9")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 9 || cfg.Source != "env" {
			t.Errorf("cap = %d (source %q), want 9 (env)", cfg.MaxConcurrent, cfg.Source)
		}
	})

	t.Run("the legacy env key is read when the new one is unset", func(t *testing.T) {
		paths := basaltTestPaths(t)
		t.Setenv("LOCAL_BASALT_MAX_CONCURRENT_PUPS", "7")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 7 || cfg.Source != "env" {
			t.Errorf("cap = %d (source %q), want 7 (env)", cfg.MaxConcurrent, cfg.Source)
		}
	})

	t.Run("an unparseable WOLFE_ value falls through to the legacy key", func(t *testing.T) {
		paths := basaltTestPaths(t)
		t.Setenv("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "abc")
		t.Setenv("LOCAL_BASALT_MAX_CONCURRENT_PUPS", "7")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 7 || cfg.Source != "env" {
			t.Errorf("cap = %d (source %q), want 7 (env)", cfg.MaxConcurrent, cfg.Source)
		}
	})
}

func TestReadLocalBasaltCapConfigInvalidAndClampedValues(t *testing.T) {
	t.Run("invalid and zero env values are safely ignored", func(t *testing.T) {
		for _, bad := range []string{"0", "-3", "abc", "  "} {
			paths := basaltTestPaths(t)
			writeFile(t, paths.FleetPolicyCfg, `{"basalt_pup_cap": 3}`)
			t.Setenv("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", bad)

			cfg := ReadLocalBasaltCapConfig(paths)
			if cfg.MaxConcurrent != 3 || cfg.Source != "fleet_policy" {
				t.Errorf("env %q: cap = %d (source %q), want 3 (fleet_policy) kept", bad, cfg.MaxConcurrent, cfg.Source)
			}
		}
	})

	t.Run("env values above the ceiling clamp to it", func(t *testing.T) {
		paths := basaltTestPaths(t)
		t.Setenv("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "20")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != MaxLocalBasaltConcurrent || cfg.Source != "env" {
			t.Errorf("cap = %d (source %q), want %d (env)", cfg.MaxConcurrent, cfg.Source, MaxLocalBasaltConcurrent)
		}
		if MaxLocalBasaltConcurrent != 12 {
			t.Errorf("MaxLocalBasaltConcurrent = %d, want 12", MaxLocalBasaltConcurrent)
		}
	})

	t.Run("an out-of-range yaml value clamps instead of disabling the cap", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml"),
			"LOCAL_BASALT_MAX_CONCURRENT_PUPS: 99\n")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 12 || cfg.Source != "config_yaml" {
			t.Errorf("cap = %d (source %q), want 12 (config_yaml)", cfg.MaxConcurrent, cfg.Source)
		}
	})

	t.Run("a zero yaml value keeps the default cap", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml"),
			"LOCAL_BASALT_MAX_CONCURRENT_PUPS: 0\n")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != DefaultLocalBasaltMaxConcurrent || cfg.Source != "default" {
			t.Errorf("cap = %d (source %q), want 4 (default) kept", cfg.MaxConcurrent, cfg.Source)
		}
	})

	t.Run("an oversized wolfeden.json value clamps", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, paths.WolfedenCfg, `{"local_basalt_max_concurrent_pups": 50}`)

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 12 || cfg.Source != "wolfeden_json" {
			t.Errorf("cap = %d (source %q), want 12 (wolfeden_json)", cfg.MaxConcurrent, cfg.Source)
		}
	})
}

func TestEffectiveSpilloverChain(t *testing.T) {
	t.Run("a zero config still yields the default chain", func(t *testing.T) {
		var cfg LocalBasaltCapConfig
		if got := cfg.EffectiveSpilloverChain(); !reflect.DeepEqual(got, []string{"helium", "qwen4", "deepseek", "glm"}) {
			t.Errorf("chain = %v, want [helium qwen4 deepseek glm]", got)
		}
	})

	t.Run("the preferred model leads and duplicates drop", func(t *testing.T) {
		cfg := LocalBasaltCapConfig{SpilloverModel: "glm"}
		if got := cfg.EffectiveSpilloverChain(); !reflect.DeepEqual(got, []string{"glm", "helium", "qwen4", "deepseek"}) {
			t.Errorf("chain = %v, want [glm helium qwen4 deepseek]", got)
		}
	})

	t.Run("entries are trimmed, blanks dropped, order preserved", func(t *testing.T) {
		cfg := LocalBasaltCapConfig{SpilloverModel: " deepseek ", SpilloverChain: []string{"glm", "", "glm", " qwen4 "}}
		if got := cfg.EffectiveSpilloverChain(); !reflect.DeepEqual(got, []string{"deepseek", "glm", "qwen4"}) {
			t.Errorf("chain = %v, want [deepseek glm qwen4]", got)
		}
	})

	t.Run("an empty preferred model falls back to helium ahead of the chain", func(t *testing.T) {
		cfg := LocalBasaltCapConfig{SpilloverChain: []string{"glm"}}
		if got := cfg.EffectiveSpilloverChain(); !reflect.DeepEqual(got, []string{"helium", "glm"}) {
			t.Errorf("chain = %v, want [helium glm]", got)
		}
	})

	t.Run("the receiver is not mutated", func(t *testing.T) {
		cfg := LocalBasaltCapConfig{SpilloverModel: "glm", SpilloverChain: []string{"qwen4"}}
		_ = cfg.EffectiveSpilloverChain()
		if cfg.SpilloverModel != "glm" || !reflect.DeepEqual(cfg.SpilloverChain, []string{"qwen4"}) {
			t.Errorf("config mutated by EffectiveSpilloverChain: %+v", cfg)
		}
	})

	t.Run("env overrides spillover model, chain, and antigravity quota ceiling", func(t *testing.T) {
		paths := basaltTestPaths(t)
		t.Setenv("WOLFE_LOCAL_BASALT_SPILLOVER_MODEL", "deepseek")
		t.Setenv("WOLFE_LOCAL_BASALT_SPILLOVER_CHAIN", "deepseek,glm")
		t.Setenv("ANTIGRAVITY_SPILLOVER_MAX_PCT", "82.5")
		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.SpilloverModel != "deepseek" {
			t.Errorf("SpilloverModel = %q, want deepseek", cfg.SpilloverModel)
		}
		if !reflect.DeepEqual(cfg.EffectiveSpilloverChain(), []string{"deepseek", "glm"}) {
			t.Errorf("EffectiveSpilloverChain() = %v, want [deepseek glm]", cfg.EffectiveSpilloverChain())
		}
		if cfg.AntigravitySpilloverMaxPct != 82.5 {
			t.Errorf("AntigravitySpilloverMaxPct = %v, want 82.5", cfg.AntigravitySpilloverMaxPct)
		}
	})
}

func TestReadLocalBasaltRoleCapsAndQueueDefaults(t *testing.T) {
	t.Run("defaults are 2B/2R with queue-first builder policy", func(t *testing.T) {
		paths := basaltTestPaths(t)
		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxBuilders != 2 || cfg.MaxReviewers != 2 {
			t.Errorf("role caps = %dB/%dR, want 2B/2R", cfg.MaxBuilders, cfg.MaxReviewers)
		}
		if cfg.BuilderSpilloverPolicy != "queue" {
			t.Errorf("BuilderSpilloverPolicy = %q, want queue", cfg.BuilderSpilloverPolicy)
		}
	})

	t.Run("fleet policy and env override role caps and wait seconds", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, paths.FleetPolicyCfg, `{"max_basalt_builders": 3, "max_basalt_reviewers": 1, "builder_spillover_policy": "spillover"}`)
		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxBuilders != 3 || cfg.MaxReviewers != 1 || cfg.BuilderSpilloverPolicy != "spillover" {
			t.Errorf("fleet policy cfg = %+v, want 3B/1R spillover", cfg)
		}

		t.Setenv("WOLFE_LOCAL_BASALT_MAX_BUILDERS", "1")
		t.Setenv("WOLFE_LOCAL_BASALT_MAX_REVIEWERS", "3")
		t.Setenv("WOLFE_LOCAL_BASALT_WAIT_SECONDS", "12")
		cfgEnv := ReadLocalBasaltCapConfig(paths)
		if cfgEnv.MaxBuilders != 1 || cfgEnv.MaxReviewers != 3 || cfgEnv.WaitSeconds != 12 {
			t.Errorf("env override cfg = %+v, want 1B/3R wait=12", cfgEnv)
		}
	})
}
