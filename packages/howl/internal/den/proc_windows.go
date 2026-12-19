//go:build windows

package den

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
)

const createNewProcessGroup = 0x00000200
const detachedProcess = 0x00000008
const createNoWindow = 0x08000000

func detachCmd(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{
		CreationFlags: detachedProcess | createNewProcessGroup | createNoWindow,
		HideWindow:    true,
	}
}

func openAppBrowser(url string, port int) error {
	localApp := os.Getenv("LOCALAPPDATA")
	pf86 := os.Getenv("ProgramFiles(x86)")
	pf := os.Getenv("ProgramFiles")

	// Prefer installed WolfeDen Edge web app shortcut if present.
	if localApp != "" {
		webAppsDir := filepath.Join(localApp, "Microsoft", "Edge", "User Data", "Default", "Web Applications")
		if entries, err := os.ReadDir(webAppsDir); err == nil {
			for _, e := range entries {
				if e.IsDir() && strings.HasPrefix(e.Name(), "_crx__") {
					if _, err := os.Stat(filepath.Join(webAppsDir, e.Name(), "WolfeDen.ico")); err == nil {
						appID := strings.TrimPrefix(e.Name(), "_crx__")
						for _, base := range []string{pf86, pf} {
							if base == "" {
								continue
							}
							proxy := filepath.Join(base, "Microsoft", "Edge", "Application", "msedge_proxy.exe")
							if _, err := os.Stat(proxy); err == nil {
								c := exec.Command(proxy, "--profile-directory=Default", "--app-id="+appID, fmt.Sprintf("--app-url=http://localhost:%d/", port))
								return c.Start()
							}
						}
					}
				}
			}
		}
	}

	// Fallback to Edge/Chrome --app mode.
	for _, exe := range []string{
		filepath.Join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
		filepath.Join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
		filepath.Join(pf, "Google", "Chrome", "Application", "chrome.exe"),
		filepath.Join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
		filepath.Join(localApp, "Google", "Chrome", "Application", "chrome.exe"),
	} {
		if exe != "" {
			if _, err := os.Stat(exe); err == nil {
				return exec.Command(exe, "--app="+url).Start()
			}
		}
	}

	return exec.Command("cmd.exe", "/c", "start", "", url).Start()
}

// Stop cleanly shuts down any local WolfeDen server listening on port and
// retires the ngrok tunnel PID the server recorded, if any.
func Stop(port int) error {
	script := fmt.Sprintf(
		"Get-NetTCPConnection -LocalPort %d -State Listen -ErrorAction SilentlyContinue | "+
			"Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { "+
			"$p = Get-CimInstance Win32_Process -Filter \"ProcessId = $_\" -ErrorAction SilentlyContinue; "+
			"if ($p -and $p.CommandLine -like '*wolfeden*server.py*') { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue } }",
		port,
	)
	err := exec.Command("powershell.exe", "-NoProfile", "-Command", script).Run()
	stopNgrokFromPIDFile()
	return err
}

// stopNgrokFromPIDFile kills the process recorded in ~/.claude/wolfeden-ngrok.pid
// only when it is still an ngrok image (a recycled PID is never touched), then
// removes the stale PID file. Best-effort throughout.
func stopNgrokFromPIDFile() {
	pidPath := ngrokPIDPath()
	raw, err := os.ReadFile(pidPath)
	if err != nil {
		return // no PID file: nothing recorded, nothing to clean
	}
	pid, cerr := strconv.Atoi(strings.TrimSpace(string(raw)))
	if cerr != nil || pid <= 0 {
		_ = os.Remove(pidPath)
		return
	}
	script := fmt.Sprintf(
		"$p = Get-CimInstance Win32_Process -Filter \"ProcessId = %d\" -ErrorAction SilentlyContinue; "+
			"if ($p -and $p.Name -like 'ngrok*') { Stop-Process -Id %d -Force -ErrorAction SilentlyContinue }",
		pid, pid,
	)
	_ = exec.Command("powershell.exe", "-NoProfile", "-Command", script).Run()
	_ = os.Remove(pidPath)
}
