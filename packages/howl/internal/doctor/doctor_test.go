package doctor

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func TestDoctorRunAndRenderNoColor(t *testing.T) {
	paths, err := config.ResolvePaths("", t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	rep := Run(paths)
	if len(rep.Tools) == 0 || len(rep.Services) == 0 {
		t.Fatalf("expected populated tools and services")
	}
	foundDen := false
	for _, s := range rep.Services {
		if s.Name == "WolfeDen UI" {
			foundDen = true
			if !strings.HasSuffix(s.URL, "/api/health") {
				t.Fatalf("expected WolfeDen UI probe to target /api/health, got %q", s.URL)
			}
		}
	}
	if !foundDen {
		t.Fatalf("expected WolfeDen UI in Services")
	}
	if httpProbeTimeout < 1500*time.Millisecond {
		t.Fatalf("expected httpProbeTimeout >= 1500ms, got %v", httpProbeTimeout)
	}
	out := Render(theme.New(true), rep)
	if out == "" {
		t.Fatalf("expected non-empty doctor output")
	}
	if strings.Count(out, "Claude Code Router") != 1 {
		t.Fatalf("expected Claude Code Router rendered exactly once, got %d", strings.Count(out, "Claude Code Router"))
	}
	foundCCR := false
	for _, tc := range rep.Tools {
		if tc.Name == "ccr" {
			foundCCR = true
		}
	}
	if !foundCCR {
		t.Fatalf("expected ccr in rep.Tools")
	}
}

func TestEnrichToolPlansAndJSON(t *testing.T) {
	makeEnv := func(goos string, bins ...string) installer.HostEnv {
		avail := make(map[string]bool, len(bins))
		for _, b := range bins {
			avail[b] = true
		}
		return installer.HostEnv{
			GOOS: goos,
			LookPath: func(bin string) string {
				if avail[bin] {
					return "/fake/" + bin
				}
				return ""
			},
		}
	}

	baseTools := []ToolCheck{
		{Name: "git", Label: "Git", Required: true},
		{Name: "gh", Label: "GitHub CLI (gh)", Required: true},
		{Name: "python", Label: "Python 3", Required: true},
		{Name: "claude", Label: "Claude Code CLI", Required: true},
		{Name: "node", Label: "Node.js (CCR)", Required: false},
		{Name: "ngrok", Label: "ngrok (Remote Mobile)", Required: false},
		{Name: "go", Label: "Go Toolchain", Required: false},
		{Name: "bd", Label: "Beads CLI (bd)", Required: false},
		{Name: "ccr", Label: "Claude Code Router", Required: false},
		{Name: "howl", Label: "howl CLI", Required: false},
		{Name: "gh_auth", Label: "GitHub Auth", Required: true},
	}

	cases := []struct {
		name         string
		env          installer.HostEnv
		wantMgrs     []string
		wantGitCmd   string
		wantBdCmd    string
		wantPyVerify string
		wantHowlCmd  string
	}{
		{
			name:         "windows winget npm go",
			env:          makeEnv("windows", "winget", "npm", "go"),
			wantMgrs:     []string{"winget", "npm", "go"},
			wantGitCmd:   "winget install --id Git.Git -e --accept-package-agreements --accept-source-agreements",
			wantBdCmd:    "go install github.com/gastownhall/beads/cmd/bd@latest",
			wantPyVerify: "python --version",
			wantHowlCmd:  "go build -o howl.exe ./cmd/howl",
		},
		{
			name:         "windows scoop",
			env:          makeEnv("windows", "scoop"),
			wantMgrs:     []string{"scoop"},
			wantGitCmd:   "scoop install git",
			wantBdCmd:    "go install github.com/gastownhall/beads/cmd/bd@latest",
			wantPyVerify: "python --version",
			wantHowlCmd:  "go build -o howl.exe ./cmd/howl",
		},
		{
			name:         "windows choco",
			env:          makeEnv("windows", "choco"),
			wantMgrs:     []string{"choco"},
			wantGitCmd:   "choco install git -y",
			wantBdCmd:    "go install github.com/gastownhall/beads/cmd/bd@latest",
			wantPyVerify: "python --version",
			wantHowlCmd:  "go build -o howl.exe ./cmd/howl",
		},
		{
			name:         "darwin brew",
			env:          makeEnv("darwin", "brew", "npm"),
			wantMgrs:     []string{"brew", "npm"},
			wantGitCmd:   "brew install git",
			wantBdCmd:    "brew install beads",
			wantPyVerify: "python3 --version",
			wantHowlCmd:  "go build -o howl ./cmd/howl",
		},
		{
			name:         "linux apt",
			env:          makeEnv("linux", "apt-get", "npm", "go"),
			wantMgrs:     []string{"apt", "npm", "go"},
			wantGitCmd:   "sudo apt-get install -y git",
			wantBdCmd:    "go install github.com/gastownhall/beads/cmd/bd@latest",
			wantPyVerify: "python3 --version",
			wantHowlCmd:  "go build -o howl ./cmd/howl",
		},
		{
			name:         "linux dnf",
			env:          makeEnv("linux", "dnf"),
			wantMgrs:     []string{"dnf"},
			wantGitCmd:   "sudo dnf install -y git",
			wantBdCmd:    "go install github.com/gastownhall/beads/cmd/bd@latest",
			wantPyVerify: "python3 --version",
			wantHowlCmd:  "go build -o howl ./cmd/howl",
		},
		{
			name:         "linux pacman",
			env:          makeEnv("linux", "pacman"),
			wantMgrs:     []string{"pacman"},
			wantGitCmd:   "sudo pacman -S --noconfirm git",
			wantBdCmd:    "go install github.com/gastownhall/beads/cmd/bd@latest",
			wantPyVerify: "python3 --version",
			wantHowlCmd:  "go build -o howl ./cmd/howl",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rep := Report{
				OS:    tc.env.GOOS,
				Tools: append([]ToolCheck(nil), baseTools...),
			}
			EnrichToolPlans(&rep, tc.env)

			if !reflect.DeepEqual(rep.PackageManagers, tc.wantMgrs) {
				t.Fatalf("PackageManagers = %v, want %v", rep.PackageManagers, tc.wantMgrs)
			}

			raw, err := json.Marshal(rep)
			if err != nil {
				t.Fatalf("json.Marshal(rep) error: %v", err)
			}
			var decoded struct {
				PackageManagers []string    `json:"package_managers"`
				Tools           []ToolCheck `json:"tools"`
			}
			if err := json.Unmarshal(raw, &decoded); err != nil {
				t.Fatalf("json.Unmarshal error: %v", err)
			}
			if !reflect.DeepEqual(decoded.PackageManagers, tc.wantMgrs) {
				t.Fatalf("decoded package_managers = %v, want %v", decoded.PackageManagers, tc.wantMgrs)
			}

			byName := make(map[string]ToolCheck, len(decoded.Tools))
			for _, item := range decoded.Tools {
				byName[item.Name] = item
				if item.VerifyCmd == "" {
					t.Errorf("tool %q missing verify_cmd", item.Name)
				}
				if item.Name != "gh_auth" && item.InstallCmd == "" {
					t.Errorf("tool %q missing install_cmd", item.Name)
				}
			}

			if byName["git"].InstallCmd != tc.wantGitCmd {
				t.Errorf("git install_cmd = %q, want %q", byName["git"].InstallCmd, tc.wantGitCmd)
			}
			if byName["bd"].InstallCmd != tc.wantBdCmd {
				t.Errorf("bd install_cmd = %q, want %q", byName["bd"].InstallCmd, tc.wantBdCmd)
			}
			if byName["bd"].SetupCmd != "bd init" {
				t.Errorf("bd setup_cmd = %q, want bd init", byName["bd"].SetupCmd)
			}
			if byName["python"].VerifyCmd != tc.wantPyVerify {
				t.Errorf("python verify_cmd = %q, want %q", byName["python"].VerifyCmd, tc.wantPyVerify)
			}
			if byName["howl"].InstallCmd != tc.wantHowlCmd {
				t.Errorf("howl install_cmd = %q, want %q", byName["howl"].InstallCmd, tc.wantHowlCmd)
			}
			if byName["gh"].SetupCmd != "gh auth login" || byName["gh_auth"].SetupCmd != "gh auth login" {
				t.Errorf("expected gh and gh_auth setup_cmd to be gh auth login")
			}
			if byName["gh_auth"].InstallCmd != "" {
				t.Errorf("expected gh_auth install_cmd empty, got %q", byName["gh_auth"].InstallCmd)
			}
			if byName["claude"].SetupCmd != "claude auth login" {
				t.Errorf("claude setup_cmd = %q, want claude auth login", byName["claude"].SetupCmd)
			}
			if byName["ccr"].SetupCmd != "ccr ui" || byName["ccr"].VerifyCmd != "ccr -v" {
				t.Errorf("unexpected ccr commands: %+v", byName["ccr"])
			}
			if byName["ngrok"].SetupCmd != "ngrok config add-authtoken <TOKEN>" {
				t.Errorf("ngrok setup_cmd = %q", byName["ngrok"].SetupCmd)
			}
		})
	}
}

func TestProbeHTTPWithFallback(t *testing.T) {
	var hits []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits = append(hits, r.URL.Path)
		switch r.URL.Path {
		case "/api/health":
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
		case "/api/old-health":
			w.WriteHeader(http.StatusNotFound)
		case "/api/config":
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{}`))
		default:
			w.WriteHeader(http.StatusInternalServerError)
		}
	}))
	defer srv.Close()

	// Primary /api/health succeeds without hitting fallback.
	up, code := probeHTTPWithFallback(srv.URL+"/api/health", srv.URL+"/api/config")
	if !up || code != http.StatusOK {
		t.Fatalf("expected primary health OK, got up=%v code=%d", up, code)
	}
	if len(hits) != 1 || hits[0] != "/api/health" {
		t.Fatalf("expected only /api/health to be probed, got %v", hits)
	}

	// 404 on primary falls back cleanly to /api/config.
	hits = nil
	up, code = probeHTTPWithFallback(srv.URL+"/api/old-health", srv.URL+"/api/config")
	if !up || code != http.StatusOK {
		t.Fatalf("expected fallback config OK, got up=%v code=%d", up, code)
	}
	if len(hits) != 2 || hits[0] != "/api/old-health" || hits[1] != "/api/config" {
		t.Fatalf("expected fallback probe sequence, got %v", hits)
	}
}
