package setupcmd

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func TestSetupAgentDryRun(t *testing.T) {
	theme.DisableColor()
	tmpRepo := filepath.Join(t.TempDir(), "repo")
	tmpClaude := filepath.Join(t.TempDir(), "claude")
	_ = os.MkdirAll(filepath.Join(tmpRepo, "packages", "wolfeden"), 0o755)
	_ = os.MkdirAll(filepath.Join(tmpRepo, "skills", "delegate-worker"), 0o755)
	_ = os.WriteFile(filepath.Join(tmpRepo, "CLAUDE.md"), []byte("# Test\n"), 0o644)
	_ = os.WriteFile(filepath.Join(tmpRepo, "config.example.yaml"), []byte("MANAGER_NAME: Wolf\n"), 0o644)
	_ = os.WriteFile(filepath.Join(tmpRepo, "packages", "wolfeden", "server.py"), []byte("# server\n"), 0o644)
	_ = os.WriteFile(filepath.Join(tmpRepo, "skills", "delegate-worker", "SKILL.md"), []byte("# skill\n"), 0o644)

	out, _, err := Run(Options{
		Agent:      true,
		DryRun:     true,
		RepoRoot:   tmpRepo,
		ClaudeHome: tmpClaude,
	}, "1.0.0")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if out.Mode != "agent" || !out.DryRun {
		t.Fatalf("unexpected mode/dryrun: %+v", out)
	}
	if len(out.StepsApplied) == 0 {
		t.Fatalf("expected dry-run steps reported")
	}
	if !strings.Contains(RenderGlossary(theme.New(true)), "howl:") {
		t.Fatalf("expected howl in glossary")
	}
}
