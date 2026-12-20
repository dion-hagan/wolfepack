//go:build !windows

package runner

import (
	"errors"
	"syscall"
)

// checkPIDAlive reports whether pid names a process that is still running. Signal
// 0 performs the kernel's permission and existence checks without delivering
// anything: nil means the process exists and we may signal it, EPERM means it
// exists but belongs to another user (still alive for our purposes). Any other
// error — ESRCH above all — means the PID is free.
func checkPIDAlive(pid int) bool {
	if pid <= 0 {
		return false
	}
	err := syscall.Kill(pid, 0)
	return err == nil || errors.Is(err, syscall.EPERM)
}
