//go:build !windows

package procutil

import "os/exec"

// HideWindow is a no-op outside Windows: POSIX systems have no console
// windows to suppress.
func HideWindow(cmd *exec.Cmd) {}