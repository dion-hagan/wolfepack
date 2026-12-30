package installer

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"time"
)

// Options configures `howl install`.
type Options struct {
	SrcRepo      string
	ClaudeHome   string
	GeminiConfig string // Optional: sync Antigravity plugin (~/.gemini/config/plugins/wolfepack)
	CodexHome    string // Optional: sync Codex skills (~/.codex/skills)
	HowlBin      string
	Only         string // "", "skills", "claude-md", "config", "self"
	DryRun       bool
	InstallBin   bool
}

// ItemAction records what happened (or would happen) for one installed component.
type ItemAction struct {
	Target string `json:"target"`
	Status string `json:"status"` // up_to_date, installed, updated, repaired, removed, preserved, warning, skipped, would_install, would_update, would_repair, would_remove
	Detail string `json:"detail"`
	Backup string `json:"backup,omitempty"`
}

// Report summarizes an install or repair run.
type Report struct {
	SourceRepo string       `json:"source_repo"`
	ClaudeHome string       `json:"claude_home"`
	DryRun     bool         `json:"dry_run"`
	Actions    []ItemAction `json:"actions"`
}

// UninstallOptions configures `howl uninstall`.
type UninstallOptions struct {
	SrcRepo      string // Optional: scopes skill removal to skills shipped by this repo
	ClaudeHome   string
	GeminiConfig string // Optional: remove ~/.gemini/config/plugins/wolfepack
	CodexHome    string // Optional: remove WolfePack-managed skills from ~/.codex/skills
	HowlBin      string // Optional: remove the howl binary/shim when RemoveShim is true
	RemoveShim   bool   // Opt-in: remove HowlBin
	RemoveConfig bool   // Opt-in: also remove wolfepack.config.yaml (never .env, settings.json, or memory)
	DryRun       bool   // Preview actions without deleting any files
}

// UninstallReport summarizes an uninstall run.
type UninstallReport struct {
	ClaudeHome string       `json:"claude_home"`
	DryRun     bool         `json:"dry_run"`
	Actions    []ItemAction `json:"actions"`
}

// Run safely installs CLAUDE.md, skills/*, wolfepack.config.yaml (never overwriting),
// and optionally the `howl` binary itself, using SHA-256 verification and backups.
func Run(opts Options) (Report, error) {
	rep := Report{
		SourceRepo: opts.SrcRepo,
		ClaudeHome: opts.ClaudeHome,
		DryRun:     opts.DryRun,
	}
	stamp := time.Now().Format("20060102-150405")

	if opts.Only != "self" {
		if opts.SrcRepo == "" {
			return rep, fmt.Errorf("wolfepack repo root not found; pass --repo <path>")
		}
		if _, err := os.Stat(filepath.Join(opts.SrcRepo, "CLAUDE.md")); err != nil {
			return rep, fmt.Errorf("CLAUDE.md not found in %s", opts.SrcRepo)
		}
		if !opts.DryRun {
			if err := os.MkdirAll(filepath.Join(opts.ClaudeHome, "skills"), 0o755); err != nil {
				return rep, err
			}
		}
	}

	want := func(section string) bool {
		return opts.Only == "" || opts.Only == section
	}

	// 1. CLAUDE.md
	if want("claude-md") && opts.Only != "self" {
		src := filepath.Join(opts.SrcRepo, "CLAUDE.md")
		dst := filepath.Join(opts.ClaudeHome, "CLAUDE.md")
		act, err := syncFile(src, dst, stamp, opts.DryRun)
		if err != nil {
			return rep, err
		}
		act.Target = "CLAUDE.md"
		rep.Actions = append(rep.Actions, act)
	}

	// 2. skills/*
	if want("skills") && opts.Only != "self" {
		skillsRoot := filepath.Join(opts.SrcRepo, "skills")
		entries, err := os.ReadDir(skillsRoot)
		if err != nil && !os.IsNotExist(err) {
			return rep, err
		}
		for _, entry := range entries {
			if !entry.IsDir() {
				continue
			}
			name := entry.Name()
			srcDir := filepath.Join(skillsRoot, name)
			dstDir := filepath.Join(opts.ClaudeHome, "skills", name)
			act, err := syncSkillDir(srcDir, dstDir, opts.ClaudeHome, name, stamp, opts.DryRun)
			if err != nil {
				return rep, err
			}
			rep.Actions = append(rep.Actions, act)
		}

		// 2b. Antigravity plugin (~/.gemini/config/plugins/wolfepack)
		if opts.GeminiConfig != "" {
			pluginRoot := filepath.Join(opts.GeminiConfig, "plugins", "wolfepack")
			agActions, err := syncAntigravityPlugin(opts.SrcRepo, pluginRoot, entries, stamp, opts.DryRun)
			if err != nil {
				return rep, err
			}
			rep.Actions = append(rep.Actions, agActions...)
		}

		// 2c. Codex CLI (~/.codex/skills)
		if opts.CodexHome != "" {
			for _, entry := range entries {
				if !entry.IsDir() || strings.HasPrefix(entry.Name(), ".") {
					continue
				}
				name := entry.Name()
				srcDir := filepath.Join(skillsRoot, name)
				dstDir := filepath.Join(opts.CodexHome, "skills", name)
				act, err := syncSkillDir(srcDir, dstDir, opts.CodexHome, name, stamp, opts.DryRun)
				if err != nil {
					return rep, err
				}
				act.Target = "codex:" + name
				rep.Actions = append(rep.Actions, act)
			}
		}
	}

	// 3. wolfepack.config.yaml (never overwrite)
	if want("config") && opts.Only != "self" {
		srcCfg := filepath.Join(opts.SrcRepo, "config.example.yaml")
		dstCfg := filepath.Join(opts.ClaudeHome, "wolfepack.config.yaml")
		if _, err := os.Stat(dstCfg); err == nil {
			rep.Actions = append(rep.Actions, ItemAction{
				Target: "wolfepack.config.yaml",
				Status: "up_to_date",
				Detail: "exists; left alone",
			})
		} else if _, err := os.Stat(srcCfg); err == nil {
			if opts.DryRun {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "wolfepack.config.yaml",
					Status: "would_install",
					Detail: "would install example config -> " + dstCfg,
				})
			} else {
				if err := copyFile(srcCfg, dstCfg); err != nil {
					return rep, err
				}
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "wolfepack.config.yaml",
					Status: "installed",
					Detail: "installed example -> " + dstCfg,
				})
			}
		}
	}

	// 4. Optional `howl` binary install to user PATH dir.
	if (opts.InstallBin || opts.Only == "self") && opts.HowlBin != "" {
		exe, err := os.Executable()
		if err == nil {
			if filepath.Clean(exe) == filepath.Clean(opts.HowlBin) {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "howl binary",
					Status: "up_to_date",
					Detail: "running directly from " + opts.HowlBin,
				})
			} else {
				act, err := syncFileSimple(exe, opts.HowlBin, opts.DryRun)
				if err != nil {
					return rep, err
				}
				act.Target = "howl binary"
				if runtime.GOOS != "windows" && !opts.DryRun {
					_ = os.Chmod(opts.HowlBin, 0o755)
				}
				rep.Actions = append(rep.Actions, act)
			}
		}
	}

	return rep, nil
}

// Repair idempotently re-syncs managed WolfePack rules, skills, optional plugin/codex
// targets, config (without overwriting), and optional howl binary, then verifies
// SHA-256/tree-hash integrity plus read-only settings.json and PATH/shim health.
func Repair(opts Options) (Report, error) {
	rep, err := Run(opts)
	if err != nil {
		return rep, err
	}

	for i := range rep.Actions {
		switch rep.Actions[i].Status {
		case "installed":
			rep.Actions[i].Status = "repaired"
			rep.Actions[i].Detail = "restored missing item: " + rep.Actions[i].Detail
		case "updated":
			rep.Actions[i].Status = "repaired"
			rep.Actions[i].Detail = "repaired drifted item: " + rep.Actions[i].Detail
		case "would_install":
			rep.Actions[i].Status = "would_repair"
			rep.Actions[i].Detail = "missing; " + rep.Actions[i].Detail
		case "would_update":
			rep.Actions[i].Status = "would_repair"
			rep.Actions[i].Detail = "drifted; " + rep.Actions[i].Detail
		}
	}

	want := func(section string) bool {
		return opts.Only == "" || opts.Only == section
	}

	if !opts.DryRun && opts.Only != "self" {
		if err := verifySyncedIntegrity(opts, want); err != nil {
			return rep, err
		}
	}

	// Read-only settings.json integrity check (never modified by repair).
	if opts.ClaudeHome != "" {
		settingsPath := filepath.Join(opts.ClaudeHome, "settings.json")
		if b, readErr := os.ReadFile(settingsPath); readErr == nil {
			if json.Valid(b) {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "settings.json",
					Status: "up_to_date",
					Detail: "valid JSON; left untouched",
				})
			} else {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "settings.json",
					Status: "warning",
					Detail: "invalid JSON at " + settingsPath + "; left untouched (manual fix required)",
				})
			}
		}
	}

	// Read-only shim and PATH check when HowlBin is configured.
	if opts.HowlBin != "" {
		binDir := filepath.Dir(opts.HowlBin)
		if dirInPath(binDir) {
			rep.Actions = append(rep.Actions, ItemAction{
				Target: "PATH",
				Status: "up_to_date",
				Detail: binDir + " is on PATH",
			})
		} else {
			rep.Actions = append(rep.Actions, ItemAction{
				Target: "PATH",
				Status: "warning",
				Detail: binDir + " is not on PATH",
			})
		}
		if !opts.InstallBin && opts.Only != "self" {
			if info, statErr := os.Stat(opts.HowlBin); statErr == nil && !info.IsDir() {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "howl binary",
					Status: "up_to_date",
					Detail: "present at " + opts.HowlBin,
				})
			} else {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "howl binary",
					Status: "warning",
					Detail: "shim missing at " + opts.HowlBin + " (re-run with --self to install)",
				})
			}
		}
	}

	return rep, nil
}

func verifySyncedIntegrity(opts Options, want func(string) bool) error {
	if want("claude-md") {
		src := filepath.Join(opts.SrcRepo, "CLAUDE.md")
		dst := filepath.Join(opts.ClaudeHome, "CLAUDE.md")
		srcHash, err := fileSHA256(src)
		if err != nil {
			return fmt.Errorf("verify CLAUDE.md source: %w", err)
		}
		dstHash, err := fileSHA256(dst)
		if err != nil {
			return fmt.Errorf("verify CLAUDE.md destination: %w", err)
		}
		if srcHash != dstHash {
			return fmt.Errorf("integrity mismatch for CLAUDE.md after repair")
		}
	}
	if want("skills") {
		skillsRoot := filepath.Join(opts.SrcRepo, "skills")
		entries, err := os.ReadDir(skillsRoot)
		if err != nil && !os.IsNotExist(err) {
			return err
		}
		for _, entry := range entries {
			if !entry.IsDir() {
				continue
			}
			name := entry.Name()
			srcDir := filepath.Join(skillsRoot, name)
			srcHash, err := TreeHash(srcDir)
			if err != nil {
				return fmt.Errorf("verify skill %s source: %w", name, err)
			}
			dstDir := filepath.Join(opts.ClaudeHome, "skills", name)
			dstHash, err := TreeHash(dstDir)
			if err != nil {
				return fmt.Errorf("verify skill %s destination: %w", name, err)
			}
			if srcHash != dstHash {
				return fmt.Errorf("integrity mismatch for skill:%s after repair", name)
			}
			if !strings.HasPrefix(name, ".") {
				if opts.GeminiConfig != "" {
					agDst := filepath.Join(opts.GeminiConfig, "plugins", "wolfepack", "skills", name)
					agHash, err := TreeHash(agDst)
					if err != nil {
						return fmt.Errorf("verify antigravity:%s destination: %w", name, err)
					}
					if srcHash != agHash {
						return fmt.Errorf("integrity mismatch for antigravity:%s after repair", name)
					}
				}
				if opts.CodexHome != "" {
					cxDst := filepath.Join(opts.CodexHome, "skills", name)
					cxHash, err := TreeHash(cxDst)
					if err != nil {
						return fmt.Errorf("verify codex:%s destination: %w", name, err)
					}
					if srcHash != cxHash {
						return fmt.Errorf("integrity mismatch for codex:%s after repair", name)
					}
				}
			}
		}
	}
	return nil
}

func dirInPath(dir string) bool {
	if dir == "" {
		return false
	}
	caseInsensitive := runtime.GOOS == "windows"
	target := normalizePathKey(dir, caseInsensitive)
	for _, entry := range filepath.SplitList(os.Getenv("PATH")) {
		if entry == "" {
			continue
		}
		if normalizePathKey(entry, caseInsensitive) == target {
			return true
		}
	}
	return false
}

// Uninstall removes ONLY WolfePack-managed rule, skill, plugin, optional config,
// and optional shim artifacts. It NEVER touches ~/.wolfepack/memory/, user repos,
// .env, settings.json, or ~/.claude/projects/.
func Uninstall(opts UninstallOptions) (UninstallReport, error) {
	rep := UninstallReport{
		ClaudeHome: opts.ClaudeHome,
		DryRun:     opts.DryRun,
	}

	if opts.ClaudeHome == "" {
		return rep, fmt.Errorf("claude home directory is required")
	}

	// Collect managed skill names from SrcRepo/skills and/or Antigravity plugin skills
	// so unrelated user-authored skills are never removed.
	managedSkills := collectManagedSkills(opts.SrcRepo, opts.GeminiConfig)

	// 1. CLAUDE.md
	claudeMD := filepath.Join(opts.ClaudeHome, "CLAUDE.md")
	if act, ok, err := removeManagedPath(claudeMD, "CLAUDE.md", false, opts.DryRun); err != nil {
		return rep, err
	} else if ok {
		rep.Actions = append(rep.Actions, act)
	}

	// 2. Managed skills under <ClaudeHome>/skills/<name>
	claudeSkillsDir := filepath.Join(opts.ClaudeHome, "skills")
	if len(managedSkills) > 0 {
		for _, name := range managedSkills {
			dstDir := filepath.Join(claudeSkillsDir, name)
			if act, ok, err := removeManagedPath(dstDir, "skill:"+name, true, opts.DryRun); err != nil {
				return rep, err
			} else if ok {
				rep.Actions = append(rep.Actions, act)
			}
		}
	} else if _, err := os.Stat(claudeSkillsDir); err == nil {
		rep.Actions = append(rep.Actions, ItemAction{
			Target: "skills",
			Status: "skipped",
			Detail: "no skill manifest (--source) found; left " + claudeSkillsDir + " untouched to preserve user skills",
		})
	}

	// 3. Antigravity plugin (~/.gemini/config/plugins/wolfepack)
	if opts.GeminiConfig != "" {
		pluginRoot := filepath.Join(opts.GeminiConfig, "plugins", "wolfepack")
		if act, ok, err := removeManagedPath(pluginRoot, "antigravity:plugin", true, opts.DryRun); err != nil {
			return rep, err
		} else if ok {
			rep.Actions = append(rep.Actions, act)
		}
	}

	// 4. Codex CLI managed skills (~/.codex/skills/<name>)
	if opts.CodexHome != "" {
		codexSkillsDir := filepath.Join(opts.CodexHome, "skills")
		if len(managedSkills) > 0 {
			for _, name := range managedSkills {
				if strings.HasPrefix(name, ".") {
					continue
				}
				dstDir := filepath.Join(codexSkillsDir, name)
				if act, ok, err := removeManagedPath(dstDir, "codex:"+name, true, opts.DryRun); err != nil {
					return rep, err
				} else if ok {
					rep.Actions = append(rep.Actions, act)
				}
			}
		} else if _, err := os.Stat(codexSkillsDir); err == nil {
			rep.Actions = append(rep.Actions, ItemAction{
				Target: "codex:skills",
				Status: "skipped",
				Detail: "no skill manifest (--source) found; left " + codexSkillsDir + " untouched",
			})
		}
	}

	// 5. Optional wolfepack.config.yaml (opt-in via RemoveConfig)
	cfgPath := filepath.Join(opts.ClaudeHome, "wolfepack.config.yaml")
	if _, err := os.Lstat(cfgPath); err == nil {
		if opts.RemoveConfig {
			if act, ok, err := removeManagedPath(cfgPath, "wolfepack.config.yaml", false, opts.DryRun); err != nil {
				return rep, err
			} else if ok {
				rep.Actions = append(rep.Actions, act)
			}
		} else {
			rep.Actions = append(rep.Actions, ItemAction{
				Target: "wolfepack.config.yaml",
				Status: "preserved",
				Detail: "kept (pass --remove-config to delete)",
			})
		}
	}

	// 6. Optional howl binary/shim (opt-in via RemoveShim)
	if opts.HowlBin != "" {
		if _, err := os.Lstat(opts.HowlBin); err == nil {
			if !opts.RemoveShim {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "howl binary",
					Status: "preserved",
					Detail: "kept at " + opts.HowlBin + " (pass --remove-shim to delete)",
				})
			} else if !isHowlShimName(filepath.Base(opts.HowlBin)) {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "howl binary",
					Status: "skipped",
					Detail: "refused to remove unexpected path: " + opts.HowlBin,
				})
			} else if exe, exeErr := os.Executable(); exeErr == nil && filepath.Clean(exe) == filepath.Clean(opts.HowlBin) {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "howl binary",
					Status: "skipped",
					Detail: "currently running executable; delete manually after exit: " + opts.HowlBin,
				})
			} else {
				if act, ok, err := removeManagedPath(opts.HowlBin, "howl binary", false, opts.DryRun); err != nil {
					return rep, err
				} else if ok {
					rep.Actions = append(rep.Actions, act)
				}
			}
		}
	}

	// 7. Report preserved user-owned state inside ClaudeHome (read-only).
	preservedChecks := []struct {
		name   string
		detail string
	}{
		{"settings.json", "user settings preserved"},
		{".env", "environment file preserved"},
		{"projects", "Claude projects preserved"},
		{"memory", "user memory preserved"},
	}
	for _, pc := range preservedChecks {
		p := filepath.Join(opts.ClaudeHome, pc.name)
		if _, err := os.Lstat(p); err == nil {
			rep.Actions = append(rep.Actions, ItemAction{
				Target: pc.name,
				Status: "preserved",
				Detail: pc.detail,
			})
		}
	}

	return rep, nil
}

func collectManagedSkills(srcRepo, geminiConfig string) []string {
	seen := map[string]bool{}
	addFromDir := func(dir string) {
		entries, err := os.ReadDir(dir)
		if err != nil {
			return
		}
		for _, entry := range entries {
			if !entry.IsDir() {
				continue
			}
			name := entry.Name()
			// Guard against path traversal names.
			if name == "." || name == ".." || strings.ContainsAny(name, `/\`) {
				continue
			}
			seen[name] = true
		}
	}
	if srcRepo != "" {
		addFromDir(filepath.Join(srcRepo, "skills"))
	}
	if geminiConfig != "" {
		addFromDir(filepath.Join(geminiConfig, "plugins", "wolfepack", "skills"))
	}
	names := make([]string, 0, len(seen))
	for name := range seen {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

func isHowlShimName(base string) bool {
	return strings.HasPrefix(strings.ToLower(strings.TrimSpace(base)), "howl")
}

func removeManagedPath(path, target string, isDir, dryRun bool) (ItemAction, bool, error) {
	info, err := os.Lstat(path)
	if err != nil {
		if os.IsNotExist(err) {
			return ItemAction{}, false, nil
		}
		return ItemAction{}, false, err
	}
	if dryRun {
		return ItemAction{
			Target: target,
			Status: "would_remove",
			Detail: "would remove " + path,
		}, true, nil
	}
	// os.RemoveAll handles symlinks without following them into external targets.
	if isDir && info.IsDir() {
		if err := os.RemoveAll(path); err != nil {
			return ItemAction{}, false, err
		}
	} else {
		if err := os.Remove(path); err != nil {
			return ItemAction{}, false, err
		}
	}
	return ItemAction{
		Target: target,
		Status: "removed",
		Detail: "removed " + path,
	}, true, nil
}

func syncFile(src, dst, stamp string, dryRun bool) (ItemAction, error) {
	srcHash, err := fileSHA256(src)
	if err != nil {
		return ItemAction{}, err
	}
	if _, err := os.Stat(dst); os.IsNotExist(err) {
		if dryRun {
			return ItemAction{Status: "would_install", Detail: "would install to " + dst}, nil
		}
		if err := copyFile(src, dst); err != nil {
			return ItemAction{}, err
		}
		return ItemAction{Status: "installed", Detail: "installed to " + dst}, nil
	}
	dstHash, err := fileSHA256(dst)
	if err != nil {
		return ItemAction{}, err
	}
	if srcHash == dstHash {
		return ItemAction{Status: "up_to_date", Detail: "already up to date"}, nil
	}
	bak := fmt.Sprintf("%s.bak-%s", dst, stamp)
	if dryRun {
		return ItemAction{Status: "would_update", Detail: "differs; would back up and replace", Backup: bak}, nil
	}
	if err := copyFile(dst, bak); err != nil {
		return ItemAction{}, err
	}
	if err := copyFile(src, dst); err != nil {
		return ItemAction{}, err
	}
	return ItemAction{Status: "updated", Detail: "backed up & updated", Backup: bak}, nil
}

func syncFileSimple(src, dst string, dryRun bool) (ItemAction, error) {
	srcHash, err := fileSHA256(src)
	if err != nil {
		return ItemAction{}, err
	}
	if _, err := os.Stat(dst); err == nil {
		if dstHash, err := fileSHA256(dst); err == nil && srcHash == dstHash {
			return ItemAction{Status: "up_to_date", Detail: "already at " + dst}, nil
		}
	}
	if dryRun {
		return ItemAction{Status: "would_install", Detail: "would copy binary -> " + dst}, nil
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return ItemAction{}, err
	}
	if err := copyFile(src, dst); err != nil {
		return ItemAction{}, err
	}
	return ItemAction{Status: "installed", Detail: "installed -> " + dst}, nil
}

func syncSkillDir(srcDir, dstDir, claudeHome, name, stamp string, dryRun bool) (ItemAction, error) {
	target := "skill:" + name
	if _, err := os.Stat(dstDir); os.IsNotExist(err) {
		if dryRun {
			return ItemAction{Target: target, Status: "would_install", Detail: "would install skill"}, nil
		}
		if err := copyDir(srcDir, dstDir); err != nil {
			return ItemAction{}, err
		}
		return ItemAction{Target: target, Status: "installed", Detail: "installed"}, nil
	}
	srcTree, err := TreeHash(srcDir)
	if err != nil {
		return ItemAction{}, err
	}
	dstTree, err := TreeHash(dstDir)
	if err != nil {
		return ItemAction{}, err
	}
	if srcTree == dstTree {
		return ItemAction{Target: target, Status: "up_to_date", Detail: "already up to date"}, nil
	}
	bakDir := filepath.Join(claudeHome, "skills-backup-"+stamp, name)
	if dryRun {
		return ItemAction{Target: target, Status: "would_update", Detail: "differs; would back up & replace", Backup: bakDir}, nil
	}
	if err := os.MkdirAll(filepath.Dir(bakDir), 0o755); err != nil {
		return ItemAction{}, err
	}
	if err := os.Rename(dstDir, bakDir); err != nil {
		return ItemAction{}, err
	}
	if err := copyDir(srcDir, dstDir); err != nil {
		return ItemAction{}, err
	}
	return ItemAction{Target: target, Status: "updated", Detail: "backed up & updated", Backup: bakDir}, nil
}

func syncAntigravityPlugin(srcRepo, pluginRoot string, skillEntries []os.DirEntry, stamp string, dryRun bool) ([]ItemAction, error) {
	var actions []ItemAction
	ver := "1.0.0"
	if b, err := os.ReadFile(filepath.Join(srcRepo, "VERSION")); err == nil {
		if trimmed := strings.TrimSpace(string(b)); trimmed != "" {
			ver = trimmed
		}
	}
	manifestBytes := []byte(fmt.Sprintf(
		"{\n  \"name\": \"wolfepack\",\n  \"displayName\": \"WolfePack\",\n  \"version\": %q,\n  \"description\": \"WolfePack cross-provider skills and workflow rules (synced via scripts/sync-skills.py).\"\n}\n",
		ver,
	))
	actMan, err := syncBytesFile(manifestBytes, filepath.Join(pluginRoot, "plugin.json"), "antigravity:plugin.json", dryRun)
	if err != nil {
		return nil, err
	}
	actions = append(actions, actMan)

	rulesTpl := filepath.Join(srcRepo, "templates", "antigravity-plugin-AGENTS.md")
	if b, err := os.ReadFile(rulesTpl); err == nil {
		posixRepo := filepath.ToSlash(srcRepo)
		rendered := strings.ReplaceAll(strings.ReplaceAll(string(b), "\r\n", "\n"), "<wolfepack-path>", posixRepo)
		actRules, err := syncBytesFile([]byte(rendered), filepath.Join(pluginRoot, "rules", "AGENTS.md"), "antigravity:AGENTS.md", dryRun)
		if err != nil {
			return nil, err
		}
		actions = append(actions, actRules)
	}

	skillsRoot := filepath.Join(srcRepo, "skills")
	for _, entry := range skillEntries {
		if !entry.IsDir() || strings.HasPrefix(entry.Name(), ".") {
			continue
		}
		name := entry.Name()
		srcDir := filepath.Join(skillsRoot, name)
		dstDir := filepath.Join(pluginRoot, "skills", name)
		act, err := syncSkillDir(srcDir, dstDir, pluginRoot, name, stamp, dryRun)
		if err != nil {
			return nil, err
		}
		act.Target = "antigravity:" + name
		actions = append(actions, act)
	}
	return actions, nil
}

func syncBytesFile(desired []byte, dst, target string, dryRun bool) (ItemAction, error) {
	if existing, err := os.ReadFile(dst); err == nil {
		if string(existing) == string(desired) {
			return ItemAction{Target: target, Status: "up_to_date", Detail: "already up to date"}, nil
		}
		if dryRun {
			return ItemAction{Target: target, Status: "would_update", Detail: "would update " + dst}, nil
		}
		if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
			return ItemAction{}, err
		}
		if err := os.WriteFile(dst, desired, 0o644); err != nil {
			return ItemAction{}, err
		}
		return ItemAction{Target: target, Status: "updated", Detail: "updated " + dst}, nil
	}
	if dryRun {
		return ItemAction{Target: target, Status: "would_install", Detail: "would install " + dst}, nil
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return ItemAction{}, err
	}
	if err := os.WriteFile(dst, desired, 0o644); err != nil {
		return ItemAction{}, err
	}
	return ItemAction{Target: target, Status: "installed", Detail: "installed " + dst}, nil
}

// TreeHash computes a deterministic sorted SHA-256 manifest matching install.ps1/install.sh.
func TreeHash(root string) (string, error) {
	cleanRoot := filepath.Clean(root)
	var entries []string
	err := filepath.WalkDir(cleanRoot, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			return nil
		}
		rel, err := filepath.Rel(cleanRoot, p)
		if err != nil {
			return err
		}
		h, err := fileSHA256(p)
		if err != nil {
			return err
		}
		entries = append(entries, filepath.ToSlash(rel)+":"+h)
		return nil
	})
	if err != nil {
		return "", err
	}
	sort.Strings(entries)
	return strings.Join(entries, "\n"), nil
}

func fileSHA256(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func copyFile(src, dst string) error {
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.Create(dst)
	if err != nil {
		return err
	}
	defer out.Close()
	if _, err := io.Copy(out, in); err != nil {
		return err
	}
	return out.Close()
}

func copyDir(src, dst string) error {
	return filepath.WalkDir(src, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, p)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		return copyFile(p, target)
	})
}
