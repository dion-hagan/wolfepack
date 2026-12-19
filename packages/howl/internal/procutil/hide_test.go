package procutil

import (
	"os/exec"
	"runtime"
	"testing"
)

func TestHideWindowNilIsSafe(t *testing.T) {
	HideWindow(nil) // must not panic
}

func TestHideWindowDoesNotPanic(t *testing.T) {
	cmd := exec.Command("go", "version")
	HideWindow(cmd)
	HideWindow(cmd) // calling twice must be safe
	if runtime.GOOS != "windows" {
		if cmd.SysProcAttr != nil {
			t.Errorf("HideWindow must be a no-op outside Windows, got SysProcAttr %#v", cmd.SysProcAttr)
		}
	}
}