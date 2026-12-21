//go:build !windows

package den

import "os"

// openAppendLog opens path with O_APPEND so concurrent writers never clobber
// each other's log lines.
func openAppendLog(path string) (*os.File, error) {
	return os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
}
