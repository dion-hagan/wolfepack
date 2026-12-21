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

	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)

const createNewProcessGroup = 0x00000200

func detachCmd(cmd *exec.Cmd) {
	// No DETACHED_PROCESS here: Windows rejects it combined with
	// CREATE_NO_WINDOW, and the detached flag is what makes console children
	// flash a window. Delegate to procutil.HideWindow after setting the fresh
	// process group so HideWindow + CREATE_NO_WINDOW stay centralized.
	cmd.SysProcAttr = &syscall.SysProcAttr{
		CreationFlags: createNewProcessGroup,
	}
	procutil.HideWindow(cmd)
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

	// Console fallback: hide the cmd.exe window; `start` hands the URL to the
	// GUI browser, which never flashes on its own.
	cmd := exec.Command("cmd.exe", "/c", "start", "", url)
	procutil.HideWindow(cmd)
	return cmd.Start()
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
	psCmd := exec.Command("powershell.exe", "-NoProfile", "-Command", script)
	procutil.HideWindow(psCmd)
	err := psCmd.Run()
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
	psCmd := exec.Command("powershell.exe", "-NoProfile", "-Command", script)
	procutil.HideWindow(psCmd)
	_ = psCmd.Run()
	_ = os.Remove(pidPath)
}
