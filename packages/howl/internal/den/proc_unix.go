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

func pidAlive(pid int) bool {
	if pid <= 0 {
		return false
	}
	return syscall.Kill(pid, 0) == nil
}

// Stop terminates a running WolfeDen proxy or server listening on port on
// macOS/Linux and retires the ngrok tunnel PID the server/proxy recorded, if any.
func Stop(port int) error {
	if tryGracefulProxyShutdown(port) {
		stopNgrokFromPIDFile()
		return nil
	}
	out, err := exec.Command("lsof", "-ti", fmt.Sprintf("tcp:%d", port)).Output()
	if err == nil {
		for _, line := range strings.Fields(string(out)) {
			if pid, perr := strconv.Atoi(line); perr == nil && pid > 0 {
				cmdline, _ := exec.Command("ps", "-p", strconv.Itoa(pid), "-o", "command=").Output()
				cmdStr := string(cmdline)
				isServer := strings.Contains(cmdStr, "wolfeden") && strings.Contains(cmdStr, "server.py")
				isProxy := strings.Contains(cmdStr, "howl") && strings.Contains(cmdStr, "den") && strings.Contains(cmdStr, "serve")
				if isServer || isProxy {
					_ = syscall.Kill(pid, syscall.SIGTERM)
				}
			}
		}
	}
	stopNgrokFromPIDFile()
	if ps, perr := LoadProxyState(claudeHomeDir()); perr == nil && (port <= 0 || ps.PublicPort == port) {
		_ = os.Remove(ProxyStatePath(claudeHomeDir()))
	}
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
