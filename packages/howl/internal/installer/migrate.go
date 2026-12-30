package installer

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

// MigrateStampFile records that an installation under ~/.wolfepack has been
// migrated and stamped by WolfePack/howl.
const MigrateStampFile = ".wolfepack-install-stamp.json"

// MigrateOptions configures Migrate.
type MigrateOptions struct {
	HomeDir      string           // Required user home directory containing .wolfepack, .claude, etc.
	SrcRepo      string           // Optional WolfePack source repo to sync managed rules/skills from
	ClaudeHome   string           // Optional override; defaults to <HomeDir>/.claude
	GeminiConfig string           // Optional override; defaults to <HomeDir>/.gemini/config
	CodexHome    string           // Optional override; defaults to <HomeDir>/.codex
	DryRun       bool             // Preview detected artifacts, backup path, and actions without mutating disk
	Now          func() time.Time // Optional clock injection for deterministic timestamps in tests
}

// LegacyArtifact describes one detected legacy or drifted WolfePack installation item.
type LegacyArtifact struct {
	Provider string `json:"provider"` // "claude", "antigravity", "codex", "wolfepack"
	Path     string `json:"path"`
	Kind     string `json:"kind"`   // "rules", "skills", "plugin", "config", "legacy_file"
	Reason   string `json:"reason"` // human-readable reason for detection
	Action   string `json:"action"` // "backup_and_sync" or "backup"
}

// MigrateReport summarizes a migration run or dry-run preview.
type MigrateReport struct {
	HomeDir    string           `json:"home_dir"`
	SourceRepo string           `json:"source_repo,omitempty"`
	DryRun     bool             `json:"dry_run"`
	HasStamp   bool             `json:"has_stamp"`
	BackupDir  string           `json:"backup_dir,omitempty"`
	Detected   []LegacyArtifact `json:"detected"`
	Preserved  []string         `json:"preserved"`
	Actions    []ItemAction     `json:"actions"`
}

type installStamp struct {
	Version    string `json:"version"`
	MigratedAt string `json:"migrated_at"`
	SourceRepo string `json:"source_repo,omitempty"`
	BackupDir  string `json:"backup_dir,omitempty"`
}

// Migrate detects legacy WolfePack/Claude/Antigravity/Codex installations under
// opts.HomeDir, backs them up into ~/.wolfepack/backups/migrate-<timestamp>/,
// and optionally syncs managed files from opts.SrcRepo.
//
// Protected user state (~/.wolfepack/memory/RULES.md, user memory, user
// projects, .env, and settings.json) is strictly preserved and never modified,
// deleted, or overwritten. When opts.DryRun is true, zero filesystem mutations
// occur.
func Migrate(opts MigrateOptions) (MigrateReport, error) {
	rep := MigrateReport{
		HomeDir:    opts.HomeDir,
		SourceRepo: opts.SrcRepo,
		DryRun:     opts.DryRun,
	}
	if strings.TrimSpace(opts.HomeDir) == "" {
		return rep, fmt.Errorf("home directory is required")
	}

	homeDir := filepath.Clean(opts.HomeDir)
	claudeHome := opts.ClaudeHome
	if strings.TrimSpace(claudeHome) == "" {
		claudeHome = filepath.Join(homeDir, ".claude")
	} else {
		claudeHome = filepath.Clean(claudeHome)
	}
	geminiConfig := opts.GeminiConfig
	if strings.TrimSpace(geminiConfig) == "" {
		geminiConfig = filepath.Join(homeDir, ".gemini", "config")
	} else {
		geminiConfig = filepath.Clean(geminiConfig)
	}
	codexHome := opts.CodexHome
	if strings.TrimSpace(codexHome) == "" {
		codexHome = filepath.Join(homeDir, ".codex")
	} else {
		codexHome = filepath.Clean(codexHome)
	}

	wpDir := filepath.Join(homeDir, ".wolfepack")
	stampPath := filepath.Join(wpDir, MigrateStampFile)
	hasStamp := hasValidStamp(stampPath)
	rep.HasStamp = hasStamp

	nowFn := opts.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	stamp := nowFn().UTC().Format("20060102-150405")
	backupDir := filepath.Join(wpDir, "backups", "migrate-"+stamp)

	// Record existing protected user state that migration strictly preserves.
	rep.Preserved = detectPreservedPaths(homeDir, claudeHome, wpDir)

	// Validate SrcRepo early when provided so errors fail cleanly before backups.
	hasSrcRepo := strings.TrimSpace(opts.SrcRepo) != ""
	if hasSrcRepo {
		if _, err := os.Stat(filepath.Join(opts.SrcRepo, "CLAUDE.md")); err != nil {
			return rep, fmt.Errorf("CLAUDE.md not found in %s", opts.SrcRepo)
		}
	}

	// Detect legacy/pre-stamp or drifted artifacts across providers.
	rep.Detected = detectLegacyArtifacts(homeDir, claudeHome, geminiConfig, codexHome, wpDir, opts.SrcRepo, hasStamp)

	// Back up every detected non-protected artifact before any migration/sync step.
	if len(rep.Detected) > 0 {
		rep.BackupDir = backupDir
		if !opts.DryRun {
			if err := os.MkdirAll(backupDir, 0o755); err != nil {
				return rep, fmt.Errorf("create backup directory: %w", err)
			}
		}
		for _, art := range rep.Detected {
			if isProtectedPath(homeDir, claudeHome, wpDir, art.Path) {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "backup:" + art.Provider + ":" + art.Kind,
					Status: "preserved",
					Detail: "protected user path skipped: " + art.Path,
				})
				continue
			}
			dst := backupDestination(backupDir, homeDir, claudeHome, geminiConfig, codexHome, wpDir, art)
			if opts.DryRun {
				rep.Actions = append(rep.Actions, ItemAction{
					Target: "backup:" + art.Provider + ":" + art.Kind,
					Status: "would_backup",
					Detail: "would back up " + art.Path,
					Backup: dst,
				})
				continue
			}
			if err := copyPathSafe(art.Path, dst); err != nil {
				return rep, fmt.Errorf("back up %s: %w", art.Path, err)
			}
			rep.Actions = append(rep.Actions, ItemAction{
				Target: "backup:" + art.Provider + ":" + art.Kind,
				Status: "backed_up",
				Detail: "backed up " + art.Path,
				Backup: dst,
			})
		}
	}

	// Sync managed WolfePack artifacts when a source repo is provided.
	if hasSrcRepo {
		syncGemini := ""
		if opts.GeminiConfig != "" || dirExists(filepath.Join(homeDir, ".gemini")) {
			syncGemini = geminiConfig
		}
		syncCodex := ""
		if opts.CodexHome != "" || dirExists(codexHome) {
			syncCodex = codexHome
		}
		syncRep, err := Run(Options{
			SrcRepo:      opts.SrcRepo,
			ClaudeHome:   claudeHome,
			GeminiConfig: syncGemini,
			CodexHome:    syncCodex,
			DryRun:       opts.DryRun,
			InstallBin:   false,
		})
		if err != nil {
			return rep, err
		}
		rep.Actions = append(rep.Actions, syncRep.Actions...)

		// Stamp the installation after a live sync so future runs know it is managed.
		if !opts.DryRun {
			st := installStamp{
				Version:    readRepoVersion(opts.SrcRepo),
				MigratedAt: nowFn().UTC().Format(time.RFC3339),
				SourceRepo: opts.SrcRepo,
				BackupDir:  rep.BackupDir,
			}
			if err := writeInstallStamp(stampPath, st); err != nil {
				return rep, fmt.Errorf("write install stamp: %w", err)
			}
			rep.Actions = append(rep.Actions, ItemAction{
				Target: "install-stamp",
				Status: "installed",
				Detail: "stamped at " + stampPath,
			})
		} else {
			rep.Actions = append(rep.Actions, ItemAction{
				Target: "install-stamp",
				Status: "would_install",
				Detail: "would write " + stampPath,
			})
		}
	}

	return rep, nil
}

func hasValidStamp(path string) bool {
	b, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	var st installStamp
	if err := json.Unmarshal(b, &st); err != nil {
		return false
	}
	return strings.TrimSpace(st.MigratedAt) != ""
}

func writeInstallStamp(path string, st installStamp) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	b, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	b = append(b, '\n')
	return os.WriteFile(path, b, 0o644)
}

func readRepoVersion(srcRepo string) string {
	b, err := os.ReadFile(filepath.Join(srcRepo, "VERSION"))
	if err != nil {
		return "unknown"
	}
	if v := strings.TrimSpace(string(b)); v != "" {
		return v
	}
	return "unknown"
}

func detectPreservedPaths(homeDir, claudeHome, wpDir string) []string {
	candidates := []string{
		filepath.Join(wpDir, "memory", "RULES.md"),
		filepath.Join(wpDir, "memory"),
		filepath.Join(wpDir, ".env"),
		filepath.Join(claudeHome, "settings.json"),
		filepath.Join(claudeHome, ".env"),
		filepath.Join(claudeHome, "projects"),
		filepath.Join(claudeHome, "memory"),
		filepath.Join(claudeHome, "wolfepack.config.yaml"),
		filepath.Join(homeDir, ".env"),
	}
	seen := map[string]bool{}
	var out []string
	for _, p := range candidates {
		clean := filepath.Clean(p)
		if seen[clean] {
			continue
		}
		if _, err := os.Lstat(clean); err == nil {
			seen[clean] = true
			out = append(out, clean)
		}
	}
	sort.Strings(out)
	return out
}

func isProtectedPath(homeDir, claudeHome, wpDir, target string) bool {
	clean := filepath.Clean(target)
	base := strings.ToLower(filepath.Base(clean))
	if base == ".env" || base == "settings.json" || base == "rules.md" {
		return true
	}
	protectedRoots := []string{
		filepath.Join(wpDir, "memory"),
		filepath.Join(wpDir, "backups"),
		filepath.Join(claudeHome, "projects"),
		filepath.Join(claudeHome, "memory"),
		filepath.Join(homeDir, ".env"),
	}
	for _, root := range protectedRoots {
		if pathWithinOrEqual(root, clean) {
			return true
		}
	}
	return false
}

func pathWithinOrEqual(root, target string) bool {
	cleanRoot := filepath.Clean(root)
	cleanTarget := filepath.Clean(target)
	rel, err := filepath.Rel(cleanRoot, cleanTarget)
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

func detectLegacyArtifacts(homeDir, claudeHome, geminiConfig, codexHome, wpDir, srcRepo string, hasStamp bool) []LegacyArtifact {
	var detected []LegacyArtifact
	syncAction := "backup"
	if strings.TrimSpace(srcRepo) != "" {
		syncAction = "backup_and_sync"
	}

	// 1. Claude CLAUDE.md
	claudeMD := filepath.Join(claudeHome, "CLAUDE.md")
	if fileExists(claudeMD) {
		if !hasStamp {
			detected = append(detected, LegacyArtifact{
				Provider: "claude",
				Path:     claudeMD,
				Kind:     "rules",
				Reason:   "unmanaged/pre-stamp CLAUDE.md",
				Action:   syncAction,
			})
		} else if srcRepo != "" {
			srcHash, err1 := fileSHA256(filepath.Join(srcRepo, "CLAUDE.md"))
			dstHash, err2 := fileSHA256(claudeMD)
			if err1 == nil && err2 == nil && srcHash != dstHash {
				detected = append(detected, LegacyArtifact{
					Provider: "claude",
					Path:     claudeMD,
					Kind:     "rules",
					Reason:   "CLAUDE.md differs from source repo",
					Action:   syncAction,
				})
			}
		}
	}

	// 2. Claude skills/
	claudeSkills := filepath.Join(claudeHome, "skills")
	if dirNonEmpty(claudeSkills) {
		if !hasStamp {
			detected = append(detected, LegacyArtifact{
				Provider: "claude",
				Path:     claudeSkills,
				Kind:     "skills",
				Reason:   "unmanaged/pre-stamp skills directory",
				Action:   syncAction,
			})
		} else if srcRepo != "" && anySkillDrifted(filepath.Join(srcRepo, "skills"), claudeSkills) {
			detected = append(detected, LegacyArtifact{
				Provider: "claude",
				Path:     claudeSkills,
				Kind:     "skills",
				Reason:   "one or more managed skills differ from source repo",
				Action:   syncAction,
			})
		}
	}

	// 3. Antigravity plugin & legacy skills
	agPlugin := filepath.Join(geminiConfig, "plugins", "wolfepack")
	if dirNonEmpty(agPlugin) {
		if !hasStamp {
			detected = append(detected, LegacyArtifact{
				Provider: "antigravity",
				Path:     agPlugin,
				Kind:     "plugin",
				Reason:   "unmanaged/pre-stamp Antigravity WolfePack plugin",
				Action:   syncAction,
			})
		} else if srcRepo != "" && anySkillDrifted(filepath.Join(srcRepo, "skills"), filepath.Join(agPlugin, "skills")) {
			detected = append(detected, LegacyArtifact{
				Provider: "antigravity",
				Path:     agPlugin,
				Kind:     "plugin",
				Reason:   "one or more Antigravity plugin skills differ from source repo",
				Action:   syncAction,
			})
		}
	}
	for _, legacyAGSkills := range []string{
		filepath.Join(geminiConfig, "skills"),
		filepath.Join(homeDir, ".gemini", "antigravity", "skills"),
	} {
		if !hasStamp && dirNonEmpty(legacyAGSkills) {
			detected = append(detected, LegacyArtifact{
				Provider: "antigravity",
				Path:     legacyAGSkills,
				Kind:     "skills",
				Reason:   "legacy Antigravity skills directory",
				Action:   "backup",
			})
		}
	}

	// 4. Codex skills/
	codexSkills := filepath.Join(codexHome, "skills")
	if dirNonEmpty(codexSkills) {
		if !hasStamp {
			detected = append(detected, LegacyArtifact{
				Provider: "codex",
				Path:     codexSkills,
				Kind:     "skills",
				Reason:   "unmanaged/pre-stamp Codex skills directory",
				Action:   syncAction,
			})
		} else if srcRepo != "" && anySkillDrifted(filepath.Join(srcRepo, "skills"), codexSkills) {
			detected = append(detected, LegacyArtifact{
				Provider: "codex",
				Path:     codexSkills,
				Kind:     "skills",
				Reason:   "one or more Codex skills differ from source repo",
				Action:   syncAction,
			})
		}
	}

	// 5. Legacy ~/.wolfepack/ files (never touches memory/, backups/, projects/, or .env)
	if !hasStamp {
		legacyWPFiles := []struct {
			name   string
			kind   string
			reason string
		}{
			{"config.yaml", "config", "legacy WolfePack config.yaml"},
			{"wolfepack.yaml", "config", "legacy WolfePack wolfepack.yaml"},
			{"wolfepack.config.yaml", "config", "pre-stamp wolfepack.config.yaml"},
			{"wolfeden.json", "config", "pre-stamp wolfeden.json"},
			{"profiles.json", "config", "pre-stamp profiles.json"},
			{"install.json", "legacy_file", "legacy install.json metadata"},
		}
		for _, item := range legacyWPFiles {
			p := filepath.Join(wpDir, item.name)
			if fileExists(p) {
				detected = append(detected, LegacyArtifact{
					Provider: "wolfepack",
					Path:     p,
					Kind:     item.kind,
					Reason:   item.reason,
					Action:   "backup",
				})
			}
		}
	}

	return detected
}

func backupDestination(backupDir, homeDir, claudeHome, geminiConfig, codexHome, wpDir string, art LegacyArtifact) string {
	bases := []struct {
		provider string
		root     string
	}{
		{"claude", claudeHome},
		{"antigravity", geminiConfig},
		{"antigravity", filepath.Join(homeDir, ".gemini")},
		{"codex", codexHome},
		{"wolfepack", wpDir},
	}
	for _, b := range bases {
		if b.provider != art.Provider {
			continue
		}
		if rel, err := filepath.Rel(b.root, art.Path); err == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
			return filepath.Join(backupDir, art.Provider, rel)
		}
	}
	return filepath.Join(backupDir, art.Provider, filepath.Base(art.Path))
}

func anySkillDrifted(srcSkillsRoot, dstSkillsRoot string) bool {
	entries, err := os.ReadDir(srcSkillsRoot)
	if err != nil {
		return false
	}
	for _, entry := range entries {
		if !entry.IsDir() || strings.HasPrefix(entry.Name(), ".") {
			continue
		}
		dstDir := filepath.Join(dstSkillsRoot, entry.Name())
		if !dirExists(dstDir) {
			continue
		}
		srcHash, err1 := TreeHash(filepath.Join(srcSkillsRoot, entry.Name()))
		dstHash, err2 := TreeHash(dstDir)
		if err1 == nil && err2 == nil && srcHash != dstHash {
			return true
		}
	}
	return false
}

func copyPathSafe(src, dst string) error {
	info, err := os.Stat(src)
	if err != nil {
		return err
	}
	if info.IsDir() {
		return copyDir(src, dst)
	}
	return copyFile(src, dst)
}

func fileExists(path string) bool {
	st, err := os.Stat(path)
	return err == nil && !st.IsDir()
}

func dirExists(path string) bool {
	st, err := os.Stat(path)
	return err == nil && st.IsDir()
}

func dirNonEmpty(path string) bool {
	entries, err := os.ReadDir(path)
	return err == nil && len(entries) > 0
}
