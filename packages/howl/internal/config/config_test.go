package config

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"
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
	t.Setenv("WOLFE_LOCAL_VLLM_MAX_CONCURRENT", "")
	t.Setenv("WOLFE_LOCAL_VLLM_MAX_BUILDERS", "")
	t.Setenv("WOLFE_LOCAL_VLLM_MAX_REVIEWERS", "")
	t.Setenv("WOLFE_VLLM_CTX_GUARDRAIL_TOKENS", "")
	t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", "")
	base := t.TempDir()
	claudeHome := filepath.Join(base, "claude")
	return Paths{
		HomeDir:             base,
		ClaudeHome:          claudeHome,
		RepoRoot:            filepath.Join(base, "repo"),
		WolfedenCfg:         filepath.Join(claudeHome, "wolfeden.json"),
		FleetPolicyCfg:      filepath.Join(claudeHome, "wolfeden-fleet-policy.json"),
		EngineModeStateFile: filepath.Join(base, "wolfepack", "engine-mode-state.json"),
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

// --- Dynamic Basalt /v1/models discovery ------------------------------------

func TestBasaltBaseURLEnvPrecedence(t *testing.T) {
	t.Setenv("WOLFEPACK_BASALT_URL", "")
	t.Setenv("BASALT_BASE_URL", "")
	t.Setenv("BASALT_URL", "")

	if got := BasaltBaseURL(); got != DefaultBasaltURL {
		t.Errorf("default BasaltBaseURL() = %q, want %q", got, DefaultBasaltURL)
	}
	if got := BasaltModelsURL(); got != DefaultBasaltURL+"/v1/models" {
		t.Errorf("default BasaltModelsURL() = %q, want %q", got, DefaultBasaltURL+"/v1/models")
	}

	t.Setenv("BASALT_URL", "  http://127.0.0.1:9003/V1/  ")
	if got := BasaltBaseURL(); got != "http://127.0.0.1:9003" {
		t.Errorf("BASALT_URL BasaltBaseURL() = %q, want http://127.0.0.1:9003", got)
	}

	t.Setenv("BASALT_BASE_URL", "http://127.0.0.1:9002/v1///")
	if got := BasaltBaseURL(); got != "http://127.0.0.1:9002" {
		t.Errorf("BASALT_BASE_URL BasaltBaseURL() = %q, want http://127.0.0.1:9002", got)
	}

	t.Setenv("WOLFEPACK_BASALT_URL", "http://127.0.0.1:9001//v1/")
	if got := BasaltBaseURL(); got != "http://127.0.0.1:9001" {
		t.Errorf("WOLFEPACK_BASALT_URL BasaltBaseURL() = %q, want http://127.0.0.1:9001", got)
	}
	if got := BasaltModelsURL(); got != "http://127.0.0.1:9001/v1/models" {
		t.Errorf("WOLFEPACK_BASALT_URL BasaltModelsURL() = %q, want http://127.0.0.1:9001/v1/models", got)
	}

	// Whitespace-only or root-only values fall through to the next env var.
	t.Setenv("WOLFEPACK_BASALT_URL", "   ")
	if got := BasaltBaseURL(); got != "http://127.0.0.1:9002" {
		t.Errorf("blank WOLFEPACK_BASALT_URL fell through to %q, want http://127.0.0.1:9002", got)
	}
}

func TestDiscoverBasaltModelsLive(t *testing.T) {
	t.Run("OpenAI data list with duplicates and whitespace", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/v1/models" {
				t.Errorf("unexpected path: %q", r.URL.Path)
			}
			if got := r.Header.Get("Accept"); got != "application/json" {
				t.Errorf("Accept header = %q, want application/json", got)
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[{"id":"qwen4-35b-a3b"},{"id":"  "},{"id":" mistral-5-nano "},{"id":"qwen4-35b-a3b"},{"id":"Mistral-5-Nano"}]}`))
		}))
		defer srv.Close()

		res := DiscoverBasaltModels(srv.URL+"/v1/", 0)
		want := []string{"qwen4-35b-a3b", "mistral-5-nano", "Mistral-5-Nano"}
		if !res.Online || res.Fallback || res.Err != "" {
			t.Fatalf("unexpected status: %+v", res)
		}
		if res.BaseURL != srv.URL || res.ModelsURL != srv.URL+"/v1/models" {
			t.Errorf("URLs = (%q, %q), want (%q, %q)", res.BaseURL, res.ModelsURL, srv.URL, srv.URL+"/v1/models")
		}
		if !reflect.DeepEqual(res.Models, want) {
			t.Errorf("Models = %v, want %v", res.Models, want)
		}
	})

	t.Run("alternate models string list", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"models":["qwen4-35b-a3b"," mistral-5-nano ","","mistral-5-nano"]}`))
		}))
		defer srv.Close()

		res := DiscoverBasaltModels(srv.URL, 0)
		want := []string{"qwen4-35b-a3b", "mistral-5-nano"}
		if !res.Online || res.Fallback || !reflect.DeepEqual(res.Models, want) {
			t.Errorf("res = %+v, want Online=true Fallback=false Models=%v", res, want)
		}
	})

	t.Run("alternate models object list", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"models":[{"id":"alpha"},{"id":"beta"},{"id":"alpha"}]}`))
		}))
		defer srv.Close()

		res := DiscoverBasaltModels(srv.URL, 0)
		want := []string{"alpha", "beta"}
		if !res.Online || res.Fallback || !reflect.DeepEqual(res.Models, want) {
			t.Errorf("res = %+v, want Online=true Fallback=false Models=%v", res, want)
		}
	})

	t.Run("empty valid JSON list stays online with nil models", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[]}`))
		}))
		defer srv.Close()

		res := DiscoverBasaltModels(srv.URL, 0)
		if !res.Online || res.Fallback || res.Models != nil {
			t.Errorf("res = %+v, want Online=true Fallback=false Models=nil", res)
		}
	})
}

func TestDiscoverBasaltModelsCached(t *testing.T) {
	t.Cleanup(InvalidateBasaltModelsCache)
	InvalidateBasaltModelsCache()

	var hits1 atomic.Int32
	srv1 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits1.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[{"id":"qwen4-35b-a3b"},{"id":"mistral-5-nano"}]}`))
	}))
	defer srv1.Close()

	var hits2 atomic.Int32
	srv2 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits2.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"data":[{"id":"other-model"}]}`))
	}))
	defer srv2.Close()

	t.Setenv("WOLFEPACK_BASALT_URL", srv1.URL)
	t.Setenv("BASALT_BASE_URL", "")
	t.Setenv("BASALT_URL", "")

	res1 := DiscoverBasaltModelsCached(false, 0)
	if res1.FromCache || !res1.Online || hits1.Load() != 1 {
		t.Fatalf("first fetch = %+v, hits1=%d; want FromCache=false Online=true hits=1", res1, hits1.Load())
	}
	// Mutating caller copy must not corrupt cached result.
	res1.Models[0] = "mutated"

	res2 := DiscoverBasaltModelsCached(false, 0)
	if !res2.FromCache || !res2.Online || hits1.Load() != 1 {
		t.Errorf("cached fetch = %+v, hits1=%d; want FromCache=true Online=true hits=1", res2, hits1.Load())
	}
	if !reflect.DeepEqual(res2.Models, []string{"qwen4-35b-a3b", "mistral-5-nano"}) {
		t.Errorf("cached models mutated: %v", res2.Models)
	}

	res3 := DiscoverBasaltModelsCached(true, 0)
	if res3.FromCache || hits1.Load() != 2 {
		t.Errorf("force refresh = %+v, hits1=%d; want FromCache=false hits=2", res3, hits1.Load())
	}

	InvalidateBasaltModelsCache()
	res4 := DiscoverBasaltModelsCached(false, 0)
	if res4.FromCache || hits1.Load() != 3 {
		t.Errorf("post-invalidate fetch = %+v, hits1=%d; want FromCache=false hits=3", res4, hits1.Load())
	}

	t.Setenv("WOLFEPACK_BASALT_URL", srv2.URL)
	res5 := DiscoverBasaltModelsCached(false, 0)
	if res5.FromCache || hits1.Load() != 3 || hits2.Load() != 1 {
		t.Errorf("URL-change fetch = %+v, hits1=%d hits2=%d; want FromCache=false hits1=3 hits2=1", res5, hits1.Load(), hits2.Load())
	}
	if !reflect.DeepEqual(res5.Models, []string{"other-model"}) {
		t.Errorf("res5.Models = %v, want [other-model]", res5.Models)
	}
}

func TestDiscoverBasaltModelsOfflineAndTimeoutFallback(t *testing.T) {
	wantFallback := []string{"qwen4-35b-a3b"}

	t.Run("connection refused", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
		closedURL := srv.URL
		srv.Close()

		res := DiscoverBasaltModels(closedURL, 0)
		if res.Online || !res.Fallback || res.Err == "" {
			t.Errorf("res = %+v, want Online=false Fallback=true non-empty Err", res)
		}
		if !reflect.DeepEqual(res.Models, wantFallback) {
			t.Errorf("Models = %v, want %v", res.Models, wantFallback)
		}
		res.Models[0] = "tampered"
		if DefaultBasaltStaticModels[0] != "qwen4-35b-a3b" {
			t.Errorf("DefaultBasaltStaticModels was mutated: %v", DefaultBasaltStaticModels)
		}
	})

	t.Run("HTTP 500", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			http.Error(w, "boom", http.StatusInternalServerError)
		}))
		defer srv.Close()

		res := DiscoverBasaltModels(srv.URL, 0)
		if res.Online || !res.Fallback || res.Err == "" || !reflect.DeepEqual(res.Models, wantFallback) {
			t.Errorf("res = %+v, want fallback %v", res, wantFallback)
		}
	})

	t.Run("malformed JSON", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{not-json`))
		}))
		defer srv.Close()

		res := DiscoverBasaltModels(srv.URL, 0)
		if res.Online || !res.Fallback || res.Err == "" || !reflect.DeepEqual(res.Models, wantFallback) {
			t.Errorf("res = %+v, want fallback %v", res, wantFallback)
		}
	})

	t.Run("timeout", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			select {
			case <-time.After(800 * time.Millisecond):
				w.Header().Set("Content-Type", "application/json")
				_, _ = w.Write([]byte(`{"data":[{"id":"too-late"}]}`))
			case <-r.Context().Done():
			}
		}))
		defer srv.Close()

		start := time.Now()
		res := DiscoverBasaltModels(srv.URL, 120*time.Millisecond)
		elapsed := time.Since(start)
		if elapsed >= 500*time.Millisecond {
			t.Errorf("timeout took %v, want < 500ms", elapsed)
		}
		if res.Online || !res.Fallback || res.Err == "" || !reflect.DeepEqual(res.Models, wantFallback) {
			t.Errorf("res = %+v, want fallback %v", res, wantFallback)
		}
	})
}

func TestDiscoverBasaltRouteKeysAndResolveModel(t *testing.T) {
	t.Run("online with qwen4 and mistral", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[{"id":"qwen4-35b-a3b"},{"id":"mistral-5-nano"}]}`))
		}))
		defer srv.Close()

		routes, online := DiscoverBasaltRouteKeys(srv.URL, 0)
		if !online {
			t.Fatal("DiscoverBasaltRouteKeys online = false, want true")
		}
		if routes["local-basalt"] != "basalt/qwen4-35b-a3b" {
			t.Errorf("routes[local-basalt] = %q, want basalt/qwen4-35b-a3b", routes["local-basalt"])
		}
		if routes["mistral-5-nano"] != "basalt/mistral-5-nano" {
			t.Errorf("routes[mistral-5-nano] = %q, want basalt/mistral-5-nano", routes["mistral-5-nano"])
		}
		if routes["basalt/mistral-5-nano"] != "basalt/mistral-5-nano" {
			t.Errorf("routes[basalt/mistral-5-nano] = %q, want basalt/mistral-5-nano", routes["basalt/mistral-5-nano"])
		}
		if _, leaked := BuiltinRouteKeys["mistral-5-nano"]; leaked {
			t.Error("BuiltinRouteKeys must not be mutated by DiscoverBasaltRouteKeys")
		}

		cases := []struct {
			input      string
			wantModel  string
			wantOnline bool
			wantOK     bool
		}{
			{"basalt/mistral-5-nano", "basalt/mistral-5-nano", true, true},
			{"Basalt/MISTRAL-5-NANO", "basalt/mistral-5-nano", true, true},
			{"mistral-5-nano", "basalt/mistral-5-nano", true, true},
			{"local-basalt", "basalt/qwen4-35b-a3b", true, true},
			{"  basalt/qwen4-35b-a3b  ", "basalt/qwen4-35b-a3b", true, true},
			{"basalt/not-served", "", true, false},
			{"qwen4", "", true, false},
			{"helium", "", true, false},
			{"", "", true, false},
		}
		for _, tc := range cases {
			got, on, ok := ResolveBasaltModel(tc.input, srv.URL, 0)
			if got != tc.wantModel || on != tc.wantOnline || ok != tc.wantOK {
				t.Errorf("ResolveBasaltModel(%q) = (%q, %v, %v), want (%q, %v, %v)",
					tc.input, got, on, ok, tc.wantModel, tc.wantOnline, tc.wantOK)
			}
		}
	})

	t.Run("online without default qwen4 uses first model for local-basalt", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"data":[{"id":"custom-model"}]}`))
		}))
		defer srv.Close()

		routes, online := DiscoverBasaltRouteKeys(srv.URL, 0)
		if !online || routes["local-basalt"] != "basalt/custom-model" {
			t.Errorf("routes = %v (online=%v), want local-basalt -> basalt/custom-model", routes, online)
		}
		got, on, ok := ResolveBasaltModel("local-basalt", srv.URL, 0)
		if got != "basalt/custom-model" || !on || !ok {
			t.Errorf("ResolveBasaltModel(local-basalt) = (%q, %v, %v), want (basalt/custom-model, true, true)", got, on, ok)
		}
	})

	t.Run("offline fallback", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
		closedURL := srv.URL
		srv.Close()

		routes, online := DiscoverBasaltRouteKeys(closedURL, 0)
		if online {
			t.Error("offline DiscoverBasaltRouteKeys online = true, want false")
		}
		if routes["local-basalt"] != "basalt/qwen4-35b-a3b" || routes["qwen4-35b-a3b"] != "basalt/qwen4-35b-a3b" {
			t.Errorf("offline routes = %v", routes)
		}

		cases := []struct {
			input     string
			wantModel string
			wantOK    bool
		}{
			{"local-basalt", "basalt/qwen4-35b-a3b", true},
			{"basalt/qwen4-35b-a3b", "basalt/qwen4-35b-a3b", true},
			{"basalt/qwen4-35b-a3b-nvfp4", "basalt/Qwen4-35B-A3B-NVFP4", true},
			{"basalt/Qwen4-35B-A3B-NVFP4", "basalt/Qwen4-35B-A3B-NVFP4", true},
			{"basalt/mistral-5-nano", "", false},
			{"mistral-5-nano", "", false},
			{"qwen4", "", false},
		}
		for _, tc := range cases {
			got, on, ok := ResolveBasaltModel(tc.input, closedURL, 0)
			if got != tc.wantModel || on || ok != tc.wantOK {
				t.Errorf("offline ResolveBasaltModel(%q) = (%q, %v, %v), want (%q, false, %v)",
					tc.input, got, on, ok, tc.wantModel, tc.wantOK)
			}
		}
	})
}

// --- Engine mode presets & dynamic vLLM slot caps (wp-vvg.2) ----------------

func TestResolvePathsEngineModeStateFile(t *testing.T) {
	base := t.TempDir()
	custom := filepath.Join(base, "custom-engine-mode.json")
	t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", custom)
	paths, err := ResolvePaths(base, filepath.Join(base, "claude"))
	if err != nil {
		t.Fatalf("ResolvePaths: %v", err)
	}
	if paths.EngineModeStateFile != custom {
		t.Errorf("EngineModeStateFile = %q, want %q", paths.EngineModeStateFile, custom)
	}

	t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", "")
	paths2, err := ResolvePaths(base, filepath.Join(base, "claude"))
	if err != nil {
		t.Fatalf("ResolvePaths default: %v", err)
	}
	wantSuffix := filepath.Join(".wolfepack", "engine-mode-state.json")
	if paths2.EngineModeStateFile == "" || filepath.Base(paths2.EngineModeStateFile) != "engine-mode-state.json" {
		t.Errorf("default EngineModeStateFile = %q, want ending in %q", paths2.EngineModeStateFile, wantSuffix)
	}
}

func TestReadEngineModeNormalization(t *testing.T) {
	cases := []struct {
		raw      string
		wantMode string
		wantExp  bool
	}{
		{`{"mode":"quality"}`, EngineModeQuality, true},
		{`{"mode":" BASALT "}`, EngineModeQuality, true},
		{`{"mode":"local-basalt"}`, EngineModeQuality, true},
		{`{"mode":"performance"}`, EngineModePerformance, true},
		{`{"mode":"vllm"}`, EngineModePerformance, true},
		{`{"mode":"LOCAL-VLLM"}`, EngineModePerformance, true},
		{`{"mode":"unknown"}`, EngineModeQuality, false},
		{`{}`, EngineModeQuality, false},
		{`{not-json`, EngineModeQuality, false},
	}
	for _, tc := range cases {
		paths := basaltTestPaths(t)
		writeFile(t, paths.EngineModeStateFile, tc.raw)
		mode, exp := ReadEngineMode(paths)
		if mode != tc.wantMode || exp != tc.wantExp {
			t.Errorf("ReadEngineMode(%s) = (%q, %v), want (%q, %v)", tc.raw, mode, exp, tc.wantMode, tc.wantExp)
		}
	}

	// Missing file -> quality, false.
	paths := basaltTestPaths(t)
	if mode, exp := ReadEngineMode(paths); mode != EngineModeQuality || exp {
		t.Errorf("missing file ReadEngineMode = (%q, %v), want (quality, false)", mode, exp)
	}

	// Empty struct field falls back to WOLFEPACK_ENGINE_MODE_STATE_FILE env var.
	envFile := filepath.Join(t.TempDir(), "state.json")
	writeFile(t, envFile, `{"mode":"performance"}`)
	t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", envFile)
	mode, exp := ReadEngineMode(Paths{})
	if mode != EngineModePerformance || !exp {
		t.Errorf("env fallback ReadEngineMode = (%q, %v), want (performance, true)", mode, exp)
	}
}

func TestReadLocalBasaltCapConfigPerformanceAndQualityModes(t *testing.T) {
	t.Run("quality default metadata", func(t *testing.T) {
		paths := basaltTestPaths(t)
		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.EngineMode != EngineModeQuality || cfg.EngineModeExplicit {
			t.Errorf("mode = %q explicit=%v, want quality false", cfg.EngineMode, cfg.EngineModeExplicit)
		}
		if cfg.ActiveLocalModel != "local-basalt" || cfg.ContextWindow != BasaltContextWindowTokens {
			t.Errorf("model=%q ctx=%d, want local-basalt / 262144", cfg.ActiveLocalModel, cfg.ContextWindow)
		}
		if cfg.ContextGuardrailTokens != 0 || cfg.MaxNumSeqs != 0 || cfg.SpilloverStrategy != "active_plan" {
			t.Errorf("unexpected quality fields: %+v", cfg)
		}
	})

	t.Run("performance ignores basalt_pup_cap=4 and uses vLLM defaults 6/5/2", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, paths.EngineModeStateFile, `{"mode":"performance"}`)
		writeFile(t, filepath.Join(paths.ClaudeHome, "wolfepack.config.yaml"),
			"LOCAL_BASALT_MAX_CONCURRENT_PUPS: 3\nLOCAL_BASALT_MAX_BUILDERS: 2\n")
		writeFile(t, paths.FleetPolicyCfg,
			`{"basalt_pup_cap": 4, "max_basalt_builders": 2, "max_basalt_reviewers": 1, "allow_openrouter_spillover": false, "builder_spillover_policy": "queue", "spillover_model": "deepseek"}`)
		t.Setenv("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "2")

		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.EngineMode != EngineModePerformance || !cfg.EngineModeExplicit {
			t.Errorf("mode = %q explicit=%v, want performance true", cfg.EngineMode, cfg.EngineModeExplicit)
		}
		if cfg.MaxConcurrent != DefaultLocalVLLMMaxConcurrent || cfg.MaxBuilders != DefaultLocalVLLMMaxBuilders || cfg.MaxReviewers != DefaultLocalVLLMMaxReviewers {
			t.Errorf("vLLM caps = %d/%d/%d, want 6/5/2 (basalt caps must not clamp vLLM)", cfg.MaxConcurrent, cfg.MaxBuilders, cfg.MaxReviewers)
		}
		if cfg.ActiveLocalModel != "local-vllm" || cfg.ContextWindow != VLLMContextWindowTokens {
			t.Errorf("model=%q ctx=%d, want local-vllm / 65536", cfg.ActiveLocalModel, cfg.ContextWindow)
		}
		if cfg.ContextGuardrailTokens != DefaultVLLMContextGuardrailTokens || cfg.MaxNumSeqs != VLLMMaxNumSeqs || cfg.SpilloverStrategy != "optional_burst" {
			t.Errorf("unexpected performance fields: %+v", cfg)
		}
		// Spillover settings are still loaded from fleet_policy.
		if cfg.AllowOpenRouterSpillover || cfg.SpilloverModel != "deepseek" {
			t.Errorf("spillover settings not loaded: allow=%v model=%q", cfg.AllowOpenRouterSpillover, cfg.SpilloverModel)
		}
	})

	t.Run("performance honors vllm overrides and clamps to [1, 8]", func(t *testing.T) {
		paths := basaltTestPaths(t)
		writeFile(t, paths.EngineModeStateFile, `{"mode":"vllm"}`)
		writeFile(t, paths.WolfedenCfg, `{"vllm_pup_cap": 7, "max_vllm_builders": 6, "max_vllm_reviewers": 3}`)
		cfg := ReadLocalBasaltCapConfig(paths)
		if cfg.MaxConcurrent != 7 || cfg.MaxBuilders != 6 || cfg.MaxReviewers != 3 || cfg.Source != "wolfeden_json" {
			t.Errorf("wolfeden vllm cfg = %+v, want 7/6/3 wolfeden_json", cfg)
		}

		writeFile(t, paths.FleetPolicyCfg, `{"vllm_pup_cap": 12, "max_vllm_builders": 9, "max_vllm_reviewers": 4}`)
		cfg2 := ReadLocalBasaltCapConfig(paths)
		if cfg2.MaxConcurrent != 8 || cfg2.MaxBuilders != 8 || cfg2.MaxReviewers != 4 || cfg2.Source != "fleet_policy" {
			t.Errorf("fleet vllm clamped cfg = %+v, want 8/8/4 fleet_policy", cfg2)
		}

		t.Setenv("WOLFE_LOCAL_VLLM_MAX_CONCURRENT", "5")
		t.Setenv("WOLFE_LOCAL_VLLM_MAX_BUILDERS", "4")
		t.Setenv("WOLFE_LOCAL_VLLM_MAX_REVIEWERS", "2")
		t.Setenv("WOLFE_VLLM_CTX_GUARDRAIL_TOKENS", "42000")
		cfg3 := ReadLocalBasaltCapConfig(paths)
		if cfg3.MaxConcurrent != 5 || cfg3.MaxBuilders != 4 || cfg3.MaxReviewers != 2 || cfg3.Source != "env" {
			t.Errorf("env vllm cfg = %+v, want 5/4/2 env", cfg3)
		}
		if cfg3.ContextGuardrailTokens != 42000 {
			t.Errorf("ContextGuardrailTokens = %d, want 42000", cfg3.ContextGuardrailTokens)
		}

		// Out-of-range guardrail env values are ignored.
		t.Setenv("WOLFE_VLLM_CTX_GUARDRAIL_TOKENS", "500")
		if cfg4 := ReadLocalBasaltCapConfig(paths); cfg4.ContextGuardrailTokens != DefaultVLLMContextGuardrailTokens {
			t.Errorf("too-low guardrail = %d, want default %d", cfg4.ContextGuardrailTokens, DefaultVLLMContextGuardrailTokens)
		}
		t.Setenv("WOLFE_VLLM_CTX_GUARDRAIL_TOKENS", "90000")
		if cfg5 := ReadLocalBasaltCapConfig(paths); cfg5.ContextGuardrailTokens != DefaultVLLMContextGuardrailTokens {
			t.Errorf("too-high guardrail = %d, want default %d", cfg5.ContextGuardrailTokens, DefaultVLLMContextGuardrailTokens)
		}
	})
}

func TestBuiltinRouteKeysAntigravityProNativeAgy(t *testing.T) {
	want := map[string]string{
		"antigravity-pro":     "gemini-4-neon-high",
		"gemini-4-neon":       "gemini-4-neon-high",
		"gemini-4-neon-low":   "gemini-4-neon-low",
		"gemini-4-neon-medium": "gemini-4-neon-medium",
		"gemini-4-neon-high":  "gemini-4-neon-high",
		"gemini-4-neon-xhigh": "gemini-4-neon-xhigh",
	}
	for key, expected := range want {
		got, ok := BuiltinRouteKeys[key]
		if !ok {
			t.Errorf("BuiltinRouteKeys missing %q", key)
			continue
		}
		if got != expected {
			t.Errorf("BuiltinRouteKeys[%q] = %q, want %q", key, got, expected)
		}
		if strings.HasPrefix(strings.ToLower(got), "openrouter/") {
			t.Errorf("BuiltinRouteKeys[%q] = %q must never route via OpenRouter cash billing", key, got)
		}
	}
}
