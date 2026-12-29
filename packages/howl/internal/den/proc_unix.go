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
// macOS/Linux.
func Stop(port int) error {
	if tryGracefulProxyShutdown(port) {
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
	if ps, perr := LoadProxyState(claudeHomeDir()); perr == nil && (port <= 0 || ps.PublicPort == port) {
		_ = os.Remove(ProxyStatePath(claudeHomeDir()))
	}
	return nil
}
