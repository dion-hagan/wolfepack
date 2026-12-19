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
