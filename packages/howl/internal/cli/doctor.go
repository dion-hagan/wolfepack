package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os/exec"
	"runtime"
	"strings"
	"time"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/doctor"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/hardware"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

// DiscoveryCLI captures the availability of one agent CLI tool.
type DiscoveryCLI struct {
	Name      string `json:"name"`
	Installed bool   `json:"installed"`
	Path      string `json:"path,omitempty"`
	Version   string `json:"version,omitempty"`
}

// DiscoveryEndpoint captures the live status of one local inference or router endpoint.
type DiscoveryEndpoint struct {
	Name   string `json:"name"`
	URL    string `json:"url"`
	Port   int    `json:"port"`
	Up     bool   `json:"up"`
	Status int    `json:"status,omitempty"`
	Detail string `json:"detail"`
}

// DiscoveryReport is the structured payload emitted by `howl doctor --discovery`.
type DiscoveryReport struct {
	OS        string              `json:"os"`
	Arch      string              `json:"arch"`
	Hardware  hardware.Specs      `json:"hardware"`
	CLIs      []DiscoveryCLI      `json:"clis"`
	Endpoints []DiscoveryEndpoint `json:"endpoints"`
}

// DiscoveryProbes holds injectable probe functions so discovery can be tested
// hermetically with zero real network or subprocess calls.
type DiscoveryProbes struct {
	DetectHardware func() hardware.Specs
	LookPath       func(bin string) string
	RunVersion     func(bin string) (bool, string)
	ProbeHTTP      func(url string) (bool, int)
}

var discoveryProbes = defaultDiscoveryProbes()

func defaultDiscoveryProbes() DiscoveryProbes {
	return DiscoveryProbes{
		DetectHardware: hardware.Detect,
		LookPath:       config.LookPathSimple,
		RunVersion:     defaultRunVersion,
		ProbeHTTP:      defaultProbeHTTP,
	}
}

func defaultRunVersion(bin string) (bool, string) {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, bin, "--version")
	procutil.HideWindow(cmd)
	var out bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &out
	err := cmd.Run()
	for _, ln := range strings.Split(strings.TrimSpace(out.String()), "\n") {
		if trimmed := strings.TrimSpace(ln); trimmed != "" {
			if len(trimmed) > 64 {
				trimmed = trimmed[:64]
			}
			return err == nil, trimmed
		}
	}
	return err == nil, ""
}

func defaultProbeHTTP(url string) (bool, int) {
	client := &http.Client{Timeout: 1500 * time.Millisecond}
	resp, err := client.Get(url)
	if err != nil {
		return false, 0
	}
	_ = resp.Body.Close()
	return resp.StatusCode < 500, resp.StatusCode
}

// RunDiscovery collects hardware/GPU specs, agent CLI availability, and local
// inference endpoint status using the supplied probe functions.
func RunDiscovery(probes DiscoveryProbes) DiscoveryReport {
	defaults := defaultDiscoveryProbes()
	if probes.DetectHardware == nil {
		probes.DetectHardware = defaults.DetectHardware
	}
	if probes.LookPath == nil {
		probes.LookPath = defaults.LookPath
	}
	if probes.RunVersion == nil {
		probes.RunVersion = defaults.RunVersion
	}
	if probes.ProbeHTTP == nil {
		probes.ProbeHTTP = defaults.ProbeHTTP
	}

	hw := probes.DetectHardware()
	rep := DiscoveryReport{
		OS:       hw.OS,
		Arch:     hw.Arch,
		Hardware: hw,
	}
	if rep.OS == "" {
		rep.OS = runtime.GOOS
	}
	if rep.Arch == "" {
		rep.Arch = runtime.GOARCH
	}

	for _, name := range []string{"claude", "agy", "codex", "bd"} {
		cli := DiscoveryCLI{Name: name}
		if path := probes.LookPath(name); path != "" {
			cli.Installed = true
			cli.Path = path
			if ok, ver := probes.RunVersion(path); ok && ver != "" {
				cli.Version = ver
			}
		}
		rep.CLIs = append(rep.CLIs, cli)
	}

	endpoints := []struct {
		name string
		url  string
		port int
	}{
		{"basalt", config.BasaltModelsURL(), 8085},
		{"vllm", "http://127.0.0.1:8100/v1/models", 8100},
		{"packwire", "http://127.0.0.1:8088/v1/models", 8088},
		{"ccr", "http://127.0.0.1:3456/", 3456},
	}
	for _, ep := range endpoints {
		up, code := probes.ProbeHTTP(ep.url)
		detail := "offline"
		if up {
			detail = fmt.Sprintf("listening (HTTP %d)", code)
		} else if code > 0 {
			detail = fmt.Sprintf("unhealthy (HTTP %d)", code)
		}
		rep.Endpoints = append(rep.Endpoints, DiscoveryEndpoint{
			Name:   ep.name,
			URL:    ep.url,
			Port:   ep.port,
			Up:     up,
			Status: code,
			Detail: detail,
		})
	}

	return rep
}

// RenderDiscovery formats a structured human-readable discovery summary.
func RenderDiscovery(t *theme.Theme, rep DiscoveryReport) string {
	var b strings.Builder
	b.WriteString(t.MiniHeader("howl doctor --discovery", "Hardware, agent CLI & local inference discovery"))
	b.WriteString("\n\n")

	hwLines := []string{
		fmt.Sprintf("  OS / Arch   : %s / %s (%d CPU cores)", rep.OS, rep.Arch, rep.Hardware.CPUCores),
		fmt.Sprintf("  GPU / SoC   : %s", rep.Hardware.GPUName),
		fmt.Sprintf("  VRAM / Tier : %d GB (%s)", rep.Hardware.VRAMGB, rep.Hardware.LocalTier),
	}
	b.WriteString(t.Box("HARDWARE & GPU", hwLines, theme.ColorCyan))
	b.WriteString("\n\n")

	cliLines := make([]string, 0, len(rep.CLIs))
	for _, c := range rep.CLIs {
		kind, detail := "optional", "not installed"
		if c.Installed {
			kind = "ok"
			detail = c.Path
			if c.Version != "" {
				detail += " (" + c.Version + ")"
			}
		}
		cliLines = append(cliLines, fmt.Sprintf("  %s %-10s %s", t.Badge(kind, ""), c.Name, t.Muted.Render(detail)))
	}
	b.WriteString(t.Box("AGENT CLIS", cliLines, theme.ColorGold))
	b.WriteString("\n\n")

	epLines := make([]string, 0, len(rep.Endpoints))
	for _, ep := range rep.Endpoints {
		kind := "warn"
		if ep.Up {
			kind = "ok"
		}
		epLines = append(epLines, fmt.Sprintf("  %s %-10s :%d  %s", t.Badge(kind, ""), ep.Name, ep.Port, t.Muted.Render(ep.Detail)))
	}
	b.WriteString(t.Box("LOCAL ENDPOINTS", epLines, theme.ColorAmber))
	b.WriteString("\n")
	return b.String()
}

func newDoctorCmd() *cobra.Command {
	var jsonOut bool
	var discovery bool
	var claudeHome string

	cmd := &cobra.Command{
		Use:   "doctor",
		Short: "Check tools, GPU/VRAM, live ports (:4100/:3456/:8085/:8100), and configs",
		RunE: func(cmd *cobra.Command, args []string) error {
			if jsonOut {
				theme.DisableColor()
			}
			out := cmd.OutOrStdout()
			if discovery {
				rep := RunDiscovery(discoveryProbes)
				if jsonOut {
					enc := json.NewEncoder(out)
					enc.SetIndent("", "  ")
					return enc.Encode(rep)
				}
				fmt.Fprint(out, RenderDiscovery(theme.Default(), rep))
				return nil
			}
			paths, err := config.ResolvePaths(flagRepo, claudeHome)
			if err != nil {
				return err
			}
			rep := doctor.Run(paths)
			if jsonOut {
				enc := json.NewEncoder(out)
				enc.SetIndent("", "  ")
				return enc.Encode(rep)
			}
			fmt.Fprint(out, doctor.Render(theme.Default(), rep))
			return nil
		},
	}

	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output clean structured JSON for agents")
	cmd.Flags().BoolVar(&discovery, "discovery", false, "Emit structured GPU/hardware, agent CLI, and local inference endpoint discovery")
	cmd.Flags().StringVar(&claudeHome, "claude-home", "", "Override ~/.claude directory")
	return cmd
}
