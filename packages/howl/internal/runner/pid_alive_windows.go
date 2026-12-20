//go:build windows

package runner

import (
	"errors"
	"syscall"
)

// processQueryLimitedInformation is PROCESS_QUERY_LIMITED_INFORMATION: enough
// access to read a process's exit code without needing full query rights, which
// a non-elevated caller cannot always get.
const processQueryLimitedInformation = 0x1000

// stillActive is STILL_ACTIVE: the exit code Windows reports for a running
// process.
const stillActive = 259

// checkPIDAlive reports whether pid names a process that is still running. It is
// deliberately conservative: a PID we cannot inspect because it belongs to an
// elevated or other-owned process is treated as alive, so a live slot lock is
// never reaped out from under its owner. Anything else — a closed handle, a
// reapable PID, a non-positive value — reports dead.
func checkPIDAlive(pid int) bool {
	if pid <= 0 {
		return false
	}
	h, err := syscall.OpenProcess(processQueryLimitedInformation, false, uint32(pid))
	if err != nil {
		// Access denied means the process exists but is owned by someone else
		// (or is elevated): still alive for our purposes.
		if errors.Is(err, syscall.ERROR_ACCESS_DENIED) {
			return true
		}
		return false
	}
	defer syscall.CloseHandle(h)

	var exitCode uint32
	if err := syscall.GetExitCodeProcess(h, &exitCode); err != nil {
		return false
	}
	return exitCode == stillActive
}
