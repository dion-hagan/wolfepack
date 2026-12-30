package cli

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
)

func runRootArgs(t *testing.T, args ...string) (string, error) {
	t.Helper()
	t.Setenv("NO_COLOR", "1")
	root := NewRootCmd()
	var buf bytes.Buffer
	root.SetOut(&buf)
	root.SetErr(&buf)
	root.SetArgs(args)
	err := root.Execute()
	return buf.String(), err
}

func makeCLITestRepo(t *testing.T) string {
	t.Helper()
	repo := filepath.Join(t.TempDir(), "repo")
	if err := os.MkdirAll(filepath.Join(repo, "skills", "delegate-worker"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(repo, "packages", "wolfeden"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, "CLAUDE.md"), []byte("# Rules\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, "config.example.yaml"), []byte("MANAGER_NAME: Wolf\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, "packages", "wolfeden", "server.py"), []byte("# stub\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(repo, "skills", "delegate-worker", "SKILL.md"), []byte("skill v1\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return repo
}

func TestRepairAndUninstallCommandsRegistered(t *testing.T) {
	root := NewRootCmd()
	var hasRepair, hasUninstall bool
	for _, c := range root.Commands() {
		switch c.Name() {
		case "repair":
			hasRepair = true
		case "uninstall":
			hasUninstall = true
		}
	}
	if !hasRepair {
		t.Error("`howl repair` is not registered on the root command")
	}
	if !hasUninstall {
		t.Error("`howl uninstall` is not registered on the root command")
	}
}

func TestRepairCLIDryRunAndApply(t *testing.T) {
	repo := makeCLITestRepo(t)
	claudeHome := filepath.Join(t.TempDir(), "claude")

	// Dry-run JSON outputs would_repair without creating files.
	out, err := runRootArgs(t, "repair", "--dry-run", "--json", "--source", repo, "--claude-home", claudeHome)
	if err != nil {
		t.Fatalf("repair --dry-run failed: %v", err)
	}
	var dryRep installer.Report
	if err := json.Unmarshal([]byte(out), &dryRep); err != nil {
		t.Fatalf("invalid JSON from repair --dry-run: %v\noutput:\n%s", err, out)
	}
	if !dryRep.DryRun {
		t.Fatalf("expected dry_run=true in report")
	}
	if _, statErr := os.Stat(filepath.Join(claudeHome, "CLAUDE.md")); !os.IsNotExist(statErr) {
		t.Fatalf("repair --dry-run must not create CLAUDE.md")
	}

	// Real repair installs missing items and reports repaired.
	out2, err := runRootArgs(t, "repair", "--json", "--source", repo, "--claude-home", claudeHome)
	if err != nil {
		t.Fatalf("repair failed: %v", err)
	}
	var rep installer.Report
	if err := json.Unmarshal([]byte(out2), &rep); err != nil {
		t.Fatalf("invalid JSON from repair: %v\noutput:\n%s", err, out2)
	}
	var sawRepaired bool
	for _, a := range rep.Actions {
		if a.Target == "CLAUDE.md" && a.Status == "repaired" {
			sawRepaired = true
		}
	}
	if !sawRepaired {
		t.Fatalf("expected CLAUDE.md repaired, got %+v", rep.Actions)
	}
}

func TestUninstallCLISafetyFlags(t *testing.T) {
	repo := makeCLITestRepo(t)
	claudeHome := filepath.Join(t.TempDir(), "claude")

	if _, err := installer.Run(installer.Options{SrcRepo: repo, ClaudeHome: claudeHome}); err != nil {
		t.Fatal(err)
	}
	memPath := filepath.Join(claudeHome, "memory", "MEMORY.md")
	if err := os.MkdirAll(filepath.Dir(memPath), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(memPath, []byte("precious memory"), 0o644); err != nil {
		t.Fatal(err)
	}

	// 1. Without --yes or --dry-run: refuses destructive removal and exits cleanly with preview.
	textOut, err := runRootArgs(t, "uninstall", "--source", repo, "--claude-home", claudeHome)
	if err != nil {
		t.Fatalf("uninstall without --yes should exit cleanly with preview, got err: %v", err)
	}
	if !strings.Contains(textOut, "--yes") {
		t.Fatalf("expected preview message mentioning --yes, got:\n%s", textOut)
	}
	if _, statErr := os.Stat(filepath.Join(claudeHome, "CLAUDE.md")); statErr != nil {
		t.Fatalf("uninstall without --yes must NOT delete CLAUDE.md: %v", statErr)
	}

	// 2. --dry-run --json reports dry_run=true and keeps files.
	dryJSON, err := runRootArgs(t, "uninstall", "--dry-run", "--json", "--source", repo, "--claude-home", claudeHome)
	if err != nil {
		t.Fatalf("uninstall --dry-run failed: %v", err)
	}
	var dryRep installer.UninstallReport
	if err := json.Unmarshal([]byte(dryJSON), &dryRep); err != nil {
		t.Fatalf("invalid JSON from uninstall --dry-run: %v\noutput:\n%s", err, dryJSON)
	}
	if !dryRep.DryRun {
		t.Fatalf("expected dry_run=true in report")
	}
	if _, statErr := os.Stat(filepath.Join(claudeHome, "CLAUDE.md")); statErr != nil {
		t.Fatalf("uninstall --dry-run must NOT delete CLAUDE.md: %v", statErr)
	}

	// 3. --yes --json removes managed artifacts while preserving memory and config.
	yesJSON, err := runRootArgs(t, "uninstall", "--yes", "--json", "--source", repo, "--claude-home", claudeHome)
	if err != nil {
		t.Fatalf("uninstall --yes failed: %v", err)
	}
	var yesRep installer.UninstallReport
	if err := json.Unmarshal([]byte(yesJSON), &yesRep); err != nil {
		t.Fatalf("invalid JSON from uninstall --yes: %v\noutput:\n%s", err, yesJSON)
	}
	if yesRep.DryRun {
		t.Fatalf("expected dry_run=false with --yes")
	}
	if _, statErr := os.Stat(filepath.Join(claudeHome, "CLAUDE.md")); !os.IsNotExist(statErr) {
		t.Fatalf("expected CLAUDE.md to be removed with --yes")
	}
	if _, statErr := os.Stat(memPath); statErr != nil {
		t.Fatalf("expected memory to be preserved with --yes: %v", statErr)
	}
	if _, statErr := os.Stat(filepath.Join(claudeHome, "wolfepack.config.yaml")); statErr != nil {
		t.Fatalf("expected config to be preserved without --remove-config: %v", statErr)
	}
}
