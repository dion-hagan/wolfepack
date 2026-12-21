//go:build windows

package procutil

import (
	"os/exec"
	"syscall"
	"testing"
)

func TestHideWindowSetsNoWindowFlags(t *testing.T) {
	cmd := exec.Command("cmd.exe", "/c", "ver")
	HideWindow(cmd)
	attr := cmd.SysProcAttr
	if attr == nil {
		t.Fatal("SysProcAttr was not initialised")
	}
	if !attr.HideWindow {
		t.Error("HideWindow flag not set")
	}
	if attr.CreationFlags&CreateNoWindow == 0 {
		t.Errorf("CreationFlags missing CREATE_NO_WINDOW (%#x): got %#x", CreateNoWindow, attr.CreationFlags)
	}
}

func TestHideWindowPreservesExistingFlags(t *testing.T) {
	const createNewProcessGroup = 0x00000200
	cmd := exec.Command("cmd.exe", "/c", "ver")
	cmd.SysProcAttr = &syscall.SysProcAttr{
		CreationFlags: createNewProcessGroup,
		HideWindow:    false,
	}
	HideWindow(cmd)
	attr := cmd.SysProcAttr
	if attr.CreationFlags&createNewProcessGroup == 0 {
		t.Errorf("existing CreationFlags lost: got %#x", attr.CreationFlags)
	}
	if attr.CreationFlags&CreateNoWindow == 0 {
		t.Errorf("CREATE_NO_WINDOW not added: got %#x", attr.CreationFlags)
	}
	if !attr.HideWindow {
		t.Error("HideWindow flag not set")
	}
}

func TestHideWindowIdempotent(t *testing.T) {
	cmd := exec.Command("cmd.exe", "/c", "ver")
	HideWindow(cmd)
	first := cmd.SysProcAttr.CreationFlags
	HideWindow(cmd)
	if cmd.SysProcAttr.CreationFlags != first {
		t.Errorf("second call changed CreationFlags: %#x -> %#x", first, cmd.SysProcAttr.CreationFlags)
	}
}

func TestHideWindowStripsDetachedProcess(t *testing.T) {
	const createNewProcessGroup = 0x00000200
	cmd := exec.Command("powershell.exe", "-NoProfile", "-Command", "echo ok")
	cmd.SysProcAttr = &syscall.SysProcAttr{
		CreationFlags: createNewProcessGroup | DetachedProcess,
	}
	HideWindow(cmd)
	attr := cmd.SysProcAttr
	if !attr.HideWindow {
		t.Error("HideWindow flag not set")
	}
	if attr.CreationFlags&DetachedProcess != 0 {
		t.Errorf("DETACHED_PROCESS must be stripped: got %#x", attr.CreationFlags)
	}
	if attr.CreationFlags&CreateNoWindow == 0 {
		t.Errorf("CREATE_NO_WINDOW missing: got %#x", attr.CreationFlags)
	}
	if attr.CreationFlags&createNewProcessGroup == 0 {
		t.Errorf("CREATE_NEW_PROCESS_GROUP lost: got %#x", attr.CreationFlags)
	}
}
