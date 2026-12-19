//go:build !windows

package den

import (
	"fmt"
	"os"
	"os/exec"
	"runtime"
	"strconv"
	"strings"
	"syscall"
)

func detachCmd(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
}

func openAppBrowser(url string, _ int) error {
	if runtime.GOOS == "darwin" {
		return exec.Command("open", url).Start()
	}
	return exec.Command("xdg-open", url).Start()
}

// Stop terminates a running WolfeDen server listening on port on macOS/Linux
// and retires the ngrok tunnel PID the server recorded, if any.
func Stop(port int) error {
	out, err := exec.Command("lsof", "-ti", fmt.Sprintf("tcp:%d", port)).Output()
	if err == nil {
		for _, line := range strings.Fields(string(out)) {
			if pid, perr := strconv.Atoi(line); perr == nil && pid > 0 {
				cmdline, _ := exec.Command("ps", "-p", strconv.Itoa(pid), "-o", "command=").Output()
				if strings.Contains(string(cmdline), "wolfeden") && strings.Contains(string(cmdline), "server.py") {
					_ = syscall.Kill(pid, syscall.SIGTERM)
				}
			}
		}
	}
	stopNgrokFromPIDFile()
	return nil
}

// stopNgrokFromPIDFile sends SIGTERM to the process recorded in
// ~/.claude/wolfeden-ngrok.pid only when it still names an ngrok process (a
// recycled PID is never touched), then removes the stale PID file.
// Best-effort throughout.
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
	if out, perr := exec.Command("ps", "-p", strconv.Itoa(pid), "-o", "comm=").Output(); perr == nil &&
		strings.Contains(strings.ToLower(string(out)), "ngrok") {
		_ = syscall.Kill(pid, syscall.SIGTERM)
	}
	_ = os.Remove(pidPath)
}
