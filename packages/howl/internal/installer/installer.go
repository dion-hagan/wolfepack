package installer

import (
	"crypto/sha256"
	"encoding/hex"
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
	Status string `json:"status"` // up_to_date, installed, updated, skipped, would_install, would_update
	Detail string `json:"detail"`
	Backup string `json:"backup,omitempty"`
}

// Report summarizes an install run.
type Report struct {
	SourceRepo string       `json:"source_repo"`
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
