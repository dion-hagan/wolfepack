//go:build !windows

package installer

import "os"

// RefreshProcessPath is a no-op on non-Windows platforms and returns the current PATH.
func RefreshProcessPath() (string, error) {
	return os.Getenv("PATH"), nil
}
