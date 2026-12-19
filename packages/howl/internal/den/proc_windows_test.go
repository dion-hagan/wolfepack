//go:build windows

package den

import (
	"os/exec"
	"testing"
)

func TestDetachCmdHidesWindowWithoutDetachedProcess(t *testing.T) {
	cmd := exec.Command("python.exe", "-c", "pass")
	detachCmd(cmd)
	attr := cmd.SysProcAttr
	if attr == nil {
		t.Fatal("detachCmd did not set SysProcAttr")
	}
	if !attr.HideWindow {
		t.Error("HideWindow not set")
	}
	const createNewProcessGroup = 0x00000200
	const createNoWindow = 0x08000000
	const detachedProcess = 0x00000008
	if attr.CreationFlags&(createNewProcessGroup|createNoWindow) != createNewProcessGroup|createNoWindow {
		t.Errorf("CreationFlags missing CREATE_NEW_PROCESS_GROUP|CREATE_NO_WINDOW: got %#x", attr.CreationFlags)
	}
	// DETACHED_PROCESS must not be combined with CREATE_NO_WINDOW: Windows
	// rejects the pair, and the detached flag is what flashes a console.
	if attr.CreationFlags&detachedProcess != 0 {
		t.Errorf("DETACHED_PROCESS (0x8) must not be set: got %#x", attr.CreationFlags)
	}
}