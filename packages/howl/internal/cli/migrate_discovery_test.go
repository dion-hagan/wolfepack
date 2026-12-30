package cli

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/hardware"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
)

func TestMigrateCommandRegistered(t *testing.T) {
	root := NewRootCmd()
	for _, c := range root.Commands() {
		if c.Name() == "migrate" {
			return
		}
	}
	t.Fatal("`howl migrate` is not registered on the root command")
}

func TestMigrateCLIDryRunAndApplyHermetic(t *testing.T) {
	repo := makeCLITestRepo(t)
	fakeHome := filepath.Join(t.TempDir(), "home")
	t.Setenv("HOME", fakeHome)
	t.Setenv("USERPROFILE", fakeHome)
	t.Setenv("CLAUDE_HOME", "")

	// Seed legacy files and strictly preserved user state.
	mustWrite := func(rel, content string) string {
		p := filepath.Join(fakeHome, filepath.FromSlash(rel))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		return p
	}
	claudeMD := mustWrite(".claude/CLAUDE.md", "# Legacy\n")
	rulesMD := mustWrite(".wolfepack/memory/RULES.md", "# My Rules\n")
	wpEnv := mustWrite(".wolfepack/.env", "API_KEY=keep\n")
	settings := mustWrite(".claude/settings.json", `{"keep":true}`)
	proj := mustWrite(".claude/projects/p1/note.txt", "keep project")

	// Dry-run JSON.
	dryOut, err := runRootArgs(t, "migrate", "--dry-run", "--json", "--source", repo)
	if err != nil {
		t.Fatalf("migrate --dry-run failed: %v", err)
	}
	var dryRep installer.MigrateReport
	if err := json.Unmarshal([]byte(dryOut), &dryRep); err != nil {
		t.Fatalf("invalid JSON from migrate --dry-run: %v\n%s", err, dryOut)
	}
	if !dryRep.DryRun || len(dryRep.Detected) == 0 || dryRep.BackupDir == "" {
		t.Fatalf("unexpected dry-run report: %+v", dryRep)
	}
	if _, err := os.Stat(dryRep.BackupDir); !os.IsNotExist(err) {
		t.Fatalf("dry-run must not create backup dir %s", dryRep.BackupDir)
	}

	// Real migrate JSON.
	out, err := runRootArgs(t, "migrate", "--json", "--source", repo)
	if err != nil {
		t.Fatalf("migrate failed: %v", err)
	}
	var rep installer.MigrateReport
	if err := json.Unmarshal([]byte(out), &rep); err != nil {
		t.Fatalf("invalid JSON from migrate: %v\n%s", err, out)
	}
	if rep.DryRun {
		t.Fatalf("expected dry_run=false")
	}
	if _, err := os.Stat(filepath.Join(rep.BackupDir, "claude", "CLAUDE.md")); err != nil {
		t.Fatalf("expected backed up CLAUDE.md in %s: %v", rep.BackupDir, err)
	}
	if got, _ := os.ReadFile(claudeMD); string(got) != "# Rules\n" {
		t.Fatalf("expected synced CLAUDE.md, got %q", string(got))
	}
	// Protected files preserved verbatim.
	for path, want := range map[string]string{
		rulesMD:  "# My Rules\n",
		wpEnv:    "API_KEY=keep\n",
		settings: `{"keep":true}`,
		proj:     "keep project",
	} {
		got, err := os.ReadFile(path)
		if err != nil || string(got) != want {
			t.Fatalf("protected file %s altered: err=%v got=%q want=%q", path, err, string(got), want)
		}
	}
}

func TestDoctorDiscoveryJSONAndTextWithMockProbes(t *testing.T) {
	t.Setenv("WOLFEPACK_BASALT_URL", "")
	t.Setenv("BASALT_BASE_URL", "")
	t.Setenv("BASALT_URL", "")

	orig := discoveryProbes
	t.Cleanup(func() { discoveryProbes = orig })

	discoveryProbes = DiscoveryProbes{
		DetectHardware: func() hardware.Specs {
			return hardware.Specs{
				OS:        "windows",
				Arch:      "amd64",
				CPUCores:  16,
				RAMGB:     64,
				GPUName:   "NVIDIA GeForce RTX 5090 (32 GB)",
				VRAMGB:    32,
				LocalTier: "strong-gpu-32gb",
			}
		},
		LookPath: func(bin string) string {
			switch bin {
			case "claude":
				return `C:\bin\claude.exe`
			case "agy":
				return `C:\bin\agy.cmd`
			case "bd":
				return `C:\bin\bd.exe`
			default:
				return ""
			}
		},
		RunVersion: func(bin string) (bool, string) {
			if strings.Contains(bin, "claude") {
				return true, "2.1.0"
			}
			if strings.Contains(bin, "agy") {
				return true, "1.4.2"
			}
			if strings.Contains(bin, "bd") {
				return true, "0.22.0"
			}
			return false, ""
		},
		ProbeHTTP: func(url string) (bool, int) {
			switch {
			case strings.Contains(url, ":8085"):
				return true, 200
			case strings.Contains(url, ":8100"):
				return false, 0
			case strings.Contains(url, ":8088"):
				return true, 200
			case strings.Contains(url, ":3456"):
				return false, 503
			default:
				return false, 0
			}
		},
	}

	// Structured JSON mode.
	jsonOut, err := runRootArgs(t, "doctor", "--discovery", "--json")
	if err != nil {
		t.Fatalf("doctor --discovery --json failed: %v", err)
	}
	var rep DiscoveryReport
	if err := json.Unmarshal([]byte(jsonOut), &rep); err != nil {
		t.Fatalf("invalid JSON from doctor --discovery --json: %v\n%s", err, jsonOut)
	}
	if rep.OS != "windows" || rep.Arch != "amd64" || rep.Hardware.VRAMGB != 32 {
		t.Fatalf("unexpected hardware in report: %+v", rep)
	}
	if !strings.Contains(rep.Hardware.GPUName, "RTX 5090") {
		t.Fatalf("expected RTX 5090 GPU name, got %q", rep.Hardware.GPUName)
	}

	cliByName := map[string]DiscoveryCLI{}
	for _, c := range rep.CLIs {
		cliByName[c.Name] = c
	}
	for _, want := range []string{"claude", "agy", "codex", "bd"} {
		if _, ok := cliByName[want]; !ok {
			t.Errorf("missing CLI %q in discovery report", want)
		}
	}
	if !cliByName["claude"].Installed || cliByName["claude"].Version != "2.1.0" {
		t.Errorf("unexpected claude CLI status: %+v", cliByName["claude"])
	}
	if !cliByName["agy"].Installed || cliByName["agy"].Version != "1.4.2" {
		t.Errorf("unexpected agy CLI status: %+v", cliByName["agy"])
	}
	if cliByName["codex"].Installed {
		t.Errorf("expected codex not installed, got %+v", cliByName["codex"])
	}
	if !cliByName["bd"].Installed || cliByName["bd"].Version != "0.22.0" {
		t.Errorf("unexpected bd CLI status: %+v", cliByName["bd"])
	}

	epByName := map[string]DiscoveryEndpoint{}
	for _, ep := range rep.Endpoints {
		epByName[ep.Name] = ep
	}
	wantEndpoints := map[string]struct {
		port int
		up   bool
	}{
		"basalt":   {8085, true},
		"vllm":     {8100, false},
		"packwire": {8088, true},
		"ccr":      {3456, false},
	}
	for name, want := range wantEndpoints {
		got, ok := epByName[name]
		if !ok {
			t.Errorf("missing endpoint %q in discovery report", name)
			continue
		}
		if got.Port != want.port || got.Up != want.up {
			t.Errorf("endpoint %s = {port:%d up:%v}, want {port:%d up:%v}", name, got.Port, got.Up, want.port, want.up)
		}
	}
	if epByName["ccr"].Status != 503 || !strings.Contains(epByName["ccr"].Detail, "503") {
		t.Errorf("expected ccr unhealthy 503 detail, got %+v", epByName["ccr"])
	}

	// Human-readable output mode.
	textOut, err := runRootArgs(t, "doctor", "--discovery", "--no-color")
	if err != nil {
		t.Fatalf("doctor --discovery failed: %v", err)
	}
	for _, want := range []string{"RTX 5090", "claude", "agy", "codex", "bd", "basalt", ":8085", "vllm", ":8100", "packwire", ":8088", "ccr", ":3456"} {
		if !strings.Contains(textOut, want) {
			t.Errorf("expected %q in human discovery output:\n%s", want, textOut)
		}
	}
}
