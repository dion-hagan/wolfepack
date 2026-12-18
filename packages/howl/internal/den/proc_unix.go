//go:build !windows

package den

import (
	"fmt"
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

// Stop terminates a running WolfeDen server listening on port on macOS/Linux.
func Stop(port int) error {
	out, err := exec.Command("lsof", "-ti", fmt.Sprintf("tcp:%d", port)).Output()
	if err != nil {
		return nil
	}
	for _, line := range strings.Fields(string(out)) {
		if pid, err := strconv.Atoi(line); err == nil && pid > 0 {
			cmdline, _ := exec.Command("ps", "-p", strconv.Itoa(pid), "-o", "command=").Output()
			if strings.Contains(string(cmdline), "wolfeden") && strings.Contains(string(cmdline), "server.py") {
				_ = syscall.Kill(pid, syscall.SIGTERM)
			}
		}
	}
	return nil
}
