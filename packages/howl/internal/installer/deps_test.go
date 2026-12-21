package installer

import (
	"context"
	"errors"
	"os"
	"reflect"
	"runtime"
	"strings"
	"testing"
)

func fakeEnv(goos string, bins ...string) HostEnv {
	avail := make(map[string]bool, len(bins))
	for _, b := range bins {
		avail[b] = true
	}
	return HostEnv{
		GOOS: goos,
		LookPath: func(bin string) string {
			if avail[bin] {
				return "/fake/bin/" + bin
			}
			return ""
		},
	}
}

func TestCmdSpecString(t *testing.T) {
	spec := CmdSpec{Bin: "winget", Args: []string{"install", "--id", "Git.Git", "some arg"}}
	got := spec.String()
	want := `winget install --id Git.Git "some arg"`
	if got != want {
		t.Fatalf("CmdSpec.String() = %q, want %q", got, want)
	}
}

func TestDetectPackageManagers(t *testing.T) {
	cases := []struct {
		name string
		env  HostEnv
		want []string
	}{
		{
			name: "windows all managers in priority order",
			env:  fakeEnv("windows", "go", "npm", "choco", "scoop", "winget"),
			want: []string{"winget", "scoop", "choco", "npm", "go"},
		},
		{
			name: "windows scoop and npm only",
			env:  fakeEnv("windows", "scoop", "npm"),
			want: []string{"scoop", "npm"},
		},
		{
			name: "darwin brew npm go",
			env:  fakeEnv("darwin", "go", "brew", "npm"),
			want: []string{"brew", "npm", "go"},
		},
		{
			name: "linux apt-get preferred as apt",
			env:  fakeEnv("linux", "pacman", "dnf", "apt-get", "npm", "go"),
			want: []string{"apt", "dnf", "pacman", "npm", "go"},
		},
		{
			name: "linux apt binary alone emits apt",
			env:  fakeEnv("linux", "apt"),
			want: []string{"apt"},
		},
		{
			name: "empty path",
			env:  fakeEnv("linux"),
			want: nil,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := DetectPackageManagers(tc.env)
			if !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("DetectPackageManagers() = %v, want %v", got, tc.want)
			}
		})
	}

	if !HasPackageManager([]string{"winget", "npm"}, "npm") {
		t.Fatalf("expected HasPackageManager to find npm")
	}
	if HasPackageManager([]string{"winget"}, "brew") {
		t.Fatalf("expected HasPackageManager not to find brew")
	}
}

func TestResolveToolPlanAllToolsAcrossOS(t *testing.T) {
	cases := []struct {
		name       string
		env        HostEnv
		tool       string
		wantMgr    string
		wantCmd    string
		wantSetup  string
		wantVerify string
		wantPrereq string
		wantExec   bool
	}{
		// git
		{
			name:       "git windows winget",
			env:        fakeEnv("windows", "winget", "scoop", "choco"),
			tool:       "git",
			wantMgr:    "winget",
			wantCmd:    "winget install --id Git.Git -e --accept-package-agreements --accept-source-agreements",
			wantVerify: "git --version",
			wantExec:   true,
		},
		{
			name:       "git windows scoop",
			env:        fakeEnv("windows", "scoop", "choco"),
			tool:       "git",
			wantMgr:    "scoop",
			wantCmd:    "scoop install git",
			wantVerify: "git --version",
			wantExec:   true,
		},
		{
			name:       "git windows choco",
			env:        fakeEnv("windows", "choco"),
			tool:       "git",
			wantMgr:    "choco",
			wantCmd:    "choco install git -y",
			wantVerify: "git --version",
			wantExec:   true,
		},
		{
			name:       "git darwin brew",
			env:        fakeEnv("darwin", "brew"),
			tool:       "git",
			wantMgr:    "brew",
			wantCmd:    "brew install git",
			wantVerify: "git --version",
			wantExec:   true,
		},
		{
			name:       "git linux apt",
			env:        fakeEnv("linux", "apt-get"),
			tool:       "git",
			wantMgr:    "apt",
			wantCmd:    "sudo apt-get install -y git",
			wantVerify: "git --version",
			wantExec:   true,
		},
		{
			name:       "git linux dnf",
			env:        fakeEnv("linux", "dnf"),
			tool:       "git",
			wantMgr:    "dnf",
			wantCmd:    "sudo dnf install -y git",
			wantVerify: "git --version",
			wantExec:   true,
		},
		{
			name:       "git linux pacman",
			env:        fakeEnv("linux", "pacman"),
			tool:       "git",
			wantMgr:    "pacman",
			wantCmd:    "sudo pacman -S --noconfirm git",
			wantVerify: "git --version",
			wantExec:   true,
		},
		{
			name:       "git windows no manager fallback",
			env:        fakeEnv("windows"),
			tool:       "git",
			wantMgr:    "",
			wantCmd:    "winget install --id Git.Git -e --accept-package-agreements --accept-source-agreements",
			wantVerify: "git --version",
			wantExec:   false,
		},
		// gh
		{
			name:       "gh windows winget",
			env:        fakeEnv("windows", "winget"),
			tool:       "gh",
			wantMgr:    "winget",
			wantCmd:    "winget install --id GitHub.cli -e --accept-package-agreements --accept-source-agreements",
			wantSetup:  "gh auth login",
			wantVerify: "gh --version",
			wantExec:   true,
		},
		{
			name:       "gh linux pacman",
			env:        fakeEnv("linux", "pacman"),
			tool:       "gh",
			wantMgr:    "pacman",
			wantCmd:    "sudo pacman -S --noconfirm github-cli",
			wantSetup:  "gh auth login",
			wantVerify: "gh --version",
			wantExec:   true,
		},
		// gh_auth
		{
			name:       "gh_auth metadata only",
			env:        fakeEnv("windows", "winget"),
			tool:       "gh_auth",
			wantMgr:    "",
			wantCmd:    "",
			wantSetup:  "gh auth login",
			wantVerify: "gh auth status",
			wantPrereq: "gh",
			wantExec:   false,
		},
		// python
		{
			name:       "python windows winget",
			env:        fakeEnv("windows", "winget"),
			tool:       "python",
			wantMgr:    "winget",
			wantCmd:    "winget install --id Python.Python.3.12 -e --accept-package-agreements --accept-source-agreements",
			wantVerify: "python --version",
			wantExec:   true,
		},
		{
			name:       "python darwin brew",
			env:        fakeEnv("darwin", "brew"),
			tool:       "python",
			wantMgr:    "brew",
			wantCmd:    "brew install python",
			wantVerify: "python3 --version",
			wantExec:   true,
		},
		{
			name:       "python linux apt",
			env:        fakeEnv("linux", "apt"),
			tool:       "python",
			wantMgr:    "apt",
			wantCmd:    "sudo apt-get install -y python3 python3-pip",
			wantVerify: "python3 --version",
			wantExec:   true,
		},
		// node
		{
			name:       "node windows scoop",
			env:        fakeEnv("windows", "scoop"),
			tool:       "node",
			wantMgr:    "scoop",
			wantCmd:    "scoop install nodejs-lts",
			wantVerify: "node --version",
			wantExec:   true,
		},
		{
			name:       "node linux dnf",
			env:        fakeEnv("linux", "dnf"),
			tool:       "node",
			wantMgr:    "dnf",
			wantCmd:    "sudo dnf install -y nodejs npm",
			wantVerify: "node --version",
			wantExec:   true,
		},
		// claude
		{
			name:       "claude prefers npm over winget",
			env:        fakeEnv("windows", "winget", "npm"),
			tool:       "claude",
			wantMgr:    "npm",
			wantCmd:    "npm install -g @anthropic-ai/claude-code",
			wantSetup:  "claude auth login",
			wantVerify: "claude --version",
			wantPrereq: "node",
			wantExec:   true,
		},
		{
			name:       "claude windows winget fallback when no npm",
			env:        fakeEnv("windows", "winget"),
			tool:       "claude",
			wantMgr:    "winget",
			wantCmd:    "winget install --id Anthropic.ClaudeCode -e --accept-package-agreements --accept-source-agreements",
			wantSetup:  "claude auth login",
			wantVerify: "claude --version",
			wantExec:   true,
		},
		{
			name:       "claude darwin brew cask fallback when no npm",
			env:        fakeEnv("darwin", "brew"),
			tool:       "claude",
			wantMgr:    "brew",
			wantCmd:    "brew install --cask claude-code",
			wantSetup:  "claude auth login",
			wantVerify: "claude --version",
			wantExec:   true,
		},
		{
			name:       "claude linux without npm unavailable",
			env:        fakeEnv("linux", "apt-get"),
			tool:       "claude",
			wantMgr:    "",
			wantCmd:    "npm install -g @anthropic-ai/claude-code",
			wantSetup:  "claude auth login",
			wantVerify: "claude --version",
			wantPrereq: "node",
			wantExec:   false,
		},
		// bd
		{
			name:       "bd darwin prefers brew",
			env:        fakeEnv("darwin", "brew", "go"),
			tool:       "bd",
			wantMgr:    "brew",
			wantCmd:    "brew install beads",
			wantSetup:  "bd init",
			wantVerify: "bd --version",
			wantExec:   true,
		},
		{
			name:       "bd windows go",
			env:        fakeEnv("windows", "winget", "go"),
			tool:       "bd",
			wantMgr:    "go",
			wantCmd:    "go install github.com/gastownhall/beads/cmd/bd@latest",
			wantSetup:  "bd init",
			wantVerify: "bd --version",
			wantPrereq: "go",
			wantExec:   true,
		},
		{
			name:       "bd linux no brew or go unavailable",
			env:        fakeEnv("linux", "apt-get"),
			tool:       "bd",
			wantMgr:    "",
			wantCmd:    "go install github.com/gastownhall/beads/cmd/bd@latest",
			wantSetup:  "bd init",
			wantVerify: "bd --version",
			wantPrereq: "go",
			wantExec:   false,
		},
		// ngrok
		{
			name:       "ngrok darwin brew",
			env:        fakeEnv("darwin", "brew"),
			tool:       "ngrok",
			wantMgr:    "brew",
			wantCmd:    "brew install ngrok/ngrok/ngrok",
			wantSetup:  "ngrok config add-authtoken <TOKEN>",
			wantVerify: "ngrok version",
			wantExec:   true,
		},
		{
			name:       "ngrok npm fallback when no native manager",
			env:        fakeEnv("linux", "npm"),
			tool:       "ngrok",
			wantMgr:    "npm",
			wantCmd:    "npm install -g ngrok",
			wantSetup:  "ngrok config add-authtoken <TOKEN>",
			wantVerify: "ngrok version",
			wantPrereq: "node",
			wantExec:   true,
		},
		// ccr
		{
			name:       "ccr with npm",
			env:        fakeEnv("linux", "npm"),
			tool:       "ccr",
			wantMgr:    "npm",
			wantCmd:    "npm install -g @musistudio/claude-code-router",
			wantSetup:  "ccr ui",
			wantVerify: "ccr -v",
			wantPrereq: "node",
			wantExec:   true,
		},
		{
			name:       "ccr without npm unavailable",
			env:        fakeEnv("windows", "winget"),
			tool:       "ccr",
			wantMgr:    "",
			wantCmd:    "npm install -g @musistudio/claude-code-router",
			wantSetup:  "ccr ui",
			wantVerify: "ccr -v",
			wantPrereq: "node",
			wantExec:   false,
		},
		// go
		{
			name:       "go windows choco",
			env:        fakeEnv("windows", "choco"),
			tool:       "go",
			wantMgr:    "choco",
			wantCmd:    "choco install golang -y",
			wantVerify: "go version",
			wantExec:   true,
		},
		{
			name:       "go linux apt",
			env:        fakeEnv("linux", "apt-get"),
			tool:       "go",
			wantMgr:    "apt",
			wantCmd:    "sudo apt-get install -y golang-go",
			wantVerify: "go version",
			wantExec:   true,
		},
		// howl
		{
			name:       "howl windows metadata only",
			env:        fakeEnv("windows", "winget", "go"),
			tool:       "howl",
			wantMgr:    "",
			wantCmd:    "go build -o howl.exe ./cmd/howl",
			wantSetup:  "howl setup",
			wantVerify: "howl --version",
			wantExec:   false,
		},
		{
			name:       "howl darwin metadata only",
			env:        fakeEnv("darwin", "brew", "go"),
			tool:       "howl",
			wantMgr:    "",
			wantCmd:    "go build -o howl ./cmd/howl",
			wantSetup:  "howl setup",
			wantVerify: "howl --version",
			wantExec:   false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := ResolveToolPlan(tc.env, tc.tool)
			if got.Manager != tc.wantMgr {
				t.Errorf("Manager = %q, want %q", got.Manager, tc.wantMgr)
			}
			if got.InstallCmd != tc.wantCmd {
				t.Errorf("InstallCmd = %q, want %q", got.InstallCmd, tc.wantCmd)
			}
			if got.SetupCmd != tc.wantSetup {
				t.Errorf("SetupCmd = %q, want %q", got.SetupCmd, tc.wantSetup)
			}
			if got.VerifyCmd != tc.wantVerify {
				t.Errorf("VerifyCmd = %q, want %q", got.VerifyCmd, tc.wantVerify)
			}
			if got.Prereq != tc.wantPrereq {
				t.Errorf("Prereq = %q, want %q", got.Prereq, tc.wantPrereq)
			}
			if got.CanExecute() != tc.wantExec {
				t.Errorf("CanExecute() = %v, want %v", got.CanExecute(), tc.wantExec)
			}
			if !tc.wantExec && tc.tool != "gh_auth" && tc.tool != "howl" && got.Notes == "" {
				t.Errorf("expected non-empty Notes for unavailable tool %q", tc.tool)
			}
		})
	}
}

func TestResolveAllToolPlansCoversCanonicalTools(t *testing.T) {
	plans := ResolveAllToolPlans(fakeEnv("windows", "winget", "npm", "go"))
	for _, name := range AllToolNames {
		if _, ok := plans[name]; !ok {
			t.Fatalf("missing tool %q in ResolveAllToolPlans", name)
		}
	}
}

func TestSortToolsForInstall(t *testing.T) {
	got := SortToolsForInstall([]string{"ccr", "bd", "claude", "gh_auth", "ngrok", "go", "node", "gh", "git", "node"})
	indexOf := func(name string) int {
		for i, v := range got {
			if v == name {
				return i
			}
		}
		return -1
	}

	if len(got) != 9 {
		t.Fatalf("expected 9 deduplicated tools, got %d: %v", len(got), got)
	}
	if indexOf("node") > indexOf("claude") {
		t.Fatalf("expected node before claude: %v", got)
	}
	if indexOf("node") > indexOf("ccr") {
		t.Fatalf("expected node before ccr: %v", got)
	}
	if indexOf("go") > indexOf("bd") {
		t.Fatalf("expected go before bd: %v", got)
	}
	if indexOf("gh") > indexOf("gh_auth") {
		t.Fatalf("expected gh before gh_auth: %v", got)
	}
	if indexOf("git") > indexOf("ngrok") {
		t.Fatalf("expected required git before optional ngrok: %v", got)
	}
}

func TestExecuteInstallPlan(t *testing.T) {
	ctx := context.Background()

	t.Run("dry run skips execution and refresh", func(t *testing.T) {
		ran := 0
		refreshed := 0
		env := fakeEnv("windows", "winget")
		env.RunCmd = func(ctx context.Context, spec CmdSpec) (string, error) {
			ran++
			return "", nil
		}
		env.RefreshPath = func() (string, error) {
			refreshed++
			return "", nil
		}
		plan := ResolveToolPlan(env, "git")
		res := ExecuteInstallPlan(ctx, env, plan, true)
		if res.Status != "would_install" {
			t.Fatalf("status = %q, want would_install", res.Status)
		}
		if ran != 0 || refreshed != 0 {
			t.Fatalf("dry-run must not run commands or refresh PATH (ran=%d refreshed=%d)", ran, refreshed)
		}
	})

	t.Run("windows install runs command and refreshes path", func(t *testing.T) {
		var calls []string
		refreshed := 0
		env := fakeEnv("windows", "winget")
		env.RunCmd = func(ctx context.Context, spec CmdSpec) (string, error) {
			calls = append(calls, spec.String())
			return "ok", nil
		}
		env.RefreshPath = func() (string, error) {
			refreshed++
			return `C:\Windows\System32;C:\Program Files\Git\cmd`, nil
		}
		plan := ResolveToolPlan(env, "git")
		res := ExecuteInstallPlan(ctx, env, plan, false)
		if res.Status != "installed" {
			t.Fatalf("status = %q, want installed (detail=%s)", res.Status, res.Detail)
		}
		if !res.PathRefreshed || refreshed != 1 {
			t.Fatalf("expected PathRefreshed=true and refreshed=1, got %v / %d", res.PathRefreshed, refreshed)
		}
		if len(calls) != 1 || calls[0] != plan.InstallCmd {
			t.Fatalf("calls = %v, want [%q]", calls, plan.InstallCmd)
		}
	})

	t.Run("linux install succeeds without windows path refresh", func(t *testing.T) {
		refreshed := 0
		env := fakeEnv("linux", "apt-get")
		env.RunCmd = func(ctx context.Context, spec CmdSpec) (string, error) {
			return "ok", nil
		}
		env.RefreshPath = func() (string, error) {
			refreshed++
			return "", nil
		}
		plan := ResolveToolPlan(env, "git")
		res := ExecuteInstallPlan(ctx, env, plan, false)
		if res.Status != "installed" {
			t.Fatalf("status = %q, want installed", res.Status)
		}
		if res.PathRefreshed || refreshed != 0 {
			t.Fatalf("linux install should not call windows RefreshPath")
		}
	})

	t.Run("command failure returns failed and skips refresh", func(t *testing.T) {
		refreshed := 0
		env := fakeEnv("windows", "winget")
		env.RunCmd = func(ctx context.Context, spec CmdSpec) (string, error) {
			return "exit code 1\nnetwork error", errors.New("exit status 1")
		}
		env.RefreshPath = func() (string, error) {
			refreshed++
			return "", nil
		}
		plan := ResolveToolPlan(env, "git")
		res := ExecuteInstallPlan(ctx, env, plan, false)
		if res.Status != "failed" {
			t.Fatalf("status = %q, want failed", res.Status)
		}
		if refreshed != 0 || res.PathRefreshed {
			t.Fatalf("must not refresh PATH on failure")
		}
		if !strings.Contains(res.Detail, "network error") {
			t.Fatalf("expected failure detail to include output, got %q", res.Detail)
		}
	})

	t.Run("unavailable manager returns unavailable without running", func(t *testing.T) {
		ran := 0
		env := fakeEnv("windows")
		env.RunCmd = func(ctx context.Context, spec CmdSpec) (string, error) {
			ran++
			return "", nil
		}
		plan := ResolveToolPlan(env, "git")
		res := ExecuteInstallPlan(ctx, env, plan, false)
		if res.Status != "unavailable" {
			t.Fatalf("status = %q, want unavailable", res.Status)
		}
		if ran != 0 {
			t.Fatalf("must not execute commands when unavailable")
		}
	})
}

func TestMergePathLists(t *testing.T) {
	winMerged := MergePathLists(
		`C:\temp\bin;c:\windows\system32\;C:\Users\Alice\go\bin`,
		`C:\Windows\System32;C:\Program Files\Git\cmd\`,
		`C:\Users\Alice\go\bin\;C:\Users\Alice\scoop\shims;;`,
		";",
		true,
	)
	wantWin := `C:\Windows\System32;C:\Program Files\Git\cmd\;C:\Users\Alice\go\bin\;C:\Users\Alice\scoop\shims;C:\temp\bin`
	if winMerged != wantWin {
		t.Fatalf("windows MergePathLists =\n%q\nwant\n%q", winMerged, wantWin)
	}

	unixMerged := MergePathLists(
		`/tmp/local:/usr/bin/:/Usr/Bin`,
		`/usr/local/bin:/usr/bin`,
		`/home/alice/.local/bin::`,
		":",
		false,
	)
	wantUnix := `/usr/local/bin:/usr/bin:/home/alice/.local/bin:/tmp/local:/Usr/Bin`
	if unixMerged != wantUnix {
		t.Fatalf("unix MergePathLists =\n%q\nwant\n%q", unixMerged, wantUnix)
	}
}

func TestRefreshProcessPathSmoke(t *testing.T) {
	orig := os.Getenv("PATH")
	t.Setenv("PATH", orig)
	got, err := RefreshProcessPath()
	if err != nil {
		t.Fatalf("RefreshProcessPath() error: %v", err)
	}
	if runtime.GOOS == "windows" && got == "" {
		t.Fatalf("expected non-empty PATH after Windows Registry refresh")
	}
}
